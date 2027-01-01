"""Exact arithmetic and programmer-mode tools, ported from the Claude `calc`
skill (~/.claude/skills/calc/calc.py) into codecalc as structured (JSON)
MCP tools.

Everything numeric is exact by default (Fraction / sympy), mirrors the
original's design: print the exact value first, the decimal approximation
second, because the two disagreeing is usually the bug.
"""

from __future__ import annotations

import ast
import functools
import math
import operator
import re
import statistics
import struct
from datetime import UTC, datetime
from decimal import Decimal, getcontext
from fractions import Fraction

from . import errors
from .guarded import guarded_call, run_guarded
from .optional import require
from .safe_expr import (
    MAX_NUMERIC_DIGITS,
    classify_unsafe,
    join_notes,
    names_alone,
    read_names,
    safe_parse,
)

getcontext().prec = 50

# ─────────────────────────── exact AST evaluator ───────────────────────────

# Whitelisted callables for the AST evaluator. Deliberately NOT eval(): parsing
# to an AST and walking a closed set of node types means no attribute access,
# imports, comprehensions, or lambdas are reachable — same safety design as the
# original calc.py.
_FUNCS = {k: getattr(math, k) for k in dir(math)
          if not k.startswith("_") and callable(getattr(math, k))}
_FUNCS.update({"abs": abs, "min": min, "max": max, "round": round,
               "int": int, "float": float})

#: Functions that are EXACT over rationals and must never see a float.
#: math.* has to go through float — that is inherent — but these do not, and
#: routing them through float silently destroyed exactness in the one module
#: whose entire purpose is exactness: abs(-1/3) returned
#: 3333333333333333/10000000000000000. Worse, the loss was data-dependent:
#: max(1/3, 1/2) came back as exactly 1/2 because 1/2 is binary-representable,
#: so the bug looked absent about half the time.
_EXACT_FUNCS = {"abs", "min", "max", "int", "round", "floor", "ceil", "trunc"}
#: Integer-only functions. Given integer arguments they are exact and never see
#: a float; a non-integer argument falls through to the float path, which
#: refuses it as before.
_INT_FUNCS = {"factorial", "comb", "perm", "gcd", "lcm", "isqrt"}
#: pi/e/tau are IRRATIONAL — no Fraction is equal to them. These are the exact
#: rational value of the binary64 approximation, which is the best a rational
#: evaluator can do, but a result computed from one is not exact and must not be
#: labelled as such. `_uses_approx_const` tracks that so eval_exact can report it.
_CONSTS = {"pi": Fraction(math.pi), "e": Fraction(math.e),
           "tau": Fraction(math.tau)}

_CMP = {
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
}


_INT_OPS = {"<<": operator.lshift, ">>": operator.rshift,
            "&": operator.and_, "|": operator.or_, "^": operator.xor}


def _as_int(v: Fraction, op: str, where: str) -> int:
    """The integer check every bitwise operator shares: refuse, never truncate."""
    if v.denominator != 1:
        raise ValueError(f"bitwise {op} needs integers; {where} is {v}")
    return int(v)


def _int_op(a: Fraction, b: Fraction, op: str) -> Fraction:
    """Bitwise on exact rationals: legal only when both sides are integers."""
    ai = _as_int(a, op, "left operand")
    bi = _as_int(b, op, "right operand")
    if op in ("<<", ">>") and bi < 0:
        raise ValueError(f"negative shift count {bi}")
    # `1 << 10**10` built a 10-billion-bit integer before anything could refuse
    # it. A non-zero left operand's result has exactly ai.bit_length() + bi bits,
    # so the same ceiling as `**` is checked on that prediction before the shift
    # runs. `>>`, `&`, `|`, `^` cannot grow past their inputs and need no guard.
    if op == "<<" and ai != 0:
        predicted_bits = ai.bit_length() + bi
        if predicted_bits > _MAX_POW_RESULT_BITS:
            raise _CeilingExceeded(
                f"{ai} << {bi} would need ~{predicted_bits} bits to represent, "
                f"exceeding the limit ({_MAX_POW_RESULT_BITS}) for exact arithmetic"
            )
    # Look up the one operator and call it once. A dict literal of results
    # here evaluated all five, so `^` also built `ai << bi` (PR #370).
    return Fraction(_INT_OPS[op](ai, bi))


#: Exponent magnitude and predicted-result-size guards for `**`, and the
#: predicted-result-size guard for `<<` (_int_op). Both are
#: checked BEFORE the exponentiation runs, not after: `a ** b` on Fraction has
#: no magnitude guard of its own, so `2**10**6` (the inner `10**6` evaluates
#: first, then `2**1000000`) takes seconds and `2**10**7` does not return in
#: any reasonable time, both reachable from ordinary expression syntax with no
#: big-integer literals involved.
_MAX_POW_EXPONENT = 10_000
_MAX_POW_RESULT_BITS = 50_000


class _CeilingExceeded(ValueError):
    """A ValueError raised specifically by a size/resource ceiling in this
    module, not by a syntax or argument mistake.

    Still a ValueError — every other `except (ValueError, ...)` in this file
    and in errors.classify() keeps working by isinstance — but `_eval_exact`
    catches this subtype BEFORE its generic `except Exception` so a ceiling
    hit gets `resource_exhausted` at the point it is raised, rather than
    falling through as a bare `{"ok": False, "error": ...}` for `ensure_code`
    to guess back at the server boundary. "exponent 387420489 exceeds the
    limit (10000)" contains none of `_MESSAGE_HINTS`' vocabulary ("exceeded",
    not "exceeds") and landed on `internal` — the same defect-vs-refusal
    confusion this type exists to close for guard rejections.
    """


def _pow_exact(a: Fraction, b: Fraction) -> Fraction:
    """a ** b, bounded before the computation runs rather than after.

    The exponent's own magnitude is checked first (catches `2**10**7` for
    free, since the huge exponent itself is rejected before any power is
    taken). For an integer exponent, the result's bit length is then
    predicted from the base's bit length — O(1) work — and rejected if it
    would blow the budget, which catches a huge BASE with a modest exponent
    too.
    """
    if abs(b) > _MAX_POW_EXPONENT:
        raise _CeilingExceeded(
            f"exponent {b} exceeds the limit ({_MAX_POW_EXPONENT}) for exact exponentiation"
        )
    if b.denominator == 1 and a != 0:
        base_bits = max(abs(a.numerator).bit_length(), abs(a.denominator).bit_length())
        predicted_bits = base_bits * abs(int(b))
        if predicted_bits > _MAX_POW_RESULT_BITS:
            raise _CeilingExceeded(
                f"{a}**{b} would need ~{predicted_bits} bits to represent, "
                f"exceeding the limit ({_MAX_POW_RESULT_BITS}) for exact exponentiation"
            )
    if b.denominator == 1:
        return a ** b
    # A non-integer exponent. A square root of a perfect square is exact, so
    # 4**(1/2) = 2 and (1/4)**(1/2) = 1/2 stay exact; any other fractional power
    # has no rational answer and goes through binary64. The float is converted
    # to a Fraction here, the way _ev converts float-path results, so no caller
    # ever sees a float, and the call is recorded as a float-path use so the
    # result is disclosed as approximate.
    if b.denominator == 2:
        root = _exact_sqrt(a)
        if root is not None:
            return _pow_exact(root, Fraction(b.numerator))
    _FLOAT_FUNCS_USED.append("**")
    return Fraction(str(math.pow(float(a), float(b))))


#: Names consulted during the current eval_exact() call, reset per call.
_APPROX_CONSTS_USED: list[str] = []
#: Float-path uses during this eval: math.* functions, and a non-integer `**`
#: (_pow_exact), which is recorded as "**". Any such call
#: makes the result approximate, whatever the final Fraction's denominator: an
#: integer can come out of a binary64 value (sqrt(2) * 10**16), and sin(0) == 0
#: is still a float-path answer. The exact exceptions never reach this list:
#: _EXACT_FUNCS, _INT_FUNCS and a perfect-square sqrt (see _ev).
_FLOAT_FUNCS_USED: list[str] = []


def _exact_sqrt(a: Fraction) -> Fraction | None:
    """The exact square root of a rational whose numerator and denominator are
    both perfect squares, else None (the caller then takes the float path)."""
    if a < 0:
        return None  # the float path raises the domain error
    n, d = math.isqrt(a.numerator), math.isqrt(a.denominator)
    if n * n == a.numerator and d * d == a.denominator:
        return Fraction(n, d)
    return None


_BIN = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: Fraction(a // b),  # Fraction // Fraction is an int
    ast.Mod: lambda a, b: a % b,
    ast.Pow: _pow_exact,
    ast.BitAnd: lambda a, b: _int_op(a, b, "&"),
    ast.BitOr: lambda a, b: _int_op(a, b, "|"),
    ast.BitXor: lambda a, b: _int_op(a, b, "^"),
    ast.LShift: lambda a, b: _int_op(a, b, "<<"),
    ast.RShift: lambda a, b: _int_op(a, b, ">>"),
}


def _num(v) -> Fraction:
    """The one entry point from evaluated values into arithmetic. A comparison
    returns a Python bool, and bool arithmetic yields int, whose `/` is binary64:
    so a bool becomes its exact Fraction here, and anything else that is not a
    Fraction is an internal error rather than a silent float."""
    if isinstance(v, bool):
        return Fraction(int(v))
    if isinstance(v, Fraction):
        return v
    raise TypeError(f"internal: expected an exact rational, got {type(v).__name__}")


def _literal_text(node, lines: list[bytes]) -> str:
    """The source text of `node`, sliced from the expression's UTF-8 lines. AST
    column offsets are UTF-8 byte offsets, so the slice is taken on bytes and
    decoded afterwards: a multibyte character earlier on the line shifts them."""
    if node.end_lineno is None or node.end_col_offset is None:
        raise ValueError("float literal has no source text")
    if node.lineno == node.end_lineno:
        return lines[node.lineno - 1][node.col_offset:node.end_col_offset].decode("utf-8")
    # A literal spanning lines: join the lines it covers and cut the joined bytes.
    span = b"".join(lines[node.lineno - 1:node.end_lineno])
    end = len(span) - len(lines[node.end_lineno - 1]) + node.end_col_offset
    return span[node.col_offset:end].decode("utf-8")


def _ev_literal(node, lines: list[bytes]):
    if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
        raise TypeError(f"unsupported literal {node.value!r}")
    if isinstance(node.value, float):
        # Build the value from the digits the caller typed, not from the
        # binary64 the parser rounded them to (#346). A float literal is
        # decimal or scientific; `_` separators are the one thing Fraction
        # cannot read.
        return Fraction(_literal_text(node, lines).replace("_", ""))
    return Fraction(str(node.value))


def _ev_call(node, lines: list[bytes]):
    if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS:
        raise ValueError("only whitelisted math functions are callable")
    args = [_num(_ev(a, lines)) for a in node.args]
    fn = _FUNCS[node.func.id]
    if node.func.id == "round" and len(args) == 2:
        if args[1].denominator != 1:
            raise TypeError("round() ndigits must be an integer")
        # Fraction(10) ** n stays exact for negative n too. A plain `10 ** n`
        # is an int here, and dividing an int by it falls through to float.
        scale = Fraction(10) ** int(args[1])
        return round(args[0] * scale) / scale
    if node.func.id in _EXACT_FUNCS:
        # Fraction supports these directly; keep the exact value.
        return Fraction(fn(*args))
    if node.func.id in _INT_FUNCS and all(a.denominator == 1 for a in args):
        return Fraction(fn(*[int(a) for a in args]))
    if node.func.id == "sqrt" and len(args) == 1:
        root = _exact_sqrt(args[0])
        if root is not None:
            return root
    _FLOAT_FUNCS_USED.append(node.func.id)
    try:
        result = fn(*[float(a) for a in args])
    except (TypeError, ValueError, OverflowError):
        # functions needing exact ints (comb, factorial, ...): coerce
        coerced = []
        for a in args:
            if isinstance(a, Fraction) and a.denominator == 1:
                coerced.append(int(a))
            else:
                coerced.append(a)
        result = fn(*coerced)
    if isinstance(result, float):
        if not math.isfinite(result):
            raise ValueError(f"{node.func.id} produced non-finite result")
        return Fraction(str(result))
    return Fraction(result)


def _ev(node, lines: list[bytes]):
    """Walk a closed set of AST nodes; anything else is refused. `lines` is the
    expression's UTF-8 lines (see _eval_exact), which float literals are read from."""
    if isinstance(node, ast.Expression):
        return _ev(node.body, lines)
    if isinstance(node, ast.Constant):
        return _ev_literal(node, lines)
    if isinstance(node, ast.Name):
        if node.id in _CONSTS:
            _APPROX_CONSTS_USED.append(node.id)
            return _CONSTS[node.id]
        raise ValueError(f"unknown name {node.id!r}")
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.UAdd):
            return _num(_ev(node.operand, lines))
        if isinstance(node.op, ast.USub):
            return -_num(_ev(node.operand, lines))
        if isinstance(node.op, ast.Invert):
            return Fraction(~_as_int(_num(_ev(node.operand, lines)), "~", "operand"))
        raise ValueError("unsupported unary op")
    if isinstance(node, ast.BinOp):
        fn = _BIN.get(type(node.op))
        if fn is None:
            raise ValueError(f"unsupported operator {type(node.op).__name__}")
        return fn(_num(_ev(node.left, lines)), _num(_ev(node.right, lines)))
    if isinstance(node, ast.Compare):
        if len(node.ops) != 1:
            raise ValueError("chained comparisons not supported")
        fn = _CMP.get(type(node.ops[0]))
        if fn is None:
            raise ValueError(f"unsupported comparison {type(node.ops[0]).__name__}")
        return fn(_ev(node.left, lines), _ev(node.comparators[0], lines))
    if isinstance(node, ast.Call):
        return _ev_call(node, lines)
    raise ValueError(f"unsupported syntax: {type(node).__name__}")


#: DoS guard on input size, consistent with logic.py's _MAX_EXPR_LEN.
_MAX_EXPR_LEN = 2000


def _too_long(*parts: str) -> dict | None:
    """Reject before sympify if any part exceeds the length cap.

    The cap used to be enforced in exactly one sympify entry point (_eval_exact).
    The others — _algebraic_equiv, _solve_expression, _limit_expression,
    _simplify_expression — reached sp.sympify with no cap, so a 120k-char
    expression blew the parser's recursion limit. The resulting failure's
    message wording is interpreter-specific ("maximum recursion depth exceeded"
    on <3.14, "stack overflow" on >=3.14), so it classified as `resource_exhausted`
    on older CPython and `internal` on 3.14 — the same input, two different codes.
    A length gate ahead of every parser rejects oversized input as "expression
    too long" on EVERY interpreter, before anything reaches sympify.
    """
    for p in parts:
        if p is not None and len(p) > _MAX_EXPR_LEN:
            return {"ok": False, "error": f"expression too long (max {_MAX_EXPR_LEN} chars)"}
    return None


def eval_exact(expr: str) -> dict:
    """Evaluate an expression with EXACT rational arithmetic.

    `0.1 + 0.2 == 0.3` is True here (False in plain Python). Supports
    arithmetic, comparisons, bitwise ops on integers, math.* functions,
    pi/e/tau. Returns the exact value plus decimal approximation.

    GUARDED, and it was the last symbolic tool that was not. #78 put the six
    SymPy tools in a killable child; this one has its own AST evaluator over
    math.*, so it was not in that set and nobody noticed. It bounded `**`
    through _MAX_POW_EXPONENT and bounded nothing about function arguments —
    `factorial(10000000)` ran until the process was killed from outside.

    Two layers, same as everywhere else here. reject_unsafe screens the string
    (it carries the heavy-argument cap); the guard bounds whatever the screen
    did not anticipate, which for this tool is every one of the ~50 callables
    dir(math) exposes.
    """
    _warm_exact()
    return guarded_call(_eval_exact, expr)


def _disclosure(approx_consts: list[str], float_funcs: list[str]) -> dict:
    """The approximation fields for a result (rational or boolean) that depends
    on an approximation. Empty when nothing was approximated."""
    if not (approx_consts or float_funcs):
        return {}
    funcs = f"{', '.join(float_funcs)} has no exact rational form"
    consts = f"{', '.join(approx_consts)} is irrational"
    if not approx_consts:
        note = f"{funcs}; the value shown is the exact rational of a binary64 approximation"
    elif not float_funcs:
        note = f"{consts}; the value used is the exact rational form of its binary64 approximation"
    else:
        note = f"{funcs}, and {consts}; the values used are binary64 approximations"
    return {"approximated": [*float_funcs, *approx_consts], "note": f"{note}, so this result is NOT exact"}


def _too_long_to_print(value: Fraction, code: str = errors.RESOURCE_EXHAUSTED) -> dict:
    """The refusal of a result past Python's digit limit. The count comes from
    `.bit_length()`, never from `str()`, the conversion that just failed."""
    bits = max(abs(value.numerator).bit_length(), abs(value.denominator).bit_length())
    digits = int(bits * 0.301029995663981) + 1  # log10(2)
    return errors.error_result(
        code, f"the result has about {digits} digits and is too large to "
              "format as a decimal string; reduce the size of the operands")


def _eval_exact(expr: str) -> dict:
    """The evaluation itself. Runs inside the guard, never called directly."""
    if len(expr) > _MAX_EXPR_LEN:
        return {"ok": False, "error": f"expression too long (max {_MAX_EXPR_LEN} chars)"}
    # The screen the other four functions in this file already call, and this
    # one never did. It carries the heavy-argument cap, which is what stops
    # factorial(<huge>) before the evaluator reaches math.factorial — a
    # DIFFERENT refusal than the RCE screen's: a heavy-argument cap
    # is a ceiling ("resource_exhausted", retry after reducing the work), not
    # a jail ("permission_denied", will never succeed). classify_unsafe
    # names which one this is at the point it is decided, rather than
    # leaving it to be guessed back out of prose at the server boundary.
    _cls = classify_unsafe(expr)
    if _cls:
        return errors.error_result(errors.code_for_safe_expr_category(_cls[0]), _cls[1])
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        return {"ok": False, "error": f"parse error: {exc.msg}"}
    # AST column offsets are UTF-8 byte offsets; encode once, not per literal.
    lines = expr.encode("utf-8").splitlines(keepends=True)
    _APPROX_CONSTS_USED.clear()
    _FLOAT_FUNCS_USED.clear()
    try:
        result = _ev(tree, lines)
    except _CeilingExceeded as exc:
        # A ceiling is a ceiling: _pow_exact's own comment on
        # RESOURCE_EXHAUSTED is "memory, output or process ceiling hit", and
        # an exponent/result-size cap is exactly that — not a defect.
        return errors.error_result(errors.RESOURCE_EXHAUSTED, str(exc))
    except ZeroDivisionError:
        # `Fraction(1, 1) / Fraction(0, 1)` raises ZeroDivisionError whose
        # message IS `str(Fraction(1, 0))` — the constructor arg the stdlib
        # built to format the exception, not a sentence for a human.
        # `//` and `%` on Fraction already say "division by zero"; `/` alone
        # leaks the repr, so it is worth a real message here rather than
        # forwarding whatever CPython happened to construct.
        return errors.error_result(errors.VALIDATION, "division by zero")
    except Exception as exc:
        # Routed through errors.classify() rather than a bare
        # `{"ok": False, "error": str(exc)}` — every OTHER refusal path in
        # this function already names a code, and a catch-all that skips
        # `classify()` is exactly how a CPython digit-limit ValueError
        # ("...use sys.set_int_max_str_digits()...", raised from deep in a
        # printer this code never calls directly) came back `internal`:
        # a resource ceiling reported as a codecalc defect (GH #326,
        # THE-1091). `classify()` special-cases that message to
        # RESOURCE_EXHAUSTED before it reaches the type-only branches.
        return errors.error_result(errors.classify(exc), errors.describe(exc))
    approx_consts = sorted(set(_APPROX_CONSTS_USED))
    float_funcs = sorted(set(_FLOAT_FUNCS_USED))

    if isinstance(result, bool):
        # A comparison of approximated operands is itself approximate: say so
        # with the same fields a rational result carries. An exact comparison
        # keeps its original shape, with no new keys.
        out = {"ok": True, "value": result, "type": "bool"}
        if approx_consts or float_funcs:
            out["exact"] = False
            out.update(_disclosure(approx_consts, float_funcs))
        return out
    if isinstance(result, Fraction):
        # The pow guard above bounds the CPU cost of exponentiation, but its
        # budget is looser than Python's own int->str conversion ceiling
        # (4300 digits by default), so a result can still be too big to
        # FORMAT even though it was cheap to compute. Catch that here rather
        # than let it escape as a bare ValueError with no tool-level context.
        try:
            d = Decimal(result.numerator) / Decimal(result.denominator)
            approx = f"{d:.12f}".rstrip("0").rstrip(".")
            exact = str(result) if result.denominator != 1 else str(result.numerator)
        except ValueError as exc:
            # errors.classify(), not a bare f-string forwarding CPython's
            # own message -- this catch is EXACTLY the digit-limit
            # ValueError (a result cheap to compute but too big to str()),
            # and a bare dict here skipped classify() entirely:
            # `server.calc_exact("10**5000")` reported `code: "internal"`
            # with CPython's raw "...use sys.set_int_max_str_digits()..."
            # advice -- addressed to nobody the caller can act on, and the
            # wrong code besides -- even after the generic catch-all below
            # this one was fixed to route through classify() (GH #326,
            # THE-1091 follow-up, cross-vendor review of 0f276a9 — this
            # specific site was missed the first time).
            return _too_long_to_print(result, errors.classify(exc))
        out = {"ok": True, "value": exact, "approx": approx,
               # `exact` previously meant "the exact form differs from the
               # 12-dp decimal", which is a different claim from the one the
               # name makes. It now means what it says: is this value the true
               # answer? An expression touching pi/e/tau is not, because those
               # are irrational and were substituted with the rational value of
               # their binary64 approximation.
               # Provenance, not the denominator (#347): any float-path call
               # makes the result approximate, even when the Fraction is an
               # integer. Exact paths (floor/ceil/round, perfect-square sqrt,
               # integer functions) never reach _FLOAT_FUNCS_USED.
               "exact": not approx_consts and not float_funcs,
               "differs_from_decimal": exact != approx,
               "type": "rational"}
        out.update(_disclosure(approx_consts, float_funcs))
        return out
    # Not reachable for a value _ev builds (every arithmetic input is a Fraction,
    # and a top-level bool is handled above). If a float ever gets here it is
    # binary64, so it must say so rather than claim nothing.
    return {"ok": True, "value": str(result), "type": type(result).__name__, "exact": False}


# ────────────────────────────── threshold cmp ──────────────────────────────

_CMP_SYMS = {">": _CMP[ast.Gt], ">=": _CMP[ast.GtE], "<": _CMP[ast.Lt],
             "<=": _CMP[ast.LtE], "==": _CMP[ast.Eq], "=": _CMP[ast.Eq],
             "!=": _CMP[ast.NotEq]}


def compare_threshold(a: str, op: str, b: str) -> dict:
    """Exact threshold comparison: does `a OP b` hold?

    Prints both sides as exact fractions plus the verdict and the shortfall,
    so a threshold comparison written out cannot be gotten backwards.
    `op` is one of ==, !=, >, >=, <, <= (= accepted for ==).
    """
    op = op.strip()
    if op not in _CMP_SYMS:
        return {"ok": False, "error": f"bad operator {op!r}; use ==, !=, >, >=, <, <="}
    ra = eval_exact(a)
    rb = eval_exact(b)
    notes = list(dict.fromkeys(ra.get("unenforced", []) + rb.get("unenforced", [])))
    limits = {"unenforced": notes} if notes else {}
    if not (ra.get("ok") and rb.get("ok")):
        return {"ok": False, "error": f"left: {ra.get('error')}; right: {rb.get('error')}", **limits}
    try:
        fa = Fraction(ra["value"] if ra["type"] == "rational" else str(ra["value"]))
        fb = Fraction(rb["value"] if rb["type"] == "rational" else str(rb["value"]))
    except (ValueError, ZeroDivisionError):
        return {"ok": False, "error": "operands must be numeric", **limits}
    holds = _CMP_SYMS[op](fa, fb)
    diff = fa - fb
    try:
        out = {"ok": True, "a": str(fa), "b": str(fb), "op": op,
               "holds": bool(holds), "difference": str(diff),
               "shortfall": None if holds else str(-diff), **limits}
    except ValueError:  # each side can be printed, their difference cannot
        return {**_too_long_to_print(diff), **limits}
    # A verdict on an approximated side is approximate too (THE-2231).
    names = {*ra.get("approximated", ()), *rb.get("approximated", ())}
    if names:
        out["exact"] = False
        out.update(_disclosure(sorted(names & _CONSTS.keys()), sorted(names - _CONSTS.keys())))
    return out


#: GH #213(c): a `round()`ed float presented alongside an exact value
#: (a fraction string, an unrounded probability, ...) read as if it carried
#: the same precision as its neighbour — nothing in the result said it had
#: been rounded at all, let alone to how many places. `"rounding"` on a
#: result names exactly which of ITS OWN keys were rounded and to how many
#: decimal digits, so a caller comparing two results (or re-deriving one from
#: the other) knows which field to treat as approximate. 6 matches the digit
#: count already used at every one of these call sites before this fix; kept
#: as one shared constant so a future change to the precision cannot update
#: the `round()` call without updating what it discloses.
ROUND_DIGITS = 6


#: The largest power of ten `percentage` reads, past any number that could still
#: be printed. `MAX_PARSE_EXPONENT` in calculators/src/ratio.rs is the same.
_MAX_PARSE_EXPONENT = 10_000
#: Room for a fraction of two numbers that can just be printed. `MAX_NUMBER_LEN`
#: in calculators/src/percent.rs is the same.
_MAX_NUMBER_LEN = 10_000
_EXPONENT_RE = re.compile(r"[eE]([+-]?\d+(?:_\d+)*)\s*$")


def _read_number(text: str) -> Fraction | None:
    """`Fraction(text)`, or None if that is not a number. Raises
    `_CeilingExceeded` for a text or a power of ten past its limit, before
    building the number."""
    if len(text) > _MAX_NUMBER_LEN:
        raise _CeilingExceeded(f"a number is too long (max {_MAX_NUMBER_LEN} chars)")
    try:
        found = _EXPONENT_RE.search(text)
        if found is None:
            return Fraction(text)
        # The same text times 10**0: checks the spelling and reads the digits.
        head = text[:found.start()]
        mantissa = Fraction(head + "e0")
        # `int`, which reads digits exactly as `Fraction` does, in any script, and
        # refuses more than 4300 of them.
        power = int(found[1])
        if mantissa == 0:
            return mantissa  # whatever power of ten it is times
        places = sum(c.isdigit() for c in head.partition(".")[2])
        if abs(power - places) > _MAX_PARSE_EXPONENT:
            raise _CeilingExceeded(f"an exponent over the limit of {_MAX_PARSE_EXPONENT} "
                                   "is too large to write out")
        return Fraction(text)
    except _CeilingExceeded:
        raise
    except (ValueError, ZeroDivisionError):
        return None


def percentage(part: str, total: str) -> dict:
    """Exact share and percentage of PART / TOTAL."""
    values: list[Fraction | None] = []
    refusal = None
    for text in (part, total):
        try:
            values.append(_read_number(text))
        except _CeilingExceeded as exc:
            refusal = refusal or errors.error_result(errors.RESOURCE_EXHAUSTED, str(exc))
    if None in values:
        return {"ok": False, "error": "part and total must be numbers"}
    if refusal is not None:
        return refusal
    p, t = values
    if t == 0:
        return {"ok": False, "error": "total is zero"}
    share = p / t
    percent = round(float(Decimal(share.numerator) / Decimal(share.denominator)) * 100, ROUND_DIGITS)
    try:
        out = {"ok": True, "part": str(p), "total": str(t),
               # `share` is the exact fraction; `percent` is a rounded float
               # derived from it — `rounding` says which of the two is which.
               "share": f"{share.numerator}/{share.denominator}",
               "percent": percent if math.isfinite(percent) else None,
               "rounding": {"percent": ROUND_DIGITS}}
    except ValueError as exc:  # more digits than Python prints
        return errors.error_result(errors.RESOURCE_EXHAUSTED, str(exc))
    if out["percent"] is None:
        out["note"] = ("percent has no finite float representation and is reported as null; "
                       "share still carries the exact value")
    return out


#: GH #329: `percentage` answers PART/TOTAL, never "what changed between two
#: values" — models were hand-building `(b - a) / a * 100` in calc_exact,
#: exactly the guessing this package exists to remove, and the easy place to
#: get the base wrong (whole-value `a` vs `abs(a)`; `(b-a)/a` vs `(a-b)/a`).
#:
#: Sign convention, decided explicitly rather than left to whichever way a
#: caller happens to write it: `(to - from) / abs(from) * 100`, the
#: conventional finance definition. Dividing by the MAGNITUDE (not the
#: signed value) of `from_value` means a negative base does not flip the
#: sign of the result the way plain `(b - a) / a` would — `direction`
#: always agrees with the sign of `percent_exact` (both driven by
#: `to - from`, since `abs(from_value)` is always positive here). That can
#: read as counter-intuitive when `from_value` is negative: -100 -> -50 is
#: `direction: "increase"` (-50 > -100 algebraically) even though the
#: MAGNITUDE of the value fell from 100 to 50 — the `note` field below spells
#: that out rather than leaving it to be discovered by surprise.
#: The exact grammar `Fraction(str)` parses (CPython's
#: `fractions._RATIONAL_FORMAT`, introspected — not a paraphrase):
#:
#:   [whitespace] [sign] (
#:       digits ['/' digits]                          # a plain/rational integer
#:     | digits? ['.' digits?] ['E' [sign] digits]     # decimal, optional exponent
#:   ) [whitespace]
#:
#: 'E' is case-insensitive, and '_' is allowed between any two digits of
#: ANY digit run (mantissa, denominator, OR exponent) as a purely visual
#: separator — '1e4_001' means the same exponent as '1e4001'. That is the
#: exact bug a round-1 version of this screen had: its exponent regex
#: required `\d+` with no `_`, so '1e4_001' silently read as "no exponent
#: found" and scored 5 raw digit characters instead of the true ~4002 the
#: value implies — the cap it exists to enforce, bypassed by exactly the
#: syntax it claimed to bound (Codex cross-vendor review, PR #337 round 2).
#:
#: Rather than re-deriving underscore GROUPING validity too (risking a
#: third grammar mismatch the next time this or CPython's own rules move —
#: see PEP 515 for how many ways '_' placement can be invalid: leading,
#: trailing, doubled, adjacent to '.'/'/'/E), '_' is refused outright.
#: `Fraction`'s underscore support exists for large literal constants
#: written in SOURCE CODE ('1_000_000' in a .py file); every example in
#: this tool's own Field description already spells numbers without one,
#: and a caller with a computed value has no reason to add one.
_SCI_EXP_RE = re.compile(r"[eE]([+-]?\d+)\s*$")

#: A bare literal — this function's whole concern — can legitimately need
#: up to MAX_NUMERIC_DIGITS characters with NO exponent shorthand at all
#: ('1' * 3999 + 'e1' is exactly at the digit cap and only 4001 characters
#: long). Reusing `_MAX_EXPR_LEN` (2000, sized for AST-PARSED EXPRESSIONS
#: elsewhere in this file — an unrelated concern, and a round-1 mistake
#: this constant fixes) would refuse a perfectly safe, digit-cap-respecting
#: literal for tripping a string-length convention that has nothing to do
#: with numeric magnitude. Sized relative to MAX_NUMERIC_DIGITS instead:
#: room for every digit plus a sign, a decimal point and an exponent marker
#: — generous, and still a hard, cheap floor against a multi-megabyte
#: string before any per-character work runs.
_MAX_NUMERIC_LITERAL_LEN = MAX_NUMERIC_DIGITS + 32


def _oversized_numeric_literal(s: str) -> str | None:
    """None if `Fraction(s)` is safe to construct; else a refusal reason.

    Cross-vendor review (Codex, PR #337) on `percent_change`: `Fraction`'s
    scientific-notation parsing builds the EXACT integer directly, never
    through `float` — so unlike a bare `float(s)` call, a short string like
    '1e5000' does not overflow to `inf`, it demands an arbitrary-precision
    integer with more digits than Python's own int<->str conversion ceiling
    (4300, CPython >=3.11) tolerates, raising an UNCAUGHT `ValueError` no
    caller ever gets a coded result for. Below that ceiling it still
    "succeeds" ('1e400' does), but with a result too large to be a useful
    answer and a `percent_decimal` that silently overflows to a non-finite
    float — invalid JSON (see the `math.isfinite` guard in `percent_change`
    for the other half of that fix).

    `abs(exponent)`, not just a positive one: '1e-4000' is exactly as
    dangerous as '1e4000' — the digits land in the DENOMINATOR instead of
    the numerator, and `str()` on either is the same int-conversion call.
    Digit count is ESTIMATED (mantissa digit characters + |exponent|), not
    computed by building the value — computing it is the exact cost this
    exists to avoid — and mirrors `MAX_NUMERIC_DIGITS` (safe_expr.py), the
    same ceiling calc_exact's own literal screen already enforces. That
    estimate can be conservative right at the boundary for a decimal
    mantissa with leading zeros ('0.000001e4000' counts the six leading
    zeros toward the total even though they partly cancel the exponent) —
    refusing a few digits early is the safe direction for an estimate
    whose entire point is never computing the real value to find out.

    Bounding each input alone is necessary but NOT sufficient — two inputs
    each individually under the cap can still combine (opposite-sign
    exponents near the boundary) into a computed result over it;
    `percent_change` below also wraps the actual computation in a
    `ValueError` backstop for that residual case, the same
    belt-and-suspenders shape `safe_expr.py`'s own module docstring
    describes for its length cap + `guarded_call` combination.
    """
    if "_" in s:
        return "must not contain '_' as a digit separator (write '1000000', not '1_000_000')"
    if len(s) > _MAX_NUMERIC_LITERAL_LEN:
        return f"too long (max {_MAX_NUMERIC_LITERAL_LEN} chars)"
    m = _SCI_EXP_RE.search(s)
    exponent = int(m.group(1)) if m else 0
    mantissa = s[: m.start()] if m else s
    digit_count = sum(1 for c in mantissa if c.isdigit()) + abs(exponent)
    if digit_count > MAX_NUMERIC_DIGITS:
        return f"would need about {digit_count} digits, over the limit of {MAX_NUMERIC_DIGITS}"
    return None


def percent_change(from_value: str, to_value: str) -> dict:
    """Exact percent change FROM_VALUE -> TO_VALUE: (to - from) / abs(from) * 100."""
    for label, s in (("from_value", from_value), ("to_value", to_value)):
        problem = _oversized_numeric_literal(s)
        if problem is not None:
            return errors.error_result(
                errors.RESOURCE_EXHAUSTED, f"{label} {problem}",
                remedy="use fewer digits or a more moderate exponent")
    try:
        a, b = Fraction(from_value), Fraction(to_value)
    except (ValueError, ZeroDivisionError):
        return {"ok": False, "error": "from_value and to_value must be numbers"}
    if a == 0:
        # Not "division by zero" (exact.py's own generic wording elsewhere) —
        # a caller who passed 0 as a base has a real, answerable question
        # (calc_exact/compare_threshold cover it), so the remedy names it
        # instead of just rejecting.
        return errors.error_result(
            errors.VALIDATION, "from_value is zero; percent change is undefined",
            remedy="report the absolute change instead")
    try:
        change = b - a
        percent = change / abs(a) * 100
        d_percent = Decimal(percent.numerator) / Decimal(percent.denominator)
        multiplier = b / a
        # Forces the int->str conversion NOW, inside the try, rather than
        # letting a still-oversized COMBINED result (two individually
        # in-bounds inputs whose ratio is not) raise the same uncaught
        # ValueError the per-input check above exists to prevent.
        percent_exact_str = str(percent)
        absolute_change_str = str(change)
        multiplier_str = str(multiplier)
    except ValueError as exc:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"the computed result is too large to represent: {exc}",
            remedy="use inputs with fewer digits or closer in magnitude")
    direction = "increase" if change > 0 else "decrease" if change < 0 else "unchanged"
    percent_decimal = round(float(d_percent), ROUND_DIGITS)
    out = {"ok": True, "from_value": str(a), "to_value": str(b),
           "absolute_change": absolute_change_str,
           # exact rational (bare integer when the denominator is 1, e.g.
           # "50" not "50/1") alongside the rounded decimal — same
           # exact-then-approximate pairing as calc_exact/eval_exact, not
           # percentage's own always-"n/d" `share` formatting, because the
           # worked examples this tool was specified against ("50", not
           # "50/1") are the bare form.
           "percent_exact": percent_exact_str,
           # GH #337: `float(d_percent)` overflows SILENTLY to `inf` for a
           # magnitude past binary64's ~1.8e308 range (Decimal does not
           # raise the way `int` conversion does) — `inf` is not valid
           # JSON, so a non-finite result is reported as `null` with a
           # `note` instead of leaking a value no JSON parser can round-trip.
           "percent_decimal": percent_decimal if math.isfinite(percent_decimal) else None,
           "direction": direction,
           "multiplier": multiplier_str,
           "rounding": {"percent_decimal": ROUND_DIGITS}}
    notes = []
    if not math.isfinite(percent_decimal):
        notes.append(
            "percent_decimal has no finite float representation (the exact "
            "value's magnitude overflows binary64's range) and is reported "
            "as null; percent_exact still carries the exact rational value")
    if a < 0:
        notes.append(
            "from_value is negative: percent_exact/percent_decimal are relative "
            "to abs(from_value) (the conventional (to - from) / |from| "
            "definition), and `direction` follows the algebraic sign of "
            "(to_value - from_value), not the change in |value| — e.g. "
            "-100 -> -50 reports direction=\"increase\" (-50 > -100) even "
            "though the magnitude fell from 100 to 50")
    if notes:
        out["note"] = " ".join(notes)
    return out


# ─────────────────────────────── stats / pctl ──────────────────────────────

def _first_non_finite(nums: list[float]) -> int | None:
    """Index of the first nan/inf in NUMS, or None if every value is finite.

    nan/inf reach these tools as ordinary floats and used to raise out of
    them uncaught — Fraction()/int() conversions elsewhere in this module
    assume a finite value and blow up on the ones that are not
    (AttributeError from statistics.stdev on a NaN-poisoned sum, ValueError
    converting NaN to int, ...). Naming the offending index turns that into
    an answerable question about the caller's input.
    """
    for i, n in enumerate(nums):
        if not math.isfinite(float(n)):
            return i
    return None


def stats(nums: list[float]) -> dict:
    """mean, median, stdev (sample), and coefficient of variation (CV)."""
    if len(nums) < 2:
        return {"ok": False, "error": "need at least 2 numbers"}
    idx = _first_non_finite(nums)
    if idx is not None:
        return {"ok": False,
                "error": f"nums[{idx}] = {nums[idx]!r} is not finite; stats needs finite numbers"}
    vals = [float(n) for n in nums]
    mean = statistics.fmean(vals)
    stdev = statistics.stdev(vals) if len(vals) > 1 else 0.0
    # CV is undefined when the mean is 0. It used to be float("nan"), which is
    # (a) not valid JSON — json.dumps emits a bare NaN that strict parsers
    # reject — and (b) silently classified as fine, because `nan > 0.2` is
    # False, so the note read "within noise budget" for a number that does not
    # exist. None serialises as null and says what it means.
    cv = stdev / mean if mean else None
    if cv is None:
        note = "CV undefined: the mean is 0, so relative variation has no meaning"
    elif cv > 0.2:
        note = "run-to-run noise swamps the effect (CV > 0.2)"
    else:
        note = "within noise budget"
    return {"ok": True, "n": len(vals), "mean": mean,
            "median": statistics.median(vals),
            "stdev": stdev, "cv": cv, "cv_note": note}


def percentiles(nums: list[float]) -> dict:
    """p50/p90/p95/p99 by nearest-rank AND linear interpolation."""
    if not nums:
        return {"ok": False, "error": "need at least 1 number"}
    idx = _first_non_finite(nums)
    if idx is not None:
        return {"ok": False,
                "error": f"nums[{idx}] = {nums[idx]!r} is not finite; percentiles needs finite numbers"}
    vals = sorted(float(n) for n in nums)
    n = len(vals)
    out = {}
    for p in (50, 90, 95, 99):
        # nearest-rank: ceil(p/100 * n), 1-indexed
        rank = max(1, math.ceil(p / 100 * n))
        nr = vals[rank - 1]
        # linear interpolation (numpy-style)
        idx = p / 100 * (n - 1)
        lo, hi = math.floor(idx), math.ceil(idx)
        interp = vals[lo] + (vals[hi] - vals[lo]) * (idx - lo)
        # `nearest_rank` is a value straight out of `vals`, exact; only
        # `interpolated` is rounded, so only it is named in `rounding` (#213c).
        out[f"p{p}"] = {"nearest_rank": nr, "interpolated": round(interp, ROUND_DIGITS),
                        "rounding": {"interpolated": ROUND_DIGITS}}
    warn = "n < 100: p99 is just the maximum wearing a label" if n < 100 else None
    return {"ok": True, "n": n, "percentiles": out, "warning": warn}


def collision_prob(items: int, bits: int) -> dict:
    """Birthday-bound hash collision probability: 1 - exp(-n^2 / (2*2^b))."""
    n, b = int(items), int(bits)
    if b <= 0 or n < 0:
        return {"ok": False, "error": "items >= 0 and bits >= 1"}
    if n < 2:
        return {"ok": True, "probability": 0.0, "items": n, "bits": b}
    if b > 2 * n.bit_length() + 1100:
        x = 0.0  # below the smallest double, whatever the width
    else:
        try:
            x = n * n / 2 ** (b + 1)
        except OverflowError:  # past the largest double
            x = math.inf
    # expm1, not 1 - exp: exp(-x) rounds to 1.0 for small x (#351).
    p = -math.expm1(-x)
    # `probability` is the full, unrounded float; `percent` is derived and
    # rounded for display — `rounding` says which (#213c).
    return {"ok": True, "items": n, "bits": b, "probability": p,
            "percent": round(p * 100, ROUND_DIGITS),
            "rounding": {"percent": ROUND_DIGITS}}


# ────────────────────────────── bytes / dur / time ─────────────────────────

def data_sizes(n: int) -> dict:
    """Byte sizes both ways: binary (KiB/MiB) and decimal (KB/MB)."""
    n = int(n)
    if n < 0:
        # GH #213(b): negative bytes used to divide through cleanly
        # and report a negative KiB/MB, same shape of bug human_duration
        # above already guards against for a negative duration. Tools here
        # return the validation contract, they do not raise (errors.py); the
        # "negative" phrasing matches `_MESSAGE_HINTS` so `ensure_code`
        # classifies it VALIDATION, same as every other bad-argument
        # rejection in this module.
        return {"ok": False, "error": f"n = {n} is negative; byte counts are >= 0"}
    try:
        return {"ok": True, "bytes": n,
                "binary": {"KiB": n / 1024, "MiB": n / 1024 ** 2,
                           "GiB": n / 1024 ** 3, "TiB": n / 1024 ** 4},
                "decimal": {"KB": n / 1000, "MB": n / 1000 ** 2,
                            "GB": n / 1000 ** 3, "TB": n / 1000 ** 4}}
    except OverflowError:
        return errors.error_result(errors.RESOURCE_EXHAUSTED,
                                   "n is too large: its size in KB is past the largest double")


#: Largest integer a float64 still represents exactly. Past this, int(s) is
#: still an EXACT integer, but its low digits are an artifact of float64's
#: binary encoding rather than measured precision — a double only carries
#: ~15-17 significant decimal digits. human_duration(1e30) used to floor that
#: into a day/hour breakdown and print ~26 digits of "days", almost all of
#: them noise past the 17th. Same threshold int_widths() already uses for its
#: "cannot round-trip through a JS number" note, reused here rather than
#: picked fresh.
_DURATION_EXACT_LIMIT = 2 ** 53


def human_duration(seconds: float) -> dict:
    """Humanised duration plus per-day and per-30d rates.

    Sub-second input carries a ms/us component instead of flooring to "0s":
    human_duration(0.5) used to report "0s", silently losing the only
    information the call had. Durations at or beyond _DURATION_EXACT_LIMIT
    switch to a capped scientific-notation report instead of a day/hour
    breakdown, since a float64 cannot back up that many decimal digits.
    """
    s = float(seconds)
    if not math.isfinite(s):
        return {"ok": False, "error": f"seconds = {s!r} is not finite"}
    if s < 0:
        return {"ok": False, "error": "negative duration"}
    per_day = round(s / 86400, ROUND_DIGITS) if s else 0.0
    per_30d = round(s / 2592000, ROUND_DIGITS) if s else 0.0
    # Both rates are rounded for display; `seconds` (the input, echoed back)
    # is not — `rounding` says which (#213c).
    _rounding = {"per_day": ROUND_DIGITS, "per_30d": ROUND_DIGITS}
    if s >= _DURATION_EXACT_LIMIT:
        return {"ok": True, "seconds": s,
                "human": f"~{s:.6e}s (too large for an exact day/hour "
                         f"breakdown: a float64 carries ~15-17 significant "
                         f"digits and this value needs more; per_day/per_30d "
                         f"below carry the same limit)",
                "per_day": per_day, "per_30d": per_30d, "rounding": _rounding}
    whole = int(s)
    frac = s - whole
    units = [("d", 86400), ("h", 3600), ("m", 60), ("s", 1)]
    parts = []
    remaining = whole
    for name, size in units:
        if remaining >= size or name == "s":
            q, remaining = divmod(remaining, size)
            parts.append(f"{q}{name}")
    if frac > 0:
        us = round(frac * 1_000_000)
        if us >= 1000:
            sub = f"{us / 1000:.3f}".rstrip("0").rstrip(".") + "ms"
        elif us > 0:
            sub = f"{us}us"
        else:
            sub = None  # sub-microsecond remainder: below reportable resolution
        if sub is not None:
            if parts == ["0s"]:
                parts = [sub]
            else:
                parts.append(sub)
    return {"ok": True, "seconds": s, "human": " ".join(parts),
            "per_day": per_day, "per_30d": per_30d, "rounding": _rounding}


def epoch_time(n: str) -> dict:
    """Epoch seconds/millis/micros/nanos to ISO 8601 UTC."""
    try:
        v = int(n)
    except ValueError:
        return {"ok": False, "error": "epoch must be an integer"}
    if v < 0:
        return {"ok": False, "error": "negative epoch"}
    # 10**17 was below a real nanosecond timestamp (now ~1.8e18), so the
    # advertised ns support was unreachable: every ns value was rejected as
    # "implausibly large". The true ceiling is the largest value that is
    # plausible in the COARSEST unit still accepted — nanoseconds — which is
    # ~3e20 for the year 11000. Anything beyond that is not a timestamp.
    if v > 10 ** 21:
        return {"ok": False, "error": "implausibly large epoch"}
    results = {}
    for name, unit in (("seconds", 10 ** 0), ("millis", 10 ** 3),
                       ("micros", 10 ** 6), ("nanos", 10 ** 9)):
        secs = v / unit
        # Lower bound raised off zero: interpreting a microsecond timestamp as
        # nanoseconds put it in 1970, and that 1970 reading was reported
        # alongside the real one. "Implausible readings suppressed" has to mean
        # both ends. 10**8 ~ 1973-03; anything earlier is a unit mismatch, not a
        # date someone meant.
        if 10 ** 8 <= secs <= 10 ** 10:  # plausible range ~1973..2286
            try:
                results[name] = datetime.fromtimestamp(secs, tz=UTC).isoformat()
            except (OverflowError, OSError, ValueError):
                # Platform timestamp range overflow or out-of-bounds value; skip this unit candidate.
                pass
    if not results:
        return {"ok": False, "error": "no plausible unit found"}
    return {"ok": True, "input": v, "interpretations": results}


# ────────────────────────────── base / radix ───────────────────────────────

#: The widest two's complement `base_repr` writes out. `MAX_REPR_WIDTH` in
#: calculators/src/bits.rs is the same. Python cannot print much wider numbers.
_MAX_REPR_WIDTH = 14_000


def base_repr(n: int, width: int | None = None) -> dict:
    """hex/oct/bin, two's complement at WIDTH, and signed-overflow detection."""
    n = int(n)
    w = width if width is not None else None
    out = {"ok": True, "value": n,
           "hex": f"{n:x}", "oct": f"{n:o}", "bin": f"{n:b}"}
    if w is not None:
        w = int(w)
        if w <= 0:
            return {"ok": False, "error": "width must be positive"}
        if w > _MAX_REPR_WIDTH:
            return errors.error_result(errors.RESOURCE_EXHAUSTED,
                                       f"width is over the limit of {_MAX_REPR_WIDTH} bits")
        lo, hi = -(2 ** (w - 1)), 2 ** (w - 1) - 1
        uhi = 2 ** w - 1
        if not (lo <= n <= uhi):
            out["overflow"] = (f"does not fit in signed i{w} "
                               f"(range {lo}..{hi}) nor unsigned u{w}")
        elif lo <= n <= hi:
            out["signed_i" + str(w)] = n
            out["unsigned_u" + str(w)] = n if n >= 0 else n + 2 ** w
            out["two_complement_bin"] = f"{n & (2 ** w - 1):0{w}b}"
        else:  # only fits unsigned
            out["signed_i" + str(w)] = n - 2 ** w
            out["unsigned_u" + str(w)] = n
            out["two_complement_bin"] = f"{n:0{w}b}"
            out["wrapped_signed"] = n - 2 ** w
            out["signed_overflow"] = (f"does not fit in signed i{w} "
                                      f"(range {lo}..{hi}); fits u{w} only")
    return out


#: The longest `value` for `radix_convert`, whose time grows with the square of
#: it: about a second. `MAX_LENGTH` in calculators/src/radix.rs is the same.
_MAX_RADIX_LEN = 10_000
_RADIX_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


def radix_convert(value: str, from_base: int = 10, to_base: int = 10) -> dict:
    """Convert a value between any bases 2..36, fractions included.

    Non-terminating results (e.g. 0.1 in base 2) are flagged.
    """
    fb, tb = int(from_base), int(to_base)
    if not (2 <= fb <= 36 and 2 <= tb <= 36):
        return {"ok": False, "error": "bases must be 2..36"}
    if len(value) > _MAX_RADIX_LEN:
        return errors.error_result(errors.RESOURCE_EXHAUSTED,
                                   f"value is too long (max {_MAX_RADIX_LEN} chars)")
    s = value.strip().lower()
    neg = s.startswith("-")
    if neg:
        s = s[1:]

    def _parse_digit(c):
        v = _RADIX_DIGITS.index(c) if c in _RADIX_DIGITS else -1
        if v < 0 or v >= fb:
            raise ValueError(f"invalid digit {c!r} for base {fb}")
        return v

    if "." in s:
        ip, fp = s.split(".", 1)
    else:
        ip, fp = s, ""
    try:
        whole = 0
        for c in ip:
            whole = whole * fb + _parse_digit(c)
        frac_num, frac_den = 0, 1
        for c in fp:
            frac_num = frac_num * fb + _parse_digit(c)
            frac_den *= fb
        num = whole * frac_den + frac_num
        den = frac_den
    except ValueError as exc:
        # errors.classify(), not a bare str(exc) -- an invalid digit here is
        # always VALIDATION either way (classify() falls through to the
        # same type-based mapping a plain ValueError already got), but a
        # bare dict is still the pattern GH #326/THE-1091's cross-vendor
        # review flagged as worth closing everywhere in this file, not only
        # where it happens to matter today.
        return errors.error_result(errors.classify(exc), errors.describe(exc))
    if den == 0:
        return {"ok": True, "value": "0", "non_terminating": False}

    # integer part to target base
    whole = num // den
    rem = num % den
    int_digits = []
    if whole == 0:
        int_digits = ["0"]
    while whole:
        int_digits.append(_RADIX_DIGITS[whole % tb])
        whole //= tb
    int_str = "".join(reversed(int_digits))

    # fractional part; terminates iff denominator (reduced) has only prime
    # factors that also divide tb
    from math import gcd
    g = gcd(rem, den)
    rn, rd = rem // g, den // g
    # Reduce a SEPARATE copy of rd's prime factors to those in tb to decide
    # `terminates`. This must not mutate rd itself: rd (paired with rn) is the
    # denominator digits get generated from below, and rn/rd == rem/den (the
    # true value) only while rd stays the reduced denominator. Stripping rd
    # down to 1 in-place — the previous bug — left digit generation dividing
    # the reduced numerator rn by the UNREDUCED den, i.e. computing rn/den,
    # which is rem/den divided by g an extra time and is not the input at all.
    check = rd
    t = tb
    while check > 1:
        d = math.gcd(check, t)
        if d == 1:
            break
        check //= d
    terminates = check == 1

    frac_digits = []
    r = rn
    seen = {}
    while r and not terminates and len(frac_digits) < 64:
        if r in seen:
            break
        seen[r] = len(frac_digits)
        r *= tb
        frac_digits.append(_RADIX_DIGITS[r // rd])
        r %= rd
    if terminates:
        guard = 0
        while r and guard < 100:
            r *= tb
            frac_digits.append(_RADIX_DIGITS[r // rd])
            r %= rd
            guard += 1
        frac_str = "".join(frac_digits) if frac_digits else "0"
    else:
        # finite-length truncation marked with ellipsis
        frac_str = "".join(frac_digits) + "…"

    sign = "-" if neg else ""
    if frac_digits:
        return {"ok": True, "value": f"{sign}{int_str}.{frac_str}",
                "non_terminating": not terminates}
    return {"ok": True, "value": f"{sign}{int_str}", "non_terminating": False}

# ────────────────────────────── float / int / bits ─────────────────────────

def float_repr(x: float) -> dict:
    """What binary64 actually stores for x: exact value, bits, ULP, neighbours."""
    x = float(x)
    if math.isnan(x) or math.isinf(x):
        return {"ok": True, "literal": repr(x), "stored": repr(x),
                "bits": "nan" if math.isnan(x) else ("inf" if x > 0 else "-inf"),
                "exact": True, "note": "non-finite value"}
    bits = struct.unpack(">Q", struct.pack(">d", x))[0]
    sign = bits >> 63
    exp = (bits >> 52) & 0x7FF
    frac = bits & 0xFFFFFFFFFFFFF
    # exact rational value
    if exp == 0:  # subnormal
        value = Fraction(frac, 2 ** 52) * Fraction(1, 2 ** 1022)
    else:
        mant = Fraction(2 ** 52 + frac, 2 ** 52)
        e = exp - 1023
        value = mant * (Fraction(2) ** e if e >= 0 else Fraction(1, 2 ** (-e)))
    if sign:
        value = -value
    # Neighbours and ULP: math.nextafter, not the raw bit pattern. The bit
    # pattern for -0.0 is 0x8000000000000000; decrementing that (the old
    # "move away from zero" step for a negative sign) underflows to
    # 0x7fffffffffffffff, which is a NaN encoding, not a neighbour. -0.0 is
    # also the likeliest negative-zero input to a float-inspection tool.
    # math.nextafter has no such special case: it is defined in terms of the
    # real number line, so ±0.0 (which compare equal) both correctly step to
    # ±5e-324. The bit-level path stays for bits_hex/exact/stored, which are
    # legitimately about the stored encoding rather than the value's
    # neighbours.
    #
    # This deliberately CHANGES +0.0 too, whose `prev` was -0.0 and is now
    # -5e-324. The old special case reasoned that the adjacent bit pattern
    # below +0.0 is -0.0, which is true of the ENCODING and false of the
    # VALUE: -0.0 == 0.0, so it is not a neighbour on the number line. Mixing
    # those two questions in one field is what produced the -0.0 bug. The
    # encoding question is still answered, by bits_hex/sign/stored.
    next_val = math.nextafter(x, math.inf)
    prev_val = math.nextafter(x, -math.inf)
    ulp = abs(next_val - x)
    # is the literal representable? (compare exact rational of literal vs stored)
    exact = (Decimal(str(x)) == Decimal(value.numerator) / Decimal(value.denominator))
    d = Decimal(value.numerator) / Decimal(value.denominator)
    stored = f"{d:.40f}".rstrip("0").rstrip(".")
    err = value - Fraction(str(x))
    rel = abs(float(err) / float(value)) if value else 0.0
    return {"ok": True, "literal": repr(x), "stored": stored,
            "bits_hex": f"0x{bits:016x}", "sign": sign, "exponent": exp,
            "fraction_hex": f"0x{frac:013x}",
            "exact": bool(exact),
            "error": str(err), "relative_error": rel,
            "ulp": ulp, "prev": prev_val, "next": next_val,
            "note": (">2^53: consecutive integers no longer distinguishable"
                     if abs(x) > 2 ** 53 else None)}


def int_widths(n: int) -> dict:
    """Which widths hold n, and the wrapped value where they do not."""
    n = int(n)
    out = {"ok": True, "value": n}
    fits = []
    wraps = []
    for w in (8, 16, 32, 64):
        lo, hi = -(2 ** (w - 1)), 2 ** (w - 1) - 1
        uhi = 2 ** w - 1
        if lo <= n <= hi:
            fits.append(f"i{w}")
            if n >= 0:
                fits.append(f"u{w}")
        elif 0 <= n <= uhi:
            # Fits unsigned only. The `n >= 0` guard is the fix: the test used
            # to be `n <= uhi`, which is true for EVERY negative number, so
            # int_widths(-200) claimed u8 and int_widths(-2**70) claimed
            # u8/u16/u32/u64. A negative value fits no unsigned width at all.
            fits.append(f"u{w}")
            wraps.append(f"i{w}: wraps to {n - 2 ** w}")
        elif n < lo:
            wraps.append(f"i{w}/u{w}: too negative (below {lo})")
        else:
            wraps.append(f"i{w}/u{w}: too large (above {uhi})")
    out["fits"] = fits
    out["wraps"] = wraps
    out["note"] = (">2^53 cannot round-trip through a JS number or JSON float"
                   if abs(n) > 2 ** 53 else None)
    return out


def bit_analysis(n: int, align: int | None = None) -> dict:
    """popcount, trailing zeros, next pow2, alignment padding.

    n must be >= 0. popcount/is_power_of_two/next_power_of_two are magnitude
    concepts with no single meaning for a negative int absent a fixed width —
    Python's int.bit_count() silently counts the ABSOLUTE VALUE's bits, so
    bit_analysis(-1) used to report popcount=1 (identical to bit_analysis(1))
    while is_power_of_two correctly said False for the same input, and
    next_power_of_two (defined here only for n>0) vanished from the result
    with no field saying why. Rejecting negatives as a validation error
    removes all three inconsistencies at once; use bitop(n, ..., width=W) for
    two's-complement bits at an explicit width instead.
    """
    n = int(n)
    if n < 0:
        return {"ok": False,
                "error": "bit_analysis requires n >= 0 (bit semantics are "
                         "undefined for a negative int without a fixed "
                         "width); use bitop(n, ..., width=W) for "
                         "two's-complement bits at a specific width"}
    out = {"ok": True, "value": n,
           "popcount": n.bit_count(),
           "bit_length": n.bit_length(),
           "trailing_zeros": (n & -n).bit_length() - 1 if n else None,
           "is_power_of_two": n > 0 and (n & (n - 1)) == 0,
           # n=0 has no next power of two under this definition (the formula
           # below is undefined at n=0) — disclosed explicitly as None rather
           # than the key silently missing from the result.
           "next_power_of_two": (1 << (n - 1).bit_length()) if n > 0 else None}
    if align is not None:
        a = int(align)
        if a <= 0:
            return {"ok": False, "error": "alignment must be positive"}
        pad = (-n) % a
        out["aligned_to"] = a
        out["padding_needed"] = pad
        out["aligned_value"] = n + pad
    return out


# ────────────────────────────── bitop (programmer mode) ────────────────────

_BITOP_OPS = ("and", "or", "xor", "nand", "nor", "xnor", "not",
              "shl", "shr", "sar", "rol", "ror")


def bitop(a: int, op: str, b: int | None = None, width: int = 64) -> dict:
    """Programmer-mode bit operations at a fixed width.

    Every result prints unsigned, signed, hex, octal and nibble-grouped
    binary at the declared width (8/16/32/64). shr = logical (zero-fill),
    sar = arithmetic (sign-propagating). A left shift that drops bits is
    flagged OVERFLOW with the unbounded answer shown.
    """
    op = op.lower()
    w = int(width)
    if w not in (8, 16, 32, 64):
        return {"ok": False, "error": "width must be 8/16/32/64"}
    mask = (1 << w) - 1
    sign_bit = 1 << (w - 1)
    a = int(a) & mask

    def to_signed(v):
        return v - (1 << w) if v & sign_bit else v

    def show(v):
        u = v & mask
        return {"unsigned": u, "signed": to_signed(u),
                "hex": f"0x{u:0{w // 4}x}",
                "oct": f"0o{u:0{(w + 2) // 3}o}",
                "bin": f"{u:0{w}b}"}

    if op == "not":
        r = ~a & mask
        return {"ok": True, "op": op, "width": w, **show(r)}
    if b is None:
        return {"ok": False, "error": f"{op} needs two operands"}
    # For shl/shr/sar/rol/ror, `b` is a SHIFT COUNT, not a value at this
    # width — masking it with the width mask truncated the count itself:
    # bitop(1, "shl", 256, 8) masked 256 to 0 and shifted by 0, silently
    # turning "shift far past the width" into "don't shift at all". Keep the
    # count as a real (unmasked) integer and reject a negative one outright;
    # only and/or/xor/nand/nor/xnor treat `b` as a VALUE, which does get
    # masked to the declared width like `a` above.
    if op in ("shl", "shr", "sar", "rol", "ror"):
        b = int(b)
        if b < 0:
            return {"ok": False, "error": f"negative shift/rotate count {b}"}
    else:
        b = int(b) & mask
    if op == "and":
        return {"ok": True, "op": op, "width": w, **show(a & b)}
    if op == "or":
        return {"ok": True, "op": op, "width": w, **show(a | b)}
    if op == "xor":
        return {"ok": True, "op": op, "width": w, **show(a ^ b)}
    if op == "nand":
        return {"ok": True, "op": op, "width": w, **show(~(a & b))}
    if op == "nor":
        return {"ok": True, "op": op, "width": w, **show(~(a | b))}
    if op == "xnor":
        return {"ok": True, "op": op, "width": w, **show(~(a ^ b))}
    if op == "shl":  # logical left
        if b >= w:
            return {"ok": True, "op": op, "width": w, **show(0),
                    "overflow": f"shift {b} >= width {w}"}
        r = a << b
        if r > mask:
            return {"ok": True, "op": op, "width": w, **show(r),
                    "overflow": True, "unbounded": r}
        return {"ok": True, "op": op, "width": w, **show(r)}
    if op == "shr":  # logical right: zero-fill
        if b >= w:
            return {"ok": True, "op": op, "width": w, "unsigned": 0,
                    "signed": 0, "hex": "0x0", "oct": "0o0",
                    "bin": "0" * w}
        return {"ok": True, "op": op, "width": w, **show(a >> b)}
    if op == "sar":  # arithmetic right: sign-propagating
        sa = to_signed(a)
        r = sa >> b if b < w else (-1 if sa < 0 else 0)
        return {"ok": True, "op": op, "width": w, **show(r & mask)}
    if op == "rol":
        b %= w
        r = ((a << b) | (a >> (w - b))) & mask if b else a
        return {"ok": True, "op": op, "width": w, **show(r)}
    if op == "ror":
        b %= w
        r = ((a >> b) | (a << (w - b))) & mask if b else a
        return {"ok": True, "op": op, "width": w, **show(r)}
    return {"ok": False, "error": f"unknown op {op!r}; use {', '.join(_BITOP_OPS)}"}

# ────────────────────────────── symbolic (sympy) ───────────────────────────

def _sympy():
    sp = require("sympy")
    return sp


def _algebraic_equiv(a: str, b: str) -> dict:
    """Are two expressions algebraically identical? (refactor verification)

    Identity over symbolic reals says nothing about float rounding, integer
    truncation or modular overflow — usually where the real difference lives.
    """
    # parse through the shared safe pipeline (safe_expr.safe_parse)
    # instead of a bare sp.sympify — see that function's docstring for why a
    # screened-but-live builtin (input()/breakpoint()) and a power tower both
    # needed more than classify_unsafe alone.
    if (_long := _too_long(a, b)):
        return _long
    sp = _sympy()
    alone = names_alone([a, b])
    _parsed, notes = {}, []
    for _name, _val in (("a", a), ("b", b)):
        _value, _err = safe_parse(_val, alone=alone, notes=notes)
        if _err:
            _category, _message = _err
            return errors.error_result(
                errors.code_for_safe_expr_category(_category), f"{_name}: {_message}")
        _parsed[_name] = _value
    note, refusal = read_names([a, b])
    if refusal:
        return errors.error_result(errors.VALIDATION, refusal)
    ea, eb = _parsed["a"], _parsed["b"]
    diff = sp.simplify(ea - eb)
    identical = diff == 0
    return {"ok": True, "a": str(ea), "b": str(eb),
            "identical": bool(identical), "difference": str(diff),
            "caveat": ("identity over symbolic reals says nothing about float "
                       "rounding, integer truncation or modular overflow") if not identical else None,
            **join_notes(notes, note)}


def _solve_expression(expr: str, var: str = "x") -> dict:
    """Solve for a root or crossover: `x**2 - 4 = 0`, `2*x + 1 = 7`."""
    # parse through the shared safe pipeline (safe_expr.safe_parse)
    # instead of a bare sp.sympify — see that function's docstring. Parsed
    # per SIDE, because this splits on '=' before parsing and safe_parse's
    # own classify_unsafe screen refuses '=' — the parts are what reach the
    # parser, so the parts are what must be checked (unprefixed message, to
    # match the pre-existing per-part screen this replaces).
    if (_long := _too_long(expr)):
        return _long
    sp = _sympy()
    notes: list = []
    try:
        sides = expr.split("=", 1) if "==" not in expr else [expr]
        alone = names_alone(sides, [var.strip()])
        if len(sides) == 2:
            lhs, rhs = sides
            lhs_val, _err = safe_parse(lhs, alone=alone, notes=notes)
            if _err:
                _category, _message = _err
                return errors.error_result(errors.code_for_safe_expr_category(_category), _message)
            rhs_val, _err = safe_parse(rhs, alone=alone, notes=notes)
            if _err:
                _category, _message = _err
                return errors.error_result(errors.code_for_safe_expr_category(_category), _message)
            eq = sp.Eq(lhs_val, rhs_val)
        else:
            val, _err = safe_parse(expr, alone=alone, notes=notes)
            if _err:
                _category, _message = _err
                return errors.error_result(errors.code_for_safe_expr_category(_category), _message)
            eq = sp.Eq(val, 0)
        note, refusal = read_names(sides, [var.strip()])
        if refusal:
            return errors.error_result(errors.VALIDATION, refusal)
        sym = sp.Symbol(var.strip())
        solutions = sp.solve(eq, sym)
    except Exception as exc:
        # errors.classify(), not a bare str(exc) -- see _eval_exact's catch
        # above for why a catch-all that skips it is how a CPython
        # digit-limit ValueError reports as `internal` (GH #326, THE-1091).
        return errors.error_result(errors.classify(exc), errors.describe(exc))
    return {"ok": True, "equation": str(eq), "variable": var,
            "solutions": [str(s) for s in solutions],
            **join_notes(notes, note)}


def _side_unconfirmed(sp, e, value) -> str | None:
    """Why `value` cannot support a claim about the two sides, or None."""
    if e.has(sp.Piecewise):
        # sympy 1.14: limit(Piecewise((1, x < 0), (2, True)), x, 0, "-") is 2.
        return "SymPy does not reliably take the left limit of a Piecewise"
    if value.has(sp.zoo):
        return "SymPy gives an infinity without a sign, and the two sides may have opposite ones"
    if value.has(sp.Limit):
        return "SymPy could not compute it"
    if value.has(sp.AccumBounds) or value.has(sp.nan):
        return "SymPy gives a range of values, not a limit"
    return None


def _left_limit(expr: str, var: str, point: str, right: str) -> dict:
    """The keys that say how the limit from the left compares with `right`."""
    sp = _sympy()
    alone = names_alone([expr, point], [var.strip()])
    e, pt = (safe_parse(text, alone=alone)[0] for text in (expr, point.strip()))
    sym = sp.Symbol(var.strip())
    left = sp.limit(e, sym, pt, "-")
    unconfirmed = _side_unconfirmed(sp, e, left)
    if unconfirmed:
        return {"direction": "right", "note": f"limit from the right; the left side is not confirmed: {unconfirmed}"}
    if str(left) == right or sp.simplify(left - sp.limit(e, sym, pt)) == 0:
        return {"direction": "both"}
    return {"direction": "right", "left_limit": str(left),
            "note": (f"the two sides differ, so there is no two-sided limit: {right} from the "
                     f"right, {left} from the left")}


def _limit_expression(expr: str, var: str = "x", point: str = "oo") -> dict:
    """Asymptotic behaviour: limit of EXPR as var -> point (default oo)."""
    # parse through the shared safe pipeline (safe_expr.safe_parse)
    # instead of a bare sp.sympify — see that function's docstring. `point`
    # is parsed too (a screened-but-live builtin or a power tower is exactly
    # as reachable through the second argument as through `expr`), except
    # for the literal "oo" sentinel, which never reaches sympify at all —
    # sp.oo IS infinity, while parsing the two-character string "oo" would
    # instead produce an unrelated symbol named oo.
    if (_long := _too_long(expr, point)):
        return _long
    sp = _sympy()
    alone = names_alone([expr, point], [var.strip()])
    notes: list = []
    try:
        e, _err = safe_parse(expr, alone=alone, notes=notes)
        if _err:
            _category, _message = _err
            return errors.error_result(
                errors.code_for_safe_expr_category(_category), f"expr: {_message}")
        sym = sp.Symbol(var.strip())
        if point.strip() == "oo":
            pt = sp.oo
        else:
            pt, _err = safe_parse(point.strip(), alone=alone, notes=notes)
            if _err:
                _category, _message = _err
                return errors.error_result(
                    errors.code_for_safe_expr_category(_category), f"point: {_message}")
        note, refusal = read_names([expr, point], [var.strip()])
        if refusal:
            return errors.error_result(errors.VALIDATION, refusal)
        result = sp.limit(e, sym, pt)
    except Exception as exc:
        # errors.classify(), not a bare str(exc) -- see _eval_exact's catch
        # above for why a catch-all that skips it is how a CPython
        # digit-limit ValueError reports as `internal` (GH #326, THE-1091).
        return errors.error_result(errors.classify(exc), errors.describe(exc))
    return {"ok": True, "expression": str(e), "variable": var,
            "point": str(pt), "limit": str(result),
            **join_notes(notes, note)}


def _simplify_expression(expr: str) -> dict:
    """Simplified, factored and expanded forms of an expression."""
    # parse through the shared safe pipeline (safe_expr.safe_parse)
    # instead of a bare sp.sympify — see that function's docstring.
    if (_long := _too_long(expr)):
        return _long
    sp = _sympy()
    notes: list = []
    e, _err = safe_parse(expr, notes=notes)
    if _err:
        _category, _message = _err
        return errors.error_result(errors.code_for_safe_expr_category(_category), _message)
    note, refusal = read_names([expr])
    if refusal:
        return errors.error_result(errors.VALIDATION, refusal)
    try:
        return {"ok": True, "original": str(e),
                "simplified": str(sp.simplify(e)),
                "factored": str(sp.factor(e)),
                "expanded": str(sp.expand(e)),
                **join_notes(notes, note)}
    except Exception as exc:
        # errors.classify(), not a bare str(exc) -- see _eval_exact's catch
        # above for why a catch-all that skips it is how a CPython
        # digit-limit ValueError reports as `internal` (GH #326, THE-1091).
        return errors.error_result(errors.classify(exc), errors.describe(exc))


# ── the bound (#84) ────────────────────────────────────────────────────────
# Each tool above reaches SymPy's parser, which evaluates what it parses. The
# screen in safe_expr runs first and still does the work it always did; these
# wrappers add the part a denylist cannot provide, which is a ceiling that did
# not have to anticipate the expression.
#
# The bodies are untouched — renamed to _name and called through guarded_call,
# so the result shapes a caller already depends on are unchanged except for an
# `unenforced` entry where the platform has no fork.

@functools.cache
def _warm_exact() -> None:
    """Warm the parent for the paths THESE tools take, once.

    Not shared with logic.py's warm set, and not merged into it: measured,
    solve/limit/simplify reach different SymPy submodules than
    evaluate_expression does, and warming the wrong ones costs the same startup
    while leaving the fork to re-import the right ones on every call. #78
    measured that mistake at +196ms on a single expression.
    """
    try:
        _simplify_expression("x**2 + 2*x + 1")
        _solve_expression("x**2 - 4 = 0", "x")
        _limit_expression("1/x", "x", "oo")
        _algebraic_equiv("(x+1)**2", "x**2 + 2*x + 1")
    except Exception:
        # Warming is an optimisation; a failure here must not take down the
        # call the caller actually made.
        pass


def algebraic_equiv(a: str, b: str) -> dict:
    """Are two expressions algebraically identical? (refactor verification)"""
    _warm_exact()
    return guarded_call(_algebraic_equiv, a, b)


def solve_expression(expr: str, var: str = "x") -> dict:
    """Solve for a root or crossover: `x**2 - 4 = 0`, `2*x + 1 = 7`."""
    _warm_exact()
    return guarded_call(_solve_expression, expr, var)


#: For the left side of a limit, after the right one has been found.
_LEFT_LIMIT_SECONDS = 4


def limit_expression(expr: str, var: str = "x", point: str = "oo") -> dict:
    """Asymptotic behaviour: limit of EXPR as var -> point (default oo).

    SymPy's limit() looks from the right unless asked, and a bare `1` for
    Abs(x)/x at 0 reads as a two-sided limit that does not exist. So at a
    finite point the left side is computed as well, in a guarded call of its
    own: one that does not finish must not cost the answer already found.
    """
    _warm_exact()
    result = guarded_call(_limit_expression, expr, var, point)
    if not result["ok"] or result["point"] in ("oo", "-oo"):
        return result  # there is one way to approach infinity
    try:
        outcome = run_guarded(_left_limit, expr, var, point, result["limit"],
                              cpu_seconds=_LEFT_LIMIT_SECONDS, wall_seconds=_LEFT_LIMIT_SECONDS)
    except OSError as exc:  # no process to spare
        outcome = {"ok": False, "error": f"it could not be computed ({exc.strerror or exc})"}
    sides = outcome["value"] if outcome["ok"] else {
        "direction": "right",
        "note": f"limit from the right; the left side is not confirmed: {outcome['error']}"}
    notes = [n for n in (sides.get("note"), result.get("note")) if n]
    return {**result, **sides, **({"note": "; ".join(notes)} if notes else {})}


def simplify_expression(expr: str) -> dict:
    """Simplified, factored and expanded forms of an expression."""
    _warm_exact()
    return guarded_call(_simplify_expression, expr)
