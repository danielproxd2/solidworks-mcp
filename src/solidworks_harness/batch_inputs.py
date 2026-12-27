"""execute_batch inputs — an op list loaded from a local JSON file, and
expression strings in numeric op args evaluated against ``variables``.

Why: a long literal op list re-typed by the model is thousands of output
tokens; a script can write it to a file once and the call passes the path.
Likewise, a derived coordinate ("R*cos(radians(30))") is cheaper and less
error-prone as an expression than as a hand-computed literal.

Both run in the server's pre-flight, BEFORE any SolidWorks call: a bad path,
bad JSON or a bad expression costs only the error — nothing is applied. The
backends (mock / COM / add-in) always receive plain numbers. Only args whose
Protocol annotation is numeric (float / int, or a list of them) are evaluated;
strings in str/bool/dict args (plane names, selectors, ...) pass through
untouched. Pure stdlib + the shared evaluator; nothing is logged.

An ops file hides the ops from whoever approves the call, so the file's
manifest (path, sha256, count, per-tool counts) rides on every execute_batch
result as ``ops_loaded``, and ``read_ops_file`` is the one reader.
"""

import hashlib
import inspect
import json
import math
import types
import typing
from pathlib import Path

from solidworks_harness.expr import eval_dim_expression
from solidworks_harness.local_paths import require_local_path
from solidworks_harness.solidworks import _BATCH_ALLOWED_OPS, SolidWorksClient

MAX_OPS_FILE_BYTES = 5 * 1024 * 1024


def _check_ops_path(ops_path) -> Path:
    """The ops file must be a plain, absolute, local ``.json`` path: no
    relative path (resolved against the server's cwd, not the caller's), no
    UNC share and no device prefix (``local_paths.require_local_path``)."""
    if not isinstance(ops_path, str) or not ops_path.strip():
        raise ValueError(f"ops_path must be a non-empty path string; got {ops_path!r}.")
    require_local_path(ops_path, "ops_path")  # no UNC share / device prefix
    path = Path(ops_path)
    if not path.is_absolute():
        raise ValueError(f"ops_path must be an absolute path; got {ops_path!r}.")
    if path.suffix.lower() != ".json":
        raise ValueError(f"ops_path must be a .json file; got {ops_path!r}.")
    return path


def read_ops_file(ops_path) -> tuple[list, dict]:
    """Read an op list from a local JSON file: a list of {tool, args}, or an
    object whose "ops" key holds that list. Returns ``(ops, manifest)`` —
    manifest = {path, sha256 (of the raw file bytes), count, tools: {tool: n}}
    so what was approved can be matched to what ran. Raises ValueError.
    """
    path = _check_ops_path(ops_path)
    if not path.is_file():
        raise ValueError(f"Ops file not found: {ops_path!r}.")
    size = path.stat().st_size
    if size > MAX_OPS_FILE_BYTES:
        raise ValueError(f"Ops file is {size} bytes (max {MAX_OPS_FILE_BYTES}).")
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"Could not read the ops JSON {ops_path!r}: {e}") from None
    except (RecursionError, MemoryError):
        raise ValueError(f"The ops JSON {ops_path!r} is nested too deeply.") from None
    if isinstance(data, dict) and "ops" in data:
        data = data["ops"]
    if not isinstance(data, list):
        raise ValueError("The ops JSON must be a list of {tool, args} (or {\"ops\": [...]}).")
    tools: dict[str, int] = {}
    for op in data:
        tool = op.get("tool") if isinstance(op, dict) else None
        key = tool if isinstance(tool, str) else "<malformed>"
        tools[key] = tools.get(key, 0) + 1
    manifest = {
        "path": str(path),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "count": len(data),
        "tools": tools,
    }
    return data, manifest


def validate_variables(variables) -> dict | None:
    """None, or a dict of name -> finite number (bools, inf/NaN and ints too
    large for a float rejected). Raises ValueError."""
    if variables is None:
        return None
    if not isinstance(variables, dict):
        raise ValueError(
            f"variables must be a dict of name -> number; got {type(variables).__name__}.")
    bad = [k for k, v in variables.items()
           if not isinstance(k, str) or isinstance(v, bool)
           or not isinstance(v, (int, float))]
    if bad:
        raise ValueError(f"variables: non-numeric entries {bad!r}.")
    non_finite = [k for k, v in variables.items() if not _is_finite(v)]
    if non_finite:
        raise ValueError(f"variables: non-finite (inf/NaN/overflowing) entries {non_finite!r}.")
    return variables


def _is_finite(v: int | float) -> bool:
    try:
        return math.isfinite(float(v))
    except OverflowError:
        return False


def _numeric_kind(ann):
    """"float" / "int" for a scalar numeric param, ("list", inner) for a
    (nested) list of numbers, None for anything else. Optional[...] unwraps."""
    origin = typing.get_origin(ann)
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(ann) if a is not type(None)]
        return _numeric_kind(args[0]) if len(args) == 1 else None
    if ann is float:
        return "float"
    if ann is int:
        return "int"
    if origin is list:
        inner = typing.get_args(ann)
        kind = _numeric_kind(inner[0]) if len(inner) == 1 else None
        return ("list", kind) if kind else None
    return None


_KIND_CACHE: dict[str, dict] = {}


def _param_kinds(tool: str) -> dict:
    kinds = _KIND_CACHE.get(tool)
    if kinds is None:
        sig = inspect.signature(getattr(SolidWorksClient, tool))
        kinds = {}
        for name, p in sig.parameters.items():
            kind = _numeric_kind(p.annotation) if name != "self" else None
            if kind:
                kinds[name] = kind
        _KIND_CACHE[tool] = kinds
    return kinds


def _resolve_value(value, kind, variables, context: str):
    if isinstance(kind, tuple):
        if isinstance(value, list):
            return [_resolve_value(v, kind[1], variables, f"{context}[{i}]")
                    for i, v in enumerate(value)]
        return value
    if not isinstance(value, str):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{context}: non-finite value {value!r}")
        return value
    v = eval_dim_expression(value, variables, context=context)
    if kind == "int":
        r = round(v)
        if abs(v - r) > 1e-9:
            raise ValueError(f"{context}: expected an integer; {value!r} = {v}")
        return int(r)
    return v


def resolve_batch_expressions(ops: list, variables: dict | None) -> tuple[list, dict | None]:
    """Evaluate expression strings in every op's numeric args.

    Returns ``(resolved_ops, failure)``. ``failure`` is None or the in-band
    pre-flight dict for the FIRST op whose expression fails ({ok: False,
    failed_index, failed_tool, error naming op + arg, applied: 0}) — the same
    shape as ``_preflight_batch_ops``. Ops that are malformed or not batch ops
    pass through unresolved; the structural pre-flight reports those."""
    resolved: list = []
    for i, op in enumerate(ops):
        tool = op.get("tool") if isinstance(op, dict) else None
        args = op.get("args") if isinstance(op, dict) else None
        if not isinstance(tool, str) or tool not in _BATCH_ALLOWED_OPS or not isinstance(args, dict):
            resolved.append(op)
            continue
        kinds = _param_kinds(tool)
        new_args = dict(args)
        for name, value in args.items():
            kind = kinds.get(name)
            if kind is None:
                continue
            try:
                new_args[name] = _resolve_value(value, kind, variables, f"arg {name!r}")
            except (ValueError, OverflowError, RecursionError, MemoryError) as e:
                # expr.py already maps the last three to ValueError; kept as a
                # backstop so a hostile arg is an in-band failure, never a raise.
                return resolved + list(ops[i:]), {
                    "ok": False,
                    "failed_index": i,
                    "failed_tool": tool,
                    "error": f"op {i} {tool}: {e}",
                    "applied": 0,
                }
        resolved.append({**op, "args": new_args} if new_args != args else op)
    return resolved, None
