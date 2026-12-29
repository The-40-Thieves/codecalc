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
    name on its own, or the name is one letter other than f, g, h, F, G, H
    before one argument: `x(x+1)` is `x*(x+1)`, and `note` says so.

Standalone runner (check()/FAILS/sys.exit), no pytest.
"""

from __future__ import annotations

import sys
import time
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import logic, safe_expr, server

FAILS: list[str] = []


sys.stdout.reconfigure(errors="backslashreplace")  # a cp1252 console has no minus sign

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
for expr in ("S(1+r)", "S(1+r)^n", "S(T-K)", "S(x)"):
    r = ev(expr)
    check(f"{expr} is refused: S() would drop the factor", refused(r, "'S'", "S_1*(...)"), f"-> {r}")
for expr in ("N(1+r)^t", "N(1-p)", "N(x+1)"):
    r = ev(expr)
    check(f"{expr} is refused: N() would drop the factor", refused(r, "'N'", "N_1*(...)"), f"-> {r}")
r = server.symbolic(op="solve", expr="S(1+r) = 100", var="r")
check("S(1+r) = 100 is not solved as 1+r = 100", refused(r, "'S'"), f"-> {r}")
r = ev("N(x/2)")
check("N(x/2) evaluates and says how N was read", r.get("expression") == "0.5*x"
      and "N_1*(...)" in r.get("note", ""), f"-> {r}")
for expr, want in (("S(1)/3", "1/3"), ("S(pi)", "pi"), ("S(2)**2 + S(1)/2", "9/2")):
    r = ev(expr)
    check(f"{expr} still evaluates, with nothing to add", r.get("expression") == want
          and "note" not in r, f"-> {r}")
for expr in ("N(pi)", "N(pi, 20)", "N(n/3, 5)"):
    check(f"{expr}: nothing to add", "note" not in ev(expr), f"-> {ev(expr)}")
for expr, word in (("E(X)", "E*(...)"), ("I(t)", "I*(...)")):
    r = ev(expr)
    check(f"{expr}: the constant is disclosed", r.get("ok") is True and word in r.get("note", ""), f"-> {r}")
for expr, name in (("Q", "'Q'"), ("Q*2", "'Q'"), ("S*2", "'S'"), ("x - degree", "'degree'")):
    r = ev(expr)
    check(f"{expr} is refused by name, not by object address", refused(r, name)
          and " at 0x" not in r["error"], f"-> {r}")
r = server.symbolic(op="solve", expr="Q = m c T", var="T")
check("Q = m c T is refused by name", refused(r, "'Q'") and " at 0x" not in r["error"], f"-> {r}")

for expr, want in (("N(pi)", "3.14159265358979"), ("N(pi, 20)", "3.1415926535897932385"),
                   ("N(x/2)", "0.5*x"), ("N(n/3, 5)", "0.33333*n")):
    r = ev(expr)
    check(f"{expr} still evaluates", r.get("ok") is True and r["expression"] == want, f"-> {r}")

# ═══ one letter before one argument is a product, except f g h F G H ═══════
for expr, want in (("n(n+1)/2", "n**2/2 + n/2"), ("P(1+r)^2", "P*r**2 + 2*P*r + P"),
                   ("p(1-p)", "-p**2 + p"), ("k(x-1)", "k*x - k"), ("2m(v+1)", "2*m*v + 2*m"),
                   ("y(x+1)", "x*y + y"), ("u(1-u)", "-u**2 + u"), ("k(x)", "k*x"), ("y(x) + y", "x*y + y"),
                   ("p^2 (1-p)", "-p**3 + p**2"), ("f(x) + f", "f*x + f")):
    r = ev(expr)
    check(f"{expr} is a product and says so", r.get("expanded") == want
          and ("*(...)" in r.get("note", "")) is ("^2 (" not in expr), f"-> {r}")
r = server.algebraic_equiv("p^k (1-p)^(n-k)", "p**k*(1-p)**(n-k)")
check("a space after an exponent ends it: p^k (1-p)^(n-k)", r.get("identical") is True, f"-> {r}")

# ═══ a variable that only occurs inside a longer name ═════════════════════
for expr, name in (("diff(ax^2+bx+c, x)", "'ax'"), ("integrate(ax^2, (x, 0, 1))", "'ax'"),
                   ("integrate(ax, x)", "'ax'"), ("limit(ax, x, 0)", "'ax'"),
                   ("series(ax, x, 0, 3)", "'ax'"), ("solve(ax+b, x)", "'ax'"),
                   ("solve((ax+b, y-1), (y, x))", "'ax'"), ("solveset(ax+b, x)", "'ax'"),
                   ("summation(k2, (k, 1, 3))", "'k2'"), ("product(k2, (k, 1, 3))", "'k2'"),
                   ("Sum(ak, (k, 1, 3))", "'ak'"), ("Derivative(ax, x)", "'ax'"),
                   ("1 + 2*diff(sin(ax_1), x_1)", "'ax_1'"), ("degree(ax, x)", "'ax'")):
    r = ev(expr)
    check(f"{expr} is refused", refused(r, name), f"-> {r}")
for expr, want in (("diff(a*x^2+b*x+c, x)", "2*a*x + b"), ("diff(rate*x, x)", "rate"),
                   ("integrate(tax*x, (x, 0, 2))", "2*tax"), ("solve(rate*3 - 12, rate)", None),
                   ("summation(k*c2, (k, 1, 3))", "6*c2"), ("diff(y**2, x)", "0")):
    r = ev(expr)
    check(f"{expr} still works", r.get("ok") is True and want in (None, r["expression"]), f"-> {r}")
for expr, var, name in (("ax_1 = 4", "x_1", "'ax_1'"), ("v = v_0 + at_1", "t_1", "'at_1'"),
                        ("MU = 6", "U", "'MU'"), ("alpha = 4", "a", "'alpha'"),
                        ("rates = 4", "rate", "'rates'")):
    for op, r in (("solve", server.symbolic(op="solve", expr=expr, var=var)),
                  ("solve_linear", server.symbolic(op="solve_linear", system=expr, variables=var))):
        check(f"{op} {expr} for {var} is refused", refused(r, name), f"-> {r}")
for expr, name in (("MU + 1", "MU"), ("PI*2", "PI"), ("xI + 1", "xI"), ("at_1 + 1", "at_1")):
    r = ev(expr)
    check(f"{expr}: the name is disclosed", r.get("ok") is True and name in r.get("note", ""), f"-> {r}")
r = ev("ax_1 + a + x_1")
check("a name made of others in the request is refused", refused(r, "a*x_1"), f"-> {r}")

# ═══ small ones ═══════════════════════════════════════════════════════════
for expr in ("2×3", "x−1", "x ≤ 2", "√x"):
    r = ev(expr)
    check(f"{expr} is refused, and not as a power", r.get("code") == "validation"
          and "write a power" not in r["error"], f"-> {r}")
check("an alias before a line break is still the function",
      ev("(log10\n(100))").get("simplified") == "2", f"-> {ev('(log10' + chr(10) + '(100))')}")
r = server.symbolic(op="solve", expr="abs(x) = 3", var="x")
check("an equation SymPy cannot solve is not a defect in codecalc",
      r.get("ok") is False and r.get("code") == "validation", f"-> {r}")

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
for expr, word in (("f(x)", "f*(...)"), ("G(x)", "'G'"), ("mu(x+1)", "'mu'"), ("π(1+r)", "'π'"),
                   ("C(n, k)", "'C'"),
                   ("y(x)", "'y'"), ("u(t) + 1", "'u'"), ("diff(y(x), x)", "'y'"), ("k()", "'k'"), ("p^k(1-p)", "'k'"),
                   ("log10^2(x)", "log10(...)"), ("abs**2(x)", "abs(...)"),
                   ("abs**2 x", "abs(...)"), ("round^2(x)", "round"),
                   ("2x3yz", "'x3yz'"), ("2ab3c", "'ab3c'"), ("rate (x+1)", "'rate'"), ("x(x, 1)", "'x'"),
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

# ═══ review of #443 ═══════════════════════════════════════════════════════
r = server.symbolic(op="solve", expr="x3y + 1 = 3", var="x3y")
check("the variable asked for is a name, also with a digit inside",
      r.get("solutions") == ["2"], f"-> {r}")
r = server.symbolic(op="solve", expr="2x3y + 1 = 3", var="x3y")
check("...but not behind a number", refused(r, "x*3*y"), f"-> {r}")
r = ev("limit(x + cost_rate, x, rate)")
check("the point of a limit is not its variable", r.get("simplified") == "cost_rate + rate", f"-> {r}")
r = ev("limit(ax, x, 0)")
check("...and its variable is still looked for", refused(r, "'ax'"), f"-> {r}")
for expr in ("nonlinsolve((ax + 1,), x)", "nonlinsolve((ax + 1, y), (x, y))", "diff(ax*y, y, x)"):
    check(f"{expr} does not lose x", refused(ev(expr), "'ax'"), f"-> {ev(expr)}")
r = logic.evaluate_expression("xy + x + y", xy=10, x=2, y=3)
check("names with a value need no reading", r.get("simplified") == "15", f"-> {r}")
r = logic.evaluate_expression("xy + x + y", x=2, y=3)
check("...the others do", refused(r, "'xy'"), f"-> {r}")
check("a trailing comma after log10's argument", ev("log10(100,)").get("simplified") == "2",
      f"-> {ev('log10(100,)')}")

# ═══ the parts, one by one (THE-1563: what mutants of them survived) ══════
def explicit(expr: str, *alone: str) -> str | None:
    text, reason = safe_expr._make_explicit(expr, None, frozenset(alone))
    return None if reason else text


for expr, want in (("sin x and y", "sin(x) and y"), ("not sin x or y", "not sin(x) or y"),
                   ("sin^2 x", "sin(x)**2 "), ("sin cos", None),
                   ("abs**2 + 1", "abs**2 + 1"), ("abs**(2)*x", "abs**(2)*x"), ("abs**(2)(x)", None),
                   ("abs**(n+1) x", None), ("abs**2 and x", "abs**2 and x"), ("abs**2", "abs**2"),
                   ("degree^2", None), ("x3yz + 1", "x3yz + 1"), ("x + x3yz", "x + x3yz"),
                   ("2 x3yz", "2 x3yz"), ("k(1) + f(x)", None), ("k(1) + m(2)", "k*(1) + m*(2)")):
    got = explicit(expr)
    check(f"written out: {expr!r} -> {want!r}", got == want, f"-> {got!r}")
for word in ("True", "False", "None", "and", "or", "not"):
    check(f"{word} is a word, not a name", safe_expr._is_word(word) and not safe_expr._is_word(word + "x"))
for expr, i, want in (("f(a, b, c)", 1, (3, 7)), ("f((a, b))", 1, (1, 7)), ("f()", 1, (0, 2)),
                      ("(a)(b, c)", 3, (2, 7)), ("f(a", 1, (0, 0))):
    try:
        tokens = safe_expr._significant_tokens(expr)
    except (SyntaxError, tokenize.TokenError):
        continue  # newer tokenizers refuse the open parenthesis themselves
    got = safe_expr._arguments_of(tokens, i)
    check(f"arguments of {expr!r} at {i}", got == want, f"-> {got}")

for expr, want in (
    ("P(1+r) + k(r) + abc + de", ("read as one name each, not as a product of letters: abc, de (write x*y "
     "for a product); read as a product, not as a function call: P(...) as P*(...), k(...) as k*(...)")),
    ("abs(x) + xy", "read as one name each, not as a product of letters: xy (write x*y for a product)"),
    ("sin(x) + sinx + x", "read as one name each, not as a product of letters: sinx (write x*y for a product)"),
):
    check(f"the whole note of {expr}", ev(expr).get("note") == want, f"-> {ev(expr).get('note')}")
for expr, want in (
    ("xy + x + y", "'xy' is read as one name, but x, y also appear on their own: write x*y for the product, or rename it"),
    ("abs^2(x)", "'abs' needs parentheses around its argument: abs(...), or (abs(...))**2"),
    ("abs**2(x)", "'abs' needs parentheses around its argument: abs(...), or (abs(...))**2"),
    ("abs x", "'abs' needs parentheses around its argument: abs(...)"),
    ("N(1-p)", safe_expr._N_IS_A_FUNCTION), ("x²", "'x²' is not a name; write a power as x**2"),
):
    check(f"the whole refusal of {expr}", ev(expr).get("error") == want, f"-> {ev(expr).get('error')}")
# Asked directly: Python 3.11's tokenizer does not take it for a name, so there the parser refuses it.
got = safe_expr._unsupported_character("×")
check("the whole refusal of ×", got == "the character '×' is not supported; use + - * / ** ( ) and names", f"-> {got}")

for expr, ok in (("integrate(ab*x, (x, 0, b))", True), ("series(ab*x, x, 0, b - b + 3)", None),
                 ("diff(ab*x, x, 2)", True), ("diff(ax, (x))", False), ("solve((ax+b, y-1), (x, y))", False),
                 ("solveset(ax+b, x)", False), ("nsolve((ax+b, y-1), (y, x), (0, 0))", False),
                 ("collect(ax*(y+1), x)", False)):
    r = ev(expr)
    lost = "does not appear on its own" in r.get("error", "")
    check(f"{expr}: variable {'found' if ok is not False else 'lost'}", lost is (ok is False)
          and (not ok or r["ok"]), f"-> {r}")
for expr in ("sqrt(factorial(1463))", "cbrt(factorial(1463))"):
    check(f"{expr} keeps the cap for roots", "root has more digits" in ev(expr).get("error", ""), f"-> {ev(expr)}")

# ═══ the screens must not get weaker ══════════════════════════════════════
# An alias becomes the SymPy name BEFORE the tree is built, so every tree-level
# bound sees what it would have seen for that name. The token-level tables are
# read from the caller's own spelling, so no alias may lead to a name in them.
for alias, target in safe_expr._FUNCTION_ALIASES.items():
    check(f"alias {alias} -> {target} bypasses no per-name cap",
          target not in safe_expr._FUNCTION_ARG_CAPS
          and target not in safe_expr._EXTRA_BOUNDED_POSITIONS)
for expr in ("abs(23)**3628800", "2**abs(10**9)", "2**(1 + abs(-10**9))",
             "2**(10**9*sin(pi/2))", "2**exp(log(10**9))", "2**tan(atan(10**9))", "abs(factorial(100000))", "log10(factorial(100000))", "min(9**9**9**9, 1)",
             "ceil(10**100000)", "abs(9**9**9)"):
    started = time.monotonic()
    r = ev(expr)
    took = time.monotonic() - started
    check(f"{expr} still hits the ceiling, promptly", r.get("code") == "resource_exhausted"
          and took < 10, f"-> {took:.2f}s {r}")
for expr, want in (("2**abs(-3)", "8"), ("2**sin(pi/2)", "2"), ("exp(log(5))", "5"),
                   ("1/sin(0)", "zoo"), ("sin(pi/3)**2", "3/4"), ("abs(3+4*I)", "5"), ("abs(x)**2", "Abs(x)**2")):
    check(f"{expr} still evaluates", ev(expr).get("expression") == want, f"-> {ev(expr)}")
for expr in ("abs(__import__)", "abs(x).real", "foo('x')"):
    r = ev(expr)
    check(f"{expr} is still a security refusal", r.get("code") == "permission_denied", f"-> {r}")

print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL ALGEBRA NAME TESTS PASS ===")
sys.exit(1 if FAILS else 0)
