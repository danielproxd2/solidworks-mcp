"""Fluent build123d-style DSL that compiles to the execute_batch op-list.

The model authors a part as ONE compact fluent expression, e.g.:

    Part().sketch('front').rectangle(-30,-20,30,20).extrude(15)
          .fillet(edges(geom='circle', sort='z', dir='desc', pick='first'), r=3)

`compile_dsl` PARSES that string (ast.parse) and INTERPRETS the validated AST
into an ordered op-list of whitelisted {tool, args} operations. It NEVER
exec/evals model-authored code: only a closed grammar is accepted — a `Part()`
base, a chain of whitelisted `.method(...)` calls whose arguments are literals
or `edges(...)` selector helpers — and anything else raises `DslError`. The
op-list is the SAME trust boundary `execute_batch` runs, so the DSL is pure
authoring sugar and cannot escape the constrained tool surface (CLAUDE.md #2).

v1 scope: single-body prismatic builds on DEFAULT planes (sketch('front'/'top'/
'right')) + edge-selector finishing (fillet/chamfer). Sketch-on-a-FACE and face
selectors are out of v1 — they need in-batch face-selector resolution in the
add-in (the server-side face selectors in Phase 3c can't pre-resolve geometry
that the batch hasn't built yet).
"""

from __future__ import annotations

import ast


class DslError(ValueError):
    """Raised when a DSL script is outside the closed grammar. The caller should
    surface it and fall back to execute_batch / individual tools."""


# --------------------------------------------------------------------------- #
# Literal + selector argument evaluation (no names, calls, or operators beyond
# the closed set below — so nothing model-authored ever executes).
# --------------------------------------------------------------------------- #
def _literal(node):
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or node.value is None or isinstance(node.value, (int, float, str)):
            return node.value
        raise DslError(f"unsupported literal: {node.value!r}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _literal(node.operand)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise DslError("unary +/- is only valid on a number")
        return -v if isinstance(node.op, ast.USub) else +v
    if isinstance(node, ast.List):
        return [_literal(e) for e in node.elts]
    raise DslError(
        f"arguments must be literals or selector helpers, not {type(node).__name__}"
    )


_EDGE_FILTER_MAP = {
    "geom": "geom", "body": "body", "radius": "radius_mm",
    "radius_tol": "radius_tol_mm", "axis": "axis", "at": "at_mm",
    "tol": "tol_mm", "min": "min_mm", "max": "max_mm",
}
_EDGE_SELECTOR_KW = set(_EDGE_FILTER_MAP) | {"sort", "dir", "pick", "scope"}


def _selector_from_call(node: ast.Call) -> dict:
    """Compile an `edges(...)` helper call into an edge-selector dict (the same
    closed schema resolve_edge_selector validates)."""
    fn = node.func
    if not isinstance(fn, ast.Name) or fn.id != "edges":
        raise DslError("the only selector helper is edges(...)")
    if node.args:
        raise DslError("edges(...) takes keyword arguments only")
    kw: dict = {}
    for k in node.keywords:
        if k.arg is None:
            raise DslError("edges(**kwargs) is not allowed")
        kw[k.arg] = _literal(k.value)
    extra = set(kw) - _EDGE_SELECTOR_KW
    if extra:
        raise DslError(f"edges(): unknown arg(s) {sorted(extra)}; allowed {sorted(_EDGE_SELECTOR_KW)}")
    if "dir" in kw and "sort" not in kw:
        raise DslError(
            "edges(): 'dir' requires 'sort' (dir orders the sorted axis; "
            "without sort it would be silently ignored)"
        )
    sel: dict = {"type": "edge"}
    flt = {_EDGE_FILTER_MAP[k]: v for k, v in kw.items() if k in _EDGE_FILTER_MAP}
    if flt:
        sel["filter"] = flt
    if "sort" in kw:
        sel["sort"] = {"axis": kw["sort"], "dir": kw.get("dir", "asc")}
    if "pick" in kw:
        sel["pick"] = kw["pick"]
    if "scope" in kw:
        sel["scope"] = kw["scope"]
    return sel


def _eval_arg(node):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "edges":
        return _selector_from_call(node)
    return _literal(node)


# --------------------------------------------------------------------------- #
# Method chain -> op-list
# --------------------------------------------------------------------------- #
# method -> (tool, [(dsl_param, op_arg), ...], {dsl_param: default})
_METHOD_SPECS = {
    "sketch":    ("create_sketch",    [("plane", "plane_name")], {}),
    "rectangle": ("create_rectangle", [("x1", "x1_mm"), ("y1", "y1_mm"), ("x2", "x2_mm"), ("y2", "y2_mm")], {}),
    "circle":    ("create_circle",    [("cx", "cx_mm"), ("cy", "cy_mm"), ("r", "radius_mm")], {}),
    "line":      ("create_line",      [("x1", "x1_mm"), ("y1", "y1_mm"), ("x2", "x2_mm"), ("y2", "y2_mm")], {}),
    "arc":       ("create_arc",       [("cx", "cx_mm"), ("cy", "cy_mm"), ("r", "radius_mm"),
                                       ("start", "start_angle_deg"), ("end", "end_angle_deg"),
                                       ("direction", "direction")], {"direction": "ccw"}),
    "extrude":   ("extrude_sketch",   [("depth", "depth_mm"), ("reverse", "reverse_direction")], {"reverse": False}),
    "cut":       ("extrude_cut",      [("depth", "depth_mm")], {"depth": 0.0}),
    "fillet":    ("fillet",           [("sel", "selector"), ("r", "radius_mm")], {}),
    "chamfer":   ("chamfer",          [("sel", "selector"), ("d", "distance_mm"), ("angle", "angle_deg")], {"angle": 45.0}),
}
# extra keyword args a method accepts beyond its spec params (special-cased)
_METHOD_EXTRA_KW = {"cut": {"through_all"}}


def _method_to_op(call: ast.Call) -> dict:
    fn = call.func
    if not isinstance(fn, ast.Attribute):
        raise DslError("expected a chained .method(...) call")
    method = fn.attr
    spec = _METHOD_SPECS.get(method)
    if spec is None:
        raise DslError(f"unknown DSL method .{method}(); allowed: {sorted(_METHOD_SPECS)}")
    tool, params, defaults = spec

    pos = [_eval_arg(a) for a in call.args]
    kw: dict = {}
    for k in call.keywords:
        if k.arg is None:
            raise DslError(f".{method}(**kwargs) is not allowed")
        kw[k.arg] = _eval_arg(k.value)

    valid = {p for p, _ in params} | _METHOD_EXTRA_KW.get(method, set())
    extra = set(kw) - valid
    if extra:
        raise DslError(f".{method}(): unknown arg(s) {sorted(extra)}")
    if len(pos) > len(params):
        raise DslError(f".{method}(): too many positional arguments")

    args: dict = {}
    for i, (pname, opname) in enumerate(params):
        if i < len(pos):
            if pname in kw:
                raise DslError(
                    f".{method}(): got multiple values for argument '{pname}'"
                )
            val = pos[i]
        elif pname in kw:
            val = kw[pname]
        elif pname in defaults:
            val = defaults[pname]
        else:
            raise DslError(f".{method}(): missing required argument '{pname}'")
        if val is not None:
            args[opname] = val

    if method == "cut" and kw.get("through_all"):
        args["end_condition"] = "through_all"
    return {"tool": tool, "args": args}


def _flatten_chain(node: ast.AST) -> list[ast.Call]:
    """Unwind Part().a(...).b(...) (nested Calls) into [Part(), a(...), b(...)]."""
    chain: list[ast.Call] = []
    cur = node
    while isinstance(cur, ast.Call):
        chain.append(cur)
        fn = cur.func
        if isinstance(fn, ast.Attribute):
            cur = fn.value
        elif isinstance(fn, ast.Name):
            break  # reached the base call (Part())
        else:
            raise DslError("unsupported call in the DSL chain")
    else:
        raise DslError("DSL must be a method chain starting from Part()")
    chain.reverse()
    return chain


def compile_dsl(script: str) -> list[dict]:
    """Compile a fluent DSL script into an execute_batch op-list. Raises DslError
    for anything outside the closed grammar (the caller falls back to the op-list
    / individual tools)."""
    script = (script or "").strip()
    if not script:
        raise DslError("empty DSL script")
    try:
        tree = ast.parse(script, mode="eval")
    except SyntaxError as e:
        raise DslError(f"DSL syntax error: {e}") from e

    calls = _flatten_chain(tree.body)
    base = calls[0]
    if not (isinstance(base.func, ast.Name) and base.func.id == "Part"):
        raise DslError("DSL must start with Part()")
    if base.args or base.keywords:
        raise DslError("Part() takes no arguments")

    ops = [_method_to_op(c) for c in calls[1:]]
    if not ops:
        raise DslError("DSL has no operations after Part()")
    return ops
