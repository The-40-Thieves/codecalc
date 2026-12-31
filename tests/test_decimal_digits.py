"""THE-2225: a remainder needs the last digit, and a decimal does not keep it.

`(10.0**30) % 7` came back as 5 with `ok: true`; for whole numbers it is 1. A
decimal keeps about 15 digits, and `%`, `//`, `floor`, `ceiling`, `frac` and
`gcd` turn the ones it lost into a different answer. The answer is still given,
as every inexact result here is, and `note` says that it is not exact and how to
write the numbers so that it is.

Asserted here:

  * the note is there when the answer differs from the one for exact numbers,
    also when the decimal is only an intermediate value;
  * it is absent when the two agree, so `5.5 % 2` looks as it always did;
  * over random expressions, both of these against exact rationals;
  * every tool that parses through `safe_expr.safe_parse` passes it on;
  * the check computes nothing that the size limits would have refused.

Standalone runner (check()/FAILS/sys.exit), no pytest.
"""

from __future__ import annotations

import ast
import math
import random
import sys
import time
from fractions import Fraction
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import decimal_digits, logic, server

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


ev = server.evaluate_expression
SAYS = "NOT be exact"
REMEDY = "write whole numbers without a decimal point"


def noted(result: dict) -> bool:
    note = result.get("note") or ""
    return result.get("ok") is True and "exact" in note and REMEDY in note


# ═══ the ticket's own cases ═══════════════════════════════════════════════
r = ev("(1000.0**factorial(12)) % 7")
check("(1000.0**factorial(12)) % 7 says it may not be exact", noted(r) and SAYS in r["note"], f"-> {r}")
r = ev("(10.0**30) % 7")
check("(10.0**30) % 7 says it is NOT exact", noted(r) and "is NOT exact" in r["note"], f"-> {r}")
check("  and names the operation", r.get("note", "").startswith("% "), f"-> {r}")
check("  and still gives the decimal answer", r.get("value") == "5.00000000000", f"-> {r}")
r = ev("(10**30) % 7")
check("the remedy works: (10**30) % 7 is 1, no note", r.get("simplified") == "1" and "note" not in r, f"-> {r}")

# ═══ wrong answers, each with the note ════════════════════════════════════
for expr in ("(10.0**30 + 1) % 7", "(10.0**30 + 1 - 10.0**30) % 7", "((10.0**30) % 7) % 3",
             "-(10.0**30) % 7", "(-10.0**30) % 7", "(10.0**30) % -7", "Mod(10.0**30, 7)",
             "(10.0**30/3) // 7", "floor(10.0**30/7)", "floor(10.0**30)", "ceil(10.0**20/7)",
             "ceiling(10.0**20/7)", "frac(10.0**20/7)", "Integer(10.0**30)", "x + floor(10.0**30/7)",
             "(x + 10.0**30 - x) % 7", "1e25 % (10.0**24 + 3)",
             "N(10**30) % 7", "factorial(25.0) % 7", "2*((10.0**30) % 7) + 1", "floor(sqrt(2.0)*10**30)",
             "floor(Max(1.5, 10.0**20/7))", "nextprime(10.0**30)", "Eq((10.0**30) % 7, 1)",
             # not large, and wrong for the same reason
             "0.3 % 0.1", "floor(0.29*100)", "floor(sqrt(3.0)**2)", "gcd(4.0, 6)", "lcm(4.0, 6)"):
    r = ev(expr)
    check(f"{expr} has the note", noted(r), f"-> {r}")
r = ev("(1000.0**factorial(12) + 1 - 1000.0**factorial(12)) % 7")
check("lost in an intermediate value too large to compare", noted(r), f"-> {r}")

# A large modulus does not make a lost digit small, and a formula is a number.
for expr in ("(2.0**64 + 5) % 2**64", "(10.0**20 + 7) % 10**20", "(2.0**70 + 12345) % 2**70",
             "(10.0**17 + 3) % 10**17", "(10.0**20 + 0.5) % 10**20", "10.0**20 % pi", "10.0**30 % (2*pi)",
             "2.0**64 % sqrt(2)", "10.0**20 % sqrt(2.0)", "gcd(4.5, 6)", "gcd(2.5, 5)", "gcd(0.3, 0.1)", "lcm(0.5, 0.75)",
             "floor(0.29*100*sign(2.0))", "floor(0.29*root(10000.0, 2))", "floor(0.29*100*re(1.0))"):
    r = ev(expr)
    check(f"{expr} is NOT exact", noted(r) and "is NOT exact" in r["note"], f"-> {r}")
# No exact value to compare with, and a whole number within the rounding.
for expr in ("floor(8.2*100/(1+x-x))", "floor(diff(0.29*x*100,x))", "floor(Sum(0.1,(k,1,10)))",
             "gcd(4.0, 6, 8)", "(0.3*sec(0.0)) % 0.1", "(0.7*sec(0.0)) % 0.1"):
    r = ev(expr)
    check(f"{expr} may NOT be exact", noted(r) and SAYS in r["note"], f"-> {r}")
# Its digits take SymPy most of a second for each term. The check must not work
# them out again: that is what the time limit then ended.
integral = "Integral(gamma(x+1)*sin(x**3),(x,0,3))"
r = ev(f"floor(0.29*100) + floor(0.1+{integral})")
check("one wrong and another of its kind not checked: the note says both",
      r["note"].startswith("floor() needs") and "its result is NOT exact" in r["note"]
      and r["note"].endswith("; could not be checked: another floor()"), f"-> {r}")
r = ev("(10.0**30) % 7 + floor(8.2*100/(1+x-x))")
check("one wrong and another kind not checked: only the first is called wrong",
      r["note"].startswith("% needs") and "its result is NOT exact" in r["note"]
      and r["note"].endswith("; could not be checked: floor()"), f"-> {r}")
asked = []
held = decimal_digits._worked_out
decimal_digits._worked_out = lambda value: asked.append(value) or held(value)
r = logic._evaluate_expression(f"floor(0.1+{integral})")
decimal_digits._worked_out = held
check("an integral is not worked out again", noted(r) and SAYS in r["note"] and not asked, f"-> {len(asked)} {r}")
started = time.monotonic()
r = ev("x" + "".join(f"+floor(0.{i}+{integral})" for i in range(1, 8)))
check("seven of them are answered", r.get("ok") is True and noted(r), f"-> {time.monotonic() - started:.1f}s {r}")
# The digits decide, not a distance: 10**-100 above 3 it is 4, and 3 if nothing is.
for expr in ("ceiling(3 + sqrt(2.0)*10**-100)", "floor((sqrt(3.0)**2 - 3)*10**20 + 5)",
             "floor(sqrt(2.0)*10**60 + 2 - sqrt(2.0)*10**60)"):
    r = ev(expr)
    check(f"{expr} is NOT exact", noted(r) and "is NOT exact" in r["note"], f"-> {r}")
# The same where the size limits let nothing through: what is left of 0 and of 2.
known, minus = decimal_digits._KNOWN, decimal_digits._OPERATORS[ast.Sub]
pi = decimal_digits._twice(lambda ctx: +ctx.pi)
large = decimal_digits._OPERATORS[ast.Mult](known["sqrt"](Fraction(2)), Fraction(10**290))
two = minus(decimal_digits._OPERATORS[ast.Add](large, Fraction(2)), large)
check("sin(pi) is 0", known["sin"](pi) == 0, f"-> {known['sin'](pi)}")
check("2 is left where 10**290 cancels", two == 2, f"-> {two}")
tiny = decimal_digits._OPERATORS[ast.Mult](known["sqrt"](Fraction(2)), Fraction(1, 10**3000))
check("10**-3000 is above 0", known["ceiling"](tiny) == 1 and known["floor"](-tiny) == -1)
r = ev("Max((10.0**30) % 7, 100)")
check("the note is about the operation, not the whole result", noted(r) and "so its result is NOT exact" in r["note"]
      and "this result" not in r["note"], f"-> {r}")
r = ev("floor(0.29*100) + (10.0**30) % 7")
check("two operations", "floor(), % need exact" in r.get("note", "") and "their results are NOT" in r["note"], f"-> {r}")

# ═══ right answers, unchanged ═════════════════════════════════════════════
for expr, want in (("5.5 % 2", "1.50000000000000"), ("(1000.0**3) % 7", "6.00000000000000"),
                   ("floor(2.7)", "2"), ("ceil(2.1)", "3"), ("-5.5 % 2", "0.500000000000000"),
                   ("7.5 // 2", "3"), ("(2.0**100) % 7", "2.00000000000000"),
                   ("(10.0**22) % 7", "4.00000000000000"), ("1e30 % 7", "1.000000000000000000000000000000"),
                   ("12345678901234567890.0 % 7", "1.00000000000000000000"),
                   ("7 % 10.0**30", "7.00000000000000"), ("7 % 10.0**400", "7.00000000000000"), ("-7 % 10.0**30", None),
                   ("floor(x + 2.5)", "floor(x + 2.5)"), ("x % 7.0", "Mod(1.0*x, 7.0)"),
                   ("(x*10.0**30) % 7", "Mod(1.0e+30*x, 7)"), ("floor(sqrt(2.0)**2)", "2"),
                   ("floor(factorial(5.0))", "120"), ("floor(sin(0.5)*1000)", "479"),
                   ("(10.0**30) % 1", None), ("0.5 % 0.25", None), ("(10**30) % 7 + 0.5", "1.50000000000000"),
                   ("nextprime(100.0)", "101"), ("1234567.89 % 7", None), ("floor(gamma(3.0))", "2"),
                   ("10.0**30", None), ("10.0**40 % 10.0**17", "0.0"), ("0.1 + 0.2", "0.300000000000000"), ("(2 + 3) % 4", "1"),
                   ("5.5 % sqrt(2.0)", "1.25735931288071"), ("10.0 % log(3.0)", None), ("5 % exp(0.5)", None),
                   ("7 % 2.0**0.5", None), ("2.5 % E", None), ("primorial(150) + floor(2.5)", None),
                   ("nextprime(6.999999999999999999)", "7"),
                   ("floor(2.7*sec(0.0))", "2"), ("floor(Max(sqrt(2), 10.0**3))", "1000"),
                   ("floor(Min(sqrt(2), 10.0**3))", "1"),
                   # Next to nothing is not nothing, at any size, and what
                   # rounding leaves of nothing is.
                   ("ceiling(sqrt(2.0)*10**-100)", "1"), ("floor(-sqrt(2.0)*10**-100)", "-1"),
                   ("floor(sqrt(2.0)*10**-100)", "0"),
                   ("sign(sqrt(2.0)*10**-100) + floor(2.5)", "3"), ("(-sqrt(2.0)*10**-100) // 1", "-1"),
                   ("floor(3 + sqrt(2.0)*10**-100)", "3"), ("(5.5*sec(0.0)) % 2", None), ("floor(2.5)" + "+x" * 480, "480*x + 2"),
                   ("(2.0**64) % 2**64", None), ("(1.1*3) % 1.1", None)):
    r = ev(expr)
    check(f"{expr} has no note", r.get("ok") is True and "note" not in r
          and (want is None or r["simplified"] == want), f"-> {r}")
r = ev("primorial(200) + 7.5 % 2")
check("a Python int past the largest float", r.get("value") == "4.94697569060e+512" and "note" not in r, f"-> {r}")
r = logic._evaluate_expression("floor(2.5) + a", a=10**400)
check("the same as a variable", r["ok"] and "note" not in r, f"-> {str(r)[:200]}")
r = logic._evaluate_expression("a % 2.5", a=7, _watch=3, _mod=4, _floordiv=5)
check("no variable hides the functions of the check", r.get("value") == "2.00000000000", f"-> {r}")
for expr in ("5.5 % 2\n+3", "5.5 % 2\n3", "pi += 5.5 % 2", "E += floor(2.5)"):
    r = ev(expr)
    check(f"{expr!r} is still a syntax error", r["ok"] is False and r["error"].startswith("parse error: invalid syntax")
          and "<string>, line" in r["error"], f"-> {r}")
held, decimal_digits.Watch._walk = decimal_digits.Watch._walk, lambda self, node: 1 / 0
r = logic._evaluate_expression("5.5 % 2")
decimal_digits.Watch._walk = held
check("a check that fails leaves the answer, and says so", r.get("value") == "1.50000000000" and noted(r)
      and SAYS in r["note"], f"-> {r}")
r = ev("floor(rate_1 + 2.7) + (10.0**30) % 7 + xy")
check("two notes are both there", noted(r) and "xy" in r["note"], f"-> {r}")
r = logic._evaluate_expression("a % 7", a=10.0**30)
check("a value passed in as a float counts as a decimal", noted(r), f"-> {r}")

# ═══ the other tools on the same path ═════════════════════════════════════
BAD, GOOD = "(10.0**30) % 7", "(1000.0**3) % 7"
for name, call in (
        ("simplify", lambda e: server.symbolic(op="simplify", expr=f"x + {e}")),
        ("solve", lambda e: server.symbolic(op="solve", expr=f"x = {e}", var="x")),
        ("solve, one side", lambda e: server.symbolic(op="solve", expr=f"x - {e}", var="x")),
        ("solve_linear", lambda e: server.symbolic(op="solve_linear", system=f"x = {e}", variables="x")),
        ("solve_linear, no =", lambda e: server.symbolic(op="solve_linear", system=f"x - {e}", variables="x")),
        ("limit", lambda e: server.symbolic(op="limit", expr=f"x + {e}", var="x", point="0")),
        ("limit point", lambda e: server.symbolic(op="limit", expr="x", var="x", point=e)),
        ("algebraic_equiv a", lambda e: server.algebraic_equiv(e, "x")),
        ("algebraic_equiv b", lambda e: server.algebraic_equiv("x", e)),
        ("matrix", lambda e: server.matrix([[e, "1"], ["0", "1"]], "det"))):
    r = call(BAD)
    check(f"{name} passes the note on", noted(r), f"-> {r}")
    r = call(GOOD)
    check(f"{name}: no note where it is right", r.get("ok") is True and not noted(r), f"-> {r}")
r = server.calc_exact("(10.0**30) % 7")
check("calc_exact was always right here", r["value"] == "1" and r["exact"] is True, f"-> {r}")

# ═══ the limits come first ════════════════════════════════════════════════
for expr in ("(9.0**9**9**9) % 7", "floor(factorial(100000)*1.0)", "(2.0*10**100000) % 7"):
    started = time.monotonic()
    r, took = ev(expr), time.monotonic() - started
    check(f"{expr} is refused as before", r.get("code") == "resource_exhausted" and took < 10, f"-> {took:.2f}s {r}")
for expr in ("(1000.0**factorial(12)) % 7", "(1.0000001**1000000000) % 7", "(10.0**1000000000000) % 7",
             "floor(exp(1400.5))", "floor((1 + sqrt(2.0))**1000000000)",
             "+".join(["(10.0**30) % 7"] * 120), "floor(" + "+".join(["sin(0.1)"] * 200) + ")"):
    started = time.monotonic()
    r, took = logic._evaluate_expression(expr), time.monotonic() - started
    check(f"{expr[:40]} is answered promptly", took < 30, f"-> {took:.2f}s {str(r)[:200]}")

# ═══ against exact rationals ══════════════════════════════════════════════
# Each expression is built twice: as text with decimals, and as a Fraction.
rng = random.Random(2225)  # noqa: S311 (test inputs)


def operand(depth: int) -> tuple[str, Fraction]:
    kind = rng.randrange(7 if depth else 4)
    if kind == 0:
        n = rng.randint(-50, 50)
        return f"({n})", Fraction(n)
    if kind == 1:
        text = f"{rng.randint(0, 10 ** rng.randint(1, 18))}.{rng.randint(0, 999)}"
        return text, Fraction(text)
    if kind in (2, 3):
        base, power = rng.choice(["2.0", "10.0", "3.0", "1.5", "0.1", "7.25"]), rng.randint(0, 40)
        return f"({base}**{power})", Fraction(base) ** power
    (a, x), (b, y) = operand(depth - 1), operand(depth - 1)
    op = rng.choice("+-*/" if y else "+-*")
    return f"({a} {op} {b})", {"+": x + y, "-": x - y, "*": x * y, "/": x / y if y else x}[op]


silent, needless, notes, right = [], [], 0, 0
TOTAL = 3000
for _ in range(TOTAL):
    (a, x), (b, y) = operand(2), operand(1)
    if not rng.randrange(8):  # wrap around at a large modulus
        b, y = rng.choice([("2**64", Fraction(2**64)), ("10**20", Fraction(10**20))])
        add = rng.randint(0, 10**6)
        a, x = f"({y.numerator}.0 + {add})", y + add
    form = rng.choice(["%", "//", "floor", "ceiling", "frac"])
    if form in ("%", "//") and not y:
        continue
    if form in ("%", "//"):
        text, truth = f"{a} {form} {b}", x % y if form == "%" else Fraction(x // y)
    else:
        text = f"{form}({a})"
        truth = {"floor": Fraction(math.floor(x)), "ceiling": Fraction(math.ceil(x)), "frac": x - math.floor(x)}[form]
    r = logic._evaluate_expression(text)
    if not r["ok"]:
        continue
    got = Fraction(r["expression"])
    # Judged by the exact result, or near 0 by 1, never by a large modulus. One
    # digit either side of the 1e-9 of the check: the text is itself rounded.
    scale = max(abs(truth), min(abs(y), Fraction(1)) if form == "%" else Fraction(1))
    off = abs(got - truth)
    if noted(r):
        notes += 1
        if off <= (0 if form in ("floor", "ceiling", "//") else scale / 10**10):
            needless.append((text, got, truth))
    else:
        right += 1
        if off > (0 if form in ("floor", "ceiling", "//") else scale / 10**8):
            silent.append((text, got, truth))
print(f"     {notes} with the note, {right} without")
check("the random expressions cover both kinds", notes > 300 and right > 300)
check("no wrong answer without the note", not silent, f"-> {len(silent)} {silent[:3]}")
check("no note on a right answer", not needless, f"-> {len(needless)} {needless[:3]}")

print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL DECIMAL DIGIT TESTS PASS ===")
sys.exit(1 if FAILS else 0)
