"""Safe dimension-expression evaluator (tool-call-layer parametrics).

Expression strings like ``"A-29"``, ``"B/2"`` or ``"sqrt(R*R - d*d)"`` are
evaluated server-side against a ``variables`` dict — used by the profile
composites' segment coordinates / ``depth_mm``, ``profile_properties`` and
``execute_batch``'s numeric op args. The planner's geometry derivation is
captured once in expressions; a size variant is the same call with a new dict.

Deliberately NOT a general eval: an ``ast`` whitelist of numbers, variable
names, ``+ - * /``, unary ``+/-``, parentheses, the constant ``pi`` and calls
to a fixed set of ``math`` functions (``_FUNCS``; trig in RADIANS — wrap
degrees with ``radians()``). No attribute access, no other names, no keyword
or star args. Anything else raises ValueError naming the offending construct.

Hardening: an expression is capped at ``MAX_EXPR_CHARS``; every literal,
constant, variable value and intermediate operator/function result must be
finite; and OverflowError / RecursionError / MemoryError during parse or
evaluation surface as ValueError — callers only ever handle ValueError.
"""

import ast
import math

# name -> (callable, min args, max args | None)
_FUNCS = {
    "sqrt": (math.sqrt, 1, 1),
    "sin": (math.sin, 1, 1),
    "cos": (math.cos, 1, 1),
    "tan": (math.tan, 1, 1),
    "asin": (math.asin, 1, 1),
    "acos": (math.acos, 1, 1),
    "atan": (math.atan, 1, 1),
    "atan2": (math.atan2, 2, 2),
    "hypot": (math.hypot, 1, None),
    "radians": (math.radians, 1, 1),
    "degrees": (math.degrees, 1, 1),
    "abs": (abs, 1, 1),
    "min": (min, 2, None),
    "max": (max, 2, None),
}
_CONSTS = {"pi": math.pi}
ALLOWED_FUNCTIONS = tuple(_FUNCS)
MAX_EXPR_CHARS = 500
# Resource-exhaustion errors a hostile/degenerate expression can provoke in
# ast.parse or the recursive walk — reported as ValueError, never raised raw.
_HARD_ERRORS = (OverflowError, RecursionError, MemoryError)


def _finite_float(value: int | float, context: str, what: str) -> float:
    """float(value), or ValueError when it overflows or is non-finite."""
    try:
        out = float(value)
    except OverflowError:
        raise ValueError(f"{context}: {what} is too large for a float") from None
    if not math.isfinite(out):
        raise ValueError(f"{context}: {what} is non-finite ({out!r})")
    return out


def eval_dim_expression(
    expr: float | int | str,
    variables: dict[str, float] | None,
    *,
    context: str = "value",
) -> float:
    """Evaluate a dimension value: a literal number, or a string expression
    over ``variables`` (see the module docstring for the grammar). Division by
    zero, math-domain errors, non-finite values (literal, constant, variable
    or any intermediate result), over-long expressions and parse/eval
    overflow or recursion all raise ValueError. A variable named like a
    constant (``pi``) shadows the constant."""
    if isinstance(expr, bool):
        raise ValueError(f"{context}: expected a number or expression; got {expr!r}")
    if isinstance(expr, (int, float)):
        return _finite_float(expr, context, f"value {expr!r}")
    if not isinstance(expr, str):
        raise ValueError(
            f"{context}: expected a number or expression string; got {expr!r}"
        )
    text = expr.strip()
    if not text:
        raise ValueError(f"{context}: empty expression string")
    if len(text) > MAX_EXPR_CHARS:
        raise ValueError(
            f"{context}: expression is {len(text)} chars (max {MAX_EXPR_CHARS}): "
            f"{text[:40]!r}... — split it or precompute a variable"
        )
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        raise ValueError(f"{context}: invalid expression {expr!r}: {e}") from None
    except _HARD_ERRORS as e:
        raise ValueError(
            f"{context}: expression {expr!r} is too complex to parse "
            f"({type(e).__name__})"
        ) from None

    def _unsupported(what: str) -> ValueError:
        return ValueError(
            f"{context}: expression {expr!r} uses an unsupported construct "
            f"({what}); only numbers, variable names, + - * /, parentheses, "
            f"pi and the functions {', '.join(ALLOWED_FUNCTIONS)} are allowed"
        )

    def _check(value: float, what: str) -> float:
        if not math.isfinite(value):
            raise ValueError(
                f"{context}: {what} in {expr!r} is non-finite ({value!r})"
            )
        return value

    def _ev(node) -> float:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(
                    f"{context}: non-numeric constant {node.value!r} in {expr!r}"
                )
            return _finite_float(node.value, context, f"constant in {expr!r}")
        if isinstance(node, ast.Name):
            if variables and node.id in variables:
                v = variables[node.id]
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(
                        f"{context}: variable {node.id!r} must be a number; got {v!r}"
                    )
                return _finite_float(v, context, f"variable {node.id!r}")
            if node.id in _CONSTS:
                return _CONSTS[node.id]
            known = sorted(variables) if variables else []
            raise ValueError(
                f"{context}: unknown variable {node.id!r} in {expr!r}; "
                f"variables provided: {known!r}"
            )
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            val = _ev(node.operand)
            return -val if isinstance(node.op, ast.USub) else val
        if isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)
        ):
            left, right = _ev(node.left), _ev(node.right)
            if isinstance(node.op, ast.Add):
                out = left + right
            elif isinstance(node.op, ast.Sub):
                out = left - right
            elif isinstance(node.op, ast.Mult):
                out = left * right
            else:
                if right == 0.0:
                    raise ValueError(f"{context}: division by zero in {expr!r}")
                out = left / right
            return _check(out, f"{type(node.op).__name__.lower()} result")
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else None
            if name not in _FUNCS:
                shown = name if name is not None else type(node.func).__name__
                raise _unsupported(f"call to {shown!r}")
            if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
                raise _unsupported(f"keyword/star arguments to {name!r}")
            fn, lo, hi = _FUNCS[name]
            n = len(node.args)
            if n < lo or (hi is not None and n > hi):
                want = str(lo) if hi == lo else (f"{lo}+" if hi is None else f"{lo}-{hi}")
                raise ValueError(
                    f"{context}: {name}() takes {want} argument(s), got {n} in {expr!r}"
                )
            args = [_ev(a) for a in node.args]
            try:
                out = float(fn(*args))
            except (ValueError, OverflowError) as e:
                raise ValueError(
                    f"{context}: {name}() failed in {expr!r}: {e}"
                ) from None
            return _check(out, f"{name}() result")
        raise _unsupported(type(node).__name__)

    try:
        return _ev(tree.body)
    except _HARD_ERRORS as e:
        raise ValueError(
            f"{context}: expression {expr!r} could not be evaluated "
            f"({type(e).__name__}) — simplify it"
        ) from None
