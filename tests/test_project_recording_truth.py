"""What codecalc/project/recording.py accepts as the truth about a function.

Every function here gives an answer that is not the function's own: it comes
from an earlier call, the clock, chance or the machine. None may be recorded
without a word. The same goes for reasons, which are sent: no source text.
"""

from __future__ import annotations

import os
import pathlib
import sys
import uuid

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT)]

from _project_db import stop_after

from codecalc import executor, registry
from codecalc import function_check as fc
from codecalc.function_check import FunctionSpec
from codecalc.project import record as rows
from codecalc.project import recording as rec
from codecalc.project.recording import Input, Unit

FAILS = []
COUNT = [0]
stop_after()
sys.stdout.reconfigure(errors="backslashreplace")


def check(name, cond, detail=""):
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else str(detail)[:700]}")
    if not cond:
        FAILS.append(name)


def plan_of(language, code, inputs, params=("int",), returns="int", **options):
    spec = FunctionSpec(language, code, "f", tuple(params), returns)
    unit = Unit(uuid.uuid4(), spec, "src/f.x", "b" * 40, rows.source_hash(code))
    options = {"held_back": 0, "timeout": 60, **options}
    return rec.record(unit, [Input([a], "real") for a in inputs], **options)


def refused(label, language, code, inputs=(1, 2, 3), says="", **options):
    plan = plan_of(language, code, inputs, **options)
    reason = plan.not_recordable_reason or ""
    check(f"{language}, refused: {label}", plan.cases == () and says in reason, (reason, plan.cases, plan.left_out, plan.warnings))


def warned(label, language, code, name, **options):
    plan = plan_of(language, code, (1, 2), **options)
    check(f"{language}, warned: {label}", plan.cases and any(name in w for w in plan.warnings),
          (plan.not_recordable_reason, plan.left_out, plan.warnings))  # fmt: skip


def installed(language, constant):
    """Only a language that is not there is left out. One that is there and does
    not work is a failure."""
    if not registry.which({"rust": "rustc"}.get(language, language)):
        print(f"SKIP {language}: not installed")
        return False
    raw = fc.verify_function(*[FunctionSpec(language, constant, "f", ("int",), "int")] * 2, [[1]], timeout=120)
    check(f"{language} is installed, and works here", raw["passed"], raw["reason"])
    return raw["passed"]


print(f"backend: {executor.backend()}")

# ---------------------------------------------------------------- earlier calls

FLIP = "sign = 1\ndef f(a):\n    global sign\n    sign = -sign\n    return a * -sign"
for count in (1, 2, 3, 4, 5):
    refused(f"flips a global, {count} input(s)", "python3", FLIP, tuple(range(1, count + 1)), "calls before it")
LATE = "seen = set()\ndef f(a):\n    seen.add(a)\n    return a + (7 in seen and a == 3)"
refused("one input changes the answer to another", "python3", LATE, (1, 2, 3, 4, 7), "calls before it")
plan = plan_of("python3", "def f(a):\n    return a", range(30))
alone = [c.id for c in plan.cases if c.alone]
check("a sample ran alone, and the plan says which", 20 <= len(alone) < 30 and plan.preview()["ran_alone"] == alone, alone)
plan = plan_of("python3", "def f(a):\n    return a", range(5))
check("few cases: all of them did", plan.preview()["ran_alone"] == [1, 2, 3, 4, 5], plan.preview()["ran_alone"])

# ---------------------------------------------------------------- the machine and the clock, python

MACHINE = "that is not in its inputs"
for label, code in {
    "local time zone": "import datetime\ndef f(a):\n    return datetime.datetime.fromtimestamp(a * 86400).hour",
    "HOME": "import os\ndef f(a):\n    return a + len(os.path.expanduser('~') + 'x' * (os.environ['HOME'] > '/m'))",
    "a clock under another name": "import logging\ndef f(a):\n    return int(logging.time.time() // 86400)",
    "a day through getattr": "import datetime\ndef f(a):\n    return getattr(datetime.date, 'to' + 'day')().toordinal()",
    "the year through getattr": "import datetime\ndef f(a):\n    return getattr(datetime.datetime, 'n' + 'ow')().year",
}.items():
    refused(label, "python3", code, says=MACHINE)
# The name of the sandbox's own folder is random, so the reason may be chance.
refused("working folder", "python3", "import os\ndef f(a):\n    return a + len(os.getcwd())")
UNORDERED = "def f(a):\n    return list(set(a))[0]"
missed = [n for n in range(12) if plan_of("python3", UNORDERED, [["left", "right"]], ("list[str]",), "str").cases]
check("python3, refused every time: the order of a small set", not missed, missed)
for label, code, name in (
    ("CPU count", "import os\ndef f(a):\n    return a + 0 * (os.cpu_count() or 1)", "cpu_count"),
    ("host name", "import socket as s\ndef f(a):\n    return a + 0 * len(s.gethostname())", "gethostname"),
    ("a file of the machine", "def f(a):\n    return a + 0 * len('/etc/hostname')", "path"),
    ("a file", "def f(a):\n    open('/dev/null').close()\n    return a", "open"),
):  # fmt: skip
    warned(label, "python3", code, name, assume_stable=True)
plan = plan_of("python3", "import datetime, zoneinfo, decimal\ndef f(a):\n    d = datetime.date(2020, 2, 29) + datetime.timedelta(a)\n"
               "    return d.toordinal() if isinstance(d, datetime.date) else 0", (1, 2))  # fmt: skip
check("python3: date arithmetic without a clock is recorded", len(plan.cases) == 4 and "clock" not in str(plan.warnings), plan)
PURE = """import calendar, dataclasses, datetime, decimal, json, logging, pickle, re, tempfile, threading, uuid
UTC = datetime.timezone.utc
def f(a):
    d = datetime.datetime(2024, 2, 28, 23, a, tzinfo=UTC)
    later = pickle.loads(pickle.dumps(d + datetime.timedelta(days=1)))
    back = datetime.datetime.fromisoformat(d.isoformat())
    return "|".join([repr(later), d.strftime("%A %d %B %Y %j %Z"), str(d.timestamp()), str(back == d), later.isoformat(),
                     str(calendar.monthrange(2024, a)), str(decimal.Decimal(a) / 3), json.dumps({"a": a}),
                     datetime.datetime.fromtimestamp(a, UTC).isoformat(), str(datetime.datetime.strptime("3 May 2020", "%d %B %Y")),
                     str(uuid.uuid5(uuid.NAMESPACE_DNS, str(a))), type(d).__name__])
"""
plan = plan_of("python3", PURE, (1, 2), returns="str")
check("python3: ordinary use of the standard library is not refused", len(plan.cases) == 4, (plan.not_recordable_reason, plan.left_out))
check("the preview says what cannot be detected", "cannot" in plan.preview()["limits"], plan.preview().get("limits"))

# ---------------------------------------------------------------- the other languages

if installed("node", "function f(a) { return a }"):
    for label, code in {
        "the clock by Intl": "function f(a) { return Number(new Intl.DateTimeFormat('en', {year: 'numeric'}).format()) }",
        "the clock by a quoted name": "function f(a) { return Math.floor(Date['now']() / 864e5) }",
        "local time": "'use strict';\nfunction f(a) { return new Date(a * 864e5).getHours() }",
        "the environment": "function f(a) { return a + process.env.HOME.length }",
    }.items():
        refused(label, "node", code, says=MACHINE)
    refused("the working folder", "node", "function f(a) { return a + process.cwd().length }")      # as for python
    refused("the flipped sign", "node", "let s = 1; function f(a) { s = -s; return a * -s }", says="calls before it")
    warned("process.env", "node", "function f(a) { return a + 0 * Object.keys(process.env).length }", "process.env")
    plan = plan_of("node", "'use strict';\nfunction f(a) { const d = new Date(Date.UTC(2020, 1, a)); return d instanceof Date && "
                   "d.constructor === Date && this === undefined ? d.getUTCDate() : -1 }", (1, 2))  # fmt: skip
    check("node: a date without a clock is recorded", [c.expected for c in plan.cases[:2]] == ['["i","1"]', '["i","2"]'], plan)

if os.environ.get("CODECALC_TEST_COMPILED", "1") == "1":
    if installed("go", "func f(a int64) int64 { return a }"):
        refused("the clock through a variable", "go", 'import "time"\nfunc f(a int64) int64 { n := time.Now; return n().Unix() / 86400 }',
                says="Now")  # fmt: skip
        ORDER = 'func f(a int64) string { m := map[string]int{"l": 1, "r": 2}; for k := range m { return k }; return "" }'
        missed = [n for n in range(4) if plan_of("go", ORDER, [1], returns="str").cases]
        check("go, refused every time: the order of a map of two", not missed, missed)
        refused("local time", "go", 'import "time"\nfunc f(a int64) int64 { return int64(time.Unix(a*86400, 0).Hour()) }', says=MACHINE)
        refused("HOME", "go", 'import "os"\nfunc f(a int64) int64 { return a + int64(len(os.Getenv("HOME"))) }', says=MACHINE)
        for label, code in {
            "a variable": 'import (\n\t"os" // the env\n)\n\nvar home = os.Getenv("HOME")\n',
            "init": 'import "strings"\nimport "os"; var home string\nfunc init() { home = strings.Clone(os.Getenv("HOME")) }\n',
            "a variable before its helper": 'import "os"\nvar home = read()\nfunc read() string { return os.Getenv("HOME") }\n',
        }.items():
            refused(f"HOME, kept from the start of the program in {label}", "go",
                    code + "func f(a int64) int64 { return a + int64(len(home)) }", says=MACHINE)  # fmt: skip
        refused("the working folder, kept from the start", "go",
                'import "os"\nvar at, _ = os.Getwd()\nfunc f(a int64) int64 { return a + int64(len(at)) }')  # fmt: skip
        plan = plan_of("go", 'package port\n\nimport "strings"\n\nvar table = strings.Fields("a b c")\n'
                       "func f(a int64) int64 { return a + int64(len(table)) }", (1, 2))  # fmt: skip
        check("go: a value that does not depend on the machine may be kept from the start",
              [c.expected for c in plan.cases[:2]] == ['["i","4"]', '["i","5"]'], (plan.not_recordable_reason, plan.left_out))
        warned("CPU count", "go", 'import "runtime"\nfunc f(a int64) int64 { return a + 0*int64(runtime.NumCPU()) }', "runtime")
    if installed("rust", "fn f(a: i64) -> i64 { a }"):
        refused("HOME", "rust", 'fn f(a: i64) -> i64 { a + std::env::var("HOME").unwrap().len() as i64 }', says=MACHINE)
        refused("the working folder", "rust",
                "fn f(a: i64) -> i64 { a + std::env::current_dir().unwrap().to_str().unwrap().len() as i64 }")  # fmt: skip
        warned("the CPU count", "rust",
               "fn f(a: i64) -> i64 { a + 0 * std::thread::available_parallelism().unwrap().get() as i64 }", "available_parallelism")  # fmt: skip
    if installed("elixir", "defmodule Port do\n  def f(a), do: a\nend"):
        refused("the date from Erlang", "elixir", "defmodule Port do\n  def f(_), do: elem(:erlang.date(), 2)\nend", says="date")
        refused("HOME", "elixir", 'defmodule Port do\n  def f(a), do: a + String.length(System.get_env("HOME"))\nend', says=MACHINE)
        warned("the environment", "elixir", "defmodule Port do\n  def f(a), do: a + 0 * map_size(System.get_env())\nend", "System")

# ---------------------------------------------------------------- reasons hold no source text

for language, code, name in (
    ("python3", 'def f(a):\n    return connect("postgres://u:hunter2@db").now()', "now"),
    ("python3", "from time import hunter2", "time"),
    ("python3", "def f(a):\n    return hunter2.today()", "today"),
    ("go", 'import "net/hunter2"\nfunc f(a int64) int64 { return hunter2.Now() }', "Now"),
    ("node", "function f(a) { hunter2(Date.now()) }", "Date.now"),
    ("elixir", "Hunter2.utc_now()", "utc_now"),
):
    plan = plan_of(language, code, (1,))
    reason = plan.not_recordable_reason or ""
    check(f"{language}: the reason names {name} and nothing of the code",
          f"uses {name}," in reason and "hunter2" not in repr(plan.preview()["sent"]).lower(), reason)  # fmt: skip

print(
    f"\n=== {len(FAILS)} FAILURES in {COUNT[0]} checks ==="
    if FAILS
    else f"\n=== ALL {COUNT[0]} CHECKS PASS: what is recorded is true ==="
)
sys.exit(1 if FAILS else 0)
