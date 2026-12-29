"""verify_function (codecalc/function_check.py): one function, two languages,
typed results.

Runs real Python and Node programs through the executor. The last section
replaces the executor with canned results, for the ones a real program cannot
produce on demand (a runtime that is missing, an unreadable output).
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import executor
from codecalc import function_check as fc
from codecalc.function_check import FunctionSpec, build_program, verify_function
from codecalc.values import FloatRule, decode, encode

#: What a program's own marker looks like.
MARKER = re.compile(r"codecalc-[0-9a-f]{32}")

FAILS = []
COUNT = [0]


# Names below hold characters a Windows code page cannot print.
sys.stdout.reconfigure(errors="backslashreplace")


def check(name, cond, detail=""):
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


if shutil.which("node") is None and executor._resolve_argv0("node") is None:
    print("SKIP: no node runtime, and every check here compares Python with Node")
    sys.exit(0)
print(f"backend: {executor.backend()}")


def py(body, params=("float", "float"), returns="float", args="a, b"):
    return FunctionSpec("python3", f"def f({args}):\n    {body}", "f", tuple(params), returns)


def js(body, params=("float", "float"), returns="float", args="a, b"):
    return FunctionSpec("node", f"function f({args}) {{ {body} }}", "f", tuple(params), returns)


def pair(py_body, js_body, params, returns, args="a"):
    return py(py_body, params, returns, args), js(js_body, params, returns, args)


def outcomes(result):
    return [c["outcome"] for c in result["cases"]]


def show(result):
    return json.dumps({"reason": result["reason"], "cases": result["cases"]})[:600]


def verdict(name, result, expected, **fields):
    """Check every case outcome, and any top-level field given."""
    ok = outcomes(result) == expected and all(result[k] == v for k, v in fields.items())
    check(name, ok, "" if ok else f"-> {show(result)}")


# ---------------------------------------------------------------- the brief's checks

PY = FunctionSpec("python3", "def f(a, b):\n    return a + b", "f", ("float", "float"), "float")
JS = FunctionSpec("node", "function f(a, b) { return a + b }", "f", ("float", "float"), "float")
CASES = [[0.1, 0.2], [-0.0, -0.0], [float("inf"), 1.0], [float("nan"), 1.0]]
PY_LEN, JS_EXIT_ON_BOOM = pair("return len(a)", 'if (a === "boom") process.exit(0); return a.length', ("str",), "int")
PY_INC, JS_INC = pair("return a + 1", "return a + 1", ("int",), "int")
PY_DIV, JS_DIV_THROWS_KIND = pair(
    "return a // b",
    'if (b === 0) throw Object.assign(new Error("no"), { codecalcKind: "zero_division" }); return Math.floor(a / b)',
    ("int", "int"),
    "int",
    "a, b",
)
PY_ECHO, JS_ECHO = pair("return a", "return a", ("str",), "str")

r = verify_function(PY, JS, CASES)
check("a right port passes", r["matched"] == 4 and r["passed"] is True, show(r))
check("a wrong port fails", verify_function(PY, js("return a - b"), CASES)["passed"] is False)
check("right text, wrong type fails", verify_function(PY, js("return String(a + b)"), CASES)["passed"] is False)
check("printing does not change the verdict", verify_function(PY, js("console.log(1); return a + b"), CASES)["passed"])
verdict(
    "one crash does not hide the others",
    verify_function(PY_LEN, JS_EXIT_ON_BOOM, [["a"], ["boom"], ["ccc"]]),
    ["match", "mismatch", "match"],
    passed=False,
)
r = verify_function(PY_INC, JS_INC, [[2**53 + 1]])
check("an integer too big for Node is inconclusive", outcomes(r) == ["inconclusive"] and not r["passed"], show(r))
r = verify_function(PY_DIV, JS_DIV_THROWS_KIND, [[1, 0]])
check("the same kind of error matches", r["matched"] == 1, show(r))
check(
    "the float rule is in the result",
    verify_function(PY, JS, CASES, float_rule=FloatRule(2))["float_rule"] == {"ulps": 2},
)
check("text survives", verify_function(PY_ECHO, JS_ECHO, [['é\x00\u2028"\\$`']])["passed"])

# ---------------------------------------------------------------- the result shape

r = verify_function(PY, JS, [[1.0, 2.0]])
check(
    "the result has exactly the documented fields",
    set(r)
    == {
        "ok", "passed", "reason", "matched", "mismatched", "inconclusive", "total", "output_truncated",
        "float_rule", "cases",
    },
    str(sorted(r)),
)  # fmt: skip
check(
    "a case has exactly the documented fields",
    r["cases"]
    == [
        {
            "index": 0,
            "input": encode([1.0, 2.0]),
            "outcome": "match",
            "reason": "",
            "source": encode(3.0),
            "target": encode(3.0),
        }
    ],
    str(r["cases"]),
)
check("a pass has no reason", r["reason"] is None and r["ok"] is True)
r = verify_function(PY, JS, [])
check("no cases is not a pass", r["ok"] is True and r["passed"] is False and r["total"] == 0 and r["reason"])
check(
    "the float rule is applied",
    not verify_function(PY, js("return a + b + Number.EPSILON / 2"), [[0.1, 0.2]])["passed"]
    and verify_function(PY, js("return a + b + Number.EPSILON / 4"), [[0.1, 0.2]], float_rule=FloatRule(4))["passed"],
)
check("either language can be the source", verify_function(JS, PY, CASES)["matched"] == 4)
check(
    "a language alias works", verify_function(PY, FunctionSpec("js", JS.code, "f", JS.params, "float"), CASES)["passed"]
)

# ---------------------------------------------------------------- every type, there and back

ECHO_CASES = {
    "int": [0, -1, 2**53 - 1, -(2**53) + 1],
    "float": [0.0, -0.0, 1.0, 5e-324, 1.7976931348623157e308, float("-inf"), float("nan"), 1e16, 1e-7],
    "bool": [True, False],
    "null": [None],
    "bytes": [b"", b"\x00\xff'\"\\"],
    "str?": [None, "", "x"],
    "list[int?]": [[], [1, None]],
    "list[list[float]]": [[[1.0], []]],
    "map[str,int]": [{}, {"b": 1, "a": 2, "__proto__": 3, "10": 4, "2": 5}],
    "map[int, list[str]]": [{10: ["a"], 2: [], -1: ["b"]}],
    "map[bool,null]": [{True: None, False: None}],
    "map[float,bytes]?": [None, {0.0: b"a", 1.5: b"b"}],
}
for kind, values in ECHO_CASES.items():
    r = verify_function(*pair("return a", "return a", (kind,), kind), [[v] for v in values])
    ok = r["matched"] == len(values) and all(c["target"] == encode(v) for c, v in zip(r["cases"], values, strict=True))
    check(f"{kind} survives both ways", ok, "" if ok else show(r))
verdict(
    "a plain object is a map when the keys are text",
    verify_function(*pair("return {'b': 1, 'a': 2}", "return { b: 1, a: 2 }", (), "map[str,int]", ""), [[]]),
    ["match"],
)
verdict(
    "a plain object is not a map with integer keys",
    verify_function(*pair("return {1: 1}", "return { 1: 1 }", (), "map[int,int]", ""), [[]]),
    ["mismatch"],
)
verdict(
    "undefined is null only where null is allowed",
    verify_function(*pair("return None", "return undefined", (), "int?", ""), [[]]),
    ["match"],
)
verdict(
    "undefined for an int fails",
    verify_function(*pair("return 0", "return undefined", (), "int", ""), [[]]),
    ["mismatch"],
)
verdict(
    "a fraction from an int function fails",
    verify_function(*pair("return a // 2", "return a / 2", ("int",), "int"), [[4], [5]]),
    ["match", "mismatch"],
)
verdict(
    "a whole number from a Python float function is that float",
    verify_function(py("return 0"), js("return 0"), [[1.0, 1.0]]),
    ["match"],
)
nested_float = "map[float,list[float?]]"
r = verify_function(
    *pair("return {1: [2, None, 3.5]}", "return new Map([[1, [2, null, 3.5]]])", (), nested_float, ""), [[]]
)
verdict("...at every nested place", r, ["match"])
check("...and only there", r["cases"][0]["source"] == encode({1.0: [2.0, None, 3.5]}), show(r))
for body, text in (
    ("return 2**53 + 1", "no float holds this integer exactly"),
    ("return 10**400", "no float holds this integer exactly"),
    ("return True", "a value of type bool is not float"),
):
    r = verify_function(js("return 1", (), "float", ""), py(body, (), "float", ""), [[]])
    check(f"the reason for {body} as a float", text in r["cases"][0]["reason"], r["cases"][0]["reason"])
r = verify_function(py("return 5.0", (), "float", ""), js("return 5n", (), "float", ""), [[]])
check("...but a BigInt that a float does hold", "a value of type int is not float" in r["cases"][0]["reason"], show(r))
verdict("...on the target side too", verify_function(js("return 0"), py("return 0"), [[1.0, 1.0]]), ["match"])
for body, declared in (
    ("return 2**53 + 1", "float"),
    ("return 10**400", "float"),
    ("return True", "float"),
    ("return True", "int"),
    ("return 1.0", "int"),
    ("return None", "int"),
    ("return '1'", "int"),
    ("return [1, 'a']", "list[int]"),
    ("return {'a': 1}", "map[int,int]"),
):
    source = py(body, (), declared, "")
    r = verify_function(source, js("return 1", (), declared, ""), [[]])
    verdict(f"source: {body} declared {declared} is inconclusive", r, ["inconclusive"])
    check("...and the reason says so", "declared" in r["cases"][0]["reason"], r["cases"][0]["reason"])
    good = {"float": "1.5", "int": "1", "list[int]": "[1]", "map[int,int]": "new Map([[1, 1]])"}[declared]
    r = verify_function(js(f"return {good}", (), declared, ""), source, [[]])
    verdict(f"target: {body} declared {declared} is a mismatch", r, ["mismatch"])
for body, declared, py_body, expected in (
    ("return -0", "int", "return 0", "mismatch"),
    ("return -5 * 0", "int", "return 0", "mismatch"),
    ("return 0", "int", "return 0", "match"),
    ("return [1, -0]", "list[int]", "return [1, 0]", "mismatch"),
    ("return -0", "float", "return -0.0", "match"),
    ("return Array(1)", "list[int?]", "return [None]", "mismatch"),
    ("return [, 1]", "list[int?]", "return [None, 1]", "mismatch"),
    ("return [null, 1]", "list[int?]", "return [None, 1]", "match"),
    ("return [undefined]", "list[int?]", "return [None]", "match"),
    ("return Array(1)", "list[null]", "return [None]", "mismatch"),
):
    r = verify_function(*pair(py_body, body, (), declared, ""), [[]])
    verdict(f"Node: {body} as {declared} against {py_body}", r, [expected])
r = verify_function(*pair("return 0", "return -0", (), "int", ""), [[]])
check("...the reason names negative zero", "negative zero" in r["cases"][0]["reason"], show(r))
r = verify_function(*pair("return [None]", "return Array(1)", (), "list[int?]", ""), [[]])
check("...the reason names the hole", "missing array element" in r["cases"][0]["reason"], show(r))
verdict(
    "...and negative zero from the source is inconclusive",
    verify_function(js("return -0", (), "int", ""), py("return 0", (), "int", ""), [[]]),
    ["inconclusive"],
)
verdict(
    "a BigInt is an integer",
    verify_function(*pair("return a", "return BigInt(a)", ("int",), "int"), [[5]]),
    ["match"],
)

# ---------------------------------------------------------------- inputs cannot leave their literal

HOSTILE = [
    '"', "'", "\\", '\\"', "\\'", '"""', "'''", "`", "${process.exit(1)}", "{0}", "%s", "$(id)", "\n", "\r\n", "\r",
    "\u2028", "\u2029", "\x00", "</script>", "<!--", "*/", "//", "#", "\\u0022", "\\x22", "\\N{QUOTATION MARK}",
    '");process.exit(1);("', "');import os;os._exit(1);('", "\x1b[0m", "\x7f\x85\xa0", "\ufeff", "\U0001f600",
    '\\\n");process.exit(1)//', "__proto__", "$&$1", "@@CASES@@", "@@CODE@@", "@@MARKER@@",
]  # fmt: skip
HOSTILE.append("".join(HOSTILE))
r = verify_function(PY_ECHO, JS_ECHO, [[s] for s in HOSTILE])
check(
    "hostile text stays inside its literal",
    r["passed"] and all(c["source"] == encode(s) for c, s in zip(r["cases"], HOSTILE, strict=True)),
    f"{r['matched']}/{len(HOSTILE)} {r['reason'] or ''}",
)
nest = pair("return a", "return a", ("map[str,list[str]]",), "map[str,list[str]]")
check("...also as map keys and list items", verify_function(*nest, [[{s: [s] for s in HOSTILE}]])["passed"])
raw = "".join(chr(c) for c in range(256))
bytes_pair = pair("return a", "return a", ("bytes",), "bytes")
check("...and bytes", verify_function(*bytes_pair, [[raw.encode("latin-1")], [raw.encode()]])["matched"] == 2)
for spec in (PY_ECHO, JS_ECHO):
    plain = build_program(spec, [["x"]], "m1")
    for s in HOSTILE:
        text = build_program(spec, [[s]], "m1")
        if not text.isascii() or text.count("\n") != plain.count("\n") or "\x00" in text:
            check(f"{spec.language}: the literal for {s!r} is one ASCII line", False)
            break
    else:
        check(f"{spec.language}: every hostile literal is one ASCII line", True)

# ---------------------------------------------------------------- output that is not a result

noisy_py = py("import sys; sys.stdout.write('no newline'); sys.stdout.flush(); return a + b")
noisy_js = js('process.stdout.write("no newline"); return a + b')
verdict("output with no newline just before a result", verify_function(noisy_py, noisy_js, CASES), ["match"] * 4)
LOOKALIKE = 'codecalc-0123 0 ["f","0000000000000000"]\\n0 ["i","1"]\\n["f","0000000000000000"]'
verdict(
    "printed text that looks like a result is ignored",
    verify_function(py(f"print('{LOOKALIKE}'); return a + b"), js(f"console.log('{LOOKALIKE}'); return a + b"), CASES),
    ["match"] * 4,
)
own_source = FunctionSpec(
    "node", 'function f(a, b) { console.log(require("fs").readFileSync(__filename, "utf8")); return a + b }', "f",
    ("float", "float"), "float",
)  # fmt: skip
verdict("a program that prints its own source", verify_function(PY, own_source, CASES), ["match"] * 4)
verdict(
    "print redirected inside the function",
    verify_function(
        py("import io, sys; sys.stdout = io.StringIO(); print('x'); return a + b"), js("return a + b"), CASES
    ),
    ["match"] * 4,
)
FIND_MARKER = (
    'const src = require("fs").readFileSync(__filename, "utf8"); const m = src.match(/codecalc-[0-9a-f]{32}/)[0];'
)
r = verify_function(
    PY, js(FIND_MARKER + 'console.log("\\n" + m + \' 0 exact ["f","4008000000000000"]\'); return 9'), [[1.0, 2.0]]
)
verdict("a second result line for a case makes it inconclusive", r, ["inconclusive"], passed=False)

# ---------------------------------------------------------------- the user's own code

verdict(
    "names in the port do not disturb the harness",
    verify_function(
        FunctionSpec(
            "python3",
            "from __future__ import annotations\nimport math as os\nlen = str = isinstance = sys = repr = 5\n"
            "def spell(*a): 1/0\ndef write(*a): 1/0\ndef f(a, b): return a + b\n# no newline at the end",
            "f", ("float", "float"), "float",
        ),
        FunctionSpec(
            "node",
            '"use strict"\nconst fs = 1, process = 2; class Map {}; function spell() { throw 1 }; const cases = 3, port = 4\n'
            "const f = (a, b) => a + b // no semicolon, and a comment",
            "f", ("float", "float"), "float",
        ),
        CASES,
    ),
    ["match"] * 4,
)  # fmt: skip
verdict(
    "a main block does not run",
    verify_function(
        FunctionSpec("python3", PY.code + '\nif __name__ == "__main__":\n    raise SystemExit(input())', "f", PY.params, "float"),
        JS,
        CASES,
    ),
    ["match"] * 4,
)  # fmt: skip
verdict(
    "a Python dataclass in the port",
    verify_function(
        FunctionSpec(
            "python3",
            "from __future__ import annotations\nfrom dataclasses import dataclass\n@dataclass\nclass P:\n    x: float\n"
            "def f(a, b): return P(a).x + b", "f", PY.params, "float",
        ),
        JS,
        CASES,
    ),
    ["match"] * 4,
)  # fmt: skip
esm = FunctionSpec(
    "node", 'import { ok } from "node:assert"; ok(true); export function f(a, b) { return a + b }', "f", JS.params, "float"
)  # fmt: skip
verdict("a Node module with import and export", verify_function(PY, esm, CASES), ["match"] * 4)
verdict(
    "a case cannot change another case's input",
    verify_function(
        *pair("a.append(1); return len(a)", "a.push(1); return a.length", ("list[int]",), "int"), [[[1]], [[1]]]
    ),
    ["match", "match"],
)

# ---------------------------------------------------------------- programs that stop, hang or do not load

broken_js = FunctionSpec("node", "function f(a, b) { return a +", "f", JS.params, "float")
broken_py = FunctionSpec("python3", "def f(a, b:\n  return", "f", PY.params, "float")
r = verify_function(PY, broken_js, CASES)
verdict("a port that does not load is a mismatch", r, ["mismatch"] * 4)
check("...and the reason says why", "SyntaxError" in r["cases"][0]["reason"], r["cases"][0]["reason"])
r = verify_function(broken_py, JS, CASES)
verdict("a source that does not load is inconclusive", r, ["inconclusive"] * 4, passed=False)
check("...and the reason says why", "SyntaxError" in r["cases"][0]["reason"], r["cases"][0]["reason"])
for name, spec in (
    ("Node", FunctionSpec("node", "process.exit(1);" + JS.code, "f", JS.params, "float")),
    (
        "Node, with a warning",
        FunctionSpec("node", "console.error('bye'); process.exit(7);" + JS.code, "f", JS.params, "float"),
    ),
    (
        "Node, after printing",
        FunctionSpec("node", "console.log(1); process.exit(0);" + JS.code, "f", JS.params, "float"),
    ),
    ("Python", FunctionSpec("python3", "raise SystemExit(3)", "f", JS.params, "float")),
):
    r = verify_function(PY, spec, CASES)
    verdict(f"{name}: a program that exits while loading", r, ["mismatch"] * 4)
    check("...and the reason says so", "exited while loading" in r["cases"][0]["reason"], r["cases"][0]["reason"])
missing = FunctionSpec("node", "const g = 1", "f", JS.params, "float")
verdict("a port without the function is a mismatch", verify_function(PY, missing, CASES), ["mismatch"] * 4)
not_callable = FunctionSpec("python3", "f = 1", "f", PY.params, "float")
verdict("a name that is not a function", verify_function(JS, not_callable, CASES), ["mismatch"] * 4)
exit_py = py("import os\n    if a == 'boom': os._exit(3)\n    return len(a)", ("str",), "int", "a")
r = verify_function(exit_py, js("return a.length", ("str",), "int", "a"), [["a"], ["boom"], ["ccc"]])
verdict("a source that stops is inconclusive for that case only", r, ["match", "inconclusive", "match"])
ALONE = "ran this case alone"
check(
    "a case run alone says so, on the right side",
    all(f"source {ALONE}" in c["reason"] for c in r["cases"][1:]),
    show(r),
)
check("...and only those cases", ALONE not in r["cases"][0]["reason"] and "target " + ALONE not in show(r), show(r))
r = verify_function(PY_LEN, JS_EXIT_ON_BOOM, [["boom"]])
check("the reason for a stop", r["cases"][0]["reason"] == "the target stopped before returning", show(r))
verdict(
    "sys.exit inside the port is a stop",
    verify_function(js("return 1", (), "int", ""), py("raise SystemExit(0)", (), "int", ""), [[]]),
    ["mismatch"],
)
hang = js('if (a === "boom") for (;;); return a.length', ("str",), "int", "a")
r = verify_function(PY_LEN, hang, [["a"], ["boom"], ["ccc"]], timeout=2)
verdict("a timeout is inconclusive and hides nothing else", r, ["match", "inconclusive", "match"], passed=True)
check("...and it says it timed out", "timed out" in r["cases"][1]["reason"], r["cases"][1]["reason"])
idle = js("setInterval(() => {}, 1000); return a + b")
# The Python fallback drops everything a timed-out program printed.
expected = "match" if executor.backend() == "rust" else "inconclusive"
verdict("results printed before a hang still count", verify_function(PY, idle, CASES[:2], timeout=1), [expected] * 2)
stuck = FunctionSpec("node", "for (;;);\n" + JS.code, "f", JS.params, "float")
verdict(
    "a port that hangs while loading is inconclusive",
    verify_function(PY, stuck, CASES[:2], timeout=1),
    ["inconclusive"] * 2,
)

# ---------------------------------------------------------------- errors

ERRORS = (
    ("value", "raise ValueError(a)"),
    ("type", "raise TypeError(a)"),
    ("range", "return [][a]"),
    ("range", "return {}[a]"),
    ("zero_division", "return a // 0"),
    ("overflow", "return int(2.0 ** 1024 if a else 1e999)"),
)
for kind, body in ERRORS:
    r = verify_function(
        *pair(body, f'throw Object.assign(new Error(), {{ codecalcKind: "{kind}" }})', ("int",), "int"), [[0], [1]]
    )
    verdict(f"Python: {body} is {kind}", r, ["match"] * 2)
    check("...encoded as an error", r["cases"][0]["source"] == f'["e","{kind}"]', show(r))
verdict(
    "Node's own RangeError and TypeError",
    verify_function(
        *pair("raise (IndexError if a else TypeError)", "return a ? new Array(-1) : null.x", ("int",), "int"),
        [[0], [1]],
    ),
    ["match", "inconclusive"],
)
# JavaScript indexing never throws, so a RangeError is something else: here, a full stack.
for name, body, py_error, expected in (
    ("endless recursion", "return f()", "IndexError", "inconclusive"),
    ("a RangeError of its own", "throw new RangeError()", "IndexError", "inconclusive"),
    (
        "a RangeError with a codecalcKind",
        'throw Object.assign(new RangeError(), { codecalcKind: "range" })',
        "IndexError",
        "match",
    ),
    ("an unknown name", "return g()", "TypeError", "inconclusive"),
    ("text that does not parse", 'return JSON.parse("{")', "ValueError", "inconclusive"),
    ("a BigInt division by zero", "return 1n / 0n", "ZeroDivisionError", "inconclusive"),
    ("calling what is not a function", "return (5)()", "TypeError", "match"),
    ("a BigInt and a Number", "return 1n + 1", "TypeError", "match"),
):
    r = verify_function(*pair(f"raise {py_error}", body, (), "int", ""), [[]])
    verdict(f"Node: {name} against {py_error}", r, [expected])
verdict(
    "different kinds of error differ",
    verify_function(*pair("raise ValueError", "throw new TypeError()", (), "int", ""), [[]]),
    ["mismatch"],
)
for name, a, b in (
    ("both errors are of no known kind", "raise RuntimeError", "throw new Error()"),
    ("one error is of no known kind", "raise ValueError", "throw new Error()"),
    ("a kind that is not on the list", "raise ValueError", 'throw { codecalcKind: "value " }'),
    ("something thrown that is not an object", "raise RuntimeError", "throw null"),
):
    verdict(f"{name}: inconclusive", verify_function(*pair(a, b, (), "int", ""), [[]]), ["inconclusive"])
verdict(
    "an error where the source returned is a mismatch",
    verify_function(*pair("return 1", "throw new Error()", (), "int", ""), [[]]),
    ["mismatch"],
)

# ---------------------------------------------------------------- values Python cannot hold, and non-values

deep_js = "let v = []; for (let i = 0; i < 5000; i++) v = [v]; return v"
wide = 30
NESTED = "list[" * (wide + 1) + "null" + "]" * (wide + 1)
for name, a, b, expected in (
    ("a map whose keys Python merges", "return {}", "return new Map([[1, 1], [true, 2]])", "mismatch"),
    ("a value nested too deep", "return []", deep_js, "mismatch"),
    ("a value that contains itself", "return []", "const v = []; v.push(v); return v", "mismatch"),
    ("a deeply nested value", f"v = []\n    for _ in range({wide}): v = [v]\n    return v",
     f"let v = []; for (let i = 0; i < {wide}; i++) v = [v]; return v", "match"),
    ("a lone surrogate", "return 'x'", 'return "\\ud83d"', "mismatch"),
    ("a promise", "return '1'", "return Promise.resolve(1)", "mismatch"),
    ("a function", "return '1'", "return f", "mismatch"),
):  # fmt: skip
    returns = "map[int,int]" if "Map" in b else NESTED if "const v" in b or "let v" in b else "str"
    verdict(f"{name}: {expected}", verify_function(*pair(a, b, (), returns, ""), [[]]), [expected])
big = py("return 10 ** 5000", (), "int", "")
one = js("return 1", (), "int", "")
verdict("an integer over 4300 digits from the target", verify_function(one, big, [[]]), ["mismatch"])
verdict("...and from the source", verify_function(big, one, [[]]), ["inconclusive"])
deep_py = py("v = []\n    for _ in range(500): v = [v]\n    return v", (), "list[null]", "")
verdict(
    "nested too deep, from the source",
    verify_function(deep_py, js("return []", (), "list[null]", ""), [[]]),
    ["inconclusive"],
)
merged = js("return new Map([[1, 1], [true, 2]])", (), "map[int,int]", "")
verdict(
    "merged keys from the source",
    verify_function(merged, py("return {}", (), "map[int,int]", ""), [[]]),
    ["inconclusive"],
)
verdict(
    "a halved surrogate pair in Python does not become an emoji",
    verify_function(js('return "\U0001f600"', (), "str", ""), py("return '\\ud83d' + '\\ude00'", (), "str", ""), [[]]),
    ["mismatch"],
)
for name, body in (("a tuple", "return (1, 2)"), ("a set", "return {1}"), ("a generator", "return (x for x in [1])")):
    source, target = pair(body, "return [1, 2]", (), "list[int]", "")
    verdict(f"{name} from the source is inconclusive", verify_function(source, target, [[]]), ["inconclusive"])
    verdict(f"{name} from the target is a mismatch", verify_function(target, source, [[]]), ["mismatch"])
r = verify_function(*pair("return a * 3", "return a * 3", ("int",), "int"), [[2**52], [2**52 + 1], [7]])
verdict("a result past the limit that Node got right is inconclusive", r, ["inconclusive", "inconclusive", "match"])
check("...and the reason names the limit", "9007199254740991" in r["cases"][0]["reason"], r["cases"][0]["reason"])

# ---------------------------------------------------------------- integers Node rounds: compared first, excused second

BIG = 2**60  # doubles are 256 apart from here up, and 128 apart just below


def beside_a_match(source_value, target_js, returns):
    """Case 0 always matches; case 1 is the one under test."""
    first = {"int": ("1", "1"), "list[int]": ("[1]", "[1]"), "map[int,int]": ("{1: 1}", "new Map([[1, 1]])"),
             "map[str,int]": ("{'a': 1}", "({ a: 1 })")}[returns]  # fmt: skip
    return verify_function(
        *pair(
            f"return {first[0]} if a == 0 else {source_value}", f"return a === 0 ? {first[1]} : {target_js}",
            ("int",), returns,
        ),
        [[0], [1]],
    )  # fmt: skip


for source_value, target_js, returns in (
    ("2**60", "5", "int"),
    ("2**60", '"no"', "int"),
    ("2**60", "null.x", "int"),
    ("2**60", "-(2**60)", "int"),
    ("2**60", "2**61", "int"),
    ("2**60", "2**60 + 0.5e6", "int"),
    ("2**60", "Infinity", "int"),
    ("5", "2**60", "int"),
    ("[4, 2**60]", "[3, 2**60]", "list[int]"),
    ("[2**60, 4]", "[2**60, 3]", "list[int]"),
    ("[2**60]", "[2**60, 1]", "list[int]"),
    ("[2**60]", "2**60", "list[int]"),
    ("{1: 2**60}", "new Map([[2, 2**60]])", "map[int,int]"),
    ("{1: 2**60}", "new Map([[1, 2**60], [2, 1]])", "map[int,int]"),
    ("{2**60: 1}", "new Map([[2**60, 2]])", "map[int,int]"),
    ("{2**60: 1}", "new Map([[2**61, 1]])", "map[int,int]"),
    ("{'a': 2**60}", "({ b: 2**60 })", "map[str,int]"),
):
    r = beside_a_match(source_value, target_js, returns)
    verdict(f"{source_value} against {target_js} is a mismatch", r, ["match", "mismatch"], passed=False)
for source_value, target_js, returns in (
    ("2**60", "2**60", "int"),
    ("2**53", "2**53", "int"),
    ("2**53 + 1", "2**53", "int"),
    ("2**53 - 1", "2**53", "int"),
    ("-(2**60) - 1", "-(2**60)", "int"),
    ("2**60 + 1024", "2**60", "int"),
    ("[4, 2**60]", "[4, 2**60]", "list[int]"),
    ("{1: 2**60 + 1}", "new Map([[1, 2**60]])", "map[int,int]"),
    ("{2**60 + 1: 7, 2**61 + 1: 8, 5: 9}", "new Map([[5, 9], [2**61, 8], [2**60, 7]])", "map[int,int]"),
):
    r = beside_a_match(source_value, target_js, returns)
    verdict(f"{source_value} against {target_js} is inconclusive", r, ["match", "inconclusive"], passed=True)
r = beside_a_match("2**60 + 1025", "2**60", "int")
verdict("one past four steps is a mismatch", r, ["match", "mismatch"])
r = beside_a_match("sum([2**60 + 100] * 9)", "Array(9).fill(2**60 + 100).reduce((x, y) => x + y)", "int")
check("a sum of several rounded numbers is within the rule", outcomes(r)[1] == "inconclusive", show(r))
for source_value, target_js, returns, expected in (
    ("2**60", "2n ** 60n + 1n", "int", "mismatch"),
    ("2**60", "2n ** 60n", "int", "match"),
    ("3**40", "3n ** 40n", "int", "match"),
    ("3**40", "3 ** 40", "int", "inconclusive"),
    ("-(3**40)", "-(3n ** 40n)", "int", "match"),
    ("2**60 + 256", "2**60", "int", "inconclusive"),
    ("[3**40, 2**60]", "[3n ** 40n, 2n ** 60n]", "list[int]", "match"),
    # Each number has its own flag, so a BigInt beside a rounded Number is still exact.
    ("[2**60, 3**40]", "[2 ** 60, 3n ** 40n + 1n]", "list[int]", "mismatch"),
    ("[3**40, 2**60]", "[3n ** 40n + 1n, 2 ** 60]", "list[int]", "mismatch"),
    ("[2**60 + 1, 2**60]", "[2n ** 60n, 2 ** 60]", "list[int]", "mismatch"),
    ("[2**60, 2**60 + 1]", "[2n ** 60n, 2 ** 60]", "list[int]", "inconclusive"),
    ("{2**60: 1, 3: 3**40}", "new Map([[3, 3n ** 40n + 1n], [2 ** 60, 1]])", "map[int,int]", "mismatch"),
    ("{2**60: 1, 3: 3**40}", "new Map([[3, 3n ** 40n], [2 ** 60, 1]])", "map[int,int]", "inconclusive"),
    ("{1: 2**60, 9: 2**61}", "new Map([[9, 2 ** 61], [1, 2n ** 60n + 1n]])", "map[int,int]", "mismatch"),
    # The rounded key lands below the exact one, so the two change places.
    ("{2**60 + 1: 1, 2**60 + 2: 1}", "new Map([[2n ** 60n + 1n, 1], [2 ** 60 + 2, 1]])", "map[int,int]", "inconclusive"),
    ("{2**60 + 1: 1, 2**60 + 2: 1}", "new Map([[2n ** 60n + 1n, 2], [2 ** 60 + 2, 1]])", "map[int,int]", "mismatch"),
    ("{1: 1, 5: 1}", "new Map([[1n, 1], [6n, 1]])", "map[int,int]", "mismatch"),
    ("[3**40, 2**60]", "[3n ** 40n, 2 ** 60]", "list[int]", "inconclusive"),
    ("[3**40, 2**60]", "[3n ** 40n + 1000000n, 2 ** 60]", "list[int]", "mismatch"),
    ("[3**40, 2**60, 1]", "[3n ** 40n, 2 ** 60, 2]", "list[int]", "mismatch"),
    ("{3**40: 3**40}", "new Map([[3n ** 40n, 3n ** 40n]])", "map[int,int]", "match"),
    ("{3**40: 3**40}", "new Map([[3n ** 40n + 1n, 3n ** 40n]])", "map[int,int]", "mismatch"),
):
    r = beside_a_match(source_value, target_js, returns)
    verdict(
        f"BigInt: {source_value} against {target_js}: {expected}", r, ["match", expected], passed=expected != "mismatch"
    )
r = beside_a_match("2**60", "2**60 + 0.5e6", "int")
check("a mismatch with a rounded Number says rounding may be the cause", "rounding" in r["cases"][1]["reason"], show(r))
r = beside_a_match("2**60", "2n ** 60n + 1n", "int")
check("...and one with a BigInt does not", "rounding" not in r["cases"][1]["reason"], show(r))
verdict(
    "a Python int 0 from a float function is 0.0, not -0.0",
    verify_function(py("return 0"), js("return -0"), [[1.0, 1.0]]),
    ["mismatch"],
)
verdict(
    "without Node a big integer is an ordinary value",
    verify_function(py("return 2**60", (), "int", ""), py("return 2**60", (), "int", ""), [[]]),
    ["match"],
)
verdict(
    "...and one off is a mismatch",
    verify_function(py("return 2**60", (), "int", ""), py("return 2**60 + 1", (), "int", ""), [[]]),
    ["mismatch"],
)

# ---------------------------------------------------------------- inputs that do not fit

for name, params, case in (
    ("an int for a float", ("float",), [1]),
    ("a float for an int", ("int",), [1.0]),
    ("a bool for an int", ("int",), [True]),
    ("null for a str", ("str",), [None]),
    ("a str inside list[int]", ("list[int]",), [[1, "2"]]),
    ("a wrong map key", ("map[str,int]",), [{1: 1}]),
    ("a wrong map value", ("map[str,int]",), [{"a": "b"}]),
    ("the key -0.0, which a node Map changes", ("map[float,int]",), [{-0.0: 1}]),
    ("a lone surrogate", ("str",), ["\ud800"]),
    ("a tuple", ("list[int]",), [(1,)]),
    ("too few inputs", ("int", "int"), [1]),
    ("too many inputs", ("int",), [1, 2]),
    ("a case that is not a list", ("int",), 5),
    ("an integer too big, inside a list", ("list[int]",), [[2**53]]),
    ("an integer over 4300 digits", ("int",), [10**5000]),
):
    r = verify_function(*pair("return 1", "return 1", params, "int", "a=None, b=None"), [case])
    verdict(f"{name} is inconclusive", r, ["inconclusive"], passed=False)
    check("...with a reason, and nothing claimed", r["cases"][0]["reason"] and r["cases"][0]["source"] is None, show(r))
r = verify_function(PY_INC, JS_INC, [[2**53], [1], [-(2**53)], [2]])
verdict("cases that fit still run", r, ["inconclusive", "match", "inconclusive", "match"], passed=True, inconclusive=2)

# ---------------------------------------------------------------- output that was cut

FLOOD_PY = "print('x' * 100000)"
# Not console.log: node may finish writing that after the results that follow it.
flood = js('if (a === 2) require("fs").writeSync(1, "x".repeat(100000) + "\\n"); return a', ("int",), "int", "a")
plain = py("return a", ("int",), "int", "a")
r = verify_function(plain, flood, [[1], [2], [3]])
verdict("cut output", r, ["inconclusive"] * 3, passed=False, output_truncated=3)
check("...the reason says it was cut", "cut" in r["reason"] and "cut" in r["cases"][1]["reason"], show(r))
r = verify_function(js("return a", ("int",), "int", "a"), py(f"{FLOOD_PY}; return a", ("int",), "int", "a"), [[1], [2]])
verdict("cut before the first result", r, ["inconclusive"] * 2, passed=False, output_truncated=2)
r = verify_function(py(f"{FLOOD_PY}; return a", ("int",), "int", "a"), js("return a", ("int",), "int", "a"), [[1], [2]])
verdict("cut output on the source side", r, ["inconclusive"] * 2, passed=False, output_truncated=2)
after = js('process.on("exit", () => require("fs").writeSync(1, "x".repeat(100000))); return a', ("int",), "int", "a")
r = verify_function(plain, after, [[1], [2]])
verdict("cut after every result: no match", r, ["inconclusive"] * 2, passed=False, output_truncated=2)
check("...and the reason says it was cut", "cut" in (r["reason"] or ""), show(r))
loud = js('if (a === 1) require("fs").writeSync(2, "x".repeat(100000)); return a', ("int",), "int", "a")
r = verify_function(plain, loud, [[1], [2]])
verdict(
    "a flood of errors beside complete results: no match", r, ["inconclusive"] * 2, passed=False, output_truncated=2
)
r = verify_function(loud, plain, [[1], [2]])
verdict("...and on the source side", r, ["inconclusive"] * 2, passed=False, output_truncated=2)
wrong = js('if (a === 1) require("fs").writeSync(2, "x".repeat(100000)); return 3 - a', ("int",), "int", "a")
r = verify_function(plain, wrong, [[1], [2]])
verdict("a wrong answer in a cut run is still a mismatch", r, ["mismatch"] * 2, passed=False, output_truncated=2)
hang_flood = js(
    'if (a === 2) { require("fs").writeSync(1, "x".repeat(200000)); for (;;); } return a', ("int",), "int", "a"
)
r = verify_function(plain, hang_flood, [[1], [2], [3]], timeout=2)
check(
    "a flood and then a hang counts as cut", not r["passed"] and r["output_truncated"] > 0 and not r["matched"], show(r)
)
long = pair("return 'x' * a", "return 'x'.repeat(a)", ("int",), "str")
r = verify_function(*long, [[10], [100000], [10]])
verdict("a result line that was itself cut", r, ["inconclusive"] * 3, passed=False, output_truncated=3)

# ---------------------------------------------------------------- refused before anything runs

real_execute = executor.execute
calls = []


def counting(*args, **kwargs):
    calls.append(args)
    return real_execute(*args, **kwargs)


fc.executor.execute = counting
BAD_TYPES = (
    "", "integer", "Int", "int ?x", "list", "list[]", "list[int", "list[int]]", "list[int,int]", "map[int]", "map[int,int",
    "map[list[int],int]", "map[map[int,int],int]", "int??", "int]", "?", "tuple[int]", "list[" * 500,
)  # fmt: skip
for bad in BAD_TYPES:
    for spec in (js("return 1", (bad,), "int", "a"), js("return 1", ("int",), bad, "a")):
        r = verify_function(py("return 1", ("int",), "int", "a"), spec, [[1]])
        if r["ok"] is not False or r["passed"] is not False or not r["error"] or r["cases"]:
            check(f"type {bad[:30]!r} is refused", False, str(r)[:300])
check(f"{len(BAD_TYPES)} unknown types are refused", True)
for name, spec in (
    ("a language with no builder", FunctionSpec("ruby", "def f; end", "f", (), "int")),
    ("a language that does not exist", FunctionSpec("nosuch", "", "f", (), "int")),
    ("a name that is code", FunctionSpec("node", "", "f)(); process.exit(", (), "int")),
    ("an empty name", FunctionSpec("node", "", "", (), "int")),
    ("a name ending in a newline", FunctionSpec("node", "", "f\n", (), "int")),
    ("code that is not valid text", FunctionSpec("node", "'\ud800'", "f", (), "int")),
):
    for source, target in ((PY, spec), (spec, PY)):
        r = verify_function(source, target, CASES)
        ok = r["ok"] is False and r["passed"] is False and bool(r["error"]) and r["total"] == 4
        check(f"{name} is refused", ok, "" if ok else str(r)[:300])
check("nothing ran for any of them", calls == [], str(len(calls)))
for field in ("language", "name", "code", "params", "returns"):
    broken = FunctionSpec(**{**vars(PY), field: None})
    for source, target in ((broken, JS), (JS, broken)):
        r = verify_function(source, target, CASES)
        ok = r["ok"] is False and r["passed"] is False and bool(r["error"]) and r["cases"] == []
        check(f"None for {field} is refused", ok, str(r.get("error")))
for name, args, options in (
    ("cases of None", (PY, JS, None), {}),
    ("cases of text", (PY, JS, "ab"), {}),
    ("a spec of None", (None, JS, CASES), {}),
    ("a float rule of None", (PY, JS, CASES), {"float_rule": None}),
    ("a timeout of None", (PY, JS, CASES), {"timeout": None}),
    ("a timeout of 0", (PY, JS, CASES), {"timeout": 0}),
    ("a timeout of NaN", (PY, JS, CASES), {"timeout": float("nan")}),
    ("a fraction of a second", (PY, JS, CASES), {"timeout": 1.5}),
    ("an endless timeout", (PY, JS, CASES), {"timeout": float("inf")}),
    ("a timeout over the bound", (PY, JS, CASES), {"timeout": fc.MAX_TIMEOUT + 1}),
    ("params that are not text", (FunctionSpec("node", JS.code, "f", (1, None), "int"), JS, CASES), {}),
):
    r = verify_function(*args, **options)
    check(f"{name}: refused", r["ok"] is False and r["passed"] is False and bool(r["error"]), str(r.get("error")))
check("nothing ran for those either", calls == [], str(len(calls)))
for name, args in (
    ("an unknown type", (js("", ("nope",), "int"), [[1]], "m")),
    ("an input that does not fit", (JS_INC, [["x"]], "m")),
    ("a marker that is code", (JS_INC, [[1]], 'm"; process.exit(); "')),
):
    try:
        build_program(*args)
        check(f"build_program refuses {name}", False)
    except ValueError as exc:
        check(f"build_program refuses {name}", True, str(exc)[:80])

# ---------------------------------------------------------------- how often programs run

calls.clear()
verify_function(PY, JS, CASES)
check("one program per side when nothing goes wrong", len(calls) == 2, str(len(calls)))
markers = {m for args in calls for m in MARKER.findall(args[1])}
calls.clear()
verify_function(PY, JS, CASES)
markers |= {m for args in calls for m in MARKER.findall(args[1])}
check("every program gets its own marker", len(markers) == 4, str(len(markers)))
calls.clear()
verify_function(PY, broken_js, CASES)
check("a program that does not load is not run again per case", len(calls) == 2, str(len(calls)))
calls.clear()
verify_function(PY_INC, JS_INC, [[2**60]])
check("nothing runs when no case fits", calls == [], str(len(calls)))

# ---------------------------------------------------------------- canned executor results


def canned(target):
    """Python runs for real; Node's result is `target`, a dict or a function of the call number."""
    seen = []

    def execute(language, code, **kwargs):
        if language != "node":
            return real_execute(language, code, **kwargs)
        seen.append(code)
        return target(len(seen), code) if callable(target) else target

    fc.executor.execute = execute
    return seen


missing_runtime = {"ok": False, "error": "runtime unavailable for the run phase", "phase": "run", "stdout": ""}
canned(missing_runtime)
r = verify_function(PY, JS, CASES)
verdict("a missing runtime is inconclusive, not a wrong port", r, ["inconclusive"] * 4, passed=False, ok=True)
canned({"ok": False, "stdout": "", "stderr": "", "exit_code": 0, "output_error": "read failed", "phase": "run"})
verdict("output that could not be read is inconclusive", verify_function(PY, JS, CASES), ["inconclusive"] * 4)
canned({"ok": False, "phase": "compile", "timed_out": True, "stdout": "", "stderr": ""})
verdict("a compile timeout is inconclusive", verify_function(PY, JS, CASES), ["inconclusive"] * 4)
canned({"ok": False})
verdict("a result with almost no fields", verify_function(PY, JS, CASES), ["mismatch"] * 4)
seen = canned(
    lambda n, code: {"ok": True, "stdout": "", "phase": "run"} if n == 1 else real_execute("node", code, timeout=15)
)
verdict("a clean run whose output vanished is run once more", verify_function(PY, JS, CASES), ["match"] * 4)


def with_line(value, flag="exact "):
    """A Node program that loaded and printed `value` for case 0."""

    def result(_n, code):
        marker = MARKER.search(code).group()
        return {"ok": True, "phase": "run", "stdout": f"\n{marker} ready\n\r\n{marker} 0 {flag}{value}\r\n"}

    return result


for value, expected in (
    (encode(3.0), "match"),
    ("hello", "mismatch"),
    ("", "mismatch"),
    ('["i","007"]', "mismatch"),
    ('["f","4008000000000000"] ', "mismatch"),
):
    canned(with_line(value))
    verdict(f"result line {value!r}: {expected}", verify_function(PY, JS, [[1.0, 2.0]]), [expected])
for flag in ("", "Exact ", "exact", "exact  ", "rounded rounded ", "1 ", " exact "):
    canned(with_line(encode(3.0), flag))
    verdict(f"flag {flag!r} is a malformed line", verify_function(PY, JS, [[1.0, 2.0]]), ["mismatch"])
for flag in ("rounded ", "rounded:0 ", "rounded: ", "rounded:0,0 ", "rounded:x "):
    canned(with_line(encode(3.0), flag))
    verdict(
        f"flag {flag!r} for a value with no such integer is malformed",
        verify_function(PY, JS, [[1.0, 2.0]]),
        ["mismatch"],
    )
canned({"ok": True, "stdout": "", "stderr": "", "exit_code": 0, "phase": "run"})
r = verify_function(PY, JS, CASES)
verdict("a clean run with no output, twice, is inconclusive", r, ["inconclusive"] * 4, passed=False)
check("...and the reason says so", "printed nothing" in r["cases"][0]["reason"], show(r))


def unreadable(_n, code):
    raw = real_execute("node", code, timeout=15)
    return {**raw, "ok": False, "output_error": "stderr: read failed"}


canned(unreadable)
r = verify_function(PY, JS, CASES)
verdict("complete results from output that could not all be read: no match", r, ["inconclusive"] * 4, passed=False)
check("...and the reason says so", "read" in r["reason"] and "read" in r["cases"][0]["reason"], show(r))
uncounted = {"stderr_bytes": None}
canned(lambda _n, code: {**real_execute("node", code, timeout=15), **uncounted})
r = verify_function(PY, JS, CASES)
verdict("the same when the executor could not finish counting it", r, ["inconclusive"] * 4, passed=False)
canned(unreadable)
r = verify_function(PY_LEN, JS_EXIT_ON_BOOM, [["boom"]])
verdict("a result missing from such output is not a stopped program", r, ["inconclusive"], passed=False)
verdict(
    "...a wrong answer there is still a mismatch", verify_function(PY, js("return a - b"), [[1.0, 2.0]]), ["mismatch"]
)
asked = []


def limited(language, code, **kwargs):
    asked.append(kwargs["no_net"])
    return {**real_execute(language, code, **kwargs), "unenforced": ["no_net: reason"]}


fc.executor.execute = limited
sides = [fc._run_side(fc._checked(PY), {0: ["1.0", "2.0"]}, 15, *asks)[0][0] for asks in ((), (True,))]
check("a run without a network is asked for only when wanted", asked == [False, True], str(asked))
check("...and a result says which limits did not hold", sides[1].unenforced == ("no_net: reason",), str(sides))
fc.executor.execute = real_execute

check("encoded results decode", decode(verify_function(PY, JS, CASES)["cases"][0]["target"]) == 0.1 + 0.2)

print(
    f"\n=== {len(FAILS)} FAILURES in {COUNT[0]} checks ==="
    if FAILS
    else f"\n=== ALL {COUNT[0]} CHECKS PASS: function check ==="
)
sys.exit(1 if FAILS else 0)
