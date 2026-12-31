#!/usr/bin/env python3
"""Runs the same inputs through the Python calculators and the Rust ones.

    python3 calculators/tests/differential.py                # native build
    python3 calculators/tests/differential.py --wasm FILE    # browser build

Needs cargo and Python 3.13, and none of codecalc's dependencies: the Python
calculators import SymPy only for tools this crate does not have.

The whole result is compared, field by field: values, `exact`, `approximated`,
`note`, `rounding`, `code`, `remedy` and `code_inferred`. Three kinds of
difference are counted and allowed, and nothing else is:

* wording that CPython owns and changes between versions (its syntax errors);
* the last digits of a function that has no exact answer (sin, exp, gamma);
* the entries of KNOWN below, each with examples that pin BOTH sides, so that a
  fix on the Python side fails here too and the entry has to go.

No verdict depends on time. The alarm (`--alarm`, one second) stops only
Python. An input Python did not finish is counted as "not compared" and listed,
except a collision chance, which is checked without Python. In the default run
Rust's answer to each such input is pinned in unfinished.json: a changed answer
fails, and so does an input left unfinished that is not pinned. An input Rust
refuses for work is run again by a build with a much higher limit, and that
answer is the one compared; which inputs the default run refuses is pinned in
WORK_REFUSALS.

`--self-test` needs no Rust build: it hands the comparison forged results and
fails if any of them is accepted.

This file is not under the repository's `tests/`, because it needs a Rust build
and that suite does not.
"""

from __future__ import annotations

import argparse
import ast
import collections
import contextlib
import json
import math
import multiprocessing
import os
import random
import re
import signal
import string
import struct
import subprocess
import sys
import unicodedata
import warnings
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

CRATE = Path(__file__).resolve().parents[1]
REPO = CRATE.parent
sys.path.insert(0, str(REPO))
sys.dont_write_bytecode = True

from codecalc import errors, exact, logic, safe_expr  # noqa: E402

DIGIT_LIMIT = "Exceeds the limit (4300 digits)"

# ───────────────────────────── the Python side ─────────────────────────────


def _load_bits():
    """`bits` lives in server.py, which imports the MCP SDK. Its three
    definitions are taken out of the file and run as they are."""
    tree = ast.parse((REPO / "codecalc" / "server.py").read_text(encoding="utf-8"))
    names = {"_mode_dispatch_error", "_BITS_MODE_PARAMS", "bits"}
    picked = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []
            for arg in node.args.args:
                arg.annotation = None
            node.returns = None
            picked.append(node)
        elif isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in names:
            picked.append(node)
    if len(picked) != len(names):
        sys.exit("server.py no longer has the shape this expects")
    scope = {"errors": errors, "exact": exact}
    exec(compile(ast.Module(picked, []), "server.py", "exec"), scope)
    return scope["bits"]


PYTHON = {
    "bits": _load_bits(),
    # Below the guard: the guard forks a child per call. `--guarded` goes
    # through it for a sample.
    "calc_exact": exact._eval_exact,
    "calc_stats": exact.stats,
    "collision_probability": exact.collision_prob,
    "compare_threshold": None,  # set below
    "data_sizes": exact.data_sizes,
    "epoch_time": exact.epoch_time,
    "float_repr": exact.float_repr,
    "human_duration": exact.human_duration,
    "percent_change": exact.percent_change,
    "percentage": exact.percentage,
    "percentiles": exact.percentiles,
    "radix_convert": exact.radix_convert,
    "truth_table": logic.truth_table,
}


def _compare_threshold(a, op, b):
    guarded, exact.eval_exact = exact.eval_exact, exact._eval_exact
    try:
        return exact.compare_threshold(a, op, b)
    finally:
        exact.eval_exact = guarded


PYTHON["compare_threshold"] = _compare_threshold


class Hang(BaseException):
    pass


class NotCompared(Exception):
    """Python had to be run again, and did not finish."""


#: Seconds Python has for one call. Set by `--alarm`.
ALARM = 1.0


def _on_alarm(*_):
    raise Hang


def finite(value):
    """Whether every float in a result has a JSON spelling."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(map(finite, value.values()))
    if isinstance(value, list):
        return all(map(finite, value))
    return True


def astronomical(text):
    found = re.search(r"[eE][+-]?(\d{6,})\s*$", text)
    return found is not None and Fraction(text[: found.start()] or "0") != 0


def run_python(case):
    """The result, or `{"raised": ...}` for a call that has none."""
    tool, args = case
    if tool == "percentage" and any(map(astronomical, args.values())):
        # Building 10**999999999 is one C call that no signal interrupts.
        return {"raised": "Hang", "text": "not run"}
    signal.signal(signal.SIGALRM, _on_alarm)
    # The outer try: the alarm can go off in an except or finally clause below,
    # and a Hang that gets out of a pool worker kills it and stalls the pool.
    try:
        try:
            signal.setitimer(signal.ITIMER_REAL, ALARM)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                result = errors.ensure_code(PYTHON[tool](**args))
            json.dumps(result)  # an int over 4300 digits fails here
            return result
        except MemoryError:  # how far it gets depends on the machine
            return {"raised": "Hang"}
        except Exception as exc:  # what the server would leak to the caller
            return {"raised": type(exc).__name__, "text": str(exc)}
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except Hang:
        return {"raised": "Hang"}


# ────────────────────────────── the Rust side ──────────────────────────────


def wire(value):
    """An argument as the crate takes it: strings for what JSON cannot say."""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, list):
        return [wire(v) for v in value]
    return value


#: Seconds the Rust side has for a whole list of cases. It takes well under one
#: minute, so only a stuck build of the crate gets here.
RUST_TIMEOUT = 600


def not_json(word):
    """`json` reads NaN and Infinity. No result this crate writes holds them."""
    sys.exit(f"the Rust side wrote {word}, which is not JSON")


def run_rust(command, cases, env=None):
    lines = [
        json.dumps({"tool": t, "args": {k: wire(v) for k, v in a.items()}}) for t, a in cases
    ]
    try:
        done = subprocess.run(command, input="\n".join(lines) + "\n", capture_output=True, text=True,
                              encoding="utf-8", env=env, timeout=RUST_TIMEOUT)  # fmt: skip
    except subprocess.TimeoutExpired:
        sys.exit(f"the Rust side did not finish {len(cases)} cases in {RUST_TIMEOUT} s")
    out = done.stdout.split("\n")[:-1]
    if done.returncode or len(out) != len(cases):
        at = cases[len(out)] if len(out) < len(cases) else None
        sys.exit(f"the Rust side stopped after {len(out)} answers, at {at!r}\n{done.stderr[-2000:]}")
    limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)  # Rust prints integers that Python would not
    try:
        return [json.loads(line, parse_constant=not_json) for line in out]
    finally:
        sys.set_int_max_str_digits(limit)


# ───────────────────────────────── comparing ────────────────────────────────


def same(a, b):
    """Equality that tells 1 from 1.0 and true, and -0.0 from 0.0."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(map(same, a, b))
    if isinstance(a, float):
        return struct.pack(">d", a) == struct.pack(">d", b)
    return a == b


#: Messages written by CPython. Both sides must still agree on every other
#: field, and on codecalc's own words in front.
CPYTHON_TEXT = ("parse error: ", "expression could not be tokenised: ", "left: ")


def cpython_wording(tool, py, rs):
    if tool not in ("calc_exact", "compare_threshold") or py.get("ok") is not False:
        return False
    if rs.get("ok") is not False:
        return False
    a, b = dict(py), dict(rs)
    ma, mb = a.pop("error", ""), b.pop("error", "")
    prefix = next((p for p in CPYTHON_TEXT if ma.startswith(p) and mb.startswith(p)), None)
    if prefix == "left: ":
        # A failed side is quoted inside compare_threshold's own message. Each
        # quote must match, or be CPython's wording on both.
        xs, ys = (m[len(prefix):].split("; right: ", 1) for m in (ma, mb))
        return same(a, b) and len(xs) == len(ys) and all(
            x == y or any(x.startswith(p) and y.startswith(p) for p in CPYTHON_TEXT[:2])
            for x, y in zip(xs, ys, strict=True)
        )
    return prefix is not None and same(a, b)


def number(text):
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def ulps(x, y):
    return abs(x - y) / math.ulp(max(abs(x), abs(y), 5e-324))


#: Functions that Python takes from the platform's libm and this crate from
#: pxfm. Everything else has to match to the last digit.
LIBM = {
    "**", "acos", "acosh", "asin", "asinh", "atan", "atan2", "atanh", "cbrt", "cos", "cosh",
    "erf", "erfc", "exp", "exp2", "expm1", "gamma", "lgamma", "log", "log10", "log1p", "log2",
    "pow", "sin", "sinh", "tan", "tanh",
}  # fmt: skip


#: For one function of literals. The most seen is 16, next to a zero of lgamma.
MAX_ULPS = 64
ONE_CALL = re.compile(r"[-\s]*\w+\([^()]*\)\s*")
#: For anything longer, relative to the larger value. The most seen is 8e-16.
MAX_RELATIVE = Fraction(1, 10**12)

FRACTION = re.compile(r"-?\d+(?:/\d+)?")


@contextlib.contextmanager
def nudged(which, way):
    """libm as it might be elsewhere: the result of call number `which` is
    MAX_ULPS further towards `way`, which is 1 or -1. Gives a list that holds
    the number of calls so far."""
    calls = [0]

    def move(x):
        calls[0] += 1
        return x + way * MAX_ULPS * math.ulp(x) if calls[0] == which else x

    def off(fn):
        def call(*args):
            value = fn(*args)
            return move(value) if isinstance(value, float) else value

        return call

    funcs, power = dict(exact._FUNCS), exact._BIN[ast.Pow]

    def powered(a, b):
        before = exact._FLOAT_FUNCS_USED.count("**")
        value = power(a, b)
        if exact._FLOAT_FUNCS_USED.count("**") > before:
            x = float(value)
            value = value if (y := move(x)) == x else Fraction(str(y))
        return value

    try:
        exact._FUNCS.update({name: off(funcs[name]) for name in LIBM & funcs.keys()})
        exact._BIN[ast.Pow] = powered
        yield calls
    finally:
        exact._FUNCS.update(funcs)
        exact._BIN[ast.Pow] = power


def shifts(work):
    """`(call, result)` of `work()` with each libm call in it nudged on its own,
    one way and then the other: moved together, two calls can cancel. The result
    is None where that leaves a function's domain."""
    with nudged(0, 0) as calls:
        work()
    for which in range(1, calls[0] + 1):
        for way in (1, -1):
            with nudged(which, way):
                try:
                    result = work()
                except Exception:
                    result = None
            yield which, result


def cancelled(expr):
    """How far a `%` can amplify a last digit in `expr`. Once the quotient is
    past 2**40 the remainder keeps none of the dividend's digits. Both operands
    are worked out again with libm nudged, one call at a time: the remainder may
    move as far as they did in all, and anywhere below the divisor only if that
    carries it over a multiple. A nudge with no result adds nothing: another libm
    would then be refused there and not answer something else."""
    total = Fraction(0)
    try:
        lines = expr.encode("utf-8").splitlines(keepends=True)
        for node in ast.walk(ast.parse(expr, mode="eval")):
            if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod)):
                continue
            work = lambda node=node: [exact._num(exact._ev(side, lines)) for side in (node.left, node.right)]  # noqa: E731
            exact._FLOAT_FUNCS_USED.clear()
            a, b = work()
            # Between exact numbers the remainder is exact too.
            if not LIBM.intersection(exact._FLOAT_FUNCS_USED) or abs(a) <= abs(b) * 2**40:
                continue
            by_a, by_b = collections.Counter(), collections.Counter()
            for which, moved in shifts(work):
                if moved is None:
                    continue
                by_a[which] = max(by_a[which], abs(moved[0] - a))
                by_b[which] = max(by_b[which], abs(moved[1] - b))
            most, left = sum(by_a.values()) + sum(by_b.values()) * abs(a / b), abs(a % b)
            total += abs(b) if most and most >= min(left, abs(b) - left) else most
    except Exception:  # an expression Python refuses has no slack
        return Fraction(0)
    return total


def close(expr, x, y):
    """Whether two printed numbers differ by no more than `expr` can explain."""
    x, y = number(x), number(y)
    if x is None or y is None:
        return False
    if x == y:
        return True
    if ONE_CALL.fullmatch(expr):
        return ulps(float(x), float(y)) <= MAX_ULPS
    return abs(x - y) <= MAX_RELATIVE * max(abs(x), abs(y)) + cancelled(expr) and remainder_fits(expr, y)


def remainder_fits(expr, value):
    """Whether `value` can be the result of `expr` where that is one `%`: it has
    the divisor's sign and is smaller. A divisor that went through libm may be a
    little larger elsewhere. True for any other expression."""
    try:
        node = ast.parse(expr, mode="eval").body
        if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod)):
            return True
        exact._FLOAT_FUNCS_USED.clear()
        divisor = exact._num(exact._ev(node.right, expr.encode("utf-8").splitlines(keepends=True)))
    except Exception:
        return True
    limit = abs(divisor)
    if LIBM.intersection(exact._FLOAT_FUNCS_USED):
        limit *= 1 + MAX_RELATIVE
    return value * divisor >= 0 and abs(value) < limit


def size_in_ulps(x, y):
    """For the table of differences printed at the end."""
    try:
        return ulps(float(Fraction(x)), float(Fraction(y)))
    except OverflowError:
        return math.inf


def approx_text(value):
    """The 12-place decimal that calc_exact prints beside `value`."""
    value = Fraction(value)
    d = Decimal(value.numerator) / Decimal(value.denominator)
    return f"{d:.12f}".rstrip("0").rstrip(".")


def libm_ran(texts):
    """Whether Python took any step of these expressions through libm."""
    used = set()
    for text in texts:
        exact._FLOAT_FUNCS_USED.clear()
        exact._eval_exact(text)
        used.update(exact._FLOAT_FUNCS_USED)
    return bool(LIBM & used)


def quote_slack(tool, args, quotes):
    """How far each number that Python's refusal quotes moves with libm nudged,
    and the pairs of numbers that always move together, such as a shift count and
    the size it leads to. One worked out exactly does not move."""
    slack = [collections.Counter() for _ in quotes]
    quoted = [Fraction(x) for x in quotes]
    tied = {(i, j) for i in range(len(quoted)) for j in range(i)}
    for which, result in shifts(lambda: run_python((tool, args))):
        found = FRACTION.findall(str(result.get("error"))) if result else []
        if len(found) != len(quotes):
            continue
        shift = [Fraction(y) - x for x, y in zip(quoted, found, strict=True)]
        for moves, by in zip(slack, shift, strict=True):
            moves[which] = max(moves[which], abs(by))
        tied = {(i, j) for i, j in tied if shift[i] == shift[j]}
    return [sum(moves.values()) for moves in slack], tied


def quoted_digits(tool, args, py, rs):
    """Two refusals that differ only in a rounded number they quote."""
    a, b = py["error"], rs["error"]
    if not libm_ran([args[k] for k in ("expr", "a", "b") if k in args]):
        return None
    if FRACTION.sub("#", a) != FRACTION.sub("#", b):
        return None
    if not all(same(py[k], rs[k]) for k in py if k != "error"):
        return None
    quotes = FRACTION.findall(a), FRACTION.findall(b)
    pairs = [(x, y) for x, y in zip(*quotes, strict=True) if x != y]
    if not pairs:
        return None
    expr = args.get("expr", " + ".join(args.values()))
    if all("/" in x and "/" in y for x, y in pairs):
        if not all(close(expr, x, y) for x, y in pairs):
            return None
    else:
        # An integer in a refusal is mostly a count or a size worked out exactly,
        # and may differ only as far as libm can move it, as in `1 << expm1(49)`.
        slack, tied = quote_slack(tool, args, quotes[0])
        shift = [Fraction(y) - Fraction(x) for x, y in zip(*quotes, strict=True)]
        if any(abs(by) > most for by, most in zip(shift, slack, strict=True)):
            return None
        if any(shift[i] != shift[j] for i, j in tied):
            return None
    return max(size_in_ulps(x, y) for x, y in pairs)


def exact_digits(args, py, rs):
    """calc_exact through a libm function: the value may differ in its last
    digits, and `approx` and `differs_from_decimal` must follow from it."""
    loose = ("value", "approx", "differs_from_decimal")
    if not all(same(py[k], rs[k]) for k in py if k not in loose):
        return None
    if py["type"] != "rational":
        return 0.0 if same(py["value"], rs["value"]) else None
    value = rs["value"]
    if not isinstance(value, str) or not close(args["expr"], py["value"], value):
        return None
    approx = approx_text(value)
    if rs["approx"] != approx or rs["differs_from_decimal"] is not (value != approx):
        return None
    return size_in_ulps(py["value"], value)


def threshold_digits(args, py, rs):
    """compare_threshold: only a side that Python itself marks as approximated
    by libm may differ, and the verdict must follow from the Rust sides."""
    worst, loose = 0.0, False
    for key in ("a", "b"):
        side = exact._eval_exact(args[key])
        if LIBM.intersection(side.get("approximated", ())):
            loose = True
            if not close(args[key], py[key], rs[key]):
                return None
            worst = max(worst, size_in_ulps(py[key], rs[key]))
        elif not same(py[key], rs[key]):
            return None
    if not loose:
        return None
    a, b = Fraction(rs["a"]), Fraction(rs["b"])
    holds = bool(exact._CMP_SYMS[py["op"]](a, b))
    expected = {"ok": True, "a": rs["a"], "b": rs["b"], "op": py["op"], "holds": holds,
                "difference": str(a - b), "shortfall": None if holds else str(b - a),
                **{k: py[k] for k in ("exact", "approximated", "note")}}  # fmt: skip
    return worst if same(rs, expected) else None


def last_digits(tool, args, py, rs):
    """The size of a rounding difference in ulps, or None if it is not one."""
    if py.keys() != rs.keys() or py["ok"] != rs["ok"]:
        return None
    if not py["ok"]:
        return quoted_digits(tool, args, py, rs)
    if tool == "collision_probability":
        rest = [k for k in py if k not in ("probability", "percent")]
        if not all(same(py[k], rs[k]) for k in rest):
            return None
        if not same(rs["percent"], round(rs["probability"] * 100, py["rounding"]["percent"])):
            return None
        size = ulps(py["probability"], rs["probability"])
        return size if size <= MAX_ULPS else None
    if tool == "calc_exact" and LIBM.intersection(py.get("approximated", ())):
        return exact_digits(args, py, rs)
    if tool == "compare_threshold":
        return threshold_digits(args, py, rs)
    return None


def agree(tool, args, py, rs):
    """The kind of agreement between two results, or None."""
    if "raised" in py:
        return None
    if same(py, rs):
        return "identical"
    if cpython_wording(tool, py, rs):
        return "CPython wording"
    return None if last_digits(tool, args, py, rs) is None else "last digits"


# ───────────────────────────── known differences ───────────────────────────


def raised(py, *kinds):
    return py.get("raised") in kinds


def refused(result, code):
    return result.get("ok") is False and result.get("code") == code


def finished(result):
    if result.get("raised") == "Hang":
        raise NotCompared
    return result


def nulled(value):
    """A result with null for every float JSON cannot write."""
    if isinstance(value, dict):
        return {k: nulled(v) for k, v in value.items()}
    if isinstance(value, list):
        return [nulled(v) for v in value]
    return value if not isinstance(value, float) or math.isfinite(value) else None


#: What this crate adds to a percentage whose percent is past the largest double.
PERCENT_NOTE = (
    "percent has no finite float representation and is reported as null; share still "
    "carries the exact value"
)


def infinity_as_null(tool, py, rs):
    expected = nulled(py)
    if tool == "percentage":
        expected["note"] = PERCENT_NOTE
    return same(expected, rs)


def expected_collision(items, bits):
    """The birthday bound for any width, without Python's float overflow."""
    n = int(items)
    size = 2 * n.bit_length() - bits
    if n < 2 or size <= -1100:
        p = 0.0
    elif size > 100:
        p = 1.0
    else:
        p = -math.expm1(-float(Fraction(n * n, 2 ** (bits + 1))))
    answer = {"ok": True, "items": n, "bits": bits, "probability": p}
    if n < 2:  # nothing to collide, and no percent
        return answer
    return {**answer, "percent": round(p * 100, 6), "rounding": {"percent": 6}}


def collision_as_expected(args, rs):
    expected = expected_collision(args["items"], args["bits"])
    if rs.keys() != expected.keys():
        return False
    if not all(same(expected[k], rs[k]) for k in expected.keys() - {"probability", "percent"}):
        return False
    p = rs["probability"]
    return (
        type(p) is float
        and ulps(p, expected["probability"]) <= 4
        and ("percent" not in expected or same(rs["percent"], round(p * 100, 6)))
    )


LARGEST = Fraction(sys.float_info.max)


def overflow_handled(tool, args, rs):
    """Where Python raised OverflowError: the one answer that is right, or a
    refusal where no answer fits."""
    if tool == "collision_probability":
        return collision_as_expected(args, rs)
    if tool == "data_sizes":
        return refused(rs, "resource_exhausted") and Fraction(int(args["n"]), 1000) > LARGEST
    nums = args["nums"]
    if not rs.get("ok"):
        # No answer fits only where the sum or the standard deviation does not.
        values = [Fraction(x) for x in nums]
        total = sum(values)
        variance = sum((x - total / len(values)) ** 2 for x in values) / (len(values) - 1)
        return refused(rs, "resource_exhausted") and (abs(total) > LARGEST or variance > LARGEST**2)
    # The same statistics of the numbers scaled down, scaled back up.
    small = finished(run_python((tool, {"nums": [x / 1024 for x in nums]})))
    if "raised" in small or small.keys() != rs.keys():
        return False
    for key, value in small.items():
        if key in ("mean", "median", "stdev"):
            if type(rs[key]) is not float or ulps(value * 1024, rs[key]) > 4:
                return False
        elif key == "cv":
            if type(rs[key]) is not float or ulps(value, rs[key]) > 4:
                return False
        elif not same(value, rs[key]):
            return False
    return True


def deep_answer(tool, args, rs):
    """What Python answers once it has the stack for it."""
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(20_000)
    try:
        deep = finished(run_python((tool, args)))
    finally:
        sys.setrecursionlimit(limit)
    return agree(tool, args, deep, rs) is not None


def one_line_answer(tool, args, rs):
    """What Python answers with each line break, and any comment before it,
    turned into a space."""
    joined = {k: re.sub(r"(#[^\r\n]*)?[\r\n]+", " ", v) for k, v in args.items()}
    return same(finished(run_python((tool, joined))), rs)


def ascii_only_refusal(tool, args, rs):
    """The refusal this crate owes an input with characters outside ASCII."""
    if all(str(v).isascii() for v in args.values()):
        return False
    if tool in ("percentage", "percent_change", "epoch_time"):
        # What Python says to something that is not a number at all.
        marked = {k: re.sub(r"[^\x00-\x7f]", "?", v) for k, v in args.items()}
        return same(finished(run_python((tool, marked))), rs)
    if tool != "calc_exact" or not refused(rs, "validation"):
        return False
    said = str(rs.get("error"))
    name = re.fullmatch(r"unknown name '(.+)'", said)
    if name:
        return name[1] in args["expr"] and not name[1].isascii()
    bad = re.fullmatch(r"parse error: invalid character '.+' \(U\+([0-9A-F]{4,6})\)", said)
    return bad is not None and int(bad[1], 16) > 127


#: This crate's refusal of a power of ten that Python builds and cannot print.
EXPONENT_WORDS = "an exponent over the limit of 10000 is too large to write out"


def long_exponent(text):
    """Whether `text` is a non-zero number times a power of ten past that limit."""
    found = re.fullmatch(r"\s*[+-]?([\d_]*)\.?([\d_]*)[eE]([+-]?[\d_]+)\s*", text, re.ASCII)
    if found is None or not (found[1] + found[2]).strip("0_"):
        return False
    return abs(int(found[3]) - len(found[2].replace("_", ""))) > 10_000


Known = collections.namedtuple("Known", "name test examples")

#: name, a test for `(tool, args, python, rust)`, and examples that must differ
#: in exactly that way.
KNOWN = [
    Known(
        "Python raises on a number too long to print; Rust refuses it",
        lambda t, a, py, rs: t in ("percentage", "compare_threshold")
        and raised(py, "ValueError")
        and DIGIT_LIMIT in py["text"]
        and refused(rs, "resource_exhausted")
        and (
            any(words in str(rs.get("error")) for words in (DIGIT_LIMIT, "too large to format"))
            or (rs.get("error") == EXPONENT_WORDS and any(map(long_exponent, a.values())))
        ),
        [
            ("percentage", {"part": "1e10001", "total": "3"}),
            ("percentage", {"part": "1e5000", "total": "1"}),
            ("compare_threshold", {"a": "1/25", "op": ">", "b": "-10**4299"}),
        ],
    ),
    Known(
        "Python returns inf, which is not JSON; Rust returns null",
        lambda t, a, py, rs: t in ("percentage", "percentiles", "calc_stats", "float_repr")
        and not finite(py)
        and infinity_as_null(t, py, rs),
        [
            ("percentage", {"part": "1e310", "total": "1"}),
            ("percentiles", {"nums": [1e308, -1e308]}),
            ("calc_stats", {"nums": [1e300, -1e300, 1e-10]}),
            ("float_repr", {"x": 1.7976931348623157e308}),
        ],
    ),
    Known(
        "Python raises OverflowError; Rust refuses, or answers if the answer fits",
        lambda t, a, py, rs: t in ("calc_stats", "data_sizes", "collision_probability")
        and raised(py, "OverflowError")
        and overflow_handled(t, a, rs),
        [
            ("calc_stats", {"nums": [1e308, 1e308]}),
            ("calc_stats", {"nums": [1e308, 1e308, -1e308]}),
            ("data_sizes", {"n": 10**320}),
            ("collision_probability", {"items": 2, "bits": 1024}),
        ],
    ),
    Known(
        "Python rounds a 1023-bit collision chance down to 0; Rust gives it",
        lambda t, a, py, rs: t == "collision_probability"
        and a["bits"] == 1023
        and py.get("probability") == 0.0
        and collision_as_expected(a, rs),
        [("collision_probability", {"items": 2, "bits": 1023})],
    ),
    Known(
        "Python runs out of stack on deep nesting; Rust answers",
        lambda t, a, py, rs: "recursion depth" in str(py.get("error", py.get("text")))
        and rs.get("ok") is True
        and deep_answer(t, a, rs),
        [("calc_exact", {"expr": "-" * 985 + "1"})],
    ),
    Known(
        "Python's literal cap misses a call whose ( is on the next line; Rust keeps it",
        lambda t, a, py, rs: t in ("calc_exact", "compare_threshold")
        and any("\n" in v or "\r" in v for v in a.values())
        and refused(rs, "resource_exhausted")
        and one_line_answer(t, a, rs),
        [("calc_exact", {"expr": "(factorial\n(1464))"})],
    ),
    Known(
        "Python reads digits and letters outside ASCII; Rust does not",
        lambda t, a, py, rs: ascii_only_refusal(t, a, rs),
        [("percentage", {"part": "\u0663", "total": "1"}), ("calc_exact", {"expr": "\uff50\uff49"})],
    ),
    Known(
        "both refuse a broken f-string, with different codes",
        lambda t, a, py, rs: t == "calc_exact"
        and "f-string" in str(py.get("error"))
        and refused(rs, "permission_denied"),
        [("calc_exact", {"expr": "f'{'"})],
    ),
]


def explain(tool, args, py, rs):
    return next((k.name for k in KNOWN if k.test(tool, args, py, rs)), None)


# ──────────────────────────────── work refusals ─────────────────────────────

#: How much higher the limit is when a refused input is run again.
WORK_TIMES = 100
WORK_WORDS = "exceeded the work limit"
CONFIRMED = "refused for work, answer confirmed"
CHECKED = "checked without Python"


def work_refusal(rs):
    return rs.get("ok") is False and WORK_WORDS in str(rs.get("error"))


def judge(tool, args, py, rs, raised_rs=None):
    """The verdict on one input: the kind of agreement, the KNOWN entry it
    falls under, CHECKED, "not compared", or None for a failure. `raised_rs` is
    the answer at the higher limit, for an input refused for work."""
    worked = work_refusal(rs)
    if worked:
        if not (refused(rs, "resource_exhausted") and rs.get("remedy") == errors.REMEDIES["resource_exhausted"]):
            return None
        if raised_rs is None:
            return None
        rs = raised_rs
    if not finite(rs):  # JSON has no NaN or infinity, so this is never right
        return None
    if py.get("raised") == "Hang":
        if tool == "collision_probability":
            return CHECKED if collision_as_expected(args, rs) else None
        return "not compared"
    try:
        if not work_refusal(rs) and (kind := agree(tool, args, py, rs)):
            return CONFIRMED if worked else kind
        # Still refused with the higher limit: only an entry can account for it.
        return explain(tool, args, py, rs)
    except NotCompared:
        return "not compared"


def key(case):
    return json.dumps(case, sort_keys=True)


def work_list_problems(cases, rust, pinned):
    """The inputs refused for work that are not pinned, and the reverse."""
    seen = {key(case) for case, rs in zip(cases, rust, strict=True) if work_refusal(rs)}
    listed = {key(case) for case in pinned}
    return sorted(seen - listed), sorted(listed - seen)


#: Every input of the default run that may be refused for work. The count is a
#: function of the input alone, so this is the same on every machine.
WORK_REFUSALS = [
    ("calc_exact", {"expr": "factorial(2**20)"}),
    ("compare_threshold", {"a": "(perm(0x6cd16) // (0o3621767 // 3691707293874669771))", "op": ">", "b": "26.3987 ** 7"}),
    ("calc_exact", {"expr": "perm(34359738368.0)"}),
    ("compare_threshold", {"a": "hypot(814, 10) * isnan(5)", "op": "<=", "b": "perm(0o3020703)"}),
    ("calc_exact", {"expr": "factorial((51e9 // 6))"}),
    ("calc_exact", {"expr": "(asinh(0x628d4 / 40281187437607) // (perm(2331767039697952547) * (894.4737 & 20)))"}),
    ("compare_threshold", {"a": "perm((10 * 0o3720470))", "op": ">=", "b": "805.1645"}),
    ("compare_threshold", {"a": "2 * factorial(44E16)", "op": "<", "b": "2 * factorial(44E16)"}),
    ("calc_exact", {"expr": "factorial(134217728.0)"}),
    ("compare_threshold", {"a": "129.8866", "op": "=", "b": "perm((7 + 0b1111101101111001011))"}),
    ("calc_exact", {"expr": "factorial(268435456.0)"}),
    ("calc_exact", {"expr": "factorial(1125899906842624.0)"}),
    ("calc_exact", {"expr": "perm(1099511627776.0)"}),
    ("compare_threshold", {"a": "265.8562 - 19 % 10 ** 3", "op": ">=", "b": "float(11) + factorial(97.e8)"}),
    ("calc_exact", {"expr": "(292.2963 / comb((1 * 9204503810324089833653), 0o1541416) ^ ((20 & 510.7743 * int(4, 10)) % (19 / 49e33 - e)))"}),
    ("compare_threshold", {"a": "perm(0b11011111111111100111)", "op": "<=", "b": "fabs(6)"}),
    ("compare_threshold", {"a": "0 - 7 % comb(282853096628391, 0o663340)", "op": "==", "b": "991.4753"}),
    ("calc_exact", {"expr": "+perm((0o3501526 * 14)) % (1033795413953184931117004282520856920458750210980 & (degrees(0b11101111000101001111) // 0 / 199.346))"}),
    ("calc_exact", {"expr": "perm(2199023255552.0)"}),
    ("compare_threshold", {"a": "factorial(32E+9)", "op": ">=", "b": "factorial(32E+9)"}),
    ("calc_exact", {"expr": "(((474447847846855551786644262745628867124174997 / 11) & factorial(28.5E+15)) * ((18 | 57362643795211011) // 40082876723729054302658102131957218103936272549543 >> 999.715))"}),
    ("calc_exact", {"expr": "(comb(252810912771980464163707014261583932625719536, 0b11110101100111010001) == (68499593909633219425120879 % 0b10101011001100110001)) ** -2 ^ (460.8674 * 0 - perm(681126) >> ((17 - e) // 4 << 10))"}),
    ("compare_threshold", {"a": "13053863294225829979", "op": "<", "b": "comb(9102387831841861296545065924689173337577, 0b11001011101010011110)"}),
    ("compare_threshold", {"a": "958.8733 / isqrt(9)", "op": "==", "b": "modf(comb(51.5E33, 56E9))"}),
]  # fmt: skip


def work_lines(extra, missing, answers):
    """What to print for the two lists of `work_list_problems`. `answers` has
    Rust's answer to each input by `key`, and the one at the higher limit."""
    lines = []
    for case in extra:
        normal, raised_rs = answers[case]
        lines += [f"WORK refused for work and not pinned: {show(json.loads(case))}",
                  f"  now              {show(normal)}",
                  f"  at higher limit  {show(raised_rs)}"]  # fmt: skip
    for case in missing:
        now = show(answers[case][0]) if case in answers else "no longer one of the inputs"
        lines += [f"WORK pinned and not refused: {show(json.loads(case))}",
                  "  pinned  refused for work",
                  f"  now     {now}"]  # fmt: skip
    if lines:
        lines.append("  The pins are WORK_REFUSALS in calculators/tests/differential.py. Before changing them, check "
                     "the answer another way, and that the change in the work limit is meant.")  # fmt: skip
    return lines


# ──────────────────────────── unfinished inputs ─────────────────────────────


def load_unfinished():
    """Rust's answer to every input of the default run that Python may not
    finish, by `key`. A slower alarm or a faster machine finishes some of them;
    their answers are held to the pin all the same."""
    limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        groups = json.loads((CRATE / "tests" / "unfinished.json").read_text(encoding="utf-8"))
    finally:
        sys.set_int_max_str_digits(limit)
    return {key(case): group["answer"] for group in groups for case in group["inputs"]}


def unfinished_problems(cases, answers, verdicts, pins):
    """The pinned inputs whose answer changed, and the inputs that were not
    compared and have no pin."""
    changed, unpinned = [], []
    for case, rs, verdict in zip(cases, answers, verdicts, strict=True):
        pin = pins.get(key(case))
        if pin is not None:
            if not same(rs, pin):
                changed.append((case, rs))
        elif verdict == "not compared":
            unpinned.append((case, rs))
    return changed, unpinned


def unfinished_lines(changed, unpinned, pins):
    """What to print for the two lists of `unfinished_problems`."""
    lines = []
    for case, rs in changed:
        lines += [f"UNFINISHED answer changed: {show(case, None)}",
                  f"  pinned  {show(pins[key(case)], None)}",
                  f"  now     {show(rs, None)}"]  # fmt: skip
    for case, rs in unpinned:
        lines += [f"UNFINISHED not compared and not pinned: {show(case)}", f"  now     {show(rs)}"]
    if lines:
        lines.append("  The pins are in calculators/tests/unfinished.json. Python did not finish these inputs, so "
                     "check the answer another way before saving it there.")  # fmt: skip
    return lines


# ───────────────────────────────── self-test ────────────────────────────────


def number_(value, **more):
    return {"ok": True, "differs_from_decimal": False, "value": value,
            "approx": value, "exact": True, "type": "rational", **more}  # fmt: skip


def shift_count(error):
    """The shift count that the refusal of `1 << expm1(49)` quotes here: it comes
    from this machine's libm."""
    return int(FRACTION.findall(error)[1])


def forgeries():
    """(name, case, forged Rust result). Python runs each case for real."""

    def changed(case, **fields):
        return {**run_python(case), **fields}

    denied = {"ok": False, "code": "permission_denied", "error": "no",
              "remedy": errors.REMEDIES["permission_denied"]}  # fmt: skip
    over = ("compare_threshold", {"a": "2**3", "op": ">", "b": "5"})
    yield "exact arithmetic with ** and a wrong verdict", over, changed(over, holds=False, shortfall="-3")
    yield "exact arithmetic with ** and a wrong side", over, changed(over, a="9", difference="4")
    root = ("compare_threshold", {"a": "2**0.5", "op": ">", "b": "1"})
    yield "a side through libm, far off", root, changed(root, a="99", difference="98")
    yield "a side through libm, wrong verdict", root, changed(root, holds=False, shortfall="0")

    sine = ("calc_exact", {"expr": "sin(1)+1"})
    yield "sin(1)+1 = 99", sine, changed(sine, value="99", approx="99", differs_from_decimal=False)
    yield "sin(1)+1 with a forged approx", sine, changed(sine, approx="99")
    slack = ("calc_exact", {"expr": "sin(1)+(10**30%10**9)"})
    yield "slack for a remainder of exact numbers", slack, number_(
        "1", exact=False, approximated=["sin"], note=run_python(slack)["note"])

    bad = ("compare_threshold", {"a": "2 +", "op": ">", "b": "1"})
    quoted = run_python(bad)
    yield "a left: refusal with another code", bad, {**quoted, "code": "internal"}
    yield "a left: refusal with another remedy", bad, {**quoted, "remedy": "none"}
    both = ("compare_threshold", {"a": "2 +", "op": ">", "b": "3 +"})
    quoted = run_python(both)
    yield "a left: refusal that lost its right side", both, {
        **quoted, "error": quoted["error"].split("; right: ")[0]}  # fmt: skip

    near = ("collision_probability", {"items": 100, "bits": 32})
    yield "a forged percent", near, changed(near, percent=99.0)
    p = run_python(near)["probability"]
    yield "a forged percent beside a last digit", near, changed(
        near, probability=math.nextafter(p, 1), percent=99.0)

    huge = ("percentage", {"part": "\u0663", "total": "1"})
    yield "any refusal of a non-ASCII number", huge, denied
    yield "any refusal of a non-ASCII name", ("calc_exact", {"expr": "\uff50\uff49"}), denied
    accent = ("truth_table", {"expression": "\u00e9 and b"})
    yield "a refusal of non-ASCII by another tool", accent, denied

    stats = ("calc_stats", {"nums": [1e308, 1e308]})
    yield "statistics where Python overflows", stats, {"ok": True, "n": 2, "mean": 1.0, "exact": True}
    fits = ("calc_stats", {"nums": [1e308, 1e308, -1e308]})
    yield "a wrong mean where Python overflows", fits, {
        "ok": True, "n": 3, "mean": 1.0, "median": 1e308, "stdev": 1.1547005383792515e308,
        "cv": 3.464101615137755, "cv_note": "run-to-run noise swamps the effect (CV > 0.2)"}  # fmt: skip
    yield "a refusal of statistics that fit", fits, {
        "ok": False, "code": "resource_exhausted", "error": "the numbers are too large",
        "remedy": errors.REMEDIES["resource_exhausted"]}  # fmt: skip
    # The honest answer with one mean that no comparison of sizes can reject.
    yield "a NaN mean where Python overflows", fits, {
        "ok": True, "n": 3, "mean": math.nan, "median": 1e308, "stdev": 1.1547005383792515e308,
        "cv": 3.464101615137755, "cv_note": "run-to-run noise swamps the effect (CV > 0.2)"}  # fmt: skip
    # sin(1) off in its last digit cannot carry this sum over a multiple of 10**9.
    wrap = ("calc_exact", {"expr": "(10**30 + sin(1)) % 10**9"})
    yield "a remainder that cannot have wrapped", wrap, changed(
        wrap, value="1", approx="1", differs_from_decimal=False)
    for expr in ("1 << 10**30", "sin(1) + (1 << 10**30)"):
        shift = ("calc_exact", {"expr": expr})
        error = run_python(shift)["error"]
        yield f"a shift count off by one in {expr}", shift, changed(
            shift, error=error.replace("1" + "0" * 30, "1" + "0" * 29 + "1", 1))
    shift = ("calc_exact", {"expr": "1 << expm1(49)"})
    error = run_python(shift)["error"]
    count = shift_count(error)
    far = str(count + 10**12)
    yield "a shift count from libm, too far off", shift, changed(
        shift, error=error.replace(str(count + 1), str(int(far) + 1)).replace(str(count), far))
    yield "a size that does not follow from its shift count", shift, changed(
        shift, error=error.replace(str(count + 1), str(count + 2)))
    mixed = ("calc_exact", {"expr": "expm1(49) + (1 << 10**30)"})
    error = run_python(mixed)["error"]
    yield "an exact shift count beside a large libm value", mixed, changed(
        mixed, error=error.replace("1" + "0" * 30, "1" + "0" * 29 + "1", 1))
    for expr, right, wrong in (
        ("(10**30+factorial(log2(8)))%7", "0", "1"),
        ("5+((10**30+factorial(log2(8)))%7)*0", "5", "6"),
        ("(expm1(49)+asin(sin(pi/2)))%7", None, "12"),
    ):
        case = ("calc_exact", {"expr": expr})
        answer = run_python(case)
        if right not in (None, answer["value"]):
            sys.exit(f"{expr} is no longer {right}: {answer}")
        yield f"a wrong remainder in {expr}", case, {**answer, "value": wrong, "approx": wrong}
    for text in ("1e5000", "1.5e10001", "1/3", "\u0661e10001"):
        short = ("percentage", {"part": text, "total": "1"})
        yield f"an exponent refusal of {text}", short, EXPONENT_REFUSAL
    sizes = ("data_sizes", {"n": 10**320})
    yield "sizes where Python overflows", sizes, {"ok": True, "bytes": 1, "exact": True}
    wide = ("collision_probability", {"items": 2, "bits": 1024})
    yield "a wrong chance where Python overflows", wide, {**expected_collision(2, 1024), "probability": 0.5}


def honest():
    """(name, case, a result that a different libm can give). These must pass."""

    def moved(case, *swaps):
        error = run_python(case)["error"]
        for old, new in swaps:
            if old not in error:
                sys.exit(f"{case} no longer quotes {old}: {error}")
            error = error.replace(old, new)
        return {**run_python(case), "error": error}

    def remainder(expr, value):
        case = ("calc_exact", {"expr": expr})
        return case, {**run_python(case), "value": value, "approx": value, "differs_from_decimal": False}

    # Close to one unit in the last place of expm1(49) further on, wherever this runs.
    shift = ("calc_exact", {"expr": "1 << expm1(49)"})
    here = shift_count(run_python(shift)["error"])
    count, bits = (str(here), str(here + 300_000)), (str(here + 1), str(here + 300_001))
    yield "a shift count from libm", shift, moved(shift, count, bits)
    power = ("calc_exact", {"expr": "2**expm1(49)"})
    yield "an exponent from libm", power, moved(power, count)
    sides = ("compare_threshold", {"a": "1 << expm1(49)", "op": ">", "b": "1"})
    yield "a shift count from libm on one side", sides, moved(sides, count, bits)
    yield "a remainder where two shifts cancel", *remainder("((atanh(0.5)-atanh(0.51))*10**30)%7", "5")
    yield "a remainder where a shift leaves a domain", *remainder("(expm1(49)+asin(sin(pi/2)))%7", "3")
    nearly = "(sin(pi/6)-0.00000000000000001)%sin(pi/6)"
    case = ("calc_exact", {"expr": nearly})
    value = "49999999999999999/100000000000000000"
    yield "a remainder just under a divisor from libm", case, {
        **run_python(case), "value": value, "approx": approx_text(value), "differs_from_decimal": True}
    for text in ("1e10001", "-1.5e10002", "1e-10001"):
        for case in (("percentage", {"part": text, "total": "3"}), ("percentage", {"part": "3", "total": text})):
            yield f"the refusal of {case[1]}", case, EXPONENT_REFUSAL


EXPONENT_REFUSAL = {"ok": False, "code": "resource_exhausted",
                    "error": EXPONENT_WORDS,
                    "remedy": errors.REMEDIES["resource_exhausted"]}  # fmt: skip


def work_forgeries():
    """(name, case, forged Rust result, forged result at the higher limit)."""
    one = ("calc_exact", {"expr": "1+1"})
    two = run_python(one)
    yield "a work refusal that the higher limit keeps", one, limit(), limit()
    yield "a work refusal hiding a wrong value", one, limit(), {**two, "value": "3", "approx": "3"}
    yield "a work refusal with no second answer", one, limit(), None
    yield "a work refusal coded internal", one, limit(code="internal"), two
    hung = ("calc_exact", {"expr": "factorial(2**20) % 7"})
    yield "a work refusal coded internal where Python hangs", hung, limit(code="internal"), limit()


def limit(**changed):
    return {"ok": False, "code": "resource_exhausted",
            "error": "the calculation exceeded the work limit; reduce the size of the operands",
            "remedy": errors.REMEDIES["resource_exhausted"], **changed}  # fmt: skip


def failure_messages(hung, one, pins):
    """(name, the lines printed, what they must hold)."""
    another_way = "another way"
    where = "calculators/tests/unfinished.json"
    new, old = number_("1"), pins[key(hung)]
    yield "a changed answer", unfinished_lines([(hung, new)], [], pins), [
        show(hung), show(old), show(new), where, another_way]  # fmt: skip
    yield "an unfinished input with no pin", unfinished_lines([], [(one, new)], pins), [
        show(one), show(new), where, another_way]  # fmt: skip
    where = "WORK_REFUSALS in calculators/tests/differential.py"
    yield "a refusal that is not pinned", work_lines([key(one)], [], {key(one): (limit(), new)}), [
        show(one), limit()["error"], show(new), where, another_way]  # fmt: skip
    yield "a pinned refusal that now answers", work_lines([], [key(one)], {key(one): (new, new)}), [
        show(one), show(new), "refused for work", where, another_way]  # fmt: skip
    yield "a pinned refusal of an input that is gone", work_lines([], [key(one)], {}), [show(one), where]


def self_test():
    """Whether the comparison rejects every forged result, accepts every honest one
    and explains itself."""
    forged_cases = [(name, case, forged, None) for name, case, forged in forgeries()]
    forged_cases += list(work_forgeries())
    results = []
    for name, case, forged, raised_rs in forged_cases:
        verdict = judge(*case, run_python(case), forged, raised_rs)
        results.append((f"accepted a forged result: {name}", verdict is None, verdict))

    for name, case, answer in honest():
        verdict = judge(*case, run_python(case), answer)
        results.append((f"rejected an honest result: {name}", verdict is not None, verdict))

    # A refusal whose second answer is right passes for its value, so it is the
    # pinned list that has to catch it.
    one = ("calc_exact", {"expr": "1+1"})
    extra, missing = work_list_problems([one], [limit()], [])
    results.append(("a work refusal of 1+1 that is not pinned", bool(extra), extra))
    extra, missing = work_list_problems([one], [run_python(one)], [one])
    results.append(("a pinned refusal that no longer happens", bool(missing), missing))

    # Where Python does not finish, the pin is what has to catch a wrong answer.
    pins = load_unfinished()
    hung = ("calc_exact", {"expr": "round(0,10**9)"})
    unfinished = [
        ("a wrong exact answer where Python hangs", hung, number_("1")),
        ("an internal error where Python hangs", hung,
         {"ok": False, "code": "internal", "error": "exceeded the number of digits", "remedy": "?"}),
        ("an unpinned input where Python hangs", one, run_python(one)),
    ]  # fmt: skip
    for name, case, forged in unfinished:
        verdict = judge(*case, {"raised": "Hang"}, forged)
        changed, unpinned = unfinished_problems([case], [forged], [verdict], pins)
        results.append((name, bool(changed or unpinned), verdict))
    wide = ("collision_probability", {"items": 2, "bits": 10**30})
    forged = {**expected_collision(2, 10**30), "probability": 0.8646647167633873, "percent": 86.466472}
    verdict = judge(*wide, {"raised": "Hang"}, forged)
    results.append(("a wrong chance where Python hangs", verdict is None, verdict))

    # What a failure prints has to say what was saved, where, and what to do.
    for name, lines, needed in failure_messages(hung, one, pins):
        absent = [text for text in needed if text not in "\n".join(lines)]
        results.append((f"the message for {name}", not absent, f"without {absent}"))

    for name, caught, verdict in results:
        if not caught:
            print(f"SELF-TEST {name}: {verdict}")
    caught = sum(c for _, c, _ in results)
    print(f"self-test: {caught} of {len(results)} checks passed")
    return caught == len(results)


BIG = 10**4299
SPECIAL = [
    0.0, -0.0, 1.0, -1.0, 0.1, 0.5, 0.25, 1 / 3, 1e-6, 5e-7, 1e15, 1e16, 2.0**53, 2.0**53 + 2,
    2.0**53 - 1, 1e22, 1e23, 1e-41, 1e-50, 1e100, 1e-300, 1e300, 5e-324, -5e-324, 2.2250738585072014e-308,
    2.225073858507201e-308, 1.7976931348623157e308, -1.7976931348623157e308, math.inf, -math.inf, math.nan,
]  # fmt: skip
INTS = [
    0, 1, -1, 2, 3, 5, 7, 8, 9, 10, 63, 64, 65, 127, 128, 129, 255, 256, 257, 511, 1000, 1023, 1024, 1025,
    -127, -128, -129, -200, -256, 2**15, 2**16 - 1, 2**31 - 1, 2**31, 2**32 - 1, 2**32, 2**53 - 1, 2**53,
    2**53 + 1, 2**63 - 1, 2**63, 2**64 - 1, 2**64, 2**64 + 1, -(2**63), -(2**63) - 1, -(2**70), 2**80, 10**21,
    10**21 + 1, 10**100, 3**500, BIG, -BIG,
]  # fmt: skip

EXPRESSIONS = r"""
1+1|0.1+0.2|0.1+0.2==0.3|1/3|2**64-1|0xff & 0x0f|0b101 | 0o17|1<<10|-1>>5|~5|~0.5|5&0.5|0.5|5
7//2|7//2+1|-7//2|7//-2|7.5//0.5|7//0|0//5|-(7//2)|7//2//2|(1/3)//(1/7)|7//2==3|sqrt(16//3)|2**(9//2)|~(9//2)|7//2*2+7%2|7%3|-7%3|7%-3|0.7%0.2|7/0|7%0|0**0|0**-1|0.0/0|1/0.0|2**-3|(-2)**3|-2**2|2**3**2|(2/3)**5
4**0.5|2**0.5|(1/4)**0.5|(-4)**0.5|(-8)**(1/3)|8**(1/3)|4**-0.5|0**0.5|0**-0.5|9**1.5|2**1.5
2**10000|2**10001|2**-10001|10**5000|3**10000|1.5**10000|10**10000|(1/7)**9999|2**50000|1**10000
1<<49999|1<<50000|0<<10**9|1<<-1|1>>10**30|-1>>10**30|1>>-1|1<<0.5
sqrt(4)|sqrt(2)|sqrt(1/4)|sqrt(-1)|sqrt(0)|sqrt(10**400)|sqrt(2*10**700)|cbrt(27)|cbrt(-8)|cbrt(2)
sin(0)|sin(1)|cos(0)|tan(1)|sin(pi)|cos(pi)|pi|e|tau|pi==pi|pi>3|e**pi|-pi|pi*1.0
log(0)|log(-1)|log(1)|log(e)|log(8,2)|log(2,1)|log(8,0)|log(10**400)|log2(2**2000)|log10(10**500)
log(10**400,10)|log(1e-400)|log(1/10**400)|log((10**400+1)/3)|log2(8)|log10(1000)|log1p(0)|log1p(-1)|log1p(1e-20)
exp(0)|exp(1)|exp(710)|exp(-800)|exp2(10)|exp2(1024)|expm1(1e-20)|expm1(1000)|sinh(711)|cosh(711)|tanh(1)
asin(1)|asin(2)|acos(1)|acos(-1)|atan(1)|atan2(1,1)|atan2(0,-1)|atanh(1)|atanh(0.5)|acosh(1)|acosh(0.5)|asinh(1)
erf(1)|erfc(1)|erfc(30)|gamma(5)|gamma(0.5)|gamma(171)|gamma(172)|gamma(0)|gamma(-1)|gamma(-0.5)|lgamma(100)|lgamma(-2)|lgamma(1e300)
factorial(0)|factorial(20)|factorial(1463)|factorial(1464)|factorial(-1)|factorial(2.5)|factorial(5.0)
comb(52,5)|comb(5,7)|comb(5,-1)|comb(-5,1)|comb(10**20,10**20-2)|comb(10**40,10**39)|comb(5)|comb(1,2,3)|comb(5.5,2)
perm(5)|perm(5,2)|perm(5,7)|perm(-1)|perm(5,-1)|perm(10**30,3)|perm()|perm(1,2,3)|perm(10**30,10**20)
gcd()|gcd(12,18)|gcd(-12,18,30)|gcd(0,0)|gcd(1.5,2)|lcm()|lcm(4,6)|lcm(0,5)|lcm(-4,6)|lcm(2,3,0,5)
isqrt(17)|isqrt(0)|isqrt(-1)|isqrt(10**400)|isqrt(2.5)
floor(2.7)|floor(-2.7)|ceil(2.1)|ceil(-2.1)|trunc(-2.7)|int(2.9)|int(-2.9)|int()|int(1,2)|int(1,2,3)|floor()|ceil(1,2)
round(2.5)|round(3.5)|round(-2.5)|round(2.675,2)|round(1234,-2)|round(1250,-2)|round(1350,-2)|round(1.5,0)|round(1,0.5)|round()|round(1,2,3)
round(1/3,50)|round(10**50,-49)|round(5,-1)|round(15,-1)|round(-5,-1)|round(0,10**9)|round(7,-10**9)|round(1/3,-3)
abs(-5)|abs(-1/2)|abs()|abs(1,2)|min(3,1,2)|max(3,1,2)|min(1)|max()|min()|max(1,1.0)|float(1/3)|float()|float(1,2)|float(10**400)|float(1/10**400)
fmod(7,3)|fmod(-7,3)|fmod(1,0)|fmod(5.5,1.1)|remainder(5,2)|remainder(7,2)|remainder(1,0)|remainder(-5,2)
copysign(3,-1)|copysign(0,-1)|fabs(-2.5)|fma(2,3,4)|fma(1e200,1e200,0)|fma(0.1,10,-1)|fma(1,2)|hypot()|hypot(3)|hypot(3,4)|hypot(1,1,1)|hypot(1e308,1e308,1e308)
degrees(pi)|degrees(1e308)|radians(180)|radians(1)|ldexp(1,10)|ldexp(0.5,-1080)|ldexp(1,5000)|ldexp(1,-5000)|ldexp(1,0.5)|ldexp(1,10**30)|ldexp(1,-10**30)|ldexp(3,-1076)
nextafter(1,2)|nextafter(1,0)|nextafter(1,1)|nextafter(1)|nextafter(1,2,3)|nextafter(1,2,3,4)|ulp(1)|ulp(0)|ulp(-3)|ulp(1.7976931348623157e308)
isclose(1,1)|isclose(1,1.0000000001)|isclose(1,1.1)|isclose(0,1e-20)|isclose(1)|isclose()|isclose(1,2,3)|isfinite(1)|isinf(1)|isnan(1)|isfinite(10**400)
modf(1.5)|frexp(8)|fsum(1)|fsum(1.5)|prod(2)|prod(1,2)|prod(0.5)|prod(1,2,3)|prod()|dist(1,2)|dist(0.5,2)|sumprod(1,2)|dist(1)|pow(2,10)|pow(2,0.5)|pow(0,-1)|pow(-1,0.5)|pow(10,400)|pow(1)
sin(10**400)|sin((10**400+1)/3)|sin()|sin(1,2)|atan2(1)|hypot(10**400)|sin(1e-400)
(1<2)+1|(1<2)==1|1<2|1<=1|1!=1|1<2<3|1==1.0|-(1<2)|sqrt(1<2)|(1<2)|max(1<2,0)
1 and 2|not 1|1 or 2|True|None|False+1|foo|foo(1)|foo(1/0)|1/0+foo|(1)(2)|sin(1)(2)|sin|abs|__import__(1)|_x|x.y|1 if 1 else 2|lambda: 1
[1]|{1}|'a'|"a|f'{1}'|1;2|1,2|()|(1,)|(1,2)|*1|max(*1)|abs(-1,**2)|abs(-1,)|abs(,)|max(1 2)|1 2|a=1|a:=1|1@2|1->2|...|1:2|print
1+|+|1**|)|(|(1|1)|((1)|1++1|1--1|+-+1|~~5|1 $ 2|1 ? 2|1!|`1`|1 <> 2|1!=2
09|00|0777|1_|1__0|0x|0xg|1abc|1or 2|1.e|1e|1e+|1..2|1_000.5_0|1_000e1_0|1e1__0|.5|5.|._5|.|1.5.2|0_0|0_7|00.5|09.5|0e0|1j|1e5j|1_j|0b12|0o8|0b|0XFF|0B11|0O17|1E5|1e-5|1e05
1e4000|1e4001|1e-4000|1e-4001|1e5000|1e999999999999|1.5e3999|0x1p3|1if 1 else 2|0xfor 1|1in 2|1n|1i
fibonacci(5)|fibonacci(99999)|binomial(1464,2)|binomial(5,2)|gamma(1464)|gamma(1463)|sqrt(1e1201)|isprime(10**26)|N(1,5000)|zeta(2)|nextprime(1,1001)|factorial(1000+1000)|factorial(factorial(7))|factorial(2**20)
2**2**2**2**2|9**9**9|(10**400)**100|10**4299|10**4300|10**4301|1/10**4300|10**4299*9.99|10**4300==10**4300|10**4300>1
1/3+1/7-10/21|1e22+1|1e23|123456789.987654321|0.1**20|1/998001|355/113|-0.0|-1/3|-1e-13|1e-12|1.0000000000005|2/3
"""

EXPR_LINES = [
    " 1+1", "1+1 ", "\n1+1", "1+1\n2", "1+1\n", "1\\\n+1", "1\\ +1", "\\", "(1+\n 1)", "1 # hi", "# hi", "",
    "   ", "\n", "1\t+1", "\t1", "1\r\n", "1\r2", "1\x0c+1", "\x0c1+1", "1\x01", "1\x7f", "1 \x00", "\x00",
    "1|2", "5|3^1&7", "1 | 2 | 4", "0.5|1", "'''a", "f'{'", 'f"{x"', "π", "1×2", "1\u00a02", "\ufeff1+1", "é+1",
    "-" * 985 + "1", "+".join(["1"] * 900), "(" * 199 + "1" + ")" * 199, "(" * 201 + "1" + ")" * 201, "2**" * 600 + "1",
    "1+" * 999 + "1", "1+" * 1000 + "1", "9" * 2000, "9" * 2001, "sqrt(" * 60 + "2" + ")" * 60,
    "*".join(["1.1"] * 480), "+".join(f"1/{i}" for i in range(3, 330)), "1 if", "if", "a\u0301",
]  # fmt: skip

NUMBER_TEXT = [
    "0", "1", "-1", "50", "100", "-100", "-50", "3/4", "-3/4", "+3/4", "1/0", "0/5", "0.5", ".5", "5.", ".", "1e3",
    "1E3", "1e-3", "1e+3", "1.5e2", " 5 ", "\t5\n", "5 /6", "5/ 6", "5/-6", "1_000", "1__0", "_1", "1_", "1/2/3", "abc",
    "", " ", "-", "+", "--1", "nan", "inf", "0x10", "1,000", "50%", "1e", "e5", "1e5.5", "2*3", "1/3", "2/3", "1e300", "1e308",
    "1e309", "1e310", "1e400", "1e-400", "1e3999", "1e4000", "1e4001", "1e-3999", "1e-4000", "1e5000", "1e-5000", "1e999999999",
    "1e-999999999", "1e99999999999999999999", "0e5000", "0e999999999", "9" * 4000, "9" * 4001, "9" * 4300, "9" * 4301, "9" * 4032,
    "9" * 4033, "0." + "0" * 3998 + "1", "0." + "0" * 4200 + "1", "1/" + "9" * 3990, "-0", "-0.0", "0.000001e4000", "1e5e6", "٣",
    "1e1_0", "0.1", "0.2", "0.3", "1e-7", "99.9999995",
]  # fmt: skip

BOOLEANS = [
    "a", "a and b", "a or b", "not a", "a xor b", "a implies b", "a iff b", "a and b or not c", "p xor q", "true", "false",
    "true and false", "A and a", "a implies b implies a", "(a implies b) implies a", "a iff b iff c", "not not a", "(a)", "((a))",
    "", " ", "(", ")", "(a", "a)", "a b", "and", "a and", "and a", "not", "a not b", "()", "a & b", "a and 1", "_x or _y", "a1 and a2",
    "result", "result and a", "result iff z", "a xor a", "a or not a", "é and b", "a\tand\nb", "a.b", "'a'", "true or x", "TRUE",
    "(" * 100 + "a" + ")" * 100, "(" * 101 + "a" + ")" * 101, "(" * 100 + "a", " and ".join(f"v{i}" for i in range(10)),
    " or ".join(f"v{i}" for i in range(17)), "a" * 2000, "a" * 2001, "not " * 499 + "a", " implies ".join(["a", "b"] * 50),
    "a and b xor c implies d iff e or not f", "e iff d implies c xor b or a", "x\x1cand\x1fy", "None", "a==b",
    " xor ".join(["p", "q", "r"] * 40),
]  # fmt: skip

RADIX = [
    ("zz", 36, 7), ("0.1", 10, 2), ("0.1", 10, 3), ("ff", 16, 2), ("-ff", 16, 10), ("FF", 16, 10), ("0.5", 10, 2), ("0.125", 10, 2),
    ("", 10, 2), (" ", 10, 2), (".", 10, 2), ("-", 10, 2), ("-.", 10, 2), (".5", 10, 2), ("5.", 10, 2), ("1.2.3", 10, 2), ("+5", 10, 2),
    ("--5", 10, 2), ("9", 8, 10), ("g", 16, 10), ("1_0", 10, 2), ("é", 36, 10), ("1", 1, 10), ("1", 37, 10), ("1", 10, 0), ("1", 10, -2),
    ("0.3333", 10, 3), ("0.1", 3, 10), ("0.0000001", 2, 10), ("0." + "0" * 120 + "1", 2, 10), ("0." + "1" * 150, 2, 4), ("0." + "1" * 99, 2, 2),
    ("9" * 5000, 10, 16), ("z" * 3000 + "." + "z" * 50, 36, 10), ("0.000", 10, 7), ("00012", 10, 10), ("1 2", 10, 2), ("0.0625", 10, 6),
    ("-0", 10, 2), ("'", 10, 2), ("٣", 10, 2), ("1e5", 10, 2), ("1e5", 16, 2),
]  # fmt: skip


class Gen:
    """Random inputs from one seed."""

    def __init__(self, seed):
        self.r = random.Random(seed)  # noqa: S311 -- repeatable test inputs, not secrets

    def integer(self, most=300):
        r = self.r
        if r.random() < 0.3:
            return r.choice(INTS)
        n = r.getrandbits(r.randint(1, most))
        return n if r.random() < 0.7 else -n

    def double(self):
        r = self.r
        kind = r.random()
        if kind < 0.12:
            return r.choice(SPECIAL)
        if kind < 0.35:
            return struct.unpack(">d", r.randbytes(8))[0]
        if kind < 0.6:
            return round(r.uniform(-1000, 1000), r.randint(0, 9))
        if kind < 0.8:
            return float(r.randint(-(10**6), 10**6))
        return r.uniform(-1, 1) * 10.0 ** r.randint(-20, 20)

    def sample(self):
        r = self.r
        n = r.choice([0, 1, 2, 3, 4, 5, 10, 50, 99, 100, 101, 250])
        kind = r.random()
        if kind < 0.2:
            return [self.double() for _ in range(n)]
        if kind < 0.6:
            mid = r.uniform(-100, 100)
            return [round(r.gauss(mid, r.choice([0, 0.1, 10, 1000])), r.randint(0, 12)) for _ in range(n)]
        if kind < 0.8:
            return [float(r.randint(-5, 5)) for _ in range(n)]
        scale = 10.0 ** r.randint(-300, 300)
        return [r.gauss(0, 1) * scale for _ in range(n)]

    def literal(self):
        r = self.r
        kind = r.random()
        if kind < 0.4:
            return str(r.randint(0, 20))
        if kind < 0.55:
            return str(r.getrandbits(r.randint(1, 200)))
        if kind < 0.8:
            return f"{r.randint(0, 999)}.{r.randint(0, 9999)}"
        if kind < 0.9:
            return f"{r.randint(0, 99)}{r.choice(['', '.5', '.'])}{r.choice('eE')}{r.choice(['', '-', '+'])}{r.randint(0, 40)}"
        return r.choice([hex, oct, bin])(r.getrandbits(20))

    def expression(self, depth, functions, bitwise=True):
        r = self.r
        if depth == 0 or r.random() < 0.15:
            return self.literal() if r.random() < 0.97 else r.choice(["pi", "e", "tau"])
        sub = lambda: self.expression(depth - 1, functions, bitwise)  # noqa: E731
        kind = r.random()
        if kind < 0.6:
            op = r.choice(["+", "-", "*", "/", "%", "//"] * 3 + ["**"] + (["&", "|", "^", "<<", ">>"] if bitwise else []))
            right = r.choice(["2", "3", "-1", "0.5", "-2", "7"]) if op == "**" else sub()
            text = f"{sub()} {op} {right}"
            return f"({text})" if r.random() < 0.6 else text
        if kind < 0.7:
            return f"{r.choice('+-~' if bitwise else '+-')}{sub()}"
        if kind < 0.75:
            return f"({sub()} {r.choice(['<', '<=', '>', '>=', '==', '!='])} {sub()})"
        name = r.choice(functions)
        count = r.choices([0, 1, 2, 3], [1, 40, 30, 5])[0] if r.random() < 0.15 else self.natural(name)
        return f"{name}({', '.join(sub() for _ in range(count))})"

    def natural(self, name):
        if name in ("min", "max", "gcd", "lcm", "hypot"):
            return self.r.randint(1, 4)
        if name in ("atan2", "comb", "copysign", "fmod", "ldexp", "pow", "remainder", "isclose", "nextafter", "dist", "sumprod"):
            return 2
        if name == "fma":
            return 3
        return self.r.choice([1, 1, 2]) if name in ("log", "round", "perm") else 1

    def one_call(self, name):
        """A function of literals, for the size of its rounding difference."""
        r = self.r
        args = []
        for _ in range(self.natural(name)):
            x = r.choice([
                lambda: r.uniform(-1, 1), lambda: r.uniform(-20, 20), lambda: r.uniform(0, 700), lambda: r.uniform(-1, 1) * 10.0 ** r.randint(-300, 300),
                lambda: float(r.randint(-50, 200)), lambda: float(2 ** r.randint(0, 60)), lambda: 10.0 ** r.randint(-20, 30),
            ])()  # fmt: skip
            args.append(repr(x) if r.random() < 0.8 else str(int(x) if abs(x) < 1e30 else 7))
        return f"{name}({', '.join(args)})"

    def mutate(self, text):
        r = self.r
        chars = list(text)
        for _ in range(r.randint(1, 3)):
            i = r.randint(0, len(chars))
            kind = r.random()
            if kind < 0.35 and chars:
                del chars[min(i, len(chars) - 1)]
            elif kind < 0.8:
                chars.insert(i, r.choice("0123456789.eEjxob_+-*/%()<>=!&|^~, \n\tpiqrtsa#'\"\\[]:$"))
            elif len(chars) > 1:
                i = r.randrange(len(chars) - 1)
                chars[i], chars[i + 1] = chars[i + 1], chars[i]
        return "".join(chars)

    def soup(self):
        r = self.r
        words = ["1", "2", "0.5", "+", "-", "*", "/", "//", "%", "**", "(", ")", ",", "sin", "max", "pi", "x", "and", "or", "not",
                 "<", "==", "~", "&", "|", "<<", "1e5", "if", "else", "\n", "="]  # fmt: skip
        return r.choice(["", " "]).join(r.choice(words) for _ in range(r.randint(1, 9)))

    def number_text(self):
        r = self.r
        kind = r.random()
        if kind < 0.3:
            return r.choice(NUMBER_TEXT)
        sign = r.choice(["", "", "-", "+"])
        if kind < 0.55:
            return f"{sign}{r.randint(0, 10**6)}"
        if kind < 0.75:
            return f"{sign}{r.randint(0, 9999)}.{r.randint(0, 10**6)}"
        if kind < 0.85:
            return f"{sign}{r.randint(0, 9999)}/{r.randint(0, 9999)}"
        if kind < 0.95:
            return f"{sign}{r.randint(0, 999)}.{r.randint(0, 999)}e{r.randint(-330, 330)}"
        return self.mutate(f"{sign}{r.randint(0, 99)}.{r.randint(0, 99)}e{r.randint(-9, 9)}")

    def boolean(self, depth):
        r = self.r
        if depth == 0 or r.random() < 0.15:
            return r.choice(["a", "b", "c", "d", "E", "x1", "_y", "true", "false"])
        kind = r.random()
        if kind < 0.2:
            return f"not {self.boolean(depth - 1)}"
        text = f"{self.boolean(depth - 1)} {r.choice(['and', 'or', 'xor', 'implies', 'iff'])} {self.boolean(depth - 1)}"
        return f"({text})" if r.random() < 0.4 else text

    def radix(self):
        r = self.r
        base, to = r.randint(2, 36), r.randint(2, 36)
        digits = (string.digits + string.ascii_lowercase)[:base]
        run = lambda most: "".join(r.choice(digits) for _ in range(r.randint(0, most)))  # noqa: E731
        text = r.choice(["", "", "-"]) + run(r.choice([3, 12, 60]))
        if r.random() < 0.6:
            text += "." + run(r.choice([2, 6, 40]))
        if r.random() < 0.05:
            text = self.mutate(text)
        return text, base, to

    def bits(self):
        r = self.r
        mode = r.choice(["analysis", "op", "op", "op", "widths", "repr"])
        args = {"mode": mode}
        if mode == "op":
            args["a"] = self.integer(80)
            args["op"] = r.choice(["and", "or", "xor", "nand", "nor", "xnor", "not", "shl", "shr", "sar", "rol", "ror", "AND", "foo"])
            if r.random() < 0.97:
                args["b"] = r.randint(-2, 70) if r.random() < 0.6 else self.integer(80)
            if r.random() < 0.9:
                args["width"] = r.choice([8, 16, 32, 64, 64, 7])
        else:
            args["n"] = self.integer(90)
            if mode == "analysis" and r.random() < 0.6:
                args["align"] = r.choice([0, -8, 1, 3, 8, 4096, 2**70])
            if mode == "repr" and r.random() < 0.8:
                args["width"] = r.choice([0, -1, 1, 2, 7, 8, 16, 32, 64, 65, 128])
        if r.random() < 0.04:
            args[r.choice(["n", "align", "a", "b", "width"])] = r.choice([0, 1])
        return args


def edge_cases():
    texts = EXPRESSIONS.strip().split("\n")
    texts = [t for line in texts for t in line.split("|")] + EXPR_LINES
    for text in texts:
        yield "calc_exact", {"expr": text}
    sides = ["1/25", "0.05", "0.3", "0.1+0.2", "1/3", "-5", "1/0", "1<2", "foo", "2 +", "1e4001", "10**4300", "1/10**4300",
             "10**4299", "-10**4299", "sqrt(4)", "", "pi", "7//2"]  # fmt: skip
    for op in [">", ">=", "<", "<=", "==", "=", "!=", " > ", "<>", "", "=>", "'"]:
        for a in sides:
            for b in ["0.05", "1/3", "-10**4299", "1<2", "foo"]:
                yield "compare_threshold", {"a": a, "op": op, "b": b}
    for a in NUMBER_TEXT:
        for b in ["1", "-3", "0", "1/3", "1e-300", "1e3999", "x", *([a] if a else [])]:
            yield "percentage", {"part": a, "total": b}
            yield "percentage", {"part": b, "total": a}
            yield "percent_change", {"from_value": a, "to_value": b}
            yield "percent_change", {"from_value": b, "to_value": a}
    samples = [[], [1.0], [1.0, 1.0], [1.0, 2.0], [0.0, 0.0], [-0.0, -0.0], [-0.0, 0.0], [1.0, -1.0], [-1.0, -30.0], [1e308, 1e308], [1e308, -1e308],
               [1.7e308, -1.7e308], [5e-324, 1e-323], [1e16, 1.0, -1e16], [0.1] * 10, [1e-300, 2e-300], [1.0, 1e-16], [3.0, 1.0, 2.0],
               [1.0, math.nan], [math.inf, 1.0], [1.0, 2.0, -math.inf], [float(i) for i in range(99)], [float(i) for i in range(100)],
               [float(i) for i in range(1000)], [1e308, 1e308, -1e308], [2.0**-1074] * 3, [1e-200, 1e200], [1.0, 1.34], [1.0, 1.32]]  # fmt: skip
    for nums in samples:
        yield "calc_stats", {"nums": nums}
        yield "percentiles", {"nums": nums}
    for items in INTS:
        for width in [0, -1, 1, 2, 8, 32, 64, 128, 256, 512, 1000, 1022, 1023, 1024, 10**6]:
            yield "collision_probability", {"items": items, "bits": width}
    yield "collision_probability", {"items": 2, "bits": 10**30}
    for n in INTS:
        yield "data_sizes", {"n": n}
        yield "epoch_time", {"n": str(n)}
        yield "bits", {"mode": "widths", "n": n}
        for align in (None, 0, -1, 1, 3, 8, 4096):
            yield "bits", {"mode": "analysis", "n": n, **({} if align is None else {"align": align})}
        for width in (None, 0, -8, 1, 2, 8, 16, 32, 64, 128, 1000, 13999, 14000):
            yield "bits", {"mode": "repr", "n": n, **({} if width is None else {"width": width})}
        for op in ["and", "or", "xor", "nand", "nor", "xnor", "not", "shl", "shr", "sar", "rol", "ror", "XOR", "", "add"]:
            for b in (None, 0, 1, 7, 8, 9, 63, 64, 65, 256, -1, 2**70):
                for width in (None, 8, 64, 12):
                    yield "bits", {"mode": "op", "a": n, "op": op, **({} if b is None else {"b": b}), **({} if width is None else {"width": width})}
    for mode in ("", "nope", "Op", "it's"):
        yield "bits", {"mode": mode, "n": 1}
    for args in [{"mode": "op"}, {"mode": "op", "a": 1}, {"mode": "analysis"}, {"mode": "widths", "n": 1, "a": 1, "width": 8}, {"mode": "repr", "n": 0, "align": 0}]:
        yield "bits", args
    for x in SPECIAL:
        yield "float_repr", {"x": x}
        yield "human_duration", {"seconds": x}
    for x in [961672348537286.25, 674859749287499.25, -590330961893730.25]:  # ties between two shortest forms
        yield "float_repr", {"x": x}
    for s in [59, 60, 61, 3599, 3600, 3661, 86399, 86400, 90061, 0.0005, 0.001, 0.9999, 0.9999994, 0.9999996, 1.9999999, 1e-7, 4.9e-7, 5e-7, 1.5e-6, 2.5e-6, 0.0009995, 1.0015, 2**53 - 0.5]:
        yield "human_duration", {"seconds": float(s)}
    for t in ["0", "99999999", "100000000", "10000000000", "10000000001", "1700000000", "1700000000123", "1700000000123456", "1700000000123456789",
              "951782400", "4107542400", " 1700000000 ", "1_700_000_000", "+1700000000", "-5", "1.5", "", "abc", "1e9", "0x10", "9" * 4301, "0" * 4301,
              "0" * 4291 + "1700000000", "1735689599999999999", "1735689599999999", "1582934400500", "٣", "1__0"]:  # fmt: skip
        yield "epoch_time", {"n": t}
    for value, a, b in RADIX:
        yield "radix_convert", {"value": value, "from_base": a, "to_base": b}
    yield "radix_convert", {"value": "12.5"}
    for text in BOOLEANS:
        yield "truth_table", {"expression": text}
    # Refused, and last digits that depend on the machine's libm: see honest().
    for text in ["1e10001", "-1.5e10002", "1e-10001"]:
        yield "percentage", {"part": text, "total": "3"}
        yield "percentage", {"part": "3", "total": text}
    for expr in ["1 << expm1(49)", "2**expm1(49)", "((atanh(0.5)-atanh(0.51))*10**30)%7", "(expm1(49)+asin(sin(pi/2)))%7"]:
        yield "calc_exact", {"expr": expr}
    yield "compare_threshold", {"a": "1 << expm1(49)", "op": ">", "b": "1"}
    for text in ["0e10001", "-0e10001", "+0e+10001", "0e-10001", "-0.000e-20000", "0.0e123456"]:
        yield "percentage", {"part": text, "total": "1"}
        yield "percentage", {"part": "1", "total": text}
        yield "percent_change", {"from_value": "1", "to_value": text}
    for expr in ["log(-(10**400+1)/3)", "log2(-(10**400+1)/3)", "log10(-(10**400+1)/3)", "log(8, -(10**400+1)/3)",
                 "log(-10**400)", "log(-1/10**400)", "log(-5/2)", "log(8, -10**400)"]:  # fmt: skip
        yield "calc_exact", {"expr": expr}
    # Combining marks and other characters that Unicode calls alphabetic and Python does not.
    for text in ["\u05b0", "a\u05b0 and b", "\u0345", "a\u093e or b", "\u24b6", "x\u24b6", "\u2160", "x\u2160", "x\u00bd", "\u0301", "a\u0301", "\u20dd", "\u200b"]:
        yield "truth_table", {"expression": text}


def random_cases(seed, count):
    """About `count` cases for each tool."""
    g = Gen(seed)
    r = g.r
    names = sorted(set(exact._FUNCS))
    steady = [n for n in names if n not in LIBM and n != "ulp"]
    for i in range(count):
        kind = i % 10
        if kind < 5:
            text = g.expression(r.randint(1, 4), steady)
        elif kind < 7:
            text = g.one_call(r.choice(names))
        elif kind < 9:
            text = g.mutate(g.expression(r.randint(1, 3), names))
        else:
            text = g.soup()
        yield "calc_exact", {"expr": text}
        a, b = (g.expression(r.randint(0, 2), steady, bitwise=False) for _ in "ab")
        yield "compare_threshold", {"a": a, "op": r.choice(["==", "!=", ">", ">=", "<", "<=", "="]), "b": r.choice([a, b, b])}
        yield "percentage", {"part": g.number_text(), "total": g.number_text()}
        yield "percent_change", {"from_value": g.number_text(), "to_value": g.number_text()}
        if i % 4 == 0:
            nums = g.sample()
            yield "calc_stats", {"nums": nums}
            yield "percentiles", {"nums": nums}
        n = g.integer()
        yield "collision_probability", {"items": abs(n) if r.random() < 0.9 else n, "bits": r.choice([8, 16, 32, 64, 128, r.randint(1, 1100)])}
        yield "data_sizes", {"n": abs(n) if r.random() < 0.9 else n}
        yield "epoch_time", {"n": str(r.randint(0, 10 ** r.choice([9, 10, 11, 13, 16, 19, 20])))}
        yield "float_repr", {"x": g.double()}
        yield "human_duration", {"seconds": abs(g.double()) if r.random() < 0.95 else g.double()}
        value, a, b = g.radix()
        yield "radix_convert", {"value": value, "from_base": a, "to_base": b}
        yield "bits", g.bits()
        if i % 4 == 0:
            text = g.boolean(r.randint(1, 5))
            yield "truth_table", {"expression": g.mutate(text) if r.random() < 0.15 else text}


# ──────────────────────────────────── main ──────────────────────────────────


def ranges(keep):
    """The code points `keep` accepts, as inclusive ranges."""
    found = []
    for c in range(sys.maxunicode + 1):
        if not 0xD800 <= c <= 0xDFFF and keep(chr(c)):
            if found and found[-1][1] + 1 == c:
                found[-1][1] = c
            else:
                found.append([c, c])
    return found


def check_tables(command):
    """The tables the crate copies from Python, entry by entry."""
    text = subprocess.run([*command, "--tables"], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    rust = json.loads(text)
    caps = {name: {"0": list(cap)} for name, cap in safe_expr._FUNCTION_ARG_CAPS.items()}
    for name, extra in safe_expr._EXTRA_BOUNDED_POSITIONS.items():
        caps.setdefault(name, {}).update({str(i): list(cap) for i, cap in extra.items()})
    python = {
        "remedies": dict(errors.REMEDIES),
        "hints": [list(pair) for pair in errors._MESSAGE_HINTS],
        "caps": caps,
        "heavy": sorted(safe_expr._HEAVY_FUNCTIONS),
        "denied_keywords": sorted(safe_expr._DENIED_KEYWORDS),
        "denied_ops": sorted(safe_expr._DENIED_OPS),
        "functions": sorted(exact._FUNCS),
        # What logic.py's tokenizer takes as the first and a later letter of a name.
        "name_start": ranges(lambda c: c.isalpha() or c == "_"),
        "name_part": ranges(lambda c: c.isalnum() or c == "_"),
        "marks": ranges(lambda c: unicodedata.category(c).startswith("M")),
    }
    bad = [name for name in python if python[name] != rust.get(name)]
    for name in bad:
        print(f"TABLE {name} differs\n  python {show(python[name])}\n  rust   {show(rust.get(name))}")
    print(f"tables: {len(python) - len(bad)} of {len(python)} match")
    return not bad


def show(value, most=400):
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if most is None or len(text) <= most else f"{text[:most]}… ({len(text)} chars)"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cases", type=int, default=5000, help="random rounds (about 12 inputs each)")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--binary", help="an already built examples/jsonl to run instead of building one")
    parser.add_argument("--wasm", help="compare the browser build: a .wasm file, run in Node")
    parser.add_argument("--guarded", type=int, default=0, help="also send this many expressions through the forking guard")
    parser.add_argument("--alarm", type=float, default=1.0, help="seconds Python has for one call")
    parser.add_argument("--show", type=int, default=20, help="how many unexplained differences to print")
    parser.add_argument("--self-test", action="store_true", help="only check that forged results are rejected")
    args = parser.parse_args()

    global ALARM
    ALARM = args.alarm
    if args.self_test:
        return 0 if self_test() else 1

    if args.wasm:
        command = ["node", str(CRATE / "tests" / "run_wasm.mjs"), args.wasm]
    elif args.binary:
        command = [args.binary]
    else:
        manifest = str(CRATE / "Cargo.toml")
        build = ["cargo", "build", "--release", "--locked", "--example", "jsonl", "--manifest-path", manifest]
        subprocess.run(build, check=True)
        command = [str(CRATE / "target" / "release" / "examples" / "jsonl")]

    # The same crate with a higher limit, for the inputs refused for work.
    manifest = str(CRATE / "Cargo.toml")
    target = CRATE / "target" / "raised"
    build = ["cargo", "build", "--release", "--locked", "--example", "jsonl", "--features", "test-budget",
             "--manifest-path", manifest, "--target-dir", str(target)]  # fmt: skip
    subprocess.run(build, check=True)
    raised_command = [str(target / "release" / "examples" / "jsonl")]

    good = args.wasm is not None or check_tables(command)
    pinned = [(known.name, case) for known in KNOWN for case in known.examples]
    cases = [case for _, case in pinned] + list(edge_cases()) + list(random_cases(args.seed, args.cases))
    with multiprocessing.get_context("fork").Pool() as pool:
        python = pool.map(run_python, cases, chunksize=200)
    rust = run_rust(command, cases)

    worked = [i for i, rs in enumerate(rust) if work_refusal(rs)]
    again = dict(zip(worked, run_rust(raised_command, [cases[i] for i in worked],
                                      env={**os.environ, "CODECALC_WORK_TIMES": str(WORK_TIMES)}), strict=True))  # fmt: skip

    counts = collections.defaultdict(collections.Counter)
    known, digits, unexplained, skipped = collections.Counter(), {}, [], []
    names = {entry.name for entry in KNOWN}
    verdicts = []
    for i, (case, py, rs) in enumerate(zip(cases, python, rust, strict=True)):
        tool, given = case
        verdict = judge(tool, given, py, rs, again.get(i))
        verdicts.append(verdict)
        if verdict == "last digits":
            for f in py.get("approximated", [tool]):
                if tool != "calc_exact" or ONE_CALL.fullmatch(given["expr"]):
                    digits.setdefault(f, []).append((last_digits(tool, given, py, again.get(i, rs)), case))
        elif verdict == "not compared":
            skipped.append((case, again.get(i, rs), i in again))
        elif verdict in names:
            known[verdict] += 1
            verdict = "known"
        elif verdict is None:
            verdict = "UNEXPLAINED"
            unexplained.append((case, py, rs))
        counts[tool][verdict] += 1

    if args.seed == 1 and args.cases == 5000:
        extra, missing = work_list_problems(cases, rust, WORK_REFUSALS)
        both = {key(case): (rs, again.get(i)) for i, (case, rs) in enumerate(zip(cases, rust, strict=True))}
        good &= not (extra or missing)
        for text in work_lines(extra, missing, both):
            print(text)
        print(f"work refusals: {len(WORK_REFUSALS)} pinned, {len(extra)} extra, {len(missing)} missing")
        pins = load_unfinished()
        answers = [again.get(i, rs) for i, rs in enumerate(rust)]
        changed, unpinned = unfinished_problems(cases, answers, verdicts, pins)
        good &= not (changed or unpinned)
        for text in unfinished_lines(changed, unpinned, pins):
            print(text)
        print(f"unfinished inputs: {len(pins)} pinned, {len(changed)} changed, {len(unpinned)} not pinned")

    # An entry whose examples stopped differing describes a bug that is gone.
    for i, ((name, case), py, rs) in enumerate(zip(pinned, python, rust, strict=False)):
        if judge(*case, py, rs, again.get(i)) != name:
            good = False
            print(f"STALE known difference {name!r}: {show(case)}\n  python {show(py)}\n  rust   {show(rs)}")

    total = collections.Counter()
    heads = ("inputs", "identical", "wording", "digits", "known", "confirmed", "oracle", "not comp.", "unexplained")
    kinds = ("identical", "CPython wording", "last digits", "known", CONFIRMED, CHECKED, "not compared", "UNEXPLAINED")
    widths = (9, 11, 9, 8, 7, 11, 8, 11, 13)
    line = lambda name, row: print(f"{name:<22}" + "".join(f"{v:>{w}}" for v, w in zip(row, widths, strict=True)))  # noqa: E731
    print()
    line("tool", heads)
    for tool in sorted(counts):
        c = counts[tool]
        total.update(c)
        line(tool, [sum(c.values()), *(c[k] for k in kinds)])
    line("total", [sum(total.values()), *(total[k] for k in kinds)])

    # Rust's answer is shown for each, and "not marked inexact" for the ones it
    # does not say are approximate: nothing here has checked those.
    print(f"\nnot compared, because Python did not finish: {len(skipped)}")
    for case, rs, was_refused in skipped:
        mark = "not marked inexact" if rs.get("ok") and rs.get("exact", True) else "refused or inexact"
        if was_refused:
            mark += ", at the higher limit"
        print(f"  [{mark}] {show(case, 90)} -> {show(rs, 90)}")
    print("\nknown differences seen:")
    for name, seen in known.most_common():
        print(f"  {seen:>7}  {name}")
    print("\nlast-digit differences of single calls (how many, largest in units of the last place):")
    for f, sizes in sorted(digits.items()):
        worst = max(sizes, key=lambda s: s[0])
        print(f"  {f:<22}{len(sizes):>7}{worst[0]:>10.1f}  {show(worst[1], 90)}")
    for case, py, rs in unexplained[: args.show]:
        print(f"\nUNEXPLAINED {show(case)}\n  python {show(py)}\n  rust   {show(rs)}")

    if args.guarded:
        good &= check_guarded(command, args.guarded, args.seed)
    print("\nFAILED" if unexplained or not good else "\nPASSED")
    return 1 if unexplained or not good else 0


def check_guarded(command, count, seed):
    """`calc_exact` as the server calls it, in a child process, on a sample."""
    cases = [c for c in random_cases(seed + 1, count) if c[0] == "calc_exact"][:count]
    bad = 0
    for (tool, given), rs in zip(cases, run_rust(command, cases), strict=True):
        py = errors.ensure_code(exact.eval_exact(given["expr"]))
        if py.get("code") == errors.TIMEOUT or work_refusal(rs):
            print(f"GUARDED not compared {show(given)}")
        elif not agree(tool, given, py, rs) and not explain(tool, given, py, rs):
            bad += 1
            print(f"GUARDED {show(given)}\n  python {show(py)}\n  rust   {show(rs)}")
    print(f"\nthrough the guard: {len(cases)} expressions, {bad} unexplained")
    return not bad


if __name__ == "__main__":
    sys.exit(main())
