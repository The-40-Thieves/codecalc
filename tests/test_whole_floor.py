"""THE-2231: `//` of plain numbers is the floor of the exact quotient.

`(-1/2) // 2` came back as 0, and `(-7/2) // 2 + x` as `x - 2`, whichever way
the numbers were written. SymPy's `Integer` cuts the left side down to a whole
number before it divides, and for a whole number over a fraction it takes one
off a negative quotient that was exact already. `floor`, `ceiling`, `frac`, `%`
and `Mod` of the same numbers were right.

With it, on the same path:

  * an expression that SymPy could or could not work out depending on Python's
    hash seed, and errors with no text in them;
  * `mod_inverse(3.0, 7)`, which divided instead (0.333);
  * `compare_threshold`, which dropped calc_exact's "NOT exact".

Standalone runner (check()/FAILS/sys.exit), no pytest.
"""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from sympy import Float, Rational

from codecalc import errors, exact, logic, safe_expr, server, whole_numbers

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


UNSTEADY = "frac(ceiling(54e10 * 8185446783606505315332))"


def random_expressions(seed: int, total: int) -> dict:
    """Whole numbers and fractions through the tool, and through Fraction."""
    rng = random.Random(seed)  # noqa: S311 (test inputs)

    def number() -> tuple[str, Fraction]:
        kind = rng.randrange(5)
        if kind == 0:
            n = rng.randint(-12, 12)
            return f"({n})", Fraction(n)
        if kind == 1:
            n, d = rng.randint(-40, 40), rng.randint(1, 12)
            return f"({n}/{d})", Fraction(n, d)
        if kind == 2:  # next to nothing, on either side of 0
            n, e = rng.choice([-3, -1, 1, 7]), rng.randint(5, 40)
            return f"({n}/10**{e})", Fraction(n, 10**e)
        if kind == 3:  # next to a whole number, on either side of it
            n, e, s = rng.randint(-10**20, 10**20), rng.randint(5, 40), rng.choice("+-")
            return f"({n} {s} 1/10**{e})", n + Fraction(1 if s == "+" else -1, 10**e)
        n = rng.randint(-10**25, 10**25)
        return f"({n})", Fraction(n)

    def expression(depth: int) -> tuple[str, Fraction]:
        if not depth or rng.random() < 0.2:
            return number()
        op = rng.choice(["//", "//", "%", "Mod", "floor", "ceiling", "frac", "+", "-", "*", "/"])
        a, x = expression(depth - 1)
        if op in ("floor", "ceiling", "frac"):
            return f"{op}({a})", {"floor": Fraction(math.floor(x)), "ceiling": Fraction(math.ceil(x)),
                                  "frac": x - math.floor(x)}[op]
        b, y = expression(depth - 1)
        if not y and op in ("//", "%", "Mod", "/"):
            op = "+"
        text = f"Mod({a}, {b})" if op == "Mod" else f"({a} {op} {b})"
        return text, (Fraction(x // y) if op == "//" else x % y if op in ("%", "Mod") else x + y if op == "+"
                      else x - y if op == "-" else x * y if op == "*" else x / y)

    wrong, answered, refused, empty = [], 0, 0, []
    for _ in range(total):
        text, truth = expression(3)
        r = logic._evaluate_expression(text)
        if not r["ok"]:
            refused += 1
            if r.get("code") != errors.RESOURCE_EXHAUSTED or not r["error"].strip():
                empty.append((text, r))
            continue
        answered += 1
        if Fraction(r["expression"]) != truth or "note" in r:
            wrong.append((text, r["expression"], str(truth)))
    return {"wrong": wrong[:5], "wrong_count": len(wrong), "answered": answered, "refused": refused,
            "other": empty[:3], "unsteady": logic._evaluate_expression(UNSTEADY)}


def random_decimals(seed: int, total: int, depth: int) -> dict:
    """`//` with a decimal through the tool, and the same digits through Fraction.
    `depth` is that of the arithmetic on the left."""
    rng = random.Random(seed)  # noqa: S311 (test inputs)

    def number() -> tuple[str, Fraction]:
        text = rng.choice((
            lambda: f"{rng.randint(0, 99)}.{rng.randint(1, 99):02d}",
            lambda: f"0.{rng.randint(1, 9)}",
            lambda: f"{rng.randint(1, 99)}.0",
            lambda: f"{rng.randint(1, 10**rng.randint(1, 12))}.{rng.randint(0, 99):02d}",
            lambda: rng.choice(["0.01", "0.05", "0.25"]),
            lambda: f"{rng.randint(1, 9)}e{rng.randint(-20, 25)}",
            lambda: str(10**rng.randint(1, 30)),
            lambda: f"{rng.randint(1, 99)}.0e{rng.randint(15, 40)}",
            lambda: str(rng.randint(1, 99) * 10**rng.randint(15, 40)),
            lambda: str(rng.randint(1, 10**rng.randint(1, 25)))))()
        return (f"(-{text})", -Fraction(text)) if rng.random() < 0.3 else (text, Fraction(text))

    def side(depth: int) -> tuple[str, Fraction]:
        if not depth:
            return number()
        (a, x), (b, y) = side(depth - 1), number()
        op = rng.choice("+-*")
        return f"({a} {op} {b})", x + y if op == "+" else x - y if op == "-" else x * y

    wrong, silent, answered = [], [], 0
    for _ in range(total):
        (a, x), (b, y) = side(depth), side(0)  # the size limits refuse more on the right
        if not y:
            continue
        r = logic._evaluate_expression(f"{a} // {b}")
        if not r["ok"]:
            continue
        answered += 1
        if Fraction(r["expression"]) != x // y:
            wrong.append((f"{a} // {b}", r["expression"], str(x // y)))
            if "note" not in r:
                silent.append(wrong[-1])
    return {"answered": answered, "wrong": wrong, "silent": silent}


if len(sys.argv) > 1:
    print(json.dumps(random_expressions(int(sys.argv[1]), 1500)))
    sys.exit(0)

ev = server.evaluate_expression

# ═══ the floor of a quotient ══════════════════════════════════════════════
for expr, want in (("((44*31)/6055) // (-13544976680214668)", "-1"), ("(-1/2) // 2", "-1"),
                   ("(3/2) // (-1)", "-2"), ("(-7/2) // (-2)", "1"),
                   ("(-1/2) // 1", "-1"),
                   ("(-1/10**40) // 5", "-1"), ("(-4) // 0.5", "-8"), ("(-0.5) // 2", "-1"),
                   ("(-7) // 2", "-4"), ("7 // 2", "3"), ("(7/2) // 3", "1"), ("(-1/2) // 2 + x", "x - 1"),
                   ("1.0 // 0.1", "10"), ("1 // 0.1", "10"), ("1 // 0.0005", "2000"),
                   ("10**30 // 3.0", "333333333333333333333333333333"), ("2**64 // 10.0", "1844674407370955161"),
                   ("10**30 // 7.25", "137931034482758620689655172413"), ("(2.0**64) // 10", "1844674407370955161"), ("7 // x", "floor(7/x)"), ("x // 2", "floor(x/2)"),
                   ("pi // (-2)", "-2"), ("nextprime(5) // (-3)", "-3"), ("floor((-1/2) // 2)", "-1"),
                   ("floor((-1/2)/2)", "-1"), ("(-1/2) % 2", "3/2"), ("ceiling(1/10**40)", "1"),
                   ("10**21 // 1e21", "1"), ("7e8 // 5e-3", "140000000000"), ("1e10 // 1e-7", "100000000000000000"),
                   ("13080615197.73 // 0.01", "1308061519773"), ("(-0.3) // (-2e-14)", "15000000000000"),
                   # 83.0e28 is not held exactly, though it has bits to spare.
                   ("830000000000000000000000000000 // 83.0e28", "1"), ("83.0e28 // 830000000000000000000000000000", "1"),
                   ("83.0e28 // (+83.0e28)", "1"), ("(-(-830000000000000000000000000000)) // (-83.0e28)", "-1"),
                   ("floor(830000000000000000000000000000 // 83.0e28)", "1"),
                   ("Mod(830000000000000000000000000000 // 83.0e28, 7)", "1"),
                   ("x + 830000000000000000000000000000 // 83.0e28", "x + 1"),
                   # Computed and held exactly, though its digits read back as the same decimal.
                   ("(2.0**73) // 1", "9444732965739290427392"), ("(-2.0**73) // 1", "-9444732965739290427392"),
                   ("(2.0**70) // 1", "1180591620717411303424"), ("9007199254740993 // 2.0", "4503599627370496"),
                   ("10.0**30 // 7", "142857142857142857142857142857"),
                   ("frac(-1/10**20)", "99999999999999999999/100000000000000000000")):
    r = ev(expr)
    check(f"{expr} is {want}", r.get("simplified") == want and "note" not in r, f"-> {r}")
# The size limits refuse a fraction to the right of `//`, so this one is direct.
rows = [Fraction(n, d) for n in range(-9, 10) for d in (1, 2, 3, 7)]
wrong = [(a, b) for a in rows for b in rows if b and Fraction(int(whole_numbers.quotient(
    Rational(a.numerator, a.denominator), Rational(b.numerator, b.denominator)))) != a // b]
check("quotient of every two small fractions", not wrong, f"-> {wrong[:3]}")
r = server.symbolic(op="solve_linear", system="x - frac(32/6)", variables="x")
check("solve_linear, frac of a division left undone", r.get("solutions") == ["{x: 1/3}"], f"-> {r}")
r = server.symbolic(op="solve_linear", system="x - floor(-38/10)", variables="x")
check("solve_linear, floor of a division left undone", r.get("solutions") == ["{x: -4}"], f"-> {r}")
r = server.symbolic(op="solve_linear", system="x - (floor)", variables="x")
check("a bare name is called by its own name", r.get("error") == "parse error: SympifyError: floor", f"-> {r}")
r = server.symbolic(op="solve_linear", system="x - (-1/2)//2", variables="x")
check("solve_linear, a side with no =", r.get("solutions") == ["{x: -1}"], f"-> {r}")
r = logic._evaluate_expression("a // 2", a=Rational(-1, 2), _quotient=3)
check("no variable hides the floor division", r.get("simplified") == "-1", f"-> {r}")
r = ev("7 // 2" + "+x" * 320)
check("a long sum is answered as before", r.get("simplified") == "320*x + 3", f"-> {str(r)[:200]}")
r = server.symbolic(op="solve_linear", system="x - 7//2\n3", variables="x")
check("solve_linear drops no second line", r["ok"] is False and "invalid syntax" in r["error"], f"-> {r}")
r = server.matrix([["(-1/2)//2", 0], [0, 1]], "det")
check("matrix", r.get("value") == "-1", f"-> {r}")
for expr in ("9**9**9**9 // 2", "factorial(100000) // 7", "(1/2) // 0"):
    check(f"{expr} is refused as before", ev(expr).get("code") == "resource_exhausted", f"-> {ev(expr)}")

# ═══ whole numbers and fractions against Fraction, with several hash seeds ═
for seed in ("0", "3", "4", "6"):
    done = subprocess.run([sys.executable, __file__, seed], capture_output=True, text=True, timeout=600,
                          env={**os.environ, "PYTHONHASHSEED": seed})
    check(f"hash seed {seed}: the run finished", done.returncode == 0, done.stderr[-500:])
    if done.returncode:
        continue
    got = json.loads(done.stdout)
    check(f"hash seed {seed}: {got['answered']} answers, none wrong", got["answered"] > 900 and not got["wrong_count"],
          f"-> {got['wrong_count']} {got['wrong']}, {got['refused']} refused")
    check(f"hash seed {seed}: refusals are the size limits, in words", not got["other"], f"-> {got['other']}")
    r = got["unsteady"]
    check(f"hash seed {seed}: {UNSTEADY}", r.get("simplified") == "0", f"-> {r}")

# ═══ decimals: the digits that were typed ═════════════════════════════════
got = random_decimals(1, 3000, 0)
check(f"{got['answered']} quotients of typed decimals, none wrong", got["answered"] > 2500 and not got["wrong"],
      f"-> {len(got['wrong'])} {got['wrong'][:3]}")
got = random_decimals(2, 1500, 1)
check(f"{got['answered']} of computed decimals, {len(got['wrong'])} wrong and each with a note",
      got["answered"] > 300 and not got["silent"], f"-> {got['silent'][:3]}")

wrong = []
for n in range(1, 200):
    a, b = f"2.0**{n}", f"2.0**{max(n - n % 40, 1)}"
    for left, truth in ((a, 2**n), (f"-{a}", -(2**n)), (f"{a} + {b}", 2**n + 2 ** max(n - n % 40, 1)),
                        (f"{a}*{b}", 2 ** (n + max(n - n % 40, 1)))):
        for right in (1, 3):
            r = logic._evaluate_expression(f"({left}) // {right}")
            if not r["ok"] or int(r["simplified"]) != truth // right or "note" in r:
                wrong.append((left, right, r))
check("powers of two, their sums and products are exact", not wrong, f"-> {len(wrong)} {wrong[:2]}")

# ═══ no error without text ════════════════════════════════════════════════
got = safe_expr._parse_failure(MemoryError())
check("a parse that runs out of memory says so", got == (
    safe_expr.CATEGORY_CEILING, "parse error: it needs more memory than there is"), f"-> {got}")
r = ev("2.5 % 0.0")
check("a decimal modulo zero says so", r.get("error") == "parse error: division by zero", f"-> {r}")
try:
    r = whole_numbers.quotient(True, Float(2.5))
except TypeError:
    r = "TypeError"
check("a truth value is no number to divide", r == "TypeError", f"-> {r}")
r = ev("2.5 +")
check("a syntax error reads as it did", r.get("error") == "parse error: invalid syntax (<unknown>, line 1)", f"-> {r}")
for exc in (MemoryError(), ArithmeticError(), ValueError(" ")):
    check(f"{exc!r} has a description", len(errors.describe(exc)) > 5, f"-> {errors.describe(exc)}")
check("an exception with text keeps it", errors.describe(ValueError("no such name")) == "no such name")

# ═══ mod_inverse ══════════════════════════════════════════════════════════
for expr in ("mod_inverse(3.0, 7)", "mod_inverse(3, 7.0)", "mod_inverse(6.0/2, 7)", "x + mod_inverse(3.0, 7)"):
    r = ev(expr)
    check(f"{expr} is refused with the remedy", r.get("code") == "validation" and "without a decimal point" in r["error"],
          f"-> {r}")
for expr, want in (("mod_inverse(3, 7)", "5"), ("mod_inverse(1/2, 7)", "2"), ("mod_inverse(2 + 1, 7)", "5")):
    check(f"{expr} is {want}", ev(expr).get("simplified") == want, f"-> {ev(expr)}")

# ═══ compare_threshold keeps the disclosure ═══════════════════════════════
r = server.compare_threshold("floor(sqrt(2)*10**20) % 7", "==", "2")
check("an approximated side makes the verdict NOT exact", r["ok"] and r.get("exact") is False
      and r.get("approximated") == ["sqrt"] and "NOT exact" in r.get("note", ""), f"-> {r}")
r = server.compare_threshold("pi", ">", "sin(3)")
check("both sides are named", r.get("approximated") == ["sin", "pi"] and r["exact"] is False, f"-> {r}")
whole = exact._eval_exact("sin(3) + pi")
check("in the words calc_exact uses", r.get("note") == whole["note"], f"-> {r}")
check("the note names both, and says of both only what holds for both", r["note"] == (
    "sin has no exact rational form, and pi is irrational; the values used are binary64 approximations, "
    "so this result is NOT exact"), f"-> {r['note']}")
r = server.compare_threshold("1/25", ">", "0.05")
# `unenforced`: macOS names the limit that it does not have.
check("an exact comparison looks as it did", set(r) - {"contract_version", "unenforced"} == {
    "ok", "a", "b", "op", "holds", "difference", "shortfall"}, f"-> {r}")

print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL WHOLE FLOOR TESTS PASS ===")
sys.exit(1 if FAILS else 0)
