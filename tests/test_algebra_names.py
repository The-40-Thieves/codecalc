"""THE-2130: a name the caller invented is ONE name, never a product of letters.

SymPy's `implicit_multiplication_application` includes `split_symbols`, which
turns every unknown name into its letters. So `abs(x)` came back as
`a*b*s*x`, `log10(1000)` as `10000*g*l*o`, `x1 + x2` as `3*x`, and
`algebraic_equiv("rate", "tear")` said identical, all with `ok: true`.

The reading asserted here, for every tool that parses through
`safe_expr.safe_parse`:

  * `2x`, `2(x+1)`, `(x+1)(x-1)`, `x y`, `2pi r` stay implicit products;
  * an unknown name of any length is one symbol, and a result that contains a
    multi-letter one says so in `note`, because `xy` MIGHT have meant `x*y`;
  * where the request itself shows the product was meant (`xy` next to `x` and
    `y`), or asks for a variable that only occurs inside a longer name, the
    call is refused instead of answered;
  * a call of an unknown function is refused, unless the request also uses the
    name on its own: `x(x+1)` is `x*(x+1)`, and `note` says so.

Standalone runner (check()/FAILS/sys.exit), no pytest.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import safe_expr, server

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def refused(result: dict, *words: str) -> bool:
    return (result.get("ok") is False and result.get("code") == "validation"
            and all(w in result["error"] for w in words))


ev = server.evaluate_expression

# ═══ the ticket's own cases ═══════════════════════════════════════════════
for expr, want in (("abs(x)", "Abs(x)"), ("abs(-3)", "3"), ("log10(1000)", "3"),
                   ("log2(8)", "3"), ("log10(log2(2**100))", "2"), ("ceil(5/2)", "3"),
                   ("min(3, 1, 2)", "1"), ("max(3, 1, 2)", "3"),
                   ("arcsin(1)", "pi/2"), ("arccos(1)", "0"), ("arctan(1)", "pi/4"),
                   ("abs(log10(1/10))", "1"), ("log10(5!/12)", "1")):
    r = ev(expr)
    check(f"{expr} == {want}", r.get("ok") is True and r["simplified"] == want, f"-> {r}")

r = ev("round(2.5)")
check("round(2.5) is refused with a way to write it", refused(r, "round", "floor"), f"-> {r}")
r = server.algebraic_equiv("rate", "tear")
check("rate and tear are not identical", r.get("ok") is True and r["identical"] is False, f"-> {r}")
r = server.symbolic(op="solve", expr="rate*3=12", var="rate")
check("rate*3=12 solves for rate", r.get("solutions") == ["4"], f"-> {r}")

# ═══ implicit multiplication stays ════════════════════════════════════════
for expr, want in (("2x", "2*x"), ("2(x+1)", "2*x + 2"), ("(x+1)(x-1)", "x**2 - 1"),
                   ("x y", "x*y"), ("2pi r", "2*pi*r"), ("pi(x+1)", "pi*x + pi"),
                   ("rate time", "rate*time"), ("2rate", "2*rate"), ("sin x", "sin(x)"),
                   ("sin**2(x)", "sin(x)**2"), ("3x**2 y", "3*x**2*y")):
    r = ev(expr)
    check(f"{expr} expands to {want}", r.get("ok") is True and r.get("expanded") == want, f"-> {r}")

# ═══ whole names ══════════════════════════════════════════════════════════
for expr, want in (("x1 + x2", "x1 + x2"), ("tax_rate*2", "2*tax_rate"),
                   ("alpha + mu", "alpha + mu"), ("min*60", "60*min"),
                   ("core + 1", "core + 1")):
    r = ev(expr)
    check(f"{expr} keeps its names", r.get("ok") is True and r["simplified"] == want, f"-> {r}")

check("a multi-letter name is disclosed", "xy" in ev("xy*2").get("note", ""), f"-> {ev('xy*2')}")
for expr in ("x + 2x", "alpha*2", "tax_rate*2", "sin(x)", "abs(x)", "2pi r"):
    check(f"{expr}: nothing to disclose", "note" not in ev(expr), f"-> {ev(expr)}")

# ═══ the request shows the product was meant ══════════════════════════════
for label, r in (
    ("algebraic_equiv(xy, x*y)", server.algebraic_equiv("xy", "x*y")),
    ("evaluate xy + x + y", ev("xy + x + y")),
    ("solve_linear xy=6; x+y=5",
     server.symbolic(op="solve_linear", system="xy = 6; x + y = 5", variables="x, y")),
    ("simplify xy/x*y", server.symbolic(op="simplify", expr="xy/x*y")),
    ("matrix [[xy, x], [y, 1]]", server.matrix([["xy", "x"], ["y", 1]], "det")),
    ("solve xy=6 for x", server.symbolic(op="solve", expr="xy = 6", var="x")),
    ("solve x2=4 for x", server.symbolic(op="solve", expr="x2 = 4", var="x")),
    ("limit xy as x -> 0", server.symbolic(op="limit", expr="xy", var="x", point="0")),
):
    check(f"{label} is refused by name", refused(r, "'xy'") or refused(r, "'x2'"), f"-> {r}")
r = server.symbolic(op="solve", expr="rate*t = 12", var="t")
check("sharing SOME letters is not a product: rate*t solves for t",
      r.get("solutions") == ["12/rate"], f"-> {r}")
r = server.symbolic(op="solve", expr="E = m*c**2", var="E")
check("solving for a name SymPy defines is refused, not 'no solutions'",
      refused(r, "'E'"), f"-> {r}")

# ═══ a name used on its own is no function: x(x+1) is a product ═══════════
for label, r, key, want in (
    ("evaluate x(x+1)", ev("x(x+1)"), "expanded", "x**2 + x"),
    ("evaluate rate (rate+1)", ev("rate (rate+1)"), "expanded", "rate**2 + rate"),
    ("evaluate x(x+1)(x-1)", ev("x(x+1)(x-1)"), "expanded", "x**3 - x"),
    ("evaluate 2x(x(x+1)+1)**2 at the same precedence as *", ev("2x(x(x+1)+1)**2 - 2*x*(x**2+x+1)**2"),
     "simplified", "0"),
    ("algebraic_equiv, x alone in the other side", server.algebraic_equiv("x(y+1)", "x*y + x"),
     "identical", True),
    ("solve, the variable asked for", server.symbolic(op="solve", expr="k(3+1) = 8", var="k"),
     "solutions", ["2"]),
    ("solve_linear", server.symbolic(op="solve_linear", system="x(1+1) = 6; x + y = 5",
                                     variables="x, y"), "solutions", ["{x: 3, y: 2}"]),
    ("simplify", server.symbolic(op="simplify", expr="x(x+1)"), "expanded", "x**2 + x"),
    ("limit", server.symbolic(op="limit", expr="n(1+1)/n", var="n"), "limit", "2"),
    ("matrix, x alone in another entry", server.matrix([["x(1+1)", 0], [0, "x"]], "det"),
     "value", "2*x**2"),
):
    check(f"{label} is a product and says so",
          r.get("ok") is True and r[key] == want and "product" in r.get("note", "")
          and "*(...)" in r["note"], f"-> {r}")

r = ev("(1 +\n x(x+1))")
check("the product is written in the right place on a second line",
      r.get("expanded") == "x**2 + x + 1", f"-> {r}")
r = ev("(1 +\r x(x+1))")
check("a lone carriage return never moves it: right answer or refusal",
      r.get("ok") is False or r.get("expanded") == "x**2 + x + 1", f"-> {r}")

# ═══ a function without parentheses: only where there is one reading ══════
# SymPy lets the function swallow all that follows: `2 sin x cos x` was
# `2*sin(x*cos(x))` and `sin x*y` was `sin(x*y)`, both with ok: true.
for expr, want in (("sin x", "sin(x)"), ("sin 2x", "sin(2*x)"), ("sin x + 1", "sin(x) + 1"),
                   ("2 sin x - y", "-y + 2*sin(x)"), ("sin^2 x", "sin(x)**2"),
                   ("sin**2 x", "sin(x)**2"), ("sin^2(x)", "sin(x)**2"),
                   ("x sin^2 2x + 1", "x*sin(2*x)**2 + 1"), ("sin^2(x)cos(x)", "sin(x)**2*cos(x)"),
                   ("y**sin x", "y**sin(x)"), ("(sin x)(cos x)", "sin(x)*cos(x)"),
                   ("exp(sin x)", "exp(sin(x))"), ("sqrt 2", "sqrt(2)"), ("ln x + ln y", "log(x) + log(y)"),
                   ("max(sin x, 2)", "Max(2, sin(x))"), ("sin pi", "0")):
    r = ev(expr)
    check(f"{expr} reads as {want}", r.get("ok") is True and r["expression"] == want, f"-> {r}")
for expr in ("2 sin x cos x", "sin x*y", "sin x y", "sin x/2", "sin x**2", "sin x^2", "sin 2 x",
             "sin x(x+1)", "sin x!", "sin cos x", "sqrt 2x", "log 2x", "log 10 x", "sin 2**x",
             "sin^-1 x", "sin**-1(x)", "sin**y(x)", "sin**2", "sin^2(x)^3", "sin^2(x)!",
             "sin**2 x y", "sin(x) + cos x tan x"):
    r = ev(expr)
    check(f"{expr} is refused and asks for parentheses", refused(r, "(...)"), f"-> {r}")
for expr, name in (("degree x", "'degree'"), ("N x", "'N'"), ("factorial 5", "'factorial'"),
                   ("degree**2", "'degree'")):
    r = ev(expr)
    check(f"{expr}: another SymPy function needs its parentheses", refused(r, name, "(...)"),
          f"-> {r}")
for label, r in (
    ("algebraic_equiv", server.algebraic_equiv("2 sin x cos x", "sin(2x)")),
    ("solve", server.symbolic(op="solve", expr="sin x*y = 1", var="x")),
    ("solve_linear", server.symbolic(op="solve_linear", system="sin x*y = 1", variables="x")),
    ("simplify", server.symbolic(op="simplify", expr="sin x cos x")),
    ("limit", server.symbolic(op="limit", expr="sin x/x", var="x", point="0")),
    ("matrix", server.matrix([["sin x*y"]], "det")),
):
    check(f"{label}: the swallowing form is refused", refused(r, "'sin'"), f"-> {r}")
r = server.algebraic_equiv("2 sin(x) cos(x)", "sin 2x")
check("with parentheses the identity is found", r.get("identical") is True, f"-> {r}")
r = ev("sqrt " + "7" * 1500)
check("sqrt 777... and sqrt(777...) get the same answer",
      r.get("code") == ev("sqrt(" + "7" * 1500 + ")").get("code") == "resource_exhausted", f"-> {r}")

r = server.symbolic(op="solve_linear", system="gamma*2 = 4", variables="gamma")
check("solve_linear gives every refusal over a name its code", refused(r, "'gamma'"), f"-> {r}")

# ═══ N is SymPy's numeric evaluation, unless the request is about a count ═
for label, r in (("N(n-1)/2", ev("N(n-1)/2")), ("N(N-1)/2", ev("N(N-1)/2")),
                 ("N(x+1) beside n", server.algebraic_equiv("N(x+1)", "n*x + n"))):
    check(f"{label} is refused with a hint", refused(r, "'N'", "N_1*(...)"), f"-> {r}")
for expr, want in (("N(pi)", "3.14159265358979"), ("N(pi, 20)", "3.1415926535897932385"),
                   ("N(x/2)", "0.5*x"), ("N(n/3, 5)", "0.33333*n")):
    r = ev(expr)
    check(f"{expr} still evaluates", r.get("ok") is True and r["expression"] == want, f"-> {r}")

# ═══ every tool: disclosure, and unknown calls refused ════════════════════
for label, r in (
    ("algebraic_equiv", server.algebraic_equiv("rate + 1", "tear + 1")),
    ("solve", server.symbolic(op="solve", expr="rate*3 = 12", var="rate")),
    ("solve_linear", server.symbolic(op="solve_linear", system="rate + cost = 3; rate - cost = 1",
                                     variables="rate, cost")),
    ("simplify", server.symbolic(op="simplify", expr="rate + rate")),
    ("limit", server.symbolic(op="limit", expr="1/rate", var="rate")),
    ("matrix", server.matrix([["rate", 1], [1, 1]], "det")),
):
    check(f"{label}: discloses the whole name", r.get("ok") is True and "rate" in r.get("note", ""),
          f"-> {r}")
r = server.symbolic(op="solve_linear", system="rate + cost = 3; rate - cost = 1",
                    variables="rate, cost, z")
check("solve_linear keeps its unsolved note beside the names",
      "does not determine z" in r.get("note", "") and "cost" in r["note"], f"-> {r}")
for label, r in (
    ("evaluate", ev("foo(3)")),
    ("algebraic_equiv", server.algebraic_equiv("foo(x)", "x")),
    ("solve", server.symbolic(op="solve", expr="foo(x) = 1")),
    ("solve_linear", server.symbolic(op="solve_linear", system="foo(x) = 1", variables="x")),
    ("simplify", server.symbolic(op="simplify", expr="foo(x)")),
    ("limit", server.symbolic(op="limit", expr="foo(x)")),
    ("limit point", server.symbolic(op="limit", expr="x", point="foo(1)")),
    ("matrix", server.matrix([["foo(x)"]], "det")),
):
    check(f"{label}: an unknown function call is refused by name", refused(r, "'foo'"), f"-> {r}")
for expr, word in (("f(x)", "f*(...)"), ("rate (x+1)", "'rate'"), ("x(x, 1)", "'x'"),
                   ("x + x()", "'x'"), ("1/x(x+1)", "'x'"), ("2**x(x+1)", "'x'"), ("input()", "'input'"),
                   ("pow(2, 3)", "a**b"), ("log10 1000", "log10(...)"), ("abs x", "abs(...)"),
                   ("round 2.5", "round"), ("gamma*2", "'gamma'"), ("gamma t", "'gamma'"),
                   ("beta", "'beta'"), ("2x3y", "x*3*y"), ("2x2x", "x*2*x"), ("(foo\n(x))", "'foo'")):
    r = ev(expr)
    check(f"{expr!r} is refused clearly", refused(r, word), f"-> {r}")
r = ev("x²")
check("x² is refused, not read as a name", r.get("ok") is False and r.get("code") == "validation",
      f"-> {r}")
check("gamma(5) still calls the function", ev("gamma(5)").get("simplified") == "24")

# ═══ the screens must not get weaker ══════════════════════════════════════
# An alias becomes the SymPy name BEFORE the tree is built, so every tree-level
# bound sees what it would have seen for that name. The token-level tables are
# read from the caller's own spelling, so no alias may lead to a name in them.
for alias, target in safe_expr._FUNCTION_ALIASES.items():
    check(f"alias {alias} -> {target} bypasses no per-name cap",
          target not in safe_expr._FUNCTION_ARG_CAPS
          and target not in safe_expr._EXTRA_BOUNDED_POSITIONS)
for expr in ("abs(factorial(100000))", "log10(factorial(100000))", "min(9**9**9**9, 1)",
             "ceil(10**100000)", "abs(9**9**9)"):
    r = ev(expr)
    check(f"{expr} still hits the ceiling", r.get("code") == "resource_exhausted", f"-> {r}")
for expr in ("abs(__import__)", "abs(x).real", "foo('x')"):
    r = ev(expr)
    check(f"{expr} is still a security refusal", r.get("code") == "permission_denied", f"-> {r}")

print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL ALGEBRA NAME TESTS PASS ===")
sys.exit(1 if FAILS else 0)
