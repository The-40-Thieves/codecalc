"""Cases for a shared project (codecalc/project/recording.py): running the
original, traps, the held-back set, coverage, masking, and saving only what a
person confirmed.

Runs real programs through the executor. Languages that are not installed are
skipped by name. Saving is checked against a stand-in for the database here, and
against Postgres at the end when there is one.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import dataclasses
import json
import os
import pathlib
import pickle
import sys
import threading
import uuid

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _project_db import stop_after

from codecalc import executor, registry
from codecalc import function_check as fc
from codecalc.function_check import FunctionSpec
from codecalc.project import record as rows
from codecalc.project import recording as rec
from codecalc.project.recording import EACH, Input, SavedSplit, Unit, confirm, drop_cases, mask_field, save, saved_split
from codecalc.values import ErrorValue, FloatRule, decode, encode

FAILS = []
COUNT = [0]
stop_after()
sys.stdout.reconfigure(errors="backslashreplace")


def check(name, cond, detail=""):
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else str(detail)[:900]}")
    if not cond:
        FAILS.append(name)


def raises(kind, work, text=""):
    try:
        work()
    except kind as exc:
        return text in str(exc)
    return False


PROJECT = uuid.uuid4()


def unit(code, params=("int",), returns="int", language="python3", name="f", **more):
    spec = FunctionSpec(language, code, name, tuple(params), returns)
    return Unit(PROJECT, spec, "src/f.py", "b" * 40, rows.source_hash(code), **more)


def record(what, inputs, **options):
    """Without held-back cases, which `record` makes itself, unless asked for."""
    return rec.record(what, inputs, **{"held_back": 0, **options})


def real(*cases):
    return [Input(list(args), "real") for args in cases]


def shown(plan, origin="real"):
    """{arguments as text: result} of a plan's cases."""
    return {repr(decode(c.input)): decode(c.expected) for c in plan.cases if (c.origin == "trap") == (origin == "trap")}


def installed(language):
    """Only a language that is not there is left out. One that is there and does
    not work is a failure."""
    if not registry.which({"rust": "rustc"}.get(language, language)):
        print(f"SKIP {language}: not installed")
        return False
    raw = fc.verify_function(*[FunctionSpec(language, CONSTANT[language], "f", ("int",), "int")] * 2, [[1]], timeout=120)
    check(f"{language} is installed, and works here", raw["passed"], raw["reason"])
    return raw["passed"]


CONSTANT = {
    "node": "function f(a) { return a }",
    "go": "func f(a int64) int64 { return a }",
    "rust": "fn f(a: i64) -> i64 { a }",
    "elixir": "defmodule Port do\n  def f(a), do: a\nend",
}

print(f"backend: {executor.backend()}")

# ---------------------------------------------------------------- the network limit is passed on and reported

SPEC = FunctionSpec("python3", "def f(a):\n    return a", "f", ("int",), "int")
function = fc._checked(SPEC)
passed_on = []
real_execute = executor.execute


def watching(*args, **kwargs):
    passed_on.append(kwargs.get("no_net"))
    return {**real_execute(*args, **kwargs), "unenforced": ["no_net_best_effort_shim", "peak_memory_kb: x"]}


executor.execute = watching
fc.verify_function(SPEC, SPEC, [[1]])
check("verify_function runs as before", passed_on == [False, False], passed_on)
passed_on.clear()
plan = record(unit(SPEC.code), real([1], [2]))
check("the original always runs without a network", passed_on and all(passed_on), passed_on)
check("a limit the host could not hold is in the result", plan.unenforced == ("no_net_best_effort_shim",), plan.unenforced)
check("...and in the preview and the warnings",
      plan.preview()["unenforced"] and any("network" in w for w in plan.warnings), plan.warnings)  # fmt: skip
executor.execute = real_execute

# ---------------------------------------------------------------- recording

DIVIDE = """def f(a, b):
    if b == 0:
        raise ZeroDivisionError("a@secret.example")
    if a > 100:
        return a - 100
    return a // b
"""
plan = record(unit(DIVIDE, ("int", "int")), [*real([7, 2], [1, 0]), Input([9, 3], "generated"), Input([7, 2], "edge")], seed=1)
check("results and error kinds are what the original did",
      shown(plan) == {"[7, 2]": 3, "[1, 0]": ErrorValue("zero_division"), "[9, 3]": 3}, plan)  # fmt: skip
check("an input given twice is one case, and a real one stays real",
      sorted(c.origin for c in plan.cases) == ["generated", "real", "real", "trap", "trap", "trap"], plan.cases)  # fmt: skip
check("the message of an error is nowhere", "secret" not in repr(plan.cases) + json.dumps(plan.preview()), "")
check("a line that no case reaches is reported", plan.unexercised == ((5, 5),), (plan.unexercised, plan.coverage))
check("...in the lines of the file",
      record(unit(DIVIDE, ("int", "int"), first_line=11), real([7, 2], [1, 0]), seed=1).unexercised == ((15, 15),))  # fmt: skip
check("nothing is left when everything is reached",
      record(unit(DIVIDE, ("int", "int")), real([7, 2], [1, 0], [101, 1])).unexercised == (), "")  # fmt: skip

plan = record(
    unit("def f(a):\n    if a == 1:\n        raise KeyboardInterrupt\n    if a == 2:\n        raise OSError\n    return a"),
    real([1], [2], [3], [4], ["x"]),
)
check("no usable result: left out, with the reason", list(shown(plan)) == ["[3]", "[4]"], plan.cases)
why = {item.input: item.reason for item in plan.left_out}
check("...a program that stopped", "stopped" in why[encode([1])], why)
check("...an error no port can be held to", "cannot be compared" in why[encode([2])], why)
check("...an input of the wrong type", "input 1" in why[encode(["x"])], why)
plan = record(unit("def f(a):\n    raise OSError"), real([1], [2]))
check("nothing usable at all: not recordable, no cases",
      plan.cases == () and "no input" in plan.not_recordable_reason and plan.unexercised is None, plan)  # fmt: skip
check("no inputs is a mistake of the caller", raises(ValueError, lambda: record(unit(SPEC.code), []), "no inputs"))
check("an origin of trap cannot be handed in", raises(ValueError, lambda: record(unit(SPEC.code), [Input([1], "trap")])))
check("too many inputs", raises(ValueError, lambda: record(unit(SPEC.code), real(*([n] for n in range(1001)))), "at most"))

# ---------------------------------------------------------------- functions that change

for label, code, params, expected in (
    ("a hidden random source", 'import os\ndef f(a):\n    return int.from_bytes(getattr(os, "ur" + "andom")(8), "big")',
     ("int",), "changes between runs"),
    ("a hidden clock in whole seconds", 'def f(a):\n    return int(getattr(__import__("ti" + "me"), "ti" + "me")())',
     ("int",), "changes between runs"),
    ("state kept between calls", "seen = []\ndef f(a):\n    seen.append(a)\n    return len(seen)", ("int",), "calls before it"),
    ("hash order", 'def f(a):\n    return hash("text")', ("int",), "changes between runs"),
):  # fmt: skip
    plan = record(unit(code, params), real([1], [2], [3]))
    check(f"not recordable: {label}", plan.cases == () and expected in (plan.not_recordable_reason or ""), plan)

calls = []
executor.execute = lambda *a, **k: calls.append(a) or real_execute(*a, **k)
CLOCK = "import datetime\ndef f(a):\n    datetime.date.today()\n    return a"
plan = record(unit(CLOCK), real([1], [2]))
check("a clock by name: refused without a run, and named",
      not calls and "uses today," in plan.not_recordable_reason and plan.cases == (), plan)  # fmt: skip
executor.execute = real_execute
plan = record(unit(CLOCK), real([1], [2]), assume_stable=True)
check("...unless told it is stable, with a warning",
      shown(plan) == {"[1]": 1, "[2]": 2} and any("today" in w for w in plan.warnings), plan)  # fmt: skip

NAMES = [
    ("python3", "import random", "random"),
    ("python3", "from time import monotonic as m", "time"),
    ("python3", "import os\nx = os.urandom(3)", "urandom"),
    ("python3", "import urllib.request", "urllib.request"),
    ("python3", "import numpy as np\nnp.random.rand()", "random"),
    ("python3", 'def f(x):\n    return f"{x.now()}"', "now"),
    ("python3", '"""random time"""\n# import random\nx = "import random"\nrandom_time = 1\ntime = 2', None),
    ("python3", "import datetime, uuid, urllib.parse\ndatetime.timedelta(1); uuid.uuid5", None),
    ("node", "Date.now()", "Date.now"),
    ("node", "new Date()", "new Date"),
    ("node", "new Date;", "new Date"),
    ("node", "const h = require('node:https')", "node:https"),
    ("node", 'import x from "net"', "net"),
    ("node", "`a ${Math.random()} b`", "Math.random"),
    ("node", "new Date(5); fetchRow(); // Math.random()\n/* fetch() */ 'Date.now()'; \"net\"", None),
    ("go", 'import (\n\t"fmt"\n\t"math/rand"\n)', "math/rand"),
    ("go", 'import "time"\nfunc f() int64 { return time.Now().Unix() }', "Now"),
    ("go", 'import "net/url"\nimport "time"\nvar d time.Duration\nvar s = "math/rand" // time.Now()', None),
    ("rust", "use std::time::SystemTime;", "SystemTime"),
    ("rust", "fn f<'a>(x: &'a str) { let i = Instant::now(); }", "Instant"),
    ("rust", '// Instant\nfn f() -> char { let s = r#"Instant"#; let b = "Instant"; \'I\' }', None),
    ("elixir", "Date.utc_today()", "utc_today"),
    ("elixir", ":rand.uniform(3)", "rand"),
    ("elixir", '"now #{System.os_time()}"', "os_time"),
    ("elixir", 'x = "System.os_time" # Date.utc_today()\nrandom = 1', None),
]
for language, code, expected in NAMES:
    found = rec._changing_name(language, code)
    check(f"{language} name {expected}: {code[:40]!r}", found == expected, found)

# ---------------------------------------------------------------- traps and the held-back set

many = record(unit("def f(a):\n    return a * 2"), real(*([n] for n in range(20))))
traps = [c for c in many.cases if c.origin == "trap"]
answers = {c.input: c.expected for c in many.cases if c.origin != "trap"}
check("there are traps, on inputs that are cases", traps and all(t.input in answers for t in traps), traps)
check("a trap's answer is wrong", all(t.expected != answers[t.input] for t in traps), traps)
given = [*real(*([n] for n in range(12))), *(Input([n], "generated") for n in range(12, 16)), *(Input([n], "edge") for n in range(16, 20))]
split = rec.record(unit("def f(a):\n    return a * 2"), given)
held = [c for c in split.cases if c.held_back]
check("a fifth is held back, and no trap", len(held) == 4 and all(c.origin != "trap" for c in held), held)
check("...half of them made here, none an edge value",
      sum(c.made for c in held) == 2 and all(c.origin != "edge" for c in held) and not any(c.made for c in split.cases if not c.held_back), held)  # fmt: skip
others = [rec.record(unit(SPEC.code), given) for _ in range(3)]
check("which ones is not fixed", len({tuple(c.input for c in p.cases if c.held_back) for p in others}) == 3)
only_edges = rec.record(unit(SPEC.code), [Input([n], "edge") for n in range(5)])
check("with nothing but edge values, the held-back one is made here", [c.made for c in only_edges.cases if c.held_back] == [True], only_edges.cases)
bare = rec.record(unit("def f():\n    return 1", ()), [Input([], "edge")])
check("a function without inputs: nothing to hold back, and the plan says so",
      not any(c.held_back for c in bare.cases) and any("only 0 case(s)" in w for w in bare.warnings), bare)  # fmt: skip
check("holding nothing back is warned about", any("held_back is 0" in w for w in many.warnings), many.warnings)
narrow = rec.record(unit('def f(s):\n    if s not in ("a", "b", "c", "0"):\n        raise OSError\n    return s', ("str",), "str"),
                    [Input([c], "edge") for c in "abc"])  # fmt: skip
check("edge values held back only when there is nothing else, with a warning",
      sum(c.held_back for c in narrow.cases) == 1 and any("easy to guess" in w for w in narrow.warnings)
      and len(narrow.left_out) == 0, narrow)  # fmt: skip

UNIT = uuid.uuid4()
inputs = [encode(i.args) for i in given]
hidden = tuple((c.input, c.origin) for c in held)
seen = frozenset(rec._shown_key(UNIT, text) for text in inputs if text not in dict(hidden))
again = rec.record(unit("def f(a):\n    return a * 2"), given, saved=SavedSplit(UNIT, seen, hidden))
check("recording again gives the same set, split included", again.preview()["sent"]["cases"] and sorted(map(str, again.preview()["sent"]["cases"]))
      == sorted(map(str, split.preview()["sent"]["cases"])), again.cases)  # fmt: skip
every = frozenset(rec._shown_key(UNIT, text) for text in inputs)
again = rec.record(unit("def f(a):\n    return a * 2"), given, held_back=0.9, saved=SavedSplit(UNIT, every, ()))
check("an input that was visible is never held back", all(c.made for c in again.cases if c.held_back)
      and any("fewer than asked" in w for w in again.warnings) is (sum(c.held_back for c in again.cases) < 18), again.cases)  # fmt: skip
# An input that was held back once stays that, whatever share is asked for now.
DOUBLE = unit("def f(a):\n    return a * 2")


def visible_in(plan):
    return {c.input for c in plan.cases if not c.held_back and c.origin != "trap"}


promised = {c.input for c in held if not c.made}
for share in (0, 0.2):
    again = rec.record(DOUBLE, given, held_back=share, saved=SavedSplit(UNIT, seen, hidden))
    check(f"what was held back stays so with a share of {share}", promised and not promised & visible_in(again), visible_in(again))
earlier = SavedSplit(UNIT, frozenset(), (), frozenset(rec._shown_key(UNIT, text) for text in promised))
again = rec.record(DOUBLE, given, held_back=0, saved=earlier)
check("... also when it is not among the cases any more", not promised & visible_in(again), visible_in(again))
both = SavedSplit(UNIT, earlier.held, (), earlier.held)
check("... unless it was visible as well", promised <= visible_in(rec.record(DOUBLE, given, held_back=0, saved=both)))
only = [Input(decode(text), "real") for text in sorted(promised)]
check("a plan of nothing else is refused, and says what is missing", raises(
    rec.PlanRefused, lambda: rec.record(DOUBLE, only, held_back=0, saved=earlier), "show_held_back"))
told = rec.record(DOUBLE, only, held_back=0, saved=earlier, show_held_back=True)
check("... or made when the owner says so, with a warning", visible_in(told) == promised
      and any("held back before" in w for w in told.warnings), (told.cases, told.warnings))
check("... and what is confirmed names each of them, but not to an agent",
      set(told.preview()["sent"]["shown_after_held_back"]) == promised
      and "held" not in json.dumps(told.agent_view()), told.preview()["sent"])
check("a plan that shows none says so", again.preview()["sent"]["shown_after_held_back"] == [])
unknown = rec.record(DOUBLE, only, held_back=0, show_held_back=True)
check("a plan that was not told what was held back names nothing, so saving it cannot show any",
      unknown.preview()["sent"]["shown_after_held_back"] == [] and not any("held back before" in w for w in unknown.warnings))
seen_ids = [c.id for c in split.cases if not c.held_back and c.origin != "trap"]
check("dropping the last visible case does not show a held-back one", raises(
    rec.PlanRefused, lambda: drop_cases(split, seen_ids), "show_held_back"))
told = drop_cases(split, seen_ids, show_held_back=True)
check("... unless the owner says so, and then only one", len(visible_in(told)) == 1
      and any("held back before" in w for w in told.warnings)
      and set(told.preview()["sent"]["shown_after_held_back"]) == visible_in(told), told.warnings)
later = drop_cases(told, [c.id for c in told.cases if c.held_back][:1])
check("... and what the owner agreed to stays agreed when the plan is edited again", visible_in(later) == visible_in(told), later.cases)
rest = [c.id for c in told.cases if not c.held_back and c.origin != "trap"]
check("... and nothing more than that", raises(rec.PlanRefused, lambda: drop_cases(told, rest), "show_held_back"))
alike = record(DOUBLE, real([1], [2], [3]))
alike = dataclasses.replace(alike, cases=tuple(dataclasses.replace(c, held_back=c.id == 1) for c in alike.cases if c.origin != "trap"))
met = mask_field(alike, (0,), 1, ids=[2])
check("a visible case that is masked into a held-back one goes, not the other way round",
      {c.id: c.held_back for c in met.cases if c.origin != "trap"} == {1: True, 3: False}, met.cases)  # fmt: skip
raised_hash = raises(ValueError, lambda: record(dataclasses.replace(unit(SPEC.code), source_hash="sha256:" + "a" * 64), real([1])), "source_hash")
check("a source hash of other code is refused", raised_hash)

RULES = (FloatRule(), FloatRule(4), FloatRule(2**62))
ANSWERS = [
    ("int", 0), ("int", 2**53 - 1), ("int", 2**60), ("int", -(2**70)), ("float", 0.0), ("float", -0.0), ("float", 0.1),
    ("float", 1e308), ("float", float("nan")), ("float", float("inf")), ("str", ""), ("bytes", b""), ("bool", True),
    ("null", None), ("int?", None), ("list[int]", []), ("list[float]", [1.0, 0.1]), ("map[str,int]", {}),
    ("map[int,list[int]]", {2**60: [2**61]}), ("list[null]", [None]), ("int", ErrorValue("type")), ("int", ErrorValue("range")),
]  # fmt: skip
for rule in RULES:
    wrong = [(k, v) for k, v in ANSWERS if fc._classify(
        fc._Result(value=v), fc._Result(value=decode(rec._trap_answer(encode(v), fc._type(k), rule))), rule)[0] != "mismatch"]  # fmt: skip
    check(f"every trap differs by the project's own rule, {rule.ulps} steps", not wrong, wrong)
near = decode(rec._trap_answer(encode(0.5), fc._type("float"), FloatRule(2**51)))
check("a trap inside the rule is not used", isinstance(near, float) and near != 0.5, near)
big = decode(rec._trap_answer(encode(2**60), fc._type("int"), FloatRule()))
check("a trap that rounding could excuse is not used", abs(big - 2**60) > 4 * 256, big)
check("the rule is shown and is part of what is confirmed",
      record(unit(SPEC.code), real([1]), float_rule=FloatRule(3)).preview()["sent"]["float_rule"] == {"ulps": 3})  # fmt: skip

# ---------------------------------------------------------------- coverage

ODD = """import functools
def helper(x):
    if x > 1000:
        return 0
    return x
def unused():
    return 1
@functools.lru_cache
def f(a):
    try:
        total = helper(
            a
        )
    except ValueError as exc:
        raise TypeError from exc
    while True:
        break
    with open("/dev/null") as handle:
        pass
    for item in [n for n in range(a)]:
        if item == 3:
            continue
        total += 1
    def inner():
        return 5
    return total if a else 0
"""
plan = record(unit(ODD), real([1], [2], [5]))
check("python: the parts not reached, helpers included, functions never used left out",
      plan.unexercised == ((4, 4), (14, 15), (25, 25)), (plan.unexercised, plan.not_recordable_reason, plan.left_out))  # fmt: skip
check("...and it says how it was measured", "by line" in plan.coverage and "partly" in plan.coverage, plan.coverage)
helped = "def g(a):\n    if a < 0:\n        return 0\n    return a\ndef f(a):\n    if a == 0:\n        return g(a)\n    return a"
rec._CHUNK = 1
plan = record(unit(helped), real([0], [1]))
rec._CHUNK = 50
check("...the same when the cases need more than one program", plan.unexercised == ((3, 3),), plan.unexercised)
plan = record(unit("f = int"), real([1], [2]))
check("a function it cannot look into is not measured, and never called complete",
      plan.cases and plan.unexercised is None and "not measured" in plan.coverage, plan)  # fmt: skip
plan = record(unit("import sys\ndef f(a):\n    sys.stdout.write('x' * 3)\n    return a"), real([1], [2]))
check("printing does not disturb it", plan.unexercised == (), plan.coverage)

if installed("node"):
    JS = """'use strict';
const note = "é😀";
function helper(x) {
  return x;
}
function f(a) {
  if (a > 100) {
    return 1;
  }
  const g = () => {
    return 7;
  };
  return a < -5 ? helper(a) :
    a + 1;
}
"""
    plan = record(unit(JS, language="node"), real([1], [2]))
    check("node: the blocks not reached", plan.unexercised == ((8, 8), (10, 11), (13, 13)), (plan.unexercised, plan.coverage))
    check("...with all of them reached but the inner function",
          record(unit(JS, language="node"), real([1], [101], [-9])).unexercised == ((10, 11),))  # fmt: skip
    plan = record(unit(JS + "f(1);\n", language="node"), real([1], [2]))
    check("node: already run while loading is not measured", plan.cases and plan.unexercised is None, plan.coverage)
    plan = record(unit("function f(a) { return a * 2 }", language="node"), real([2**51], [2**53 - 1], [1]))
    check("node: a result that may be rounded is left out", list(shown(plan)) == [f"[{2**51}]", "[1]"], plan)

if os.environ.get("CODECALC_TEST_COMPILED", "1") == "1":
    for language, name in (("go", "f"), ("rust", "f"), ("elixir", "f")):
        if installed(language):
            plan = record(unit(CONSTANT[language], language=language, name=name), real([1], [2]), timeout=120)
            check(f"{language}: recorded, and coverage said to be missing",
                  shown(plan) == {"[1]": 1, "[2]": 2} and plan.unexercised is None and language in plan.coverage, plan)  # fmt: skip

# ---------------------------------------------------------------- inputs

TESTS = '''
import pytest, app
from app import f as g, other
def test_a():
    assert g(1, "x") == 2
    assert app.f(2, b="y")
    app.f(*args)
    self.f(9, "no")
    g(len("a"), "z")
    f(3)
@pytest.mark.parametrize("n, want", [(4, object()), pytest.param(5, 1), (six, 1)])
@pytest.mark.parametrize("s", ["p", "q"])
def test_b(n, s, want):
    assert g(n, s) == want
'''
two = FunctionSpec("python3", "raise SystemExit\ndef f(a, b):\n    return a", "f", ("float", "str"), "float")
found = rec.inputs_from_tests(TESTS, two)
check("inputs come out of a test file without running it",
      [i.args for i in found.inputs] == [[1.0, "x"], [2.0, "y"], [4.0, "p"], [5.0, "p"], [4.0, "q"], [5.0, "q"]]
      or sorted(map(repr, (i.args for i in found.inputs)))
      == sorted(map(repr, [[1.0, "x"], [2.0, "y"], [4.0, "p"], [5.0, "p"], [4.0, "q"], [5.0, "q"]])), found.inputs)  # fmt: skip
ONE = """import pytest
@pytest.mark.parametrize("x,", [(1,), (2,)])
def test_a(x): f(x)
@pytest.mark.parametrize(["x"], [(3,), pytest.param(4)])
def test_b(x): f(x)
@pytest.mark.parametrize(("x",), [[5]])
def test_c(x): f(x)
@pytest.mark.parametrize("x", [6, 7])
def test_d(x): f(x)
"""
one = FunctionSpec("python3", "def f(a):\n    return a", "f", ("int",), "int")
apart = rec.inputs_from_tests(ONE, one)
check("one name in a list, or with a comma, takes the row apart",
      ([i.args for i in apart.inputs], apart.skipped) == ([[n] for n in range(1, 8)], []), apart)
LISTS = """import pytest
@pytest.mark.parametrize("x", [(1,), (2, 3)])
def test_a(x): f(x)
"""
apart = rec.inputs_from_tests(LISTS, dataclasses.replace(one, params=("list[int]",)))
check("... and one name alone takes it whole", [i.args for i in apart.inputs] == [[[1]], [[2, 3]]], apart)
check("...as real ones, of the declared types", all(i.origin == "real" and type(i.args[0]) is float for i in found.inputs))
check("...and what could not be read is listed", [line for line, _ in found.skipped] == [7, 9, 10, 14], found.skipped)
check("...only for Python", raises(ValueError, lambda: rec.inputs_from_tests("", unit("", language="go").spec), "pass them"))
check("...and not for a broken file", raises(ValueError, lambda: rec.inputs_from_tests("def (", two), "test file"))

WIDE = FunctionSpec("python3", "def f(*a): return 1", "f", ("int", "float", "str?", "list[bytes]", "map[str,list[int]]", "bool"), "int")  # fmt: skip
edges, made = rec.edge_inputs(WIDE), rec.generated_inputs(WIDE, 30, 7)
check("edge values reach each type", {0, -1, 2**53 - 1} <= {i.args[0] for i in edges}
      and None in [i.args[2] for i in edges] and [] in [i.args[3] for i in edges], len(edges))  # fmt: skip
check("generated inputs repeat for a seed", len(made) == 30 and made == rec.generated_inputs(WIDE, 30, 7)
      and made != rec.generated_inputs(WIDE, 30, 8), len(made))  # fmt: skip


def fits(language, inputs):
    port = fc._checked(dataclasses.replace(WIDE, language=language, code=""))
    return all(port.literals(i.args) for i in inputs)


check("...and every language can be given them", all(fits(name, edges + made) for name in fc._BUILDERS))
check("fewer languages, more values", any(i.args[1] == float("inf") for i in rec.edge_inputs(WIDE, languages=["go"]))
      and not any(i.args[1] == float("inf") for i in edges))  # fmt: skip
plan = record(unit(SPEC.code), real([2**70], [1]))
check("an input that a port cannot be given is warned about", any("a go port" in w for w in plan.warnings), plan.warnings)

# ---------------------------------------------------------------- masking

MAIL = """def f(user, note):
    if "@" in user["email"]:
        return user["email"].split("@")[0] + note
    return user["email"].upper()
"""
people = real(*([{"email": f"ann{n}@corp.example", "id": str(n)}, "hi"] for n in range(6)), [{"email": "ann0@corp.example", "id": "9"}, "hi"])
before = record(unit(MAIL, ("map[str,str]", "str"), "str"), people, held_back=0.2, seed=3)
after = mask_field(before, (0, "email"))
text = json.dumps(after.preview()["sent"])
check("a masked field is gone from everything that is sent", "corp" not in text and "ann" not in text, text)
check("the plan it came from is unchanged", "corp" in json.dumps(before.preview()["sent"]))


def true_to_original(plan, work):
    return all(decode(c.expected) == work(*decode(c.input)) for c in plan.cases if c.origin != "trap")


def mail(user, note):
    return user["email"].split("@")[0] + note if "@" in user["email"] else user["email"].upper()


check("masked cases are what the original does now", len(shown(after)) == 7 and true_to_original(after, mail), after.cases)
emails = [decode(c.input)[0]["email"] for c in after.cases if c.origin != "trap" and not c.made]
check("equal values stay equal and different ones different",
      emails[0] == emails[6] and len(set(emails)) == 6, emails)  # fmt: skip
check("coverage is measured again", before.unexercised == ((4, 4),) and after.unexercised == ((3, 3),), after.unexercised)
fixed = mask_field(before, (0, "email"), "who@x.example")
check("a replacement of one's own", true_to_original(fixed, mail) and fixed.unexercised == ((4, 4),), fixed.cases)
visible = {c.input for c in after.cases if not c.held_back and c.origin != "trap"}
check("no held-back case equals a visible one", not visible & {c.input for c in after.cases if c.held_back})

same = mask_field(mask_field(before, (0, "email"), "z"), (0, "id"), "1", show_held_back=True)
check("cases that become the same are one, and a visible one",
      len(shown(same)) == 1 and not any(c.held_back for c in same.cases)
      and sum("same as another" in i.reason for i in same.left_out) == 6, same)  # fmt: skip

# An unmasked case that already looks like a stand-in, held back or visible.
trick = record(unit("def f(s):\n    return s", ("str",), "str"), real(["masked-1"], ["masked-2"], ["private"], ["other"]))
target = [c.id for c in trick.cases if c.origin != "trap" and decode(c.input) in (["private"], ["other"])]
masked = mask_field(trick, (0,), ids=target)
check("a stand-in is never a value that another case has", len(shown(masked)) == 4, masked.cases)

held_two = dataclasses.replace(trick, cases=tuple(dataclasses.replace(c, held_back=c.id in (1, 2)) for c in trick.cases))
masked = mask_field(held_two, (0,), "same", ids=[1, 3])
check("where a held-back and a visible case meet, the visible one stays",
      {c.id: c.held_back for c in masked.cases if c.origin != "trap"} == {2: True, 3: False, 4: False}, masked.cases)  # fmt: skip

numbers = record(unit("def f(a):\n    return a + 1000"), real([4111], [4112], [1]))
masked = mask_field(numbers, (0,))
check("numbers too", true_to_original(masked, lambda a: a + 1000) and not {4111, 4112} & {decode(c.input)[0] for c in masked.cases})

rows_plan = record(unit('def f(r):\n    return [x["n"] for x in r]', ("list[map[str,str]]",), "list[str]"),
                   real([[{"n": "Zoe"}, {"n": "Yan"}]], [[]]))  # fmt: skip
masked = mask_field(rows_plan, (0, EACH, "n"))
check("every element of a list", "Zoe" not in repr(masked.cases) and "Yan" not in repr(masked.cases) and len(shown(masked)) == 2)

partial = mask_field(before, (0, "email"), ids=[before.cases[0].id])
check("a masked value that is still somewhere else is warned about, without showing it",
      any("still in case" in w for w in partial.warnings) and "corp" not in str(partial.warnings), partial.warnings)  # fmt: skip
for label, code, value, rest, there in (
    ("a number inside text", 'def f(a, s):\n    return s', 4111, "card 4111.", True),
    ("part of a longer number", 'def f(a, s):\n    return s', 4111, "card 141112", False),
    ("upper case", 'def f(a, s):\n    return s', "Zoe", "hello ZOE!", True),
    ("bytes as text", 'def f(a, s):\n    return s', b"Zoe", "hello zoe", True),
    ("a letter", 'def f(a, s):\n    return s', "e", "hello", False),
):
    kind = type(value).__name__
    masked = mask_field(record(unit(code, (kind, "str"), "str"), real([value, rest])), (0,))
    check(f"a masked value elsewhere: {label}", any("still in case" in w for w in masked.warnings) is there, masked.warnings)
masked = mask_field(record(unit("def f(m):\n    return 1", ("map[str,str]",)), real([{"Zoe": "Zoe"}])), (0, "Zoe"))
check("...as a key", any("still in case" in w for w in masked.warnings), masked.warnings)
check("a field no case has", raises(ValueError, lambda: mask_field(before, (0, "phone")), "no chosen case"))
check("a replacement of another type", raises(ValueError, lambda: mask_field(before, (0, "email"), 5), "cannot go there"))
check("a trap cannot be masked or dropped", raises(ValueError, lambda: drop_cases(before, [-1]), "trap"))

picky = record(unit('def f(s):\n    if s == "bad":\n        raise OSError\n    return s', ("str",), "str"), real(["one"], ["two"], ["six"]))
masked = mask_field(picky, (0,), "bad", ids=[1])
check("a masked case without a usable result is left out, not guessed",
      list(shown(masked)) == ["['two']", "['six']"] and any("cannot be compared" in i.reason for i in masked.left_out), masked)  # fmt: skip
shaky = record(unit('def f(s):\n    return hash(s) if s == "bad" else 1', ("str",), "int"), real(["one"], ["two"]))
masked = mask_field(shaky, (0,), "bad", ids=[1])
check("masking that shows the function changes makes it not recordable",
      masked.cases == () and "changes between runs" in masked.not_recordable_reason, masked)  # fmt: skip

fewer = drop_cases(split, [c.id for c in split.cases if c.held_back])
check("dropping cases keeps a held-back set and traps",
      len(shown(fewer)) == 18 and any(c.held_back for c in fewer.cases) and any(c.origin == "trap" for c in fewer.cases))  # fmt: skip
gone = fewer.left_out[0].input
check("a dropped case is not sent, not even as a trap", gone not in repr(fewer.preview()["sent"]["cases"]))
none = drop_cases(many, [c.id for c in many.cases if c.origin != "trap"])
check("dropping all of them", none.cases == () and "removed" in none.not_recordable_reason, none)

# ---------------------------------------------------------------- the review and the confirmation

view = before.preview()
check("the preview is JSON", json.loads(json.dumps(view)) == view)
check("...it lists every case that would be sent, traps and held-back ones included",
      len(view["sent"]["cases"]) == len(before.cases) == len(view["readable"])
      and {c["origin"] for c in view["sent"]["cases"]} == {"real", "trap"})  # fmt: skip
check("...the source code and the seed are not in it", "split(" not in json.dumps(view) and "seed" not in json.dumps(view))
agent = json.dumps(split.agent_view())
hidden_text = [json.dumps(c.input) for c in split.cases if c.held_back]
check("what an agent may see holds no hidden case, no count of them and no digest",
      len(split.agent_view()["visible"]["cases"]) == 18 and not any(t in agent for t in hidden_text)
      and "trap" not in agent and "held" not in agent and "unexercised" not in agent and split.digest not in agent, agent)  # fmt: skip
yes = confirm(before, view["digest"])
Refused = rec.PlanRefused
check("a yes to an older plan is not a yes to this one", raises(Refused, lambda: confirm(after, view["digest"]), "show it again"))
check("a confirmed plan cannot be made by hand", raises(Refused, rec.ConfirmedPlan))


class FakeTx:
    """Answers the few statements that save sends itself."""

    def __init__(self, existing=0, shown=0):
        self.existing, self.shown, self.log = existing, shown, []

    @contextlib.contextmanager
    def savepoint(self):
        try:
            yield
        except BaseException:
            self.log.clear()
            raise

    def value(self, sql, *params):
        return self.shown

    def execute(self, sql, *params):
        self.log.append((sql.split()[0], params))
        return 1


written = []
originals = {name: getattr(rows, name) for name in ("put_unit", "_insert_cases", "cases_besides", "_delete_cases_besides")}
to_json = rec.to_json
rows.put_unit = lambda tx, project_id, **fields: tx.log.append(("put_unit", fields)) or UNIT
rows._insert_cases = lambda tx, unit_id, cases: written.extend(cases) or len(cases)
rows.cases_besides = rows._delete_cases_besides = lambda tx, unit_id, hashes: tx.existing
rec.to_json = json.dumps

tx = FakeTx()
saved = save(tx, yes)
check("a confirmed plan is written as shown",
      [(encode(c.args), encode(c.expected), c.origin, c.held_back) for c in written]
      == [(c["input"], c["expected"], c["origin"], c["held_back"]) for c in view["sent"]["cases"]]
      and saved == rec.Saved(UNIT, len(before.cases), 0), written)  # fmt: skip
check("...with its rule and its reports", tx.log[0][1]["float_rule"] == FloatRule()
      and tx.log[-1] == ("update", (None, "[[4, 4]]", UNIT)), tx.log)  # fmt: skip


def refused(confirmed, text, error=Refused, **options):
    written.clear()
    tx = FakeTx(**options)
    return raises(error, lambda: save(tx, confirmed), text) and not written and not tx.log


check("a plan that was not confirmed is refused", refused(before, "not been confirmed"))
for how, copied in (("copied", copy.copy), ("pickled", lambda c: pickle.loads(pickle.dumps(c))),  # noqa: S301
                    ("built without confirm", lambda c: object.__new__(rec.ConfirmedPlan))):
    try:
        other = copied(yes)
    except Exception:
        other = None
    check(f"a confirmed plan that was {how} is refused", refused(other, "not been confirmed"))
changed = confirm(after, after.digest)
changed.plan = before
check("a plan swapped after the yes is refused", refused(changed, "changed after"))
for field, value in (
    ("cases", (dataclasses.replace(before.cases[0], expected=encode("other")), *before.cases[1:])),
    ("float_rule", FloatRule(9)), ("unexercised", ()), ("unit", dataclasses.replace(before.unit, file_path="b")),
    ("not_recordable_reason", "x"),
):  # fmt: skip
    edited = dataclasses.replace(before)
    agreed = confirm(edited, edited.digest)
    object.__setattr__(edited, field, value)
    check(f"a plan whose {field} changed after the yes is refused", refused(agreed, "changed after"))

check("other recorded cases are not removed without being told", refused(yes, "3 recorded", rec.ExistingCases, existing=3))
check("a held-back case that was visible is not saved", refused(yes, "saved_split", rec.AlreadyShown, shown=1))
written.clear()
saved = save(FakeTx(existing=3), yes, replace_existing=True)
check("...and are counted when they are", saved.removed == 3 and written, saved)

for name, value in originals.items():
    setattr(rows, name, value)
rec.to_json = to_json

# ---------------------------------------------------------------- the only way in


def names_in(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        for field in ("id", "attr", "name"):
            if isinstance(getattr(node, field, None), str):
                yield getattr(node, field)


writers, sql_writers = set(), set()
for path in sorted((REPO_ROOT / "codecalc").rglob("*.py")):
    place = path.relative_to(REPO_ROOT / "codecalc").as_posix()
    for name in names_in(path):
        if name == "_insert_cases":
            writers.add(place)
        if "insert into codecalc.cases" in " ".join(name.lower().split()):
            sql_writers.add(place)
check("only save can reach the function that writes cases", writers == {"project/record.py", "project/recording.py"}, writers)
check("...and no other SQL writes them", sql_writers <= {"project/record.py"}, sql_writers)
calls = [n for n in ast.walk(ast.parse(pathlib.Path(rec.__file__).read_text(encoding="utf-8")))
         if isinstance(n, ast.FunctionDef) and "_insert_cases" in ast.unparse(n)]  # fmt: skip
check("...inside recording.py it is save", [n.name for n in calls] == ["save"], [n.name for n in calls])
check("no tool reaches it", not {"server.py", "tools.py", "project/tools.py"} & writers)

# ---------------------------------------------------------------- Postgres


def postgres():
    from _project_db import NoPostgresError, has_pooler, new_database, query

    from codecalc.project.database import Address, Database

    try:
        urls = [new_database(pooled=pooled) for pooled in ((False, True) if has_pooler() else (False,))]
    except (ImportError, NoPostgresError) as exc:
        if os.environ.get("CODECALC_TEST_POSTGRES") == "required":
            check("Postgres is there", False, exc)
        print(f"SKIP Postgres: {exc}")
        return
    for url in urls:
        on_postgres(url, Database(Address.parse(url)), query)


def on_postgres(url, db, query):
    with db.transaction() as tx:
        project = rows.create_project(tx, name="p", source_language="python3")

    def put(plan, **options):
        with db.transaction() as tx:
            return save(tx, confirm(plan, plan.digest), **options)

    mine = dataclasses.replace(unit(MAIL, ("map[str,str]", "str"), "str"), project_id=project)
    plan = record(mine, people, float_rule=FloatRule(2), held_back=0.3)
    after_rule = record(mine, people[:3], float_rule=FloatRule(7))
    saved = put(plan)
    stored = query(url, "select input, expected, origin, false from codecalc.cases union all select input, expected, origin, origin <> 'trap' from codecalc.hidden_cases")
    check("Postgres holds exactly what was shown", sorted(stored) == sorted(
        (c.input, c.expected, c.origin, c.held_back) for c in plan.cases) and saved.added == len(plan.cases), stored)  # fmt: skip
    check("...and the reports and the rule", query(
        url, "select unexercised, not_recordable_reason, float_rule from codecalc.units") == [([[4, 4]], None, {"ulps": 2})])  # fmt: skip
    check("saving it again changes nothing", put(plan) == rec.Saved(saved.unit_id, 0, 0))
    with db.transaction() as tx:
        job = rows.add_job(tx, saved.unit_id, "node")
        with contextlib.suppress(rec.ExistingCases, rec.HeldBackBefore):
            save(tx, confirm(after_rule, after_rule.digest))
    check("a refused save leaves nothing behind, even when the caller goes on",
          query(url, "select float_rule from codecalc.units") == [({"ulps": 2},)] and job, "")  # fmt: skip
    with db.transaction() as tx:
        split = saved_split(tx, mine)
    same = record(mine, people, float_rule=FloatRule(2), held_back=0.3, saved=split)
    check("recording an unchanged function again changes nothing",
          len(split.hidden) == 2 and put(same) == rec.Saved(saved.unit_id, 0, 0), (split.hidden, same.cases))  # fmt: skip
    swapped = dataclasses.replace(plan, cases=tuple(
        dataclasses.replace(c, held_back=not c.held_back) if c.origin != "trap" else c for c in plan.cases))  # fmt: skip
    check("hiding what was visible is refused", raises(rec.AlreadyShown, lambda: put(swapped, replace_existing=True)))
    put(drop_cases(plan, [c.id for c in plan.cases if c.origin != "trap" and not c.held_back][:1]), replace_existing=True)
    check("...even after the visible case was deleted", raises(rec.AlreadyShown, lambda: put(swapped, replace_existing=True)))
    put(plan, replace_existing=True)
    # The other way round: held back once, and now visible in a plan that does not know it.
    hidden_one = [Input(decode(next(c.input for c in plan.cases if c.held_back and not c.made)), "real")]
    blind = record(mine, hidden_one, float_rule=FloatRule(2))
    check("showing what was held back is refused", raises(
        rec.HeldBackBefore, lambda: put(blind, replace_existing=True), "show_held_back"))
    none_held = dataclasses.replace(plan, _settings=dataclasses.replace(plan._settings, held_back=0))
    put(drop_cases(none_held, [c.id for c in plan.cases if c.held_back]), replace_existing=True)
    check("...even after the held-back case was deleted", raises(rec.HeldBackBefore, lambda: put(blind, replace_existing=True)))
    with db.transaction() as tx:
        split = saved_split(tx, mine)
    check("...and the next plan knows it", not split.hidden and raises(
        rec.PlanRefused, lambda: record(mine, hidden_one, float_rule=FloatRule(2), saved=split), "show_held_back"))
    blanket = record(mine, hidden_one, float_rule=FloatRule(2), show_held_back=True)
    check("...the flag does not help a plan that does not know what it shows", raises(
        rec.HeldBackBefore, lambda: put(blanket, replace_existing=True), "saved_split"))
    another = dict(hidden_one[0].args[0], id="late")
    told = record(mine, [*hidden_one, Input([another, "hi"], "real")], float_rule=FloatRule(2), saved=split, show_held_back=True)
    key = rec._shown_key(saved.unit_id, encode([another, "hi"]))
    query(url, f"insert into codecalc.held_inputs (unit_id, hash) select id, '{key}' from codecalc.units returning 1")  # noqa: S608
    check("...nor for an input that was held back after the plan was made", raises(
        rec.HeldBackBefore, lambda: put(told, replace_existing=True), "1 visible"))
    query(url, f"delete from codecalc.held_inputs where hash = '{key}' returning 1")  # noqa: S608
    told = record(mine, hidden_one, float_rule=FloatRule(2), saved=split, show_held_back=True)
    put(told, replace_existing=True)
    with db.transaction() as tx:
        split = saved_split(tx, mine)
    check("...unless the owner says so, and from then on it was visible", split.was_shown(encode(hidden_one[0].args))
          and not split.was_held(encode(hidden_one[0].args)))
    file = "src/three.py"
    fresh = record(dataclasses.replace(mine, file_path=file), people, float_rule=FloatRule(2), held_back=0.3)
    mine, plan = dataclasses.replace(mine, file_path=file), fresh
    query(url, "delete from codecalc.units returning 1")
    put(plan)
    stored = query(url, "select input, expected, origin, false from codecalc.cases union all select input, expected, origin, origin <> 'trap' from codecalc.hidden_cases")
    masked = mask_field(plan, (0, "email"))
    check("other cases are kept unless told", raises(rec.ExistingCases, lambda: put(masked)))
    check("...untouched", sorted(query(url, "select input, expected, origin, false from codecalc.cases union all select input, expected, origin, origin <> 'trap' from codecalc.hidden_cases")) == sorted(stored))
    again = put(masked, replace_existing=True)
    left = repr(query(url, "select input, expected from codecalc.cases union all select input, expected from codecalc.hidden_cases"))
    check("...and replaced when told", again.removed == len(plan.cases) and "corp" not in left, again)
    put(record(dataclasses.replace(mine, spec=dataclasses.replace(mine.spec, code="import random\n" + MAIL),
        source_hash=rows.source_hash("import random\n" + MAIL)), people),
        replace_existing=True)  # fmt: skip
    check("a function that cannot be recorded is stored with its reason and no cases", query(
        url, "select not_recordable_reason like '%random%', unexercised from codecalc.units") == [(True, None)]
        and query(url, "select (select count(*) from codecalc.cases) + (select count(*) from codecalc.hidden_cases)") == [(0,)])  # fmt: skip
    # Two machines save the same function for the first time at once.
    fresh = [record(dataclasses.replace(mine, file_path="src/two.py"), real([{"email": who}, "x"])) for who in ("a@b", "c@d")]
    first_in, outcomes = threading.Barrier(2), []

    def machine(plan):
        first_in.wait(60)
        try:
            outcomes.append(db.run(lambda tx: save(tx, confirm(plan, plan.digest))).added)
        except rec.ExistingCases:
            outcomes.append("told")

    threads = [threading.Thread(target=machine, args=(plan,)) for plan in fresh]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    held = query(url, "select (select count(*) from codecalc.cases c where c.unit_id = u.id) + (select count(*) from "
                 "codecalc.hidden_cases c where c.unit_id = u.id) from codecalc.units u where u.file_path = 'src/two.py'")
    check("two first saves at once: one is told, and the sets do not mix",
          sorted(map(str, outcomes)) == ["2", "told"] and held == [(2,)], (outcomes, held))  # fmt: skip
    db.close()


postgres()

print(
    f"\n=== {len(FAILS)} FAILURES in {COUNT[0]} checks ==="
    if FAILS
    else f"\n=== ALL {COUNT[0]} CHECKS PASS: project recording ==="
)
sys.exit(1 if FAILS else 0)
