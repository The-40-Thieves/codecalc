"""Differential test: the tree-sitter analyser against the regex heuristic.

The point is not that the two agree — they must NOT agree, because the regex
version is wrong on cases a parser gets right. Each case below states the
correct answer and which implementation produces it, so "replace the analyser"
is backed by evidence rather than by the assertion that parsers are better.

The regex baseline is kept verbatim in `_legacy_*` so the comparison stays
honest as `complexity.py` changes.
"""

from __future__ import annotations

import pathlib
import re
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import parsing

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


# ── the regex heuristic, exactly as complexity.py had it ────────────────────
_LEGACY_LOOP_RE = re.compile(
    r"\b(for|while|foreach|until|loop|repeat)\b"
    r"|\bfor\s*\("
    r"|\.forEach\(|\.map\(|\.filter\(|\.reduce\("
    r"|for\s+\w+\s+in\b"
    r"|for\s+\w+\s*:="
    r"|for\s+\w+\s+of\b"
)


def _legacy_loops(code: str) -> int:
    n = 0
    for raw in code.splitlines():
        if not raw.strip() or raw.strip().startswith(("#", "//", "/*", "*")):
            continue
        if _LEGACY_LOOP_RE.search(raw) and not raw.strip().startswith(("}", ")")):
            n += 1
    return n


def loops(code: str, lang: str = "python3") -> int:
    return parsing.analyse(code, lang).loops


# ── 1. a loop keyword inside a STRING is not a loop ─────────────────────────
CASE = 'msg = "for each item, while you wait"\nprint(msg)\n'
check("string containing 'for'/'while': parser says 0",
      loops(CASE) == 0, f"-> parser {loops(CASE)}, regex {_legacy_loops(CASE)}")
check("  ...and the regex over-counted it",
      _legacy_loops(CASE) > 0, f"-> regex {_legacy_loops(CASE)}")

# ── 2. a loop keyword inside a COMMENT is not a loop ────────────────────────
CASE = "x = 1  # for the record, while testing\ny = 2\n"
check("trailing comment containing 'for': parser says 0",
      loops(CASE) == 0, f"-> parser {loops(CASE)}, regex {_legacy_loops(CASE)}")
check("  ...and the regex over-counted it", _legacy_loops(CASE) > 0)

# ── 3. an identifier that merely CONTAINS a keyword ─────────────────────────
CASE = 'formatted = format(value)\nforest = 3\n'
check("identifiers 'format'/'forest' are not loops", loops(CASE) == 0,
      f"-> parser {loops(CASE)}, regex {_legacy_loops(CASE)}")

# ── 4. a real nested loop is still counted, and nesting depth is right ──────
CASE = "for i in range(n):\n    for j in range(n):\n        pass\n"
f = parsing.analyse(CASE, "python3")
check("real nested loops counted", f.loops == 2, f"-> {f.loops}")
check("nesting depth is 2", f.max_loop_depth == 2, f"-> {f.max_loop_depth}")

# ── 5. a chained pipeline is ONE expression, not three loops ────────────────
CASE = "const out = xs.map(f).filter(g).reduce(h);\n"
check("chained .map/.filter/.reduce is not 3 loops",
      loops(CASE, "node") == 0,
      f"-> parser {loops(CASE, 'node')}, regex {_legacy_loops(CASE)}")
check("  ...and the regex saw a loop there", _legacy_loops(CASE) > 0)

# ── 6. recursion: a real self-call ──────────────────────────────────────────
CASE = "def fact(n):\n    return 1 if n <= 1 else n * fact(n - 1)\n"
f = parsing.analyse(CASE, "python3")
check("direct recursion detected", "fact" in f.recursive_functions, f"-> {f.recursive_functions}")

# ── 7. recursion: a name that only appears in a DOCSTRING is not a call ─────
CASE = 'def fact(n):\n    """calls fact recursively (it does not)"""\n    return n\n'
f = parsing.analyse(CASE, "python3")
check("name in a docstring is not recursion", f.recursive_functions == [],
      f"-> {f.recursive_functions}")

# ── 8. recursion: a DIFFERENT function sharing a prefix ─────────────────────
CASE = "def fact(n):\n    return factorial_helper(n)\n\ndef factorial_helper(n):\n    return n\n"
f = parsing.analyse(CASE, "python3")
check("prefix-sharing callee is not recursion", "fact" not in f.recursive_functions,
      f"-> {f.recursive_functions}")

# ── 9. it works across languages, not just python ──────────────────────────
# EXACT counts, not `>=`. An earlier version of this block used `>=` and passed
# while the analyser reported 3 loops for a 2-loop Rust function — it was
# counting the bare `while` keyword token as well as the `while_expression` that
# contains it. A loose assertion hid an over-count, which is the same failure the
# regex heuristic had.
MULTI = {
    "node": ("for (let i=0;i<n;i++){ for (const x of xs) {} }", 2),
    "go": ("package main\nfunc main(){ for i:=0;i<3;i++ { for range xs {} } }", 2),
    "rust": ("fn main(){ for i in 0..3 { while true {} } }", 2),
    "c": ("int main(){ for(int i=0;i<3;i++){ while(1){} } return 0; }", 2),
}
for lang, (src, want) in MULTI.items():
    got = parsing.analyse(src, lang)
    check(f"{lang}: loops counted EXACTLY", got.loops == want,
          f"-> {got.loops} (want {want}), parsed={got.parsed}")

# ── 10. every registry language has a parser ────────────────────────────────
from codecalc import registry

supported = parsing.supported_languages()
missing = sorted(set(registry.LANGUAGES) - set(supported))
# Report WHY, not just which. `missing ['python3']` was the entire diagnosis
# available when grammars stopped loading on py3.14 in CI, and it is
# indistinguishable from a language this pack genuinely does not ship.
#
# Distinct REASONS rather than one per language: a pack-wide failure produces
# the same error 32 times, and printing it 32 times buries the line that matters.
_reasons = sorted({
    (parsing.grammar_error(parsing.grammar_name(m)) or "no grammar in this pack")[:160]
    for m in missing
})
check("every registry language has a grammar", not missing,
      f"-> missing {len(missing)}: {missing[:6]}"
      + (f" — {len(_reasons)} distinct reason(s): {_reasons[:2]}" if _reasons else ""))

# ── 10b. FLOOR: is the parser alive at all? ─────────────────────────────────
#
# Half this file passes VACUOUSLY when tree-sitter is absent. Every case of the
# form "the regex over-counts here and the parser correctly says 0" is also
# satisfied by a parser that says 0 about everything, so a total outage presents
# as a partial pass — five scattered failures among a dozen PASSes, with nothing
# saying "the analyser is not running at all".
#
# That is exactly what looked like in CI. This is the existence floor
# the gate scripts already carry, applied to the differential: if the parser
# cannot count the loops in a nested loop, nothing above measured a parser, and
# the file should SAY so rather than leave a reader to infer it from which
# assertions happened to fail.
_alive = parsing.analyse("for i in range(3):\n    for j in range(3):\n        pass\n", "python3")
check("FLOOR: the parser is actually running — everything above is vacuous if not",
      _alive.parsed and _alive.loops > 0,
      f"-> parsed={_alive.parsed} loops={_alive.loops} "
      f"reason={_alive.reason or '(none)'} "
      # The underlying exception, which `reason` summarises away. This is the
      # line needed and did not have.
      f"| grammar_error={parsing.grammar_error('python') or '(none)'}")

# ── 11. an unknown language degrades honestly ───────────────────────────────
f = parsing.analyse("x", "notalanguage")
check("unknown language: parsed=False with a reason",
      f.parsed is False and bool(f.reason), f"-> {f.reason}")

# ── 12. broken source is reported, not crashed on ───────────────────────────
f = parsing.analyse("def f(:\n  ???", "python3")
check("syntactically broken source sets has_error", f.parsed and f.has_error,
      f"-> parsed={f.parsed} has_error={f.has_error}")

# ── 13. a deeply nested tree is refused, not a RecursionError (GH #324) ─────
# `analyse`'s own docstring promises "Never raises" — the post-parse `walk`
# used to be plain unguarded recursion with no depth cap, so this exact input
# raised an uncaught RecursionError straight out of the MCP tool. depth=4000
# is the issue's own repro; depth=10 is its "normal result unaffected" case.
DEEP = "(" * 4000 + "1" + ")" * 4000
try:
    f = parsing.analyse(DEEP, "python3")
    _raised = None
except RecursionError as exc:  # pragma: no cover — the bug this file guards
    f = None
    _raised = exc
check("depth-4000 parens: analyse() does not raise", _raised is None, f"-> raised {_raised!r}")
check("depth-4000 parens: parsed=False, too_deep=True, with a reason",
      f is not None and f.parsed is False and f.too_deep is True and bool(f.reason),
      f"-> {f}")

SHALLOW = "(" * 10 + "1" + ")" * 10
f = parsing.analyse(SHALLOW, "python3")
check("depth-10 parens: still parses normally (unaffected by the cap)",
      f.parsed is True and f.too_deep is False, f"-> {f}")

# The tool-facing shape: complexity.analyze()/server.analyze_complexity() turn
# `too_deep` into a coded refusal rather than an internal error OR a silent
# regex-fallback guess over adversarial input (unlike every other parsed=False
# reason, which still falls back to the regex heuristic below, unchanged).
from codecalc import complexity, errors, server

try:
    cx = complexity.analyze(DEEP, "python3")
    tool = server.analyze_complexity(DEEP, "python3")
    _cx_raised = None
except RecursionError as exc:  # pragma: no cover — the bug this file guards
    cx = tool = None
    _cx_raised = exc
check("analyze_complexity: depth-4000 parens does not raise",
      _cx_raised is None, f"-> raised {_cx_raised!r}")
check("analyze_complexity: depth-4000 parens is a coded refusal, not ok",
      tool is not None and tool.get("ok") is False
      and tool.get("code") == errors.RESOURCE_EXHAUSTED and bool(tool.get("remedy")),
      f"-> {tool}")
check("complexity.analyze agrees with the tool wrapper",
      cx is not None and cx.get("ok") is False and cx.get("code") == errors.RESOURCE_EXHAUSTED,
      f"-> {cx}")

# A normal program is unaffected: same facts, same estimate, as before the cap.
NORMAL = "for i in range(n):\n    for j in range(n):\n        pass\n"
f = parsing.analyse(NORMAL, "python3")
check("normal program: parsing facts unaffected by the depth cap",
      f.parsed is True and f.too_deep is False and f.loops == 2 and f.max_loop_depth == 2,
      f"-> {f}")
normal_result = complexity.analyze(NORMAL, "python3")
check("normal program: analyze_complexity unaffected by the depth cap",
      normal_result.get("ok") is True and normal_result.get("estimate") == "O(n^2)",
      f"-> {normal_result}")

# ── 14. GH #395 fallback regex accuracy (no-grammar / unparsed path) ────────
for _lbl, _src, _want in (
    ("string literal keywords", 'msg = "for each item, while you wait"\nprint(msg)\n', (0, 0)),
    ("trailing comment keywords", "x = 1  # for the record, while testing\ny = 2\n", (0, 0)),
    ("identifier loop = 5 / format / inform", "loop = 5\nformatted = format(value)\ninform(x)\n", (0, 0)),
    ("chained .map/.filter/.reduce", "const out = xs.map(f).filter(g).reduce(h);\n", (1, 1)),
    ("single-line brace nesting", "for(a){for(b){}}\n", (2, 2)),
    ("same-indent brace nesting", "for (int i=0; i<n; i++) {\nfor (int j=0; j<n; j++) {\n}\n}\n", (2, 2)),
    ("bare map() / reduce()", "res = list(map(f, data))\n", (1, 1)),
    ("nested comprehension on one line", "pairs = [[y for y in r] for r in m]\n", (2, 2)),
):
    _got = complexity._count_loops(_src)
    check(f"GH #395 fallback loops ({_lbl}): {_got} == {_want}", _got == _want, f"-> {_got}")

for _lbl, _src, _want_rec in (
    ("docstring self-mention", 'def fact(n):\n    """e.g. fact(n)"""\n    return n\n', False),
    ("mutual recursion", "def is_even(n):\n    return True if n == 0 else is_odd(n - 1)\ndef is_odd(n):\n    return False if n == 0 else is_even(n - 1)\n", True),
    ("lambda self-call", "g = lambda n: 1 if n <= 1 else n * g(n - 1)\n", True),
):
    _rec, _fn = complexity._detect_recursion(_src)
    check(f"GH #395 fallback recursion ({_lbl}): {_rec} == {_want_rec}",
          _rec is _want_rec, f"-> rec={_rec} fn={_fn!r}")

_fb = complexity.analyze("const out = xs.map(f).filter(g).reduce(h);\n", "unknown-lang")
check("GH #395 fallback via analyze(unknown-lang): chained pipeline is O(n) / 1 loop",
      _fb.get("ok") is True and _fb.get("analysis") == "regex-fallback"
      and _fb.get("loops") == 1 and _fb.get("method") == "static-estimate",
      f"-> {_fb}")

# ── 15. loops one AFTER another are linear, not constant (THE-2134) ─────────
# The estimate handled exactly one loop at depth 1, so two or more in a row fell
# through to O(1) "no loops" in the same result that reported `loops: 2`.
# "nolang" has no grammar, which drives the regex fallback through analyze().
_PY_TWO = "for i in a:\n    pass\nfor j in a:\n    pass\n"
_LINEAR = "O(n) — with sort: O(n log n)"
for _lbl, _lang, _src, _loops in (
    ("python two", "python3", _PY_TWO, 2),
    ("python three", "python3", _PY_TWO + "while x:\n    x -= 1\n", 3),
    ("python one per function", "python3",
     "def f(a):\n    for i in a:\n        pass\ndef g(a):\n    for i in a:\n        pass\n", 2),
    ("python two beside a sort", "python3", "a.sort()\n" + _PY_TWO, 2),
    ("node two", "node", "for (const x of a) {}\nwhile (y) {}\n", 2),
    ("go two", "go", "package main\nfunc f(){\nfor i:=0;i<n;i++{}\nfor range a {}\n}\n", 2),
    ("rust two", "rust", "fn f(){ for x in a {} while y {} }\n", 2),
    ("c two", "c", "void f(){ for(;i<n;i++){} while(j){} }\n", 2),
    ("fallback python two", "nolang", _PY_TWO, 2),
    ("fallback braces two", "nolang", "for (;i<n;i++) {\n}\nwhile (j) {\n}\n", 2),
):
    _r = complexity.analyze(_src, _lang)
    _how = "regex-fallback" if _lang == "nolang" else "tree-sitter"
    check(f"THE-2134 sequential loops are linear ({_lbl})",
          _r.get("analysis") == _how and _r.get("loops") == _loops
          and _r.get("max_nesting") == 1 and _r.get("estimate") == _LINEAR
          and _r.get("basis") == "1 loop level",
          f"-> {_r.get('analysis')} loops={_r.get('loops')} "
          f"{_r.get('estimate')!r} ({_r.get('basis')!r})")

_r = complexity.analyze(
    "for i in a:\n    for j in a:\n        pass\nfor k in a:\n    pass\n", "python3")
check("THE-2134: a loop after a nested pair leaves O(n^2)",
      _r.get("estimate") == "O(n^2)", f"-> {_r.get('estimate')!r}")

# ── 16. comprehensions, Ruby `for`, Lua `do` blocks (THE-2204) ──────────────
# A comprehension was counted AND its `for` clause inside it, so one was O(n^2);
# dict and set comprehensions were not counted and their clauses are siblings, so
# two were O(n). Ruby's `for` node is plain `for`; Lua's `do ... end` is a block.
def _regex_only(src: str, lang: str) -> dict:
    """analyze() with no grammar for `lang`: the real fallback path."""
    saved = parsing.parser_for
    parsing.parser_for = lambda _language: None
    try:
        return complexity.analyze(src, lang)
    finally:
        parsing.parser_for = saved


_BOTH = ("tree-sitter", "regex-fallback")
_TS = ("tree-sitter",)
#: (label, language, source, loops, depth, which analysers)
_SHAPES = (
    ("list comprehension", "python3", "r = [x for x in a]\n", 1, 1, _BOTH),
    ("generator expression", "python3", "r = sum(x for x in a)\n", 1, 1, _BOTH),
    ("set comprehension", "python3", "r = {x for x in a}\n", 1, 1, _BOTH),
    ("dict comprehension", "python3", "r = {x: 1 for x in a}\n", 1, 1, _BOTH),
    ("comprehension over lines", "python3",
     "r = [\n    x\n    for x in a\n]\n", 1, 1, _BOTH),
    ("list, two for clauses", "python3", "r = [x for x in a for y in b]\n", 2, 2, _BOTH),
    ("set, two for clauses", "python3", "r = {x + y for x in a for y in b}\n", 2, 2, _BOTH),
    ("dict, two for clauses", "python3", "r = {x: y for x in a for y in b}\n", 2, 2, _BOTH),
    ("two for clauses over lines", "python3",
     "r = [\n    x + y\n    for x in a\n    for y in b\n]\n", 2, 2, _BOTH),
    ("two for clauses, filter between", "python3",
     "r = {\n    x + y\n    for x in a\n    if x\n    for y in b\n}\n", 2, 2, _BOTH),
    ("two comprehensions over lines", "python3",
     "f(\n    [x for x in a],\n    [y for y in b],\n)\n", 2, 1, _BOTH),
    ("comprehension in the body", "python3",
     "r = [[y for y in row] for row in m]\n", 2, 2, _BOTH),
    ("comprehension as the iterable", "python3",
     "r = [x for x in [y for y in a]]\n", 2, 1, _BOTH),
    ("comprehension in the filter", "python3",
     "r = [x for x in a if x in [y for y in b]]\n", 2, 2, _BOTH),
    ("comprehension inside a for", "python3",
     "for i in a:\n    r = [x for x in b]\n", 2, 2, _BOTH),
    ("ruby for", "ruby", "for i in a\n  puts i\nend\n", 1, 1, _BOTH),
    ("ruby nested for", "ruby",
     "for i in a\n  for j in a\n    puts j\n  end\nend\n", 2, 2, _BOTH),
    ("lua do block", "lua", "do\n  local x = 1\nend\n", 0, 0, _BOTH),
    ("lua for inside do", "lua",
     "do\n  for i = 1, n do\n    print(i)\n  end\nend\n", 1, 1, _BOTH),
    ("c do-while is still a loop", "c", "void f(){ do { x--; } while (x); }\n", 1, 1, _TS),
    ("ruby while modifier", "ruby", "x += 1 while y\n", 1, 1, _BOTH),
    ("ruby until modifier", "ruby", "x += 1 until y\n", 1, 1, _BOTH),
    ("ruby modifier inside for", "ruby",
     "for i in a\n  x -= 1 while x > 0\nend\n", 2, 2, _BOTH),
    ("ruby trailing if is no loop", "ruby", "x = 1 if y\n", 0, 0, _BOTH),
    ("lua repeat", "lua", "repeat\n  x = x - 1\nuntil x == 0\n", 1, 1, _BOTH),
    ("lua repeat on one line", "lua", "repeat x = x - 1 until x == 0\n", 1, 1, _BOTH),
    ("lua nested repeat", "lua",
     "repeat\n  repeat y = 1 until y\nuntil x\n", 2, 2, _BOTH),
    ("swift do/catch", "swift",
     "do {\n  try f()\n} catch {\n  g()\n}\n", 0, 0, _BOTH),
    ("swift repeat-while is still a loop", "swift",
     "repeat {\n  x -= 1\n} while x > 0\n", 1, 1, _TS),
    # Constant bounds are read as any other loop: the analyser does not evaluate them.
    ("constant bound stays linear", "python3",
     "for i in range(10):\n    pass\n", 1, 1, _BOTH),
)
for _lbl, _lang, _src, _loops, _depth, _which in _SHAPES:
    for _how in _which:
        _r = (complexity.analyze if _how == "tree-sitter" else _regex_only)(_src, _lang)
        _got = (_r.get("analysis"), _r.get("loops"), _r.get("max_nesting"))
        check(f"THE-2204 {_lbl} [{_how}]", _got == (_how, _loops, _depth),
              f"-> {_got} (want loops={_loops} depth={_depth}) {_r.get('estimate')!r}")

# ── 18. the fallback takes any input without failing or stalling ────────────
# It is what answers when no grammar is downloaded, so it gets the same inputs
# the parser does. It recursed once per nested `.map(` and once per function in a
# call chain, and searched every function body for every name.
import time

_N = 3000
_CHAIN = "".join(f"def f{i}():\n    f{i + 1}()\n" for i in range(_N))
_LIMIT = complexity.MAX_FALLBACK_CHARS


def _fill(unit: str) -> str:
    return (unit * (_LIMIT // len(unit) + 1))[:_LIMIT]


_HOSTILE = (
    ("nested .map(", "x" + ".map(" * _N + ")" * _N),
    ("chain of functions", _CHAIN),
    ("cycle of functions", _CHAIN + f"def f{_N}():\n    f0()\n"),
    ("nested .map( at the limit", _fill(".map(")),
    ("defs on one line", _fill("def f(a): ")),
    ("unclosed defs", _fill("def f(\n")),
    ("public at the limit", _fill("public f(")),
    ("open brackets", _fill("(\n")),
    ("continuation lines", "[\n" + _fill("for x in a\n")[:_LIMIT - 2]),
    ("braces and loops", _fill("for(;;){")),
    ("ever deeper indent", "".join(" " * i + "def f():\n" for i in range(600))),
    ("many functions, many calls",
     "".join(f"def g{i}():\n" for i in range(4000)) + "    g0()\n" * 4000),
    ("unterminated comment and strings", _fill("/* ' \" ` # ")),
    ("long whitespace", _fill("for" + " " * 5000)),
)
for _lbl, _src in _HOSTILE:
    _started = time.perf_counter()
    try:
        _r = _regex_only(_src[:_LIMIT], "python3")
        _err = None
    except Exception as exc:
        _r, _err = {}, type(exc).__name__
    _took = time.perf_counter() - _started
    check(f"fallback {_lbl}: answers in time", _err is None and _r.get("ok") is True
          and _took < 3.0, f"-> {_err or _r.get('estimate')} {_took:.2f}s")

_src = "a.forEach(function (r) {\n  f(r);\n});\nb.filter(g);\n"
check("a callback left open on its line keeps its brace: the next loop is not nested",
      complexity._count_loops(_src) == (2, 1), f"-> {complexity._count_loops(_src)}")
for _src, _want in (("const o = xs.map (f).filter (g);", (1, 1)),
                    ("xs.map (x => x.filter (g))", (2, 2)),
                    ("xs\n  .map (f)\n  .filter (g)", (2, 1))):
    check(f"a space before the bracket does not hide the loop: {_src!r}",
          complexity._count_loops(_src) == _want, f"-> {complexity._count_loops(_src)}")
for _lbl, _src, _lang, _want in (
    ("a blank line between two clauses", "r = {x: y\n    for x in a\n\n    for y in b\n}", "python", (2, 2)),
    ("a comment between two clauses", "r = {x: y\n    for x in a\n    # why\n    for y in b\n}", "python", (2, 2)),
    ("an iterable over several lines", "r = {x: y for x in (\n    xs\n)\nfor y in ys}", "python", (2, 2)),
    ("two comprehensions in one list", "r = [\n  [a for a in x],\n  [b for b in y],\n]", "python", (2, 1)),
    ("floor division", "y = [x // 2 for x in xs]", "python", (1, 1)),
    ("a first clause after a closing bracket", "r = {\n    x: (\n        y\n    ) for x in xs\n    for y in ys\n}", "python", (2, 2)),
    ("words inside a shell expansion", "out=${msg//for/while}", "bash", (0, 0)),
    ("a # inside a shell expansion", "n=${#a[@]}; for i in $n; do :; done", "bash", (1, 1)),
    ("a glob", "ls /tmp/*\nfor f in a b; do :; done", "bash", (1, 1)),
    ("a // comment", "// for x\nx = 1", "go", (0, 0)),
    ("a nested Haskell comment", "{- a {- b -} for -} x = 1", "haskell", (0, 0)),
    ("a Lua line comment", "x = 1 -- for i = 1, n do\n", "lua", (0, 0)),
    ("a Lua long comment", "--[==[ for a\nwhile ]] b\n]==]\nfor i = 1, #t do end", "lua", (1, 1)),
    ("Lua's length and floor division are code", "x = #t // 2 for i = 1, n do end", "lua", (1, 1)),
    ("a Haskell comment", "f = 1 -- loop\n{- for\n while -}", "haskell", (0, 0)),
    ("SQL comments", "SELECT 1; -- while\n/* loop */", "sql", (0, 0)),
    ("-- is a decrement elsewhere", "i--; while (i) {}", "c", (1, 1)),
):
    check(f"fallback: {_lbl}", complexity._count_loops(_src, _lang) == _want,
          f"-> {complexity._count_loops(_src, _lang)}")
# ── 19. Bash and Python without a grammar: a scanner, not patterns (THE-2221) ─
# What a `#`, a quote or a `for` means there depends on everything still open.
# (label, source, answer, the parser's answer or None where the parser is wrong)
for _lbl, _src, _want, _ts in (
    ("a loop in an expansion, and one after it",
     "out=${msg#$(for i in a b; do :; done)}; for j in a b; do :; done", (2, 1), None),
    ("# inside a word", "echo word#while", (0, 0), (0, 0)),
    ("a quoted ${, then # after a bracket", "echo '${'; (cd x)# while", (0, 0), (0, 0)),
    ("# after $( ) is no comment", "echo $(x)#a; for i in a; do :; done", (1, 1), (1, 1)),
    ("loop words as arguments", "echo wait for it, while done", (0, 0), (0, 0)),
    ("two loops on one line", "for i in a; do :; done; while x; do :; done", (2, 1), (2, 1)),
    ("nested on one line", "for i in a; do for j in b; do :; done done", (2, 2), (2, 2)),
    ("a loop in a condition", "while $(for i in a; do x; done); do y; done", (2, 2), (2, 2)),
    ("a redirection right after the word", "while<f read x; do until>o y; do :; done; done<g", (2, 2), None),
    ("loops with braces", "for ((i=0;i<3;i++)) { a; }; for ((;;)) { b; }", (2, 1), (2, 1)),
    ("quotes nested in a string", 'echo "$(echo "a # b")"; for i in a; do :; done', (1, 1), (1, 1)),
    ("a loop in a string, as the parser", 'x="$(for i in a; do :; done)"', (0, 0), (0, 0)),
    ("a quoted quote in an expansion", "x=\"${a//'\"'/b}\"; for i in a; do :; done", (1, 1), (1, 1)),
    ("an apostrophe in a default", "x=\"${a:-it's}\"; for i in a; do :; done", (1, 1), None),
    ("a string over lines", "echo 'a\nfor b\nwhile'\n", (0, 0), (0, 0)),
    ("a here-document", "cat <<EOF\nfor it's $(for i in a; do :; done)\nEOF\nuntil x; do :; done",
     (2, 1), (2, 1)),
    ("a quoted here-document", "cat <<'EOF'\nwhile $( \" ` for\nEOF\nfor i in a; do :; done",
     (1, 1), (1, 1)),
    ("two here-documents", "cat <<'A' <<-B\nfor\nA\n\twhile\n\tB\nfor i in a; do :; done", (1, 1), None),
    ("a here-document that starts after $( )", "cat <<E $(x\ny)\nit's\nE\nfor i in a; do :; done",
     (1, 1), None),
    ("a here-document that never ends", "cat <<E\nfor i in a; do :; done", (1, 1), None),
    ("a shift is no here-document", "x=$((1<<2))\nfor i in a; do :; done\n2", (1, 1), (1, 1)),
    ("words of an array", "a=(\nfor\nwhile\n)", (0, 0), (0, 0)),
    ("case patterns", "for i in a; do case $1 in\n done) x;;\n for) y;; esac; done; while x; do :; done",
     (2, 1), (2, 1)),
    ("a substitution as the word of a case",
     "case <(a; while x; do :; done) in (a) for i in a; do :; done;; esac", (2, 1), (2, 1)),
    ("backticks", "a=`for i in a; do echo '#'; done`; select x in a; do :; done", (2, 1), (2, 1)),
    ("commands in $((", "x=$((cd a; for i in b; do :; done); y); while x; do :; done", (2, 1), None),
    ("a comment and a loop after a subshell in $((",
     "x=$((cd a; b)# while\n:\nfor i in b; do :; done); while x; do :; done", (2, 1), None),
    ("two subshells opened as ((", "((cd a; for i in b; do :; done)\n:)\nwhile x; do :; done", (2, 1), None),
    ("a function in a loop", "for i in a; do function f { while y; do :; done; }; done", (2, 2), (2, 2)),
    ("a here-document in a substitution on the line of another",
     "cat <<OUT $(cat <<'IN'\nwhile fake; do :; done\nIN\n)\nouter\nOUT\n", (0, 0), None),
    ("a delimiter with $", "cat <<$END\nwhile fake; do :; done\n$END\n", (0, 0), None),
    ("a delimiter with a quote in it", "cat <<'A\"B'\nwhile fake; do :; done\nA\"B\n", (0, 0), None),
    ("a delimiter in $' '", "cat <<$'E'\nwhile fake; do :; done\nE\n", (0, 0), None),
    ("a delimiter over two lines", "cat <<EOF\nEO\\\nF\nwhile x; do :; done\nEOF\n", (1, 1), None),
    ("no such joining when quoted", "cat <<'EOF'\nEO\\\nF\nwhile x\nEOF\nwhile x; do :; done", (1, 1), None),
    ("time with options", "time -p while x; do :; done; time -p -- while y; do :; done", (2, 1), None),
    ("a named coproc", "coproc worker { while x; do :; done; }; coproc w while y; do :; done", (2, 1), None),
    ("a coproc of a loop", "coproc while x; do :; done", (1, 1), None),
    ("a loop first in $((", "x=$((while x; do :; done); :)", (1, 1), None),
    ("a loop that reads a file first in $((", "x=$((while<f read y; do :; done); :)", (1, 1), None),
    ("a command first in $((", "x=$((cd a && while x; do :; done); :)", (1, 1), None),
    ("a sum of loop words", "((x = while + done, for << 2)); while x; do :; done", (1, 1), None),
    ("a negated sum", "(( ! x )) && while x; do :; done", (1, 1), None),
    ("a word over two lines", "whi\\\nle x; do :; do\\\nne; while y; do :; done", (2, 1), None),
    ("a longer word over two lines", "while\\\nver\n", (0, 0), (0, 0)),
    ("words in [[ ]]", "[[ x && while ]]\nfor i in a; do :; done", (1, 1), None),
    ("brackets in [[ ]]", "[[ a =~ (b|while) && ( c || for ) ]] && for i in a; do :; done", (1, 1), None),
    ("[[ ]] before do", "while [[ a ]] do for i in b; do :; done; done", (2, 2), None),
    ("]] straight after a group", "[[ ( x )]] && while a; do :; done; [[ (a && (b))]] && while c; do :; done",
     (2, 1), None),
    ("words in nested groups", "[[ ((a) && while) || (b && (for)) ]]; while c; do :; done", (1, 1), None),
    ("an escape that goes on with a word", "whi\\\nle\\x\nfor i in a; do :; done", (1, 1), None),
    ("a here-document after a comment that ends in a backslash",
     "cat <<EOF # \\\nEOF\nwhile x; do :; done\nEOF\n", (1, 1), None),
    ("the same with a split delimiter", "cat <<-EOF # \\\n\tEO\\\nF\nwhile x; do :; done\nEOF\n", (1, 1), None),
    ("the same with text first", "cat <<EOF # \\\nwhile\nEOF\nwhile x; do :; done\n", (1, 1), None),
    ("for without in", "for x do while y; do :; done; done", (2, 2), None),
    ("a case with no patterns", "case $x in esac; while y; do :; done", (1, 1), None),
    ("esac as a pattern", "case x in a|esac) for i in a; do :; done;; esac; while y; do :; done", (2, 1), None),
    ("a subshell in <( )", "cat <((a); while x; do :; done); while y; do :; done", (2, 1), None),
    ("CRLF", "for i in a\r\ndo\r\n  :\r\ndone\r\nwhile x; do :; done\r\n", (2, 1), None),
):
    _r = _regex_only(_src, "bash")
    check(f"THE-2221 bash: {_lbl}", (_r["loops"], _r["max_nesting"]) == _want,
          f"-> {_r['loops'], _r['max_nesting']}")
    if _ts:
        _f = parsing.analyse(_src, "bash")
        check(f"THE-2221 bash: {_lbl} [tree-sitter]", (_f.loops, _f.max_loop_depth) == _ts,
              f"-> {_f.loops, _f.max_loop_depth}")
for _lbl, _src, _want in (
    ("later clauses after a bracket",
     "r = {x: y for x in xs for y in (\n    ys\n) for z in zs\nfor w in ws}", (4, 4)),
    ("a third clause", "r = [x\n  for x in (\n    xs\n  )\n  for y in ys\n  for z in zs]", (3, 3)),
    ("two comprehensions on one line", "f([x for x in a], [y for y in b])", (2, 1)),
    ("a comprehension as an iterable", "for i in [x for x in a]:\n    pass", (2, 2)),
    ("a loop in the else of a loop",
     "for i in a:\n    pass\nelse:\n    while b:\n        pass\nwhile c:\n    pass", (3, 2)),
    ("loop words that are names", "loop = repeat(until, xs.map(f))", (0, 0)),
    ("a comprehension in a filter", "r = [x for x in xs if x in [y for y in ys]]", (2, 2)),
    ("in inside a target and an element", "r = [a in b for x[c in d] in [y for y in ys]]", (2, 1)),
    ("Mojo's words as names", "r = [\n    fn\n    for x in xs\n    for y in (\n        struct\n    )\n]", (2, 2)),
    ("strings", "x = 'for\'\ny = \"\"\"\nwhile \\\"\"\" for\n\"\"\"\nz = f'{x} for y in z'", (0, 0)),
    ("siblings after a nested pair",
     "for i in a:\n    while b:\n        pass\nasync def f():\n    async for c in d:\n        pass", (3, 2)),
):
    _f = parsing.analyse(_src, "python3")
    # The last line makes the same source one that `ast` refuses.
    for _how, _s in (("parses", _src), ("does not parse", _src + "\nx = = 1\n")):
        _r = _regex_only(_s, "python3")
        check(f"THE-2221 python: {_lbl} [{_how}]",
              (_r["loops"], _r["max_nesting"]) == _want == (_f.loops, _f.max_loop_depth),
              f"-> {_r['loops'], _r['max_nesting']}, parser {_f.loops, _f.max_loop_depth}")
_src = "x = f(\ndef g():\n    for i in a:\n        pass\n    for j in a:\n        pass\n"
check("THE-2221 python: a bracket left open ends at the next statement",
      complexity._count_loops(_src, "python") == (2, 1), f"-> {complexity._count_loops(_src, 'python')}")
for _lbl, _src, _want in (
    ("repeat", "repeat 3 { echo hi; }\n", (1, 1)),
    ("foreach", "foreach x (a b)\n  echo \"$x\"\nend\n", (1, 1)),
    ("while with braces", "while (x) { y }\nfor x (a b) { z }\n", (2, 1)),
    ("a # in an expansion", "n=${#a}; for i in $n; do :; done", (1, 1)),
):
    _r = _regex_only(_src, "zsh")
    check(f"THE-2221 zsh keeps its loops: {_lbl}", (_r["loops"], _r["max_nesting"]) == _want
          and _r["grammar"] == "bash", f"-> {_r['loops'], _r['max_nesting']}")
_src = "x = f(\n{} g():\n    for i in a:\n        pass\n    for j in a:\n        pass\n"
check("THE-2221 fn starts a statement in Mojo only",
      complexity._count_loops(_src.format("fn"), "mojo") == (2, 1)
      and complexity._count_loops("[\nfn\nfor x in y\nfor z in w\n](", "python") == (2, 2))
check("THE-2221 bash: brackets are no call, so no recursion is guessed",
      _regex_only("function f() { x; }\nfunction g() { f() { y; }; }\nfunction f() { g() { z; }; }",
                  "bash")["recursion"] is False)
_slow, _raised = (0.0, "", ""), []
for _unit in ("$(", "${", "$((", "(", "`", '"', "'", '"$(', '"${x#', "${a[", "<<A ", "<<A\n", "$(<<A\n",
              "case x in a) ", "for x in ", "while ", "} ", "a=(", "\\", "#", "[", '"""\\"', "'''a'",
              "[x for x in ", "(\nfor ", "f'{", "time -p ", "coproc w { ", "[[ x && ", "((a b", "$((a b; ",
              "<<$A ", "<<A $(cat <<A\n", "A\\\n", "<<A\nx\\\n", "for x do ", "case x in ", "1+", "a.", "not ", "\0", "\ud800", "\n"):
    for _lang in ("bash", "python"):
        for _tail in ("", ")", "A\n"):
            _half = _fill(_unit)[:_LIMIT // 2]
            _src = _half + (_tail * (_LIMIT // 2 // len(_tail)) if _tail else _half)
            _started = time.perf_counter()
            try:
                complexity._count_loops(_src, _lang)
            except Exception as exc:
                _raised.append((_lang, _unit, _tail, type(exc).__name__))
            _slow = max(_slow, (time.perf_counter() - _started, _lang, _unit + _tail))
check("THE-2221 hostile sources at the size limit: nothing raises", not _raised, f"-> {_raised[:5]}")
check("THE-2221 ...and none takes long", _slow[0] < 3.0, f"-> {_slow}")

check("a name at the end of a body and a bracket below it are no recursive call",
      complexity._detect_recursion("def f():\n    return f\n(1)\n") == (False, "")
      and complexity._detect_recursion("def f():\n    return f\\\n    (1)\n")[0] is False
      and complexity._detect_recursion("def f():\n    return f(1)\n") == (True, "f"))
check("recursion is found where lines end in a bare CR",
      complexity._detect_recursion("let a = x => x;\rlet r = x => r(x);", "javascript") == (True, "r"))
_f = parsing.analyse("[None for a[sum(j for j in xs)] in ys]", "python3")
check("a comprehension inside another's target nests",
      not _f.parsed or (_f.loops, _f.max_loop_depth) == (2, 2), f"-> {_f}")
check("the prefetch command can be pasted: quoted only where it must be",
      parsing._prefetch_hint(r"C:\py\python.exe", True) == r"`C:\py\python.exe -m codecalc.prefetch`"
      and "PowerShell" in parsing._prefetch_hint(r"C:\a b\python.exe", True)
      and parsing._prefetch_hint(r"C:\R&D\python.exe", True).startswith(r'`"C:\R&D')
      and parsing._prefetch_hint("/a b/python", False) == "`'/a b/python' -m codecalc.prefetch`")
check("fallback finds the cycle through every function",
      _regex_only(_CHAIN + f"def f{_N}():\n    f0()\n", "python3")["recursion"] is True)
check("...and none in the chain without it",
      _regex_only(_CHAIN, "python3")["recursion"] is False)
_r = _regex_only("x = 1\n" * _LIMIT, "python3")
check("fallback over its size limit: a coded refusal that says why",
      _r.get("ok") is False and _r.get("code") == errors.RESOURCE_EXHAUSTED
      and str(_LIMIT) in str(_r) and "tree-sitter grammar" in str(_r),
      f"-> {str(_r)[:300]}")

# ── 17. an empty grammar cache opens no connection (THE-2206) ───────────────
# `get_language`/`parser` DOWNLOAD a grammar that is not cached, so the first
# analysis of a language reached the network. Run in a child with an empty cache
# and the pack's manifest URL pointed at a listener here: any download attempt,
# on any OS, arrives there and nowhere else.
_CHILD = r'''
import json, os, pathlib, shutil, socket, sys, threading
import tree_sitter_language_pack as pack_module

warm_dir = pathlib.Path(sys.argv[2])
server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen(64)
hits = []

def serve():
    while True:
        conn, _ = server.accept()
        hits.append(1)
        conn.close()

threading.Thread(target=serve, daemon=True).start()
os.environ["TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL"] = (
    f"http://127.0.0.1:{server.getsockname()[1]}/parsers.json")
os.environ["TREE_SITTER_LANGUAGE_PACK_CACHE_DIR"] = sys.argv[1]
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1"

from codecalc import complexity, parsing, prefetch, registry

SOURCE = "for i in a:\\n    pass\\n"
results = {lang: complexity.analyze(SOURCE, lang) for lang in registry.LANGUAGES}
out = {
    "analysis": sorted({r["analysis"] for r in results.values()}),
    "notes": results["python3"]["notes"],
    "supported": parsing.supported_languages(),
    "hits_analysis": len(hits),
}
prefetch.ATTEMPTS = 1
sys.stdout, real = sys.stderr, sys.stdout
prefetch.main([])
sys.stdout = real
out["hits_prefetch"] = len(hits) - out["hits_analysis"]
# A grammar that arrives later is used without restarting the process.
cache = pathlib.Path(pack_module.Pack.default().cache_dir())
cache.mkdir(parents=True, exist_ok=True)
# The pack refuses a cache directory that others can write (a umask of 002).
for d in (cache, *cache.parents):
    if d.is_relative_to(pathlib.Path(sys.argv[1]).resolve()) or d.is_relative_to(sys.argv[1]):
        d.chmod(0o700)
for f in warm_dir.glob("*tree_sitter_python*"):
    shutil.copy(f, cache / f.name)
out["after_warm"] = complexity.analyze(SOURCE, "python3")["analysis"]
print(json.dumps(out))
'''
import json
import os
import subprocess
import tempfile

import tree_sitter_language_pack

_warm = str(tree_sitter_language_pack.Pack.default().cache_dir())
with tempfile.TemporaryDirectory() as _empty:
    _proc = subprocess.run(
        [sys.executable, "-c", _CHILD, _empty, _warm], capture_output=True, text=True,
        cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, timeout=240,
        # Windows cannot delete a grammar the child still has loaded, so the
        # child has exited before the directory is removed.
    )
try:
    _o = json.loads(_proc.stdout.strip().splitlines()[-1])
except (IndexError, ValueError):
    _o = {}
    check("THE-2206 child ran", False, f"-> rc={_proc.returncode} {_proc.stderr[-800:]!r}")
check("THE-2206 empty cache: analysing every language opens no connection",
      _o.get("hits_analysis") == 0, f"-> {_o.get('hits_analysis')}")
check("THE-2206 empty cache: the regex analyser answers, and is named",
      _o.get("analysis") == ["regex-fallback"] and _o.get("supported") == [],
      f"-> {_o.get('analysis')} supported={_o.get('supported')}")
check("THE-2206 ...and the result says why and which command gets the parser",
      any("not downloaded" in n and sys.executable in n and "-m codecalc.prefetch" in n
          for n in _o.get("notes", [])),
      f"-> {_o.get('notes')}")
check("THE-2206 prefetch is still what downloads (and the listener would see it)",
      _o.get("hits_prefetch", 0) > 0, f"-> {_o.get('hits_prefetch')}")
check("THE-2206 a grammar cached later is used without a restart",
      _o.get("after_warm") == "tree-sitter", f"-> {_o.get('after_warm')}")

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else
      "\n=== TREE-SITTER BEATS THE REGEX ON EVERY DIVERGENT CASE ===")
sys.exit(1 if FAILS else 0)
