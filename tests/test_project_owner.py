"""The owner's commands `codecalc project record` and `judge`, as a person gives
them: a process of their own, a real Postgres, the key typed or piped in.

Needs Postgres (see _project_db), and what test_project_confined.py needs. Root is
refused by the commands themselves, so give this file as an ordinary user.

CODECALC_TEST_CONFINED=refused is for a computer that restricts namespaces: both
commands have to refuse there before they ask for the key, and nothing else is run.
"""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import platform
import pty
import re
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from typing import ClassVar

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT)]

from _project_db import new_database, password_of, query, require_postgres

from codecalc.function_check import FloatRule, FunctionSpec, running_with
from codecalc.project import claims, confined, owner, record
from codecalc.project.database import Address, Database
from codecalc.project.errors import Unavailable
from codecalc.values import decode, encode

FAILS: list[str] = []
COUNT = [0]
# A shell that starts this in the background has it ignore Ctrl-C, and the commands
# below would inherit that.
signal.signal(signal.SIGINT, signal.default_int_handler)


def check(name: str, cond: object, detail: object = "") -> None:
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else str(detail)[:3000]}", flush=True)
    if not cond:
        FAILS.append(name)


@contextlib.contextmanager
def swapped(what: object, name: str, value: object):
    before = getattr(what, name)
    setattr(what, name, value)
    try:
        yield
    finally:
        setattr(what, name, before)


def raised(work) -> BaseException | None:
    try:
        work()
    except Exception as exc:
        return exc
    return None


# ---- what needs neither a database nor a program ------------------------------

for name, code, found in (
    ("area", "def area(w): pass", "area"), ("unit_price", "func UnitPrice(a int64) int64 {", "UnitPrice"),
    ("unit_price", "function unitPrice(a) {", "unitPrice"), ("unitPrice", "fn unit_price(a: i64)", "unit_price"),
    ("area", "// areas\nfunction size(w) {", None), ("parseURL", "def parse_url(text):", "parse_url"),
):  # fmt: skip
    try:
        got = owner.port_name("x", name, code)
    except owner.CodeNotHere:
        got = None
    check(f"{name} in {code!r:.30} is {found}", got == found, got)

folder = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-ports-"))
(folder / "in").mkdir()
(folder / "in/port.py").write_bytes(b"x = 1\r\n")
(folder / "outside").symlink_to("/etc")
(folder / "in/link.py").symlink_to("port.py")
os.mkfifo(folder / "pipe")
check("a port is read from inside the repository", owner._read_inside(folder, "in/port.py") == b"x = 1\r\n")
for path in ("outside/hostname", "in/link.py", "../" + folder.name + "/in/port.py", str(folder / "in/port.py"), "", "in", "pipe",
             "in/none.py", "in/port.py/x", "a\0b"):  # fmt: skip
    check(f"... and not through {path!r:.24}", owner._read_inside(folder, path) is None)


def waiting(path: str | None, code: str = "x = 1\n") -> claims.Check:
    ident = uuid.uuid4()
    return claims.Check(ident, ident, "node", ident, path, "c" * 40, record.source_hash(code), "", 0)


check("its hash is that of the text that was read", owner.port_code(folder, waiting("in/port.py"), "ann")
      == ("x = 1\r\n", record.source_hash("x = 1\n")))
for why, given in {"other code": waiting("in/port.py", "x = 2\n"), "no such file": waiting("none.py"),
                   "a path that was withheld": waiting(claims.WITHHELD), "no path": waiting(None)}.items():
    exc = raised(lambda given=given: owner.port_code(folder, given, "ann\x1b[2J"))
    check(f"refused, naming who sent it and the commit: {why}", isinstance(exc, owner.CodeNotHere) and "c" * 40 in str(exc)
          and "ann" in str(exc) and "\x1b" not in str(exc), exc)


def answers(*said: str, **more: object):
    """In place of a program: these lines, with the marker that the program was given."""
    def execute(language: str, code: str, **_: object) -> dict:
        marker = re.search(r"codecalc-[0-9a-f]{32}", code)[0]
        out = "".join(f"{marker} {line}\n" for line in ("ready", *said))
        return {"ok": True, "stdout": out, "stderr": "", "exit_code": 0, "backend": "rust", **more}
    return execute


CASES = [{"input": encode([n]), "expected": encode(n + 1), "origin": "real"} for n in (1, 1)]
TRAP = {"input": encode([1]), "expected": encode(7), "origin": "trap"}
PORT = FunctionSpec("python3", "def f(n): return n + 1", "f", ("int",), "int")
def once(first, then):
    """The first program goes one way and the others another."""
    ran = []
    return lambda *args, **kw: (ran.append(1), (first if len(ran) == 1 else then)(*args, **kw))[1]


STOPPED = {"ok": False, "stdout": "", "stderr": "", "exit_code": None, "backend": "rust"}
right = answers(f"0 exact {encode(2)}")
for what, broken in (("cannot be started", {"error": "no such program"}), ("does not compile in time", {"timed_out": True, "phase": "compile"}),
                     ("prints nothing at all", {"ok": True, "exit_code": 0})):  # fmt: skip
    fails = lambda *_, broken=broken, **__: STOPPED | broken  # noqa: E731
    with running_with(fails):
        judged = owner.judge_port(PORT, [*CASES, TRAP], FloatRule())
    check(f"a port that {what} here was not judged", judged.never_loaded and judged.trouble, judged)
    if broken.get("ok"):
        continue        # function_check gives that a second try by itself.
    with running_with(once(fails, right)):
        judged = owner.judge_port(PORT, [*CASES, TRAP], FloatRule())
    check("... nor one with which that happened once", judged.verdict == "inconclusive" and judged.trouble and not judged.never_loaded, judged)
with running_with(lambda *_, **__: STOPPED | {"error": "ended", "was_running": True}):
    judged = owner.judge_port(PORT, [*CASES, TRAP], FloatRule())
check("one that ended its own run was", judged.verdict == "inconclusive" and not judged.trouble and not judged.never_loaded, judged)


for what, cases, execute, verdict in (
    ("right", [*CASES, TRAP], answers(f"0 exact {encode(2)}"), "passed"),
    ("wrong", [*CASES, TRAP], answers(f"0 exact {encode(3)}"), "failed"),
    ("right, but no trap", CASES, answers(f"0 exact {encode(2)}"), "inconclusive"),
    ("wrong as the trap is", [*CASES, TRAP], answers(f"0 exact {encode(7)}"), "inconclusive"),
    ("nothing but a trap", [TRAP], answers(f"0 exact {encode(2)}"), "inconclusive"),
    ("cut off", [*CASES, TRAP], answers(f"0 exact {encode(2)}", output_truncated=True), "inconclusive"),
    ("two answers", [*CASES, TRAP], answers(f"0 exact {encode(2)}", f"0 exact {encode(3)}"), "inconclusive"),
    ("nonsense", [*CASES, TRAP], answers('0 exact ["l",' * 1), "failed"),
    ("very deep", [*CASES, TRAP], answers("0 exact " + '["l",[' * 100_000), "failed"),
    ("a number without end", [*CASES, TRAP], answers(f'0 exact ["i","{"9" * 1_000_000}"]'), "failed"),
):  # fmt: skip
    with running_with(execute):
        judged = owner.judge_port(PORT, cases, FloatRule())
    check(f"the verdict on a port that is {what}: {verdict}", judged.verdict == verdict, judged)
    check("... no trap is counted as a case", judged.total == len(cases) - (TRAP in cases), judged)


with running_with(answers("0 exact \0\ud800")):
    judged = owner.judge_port(PORT, [*CASES, TRAP], FloatRule())
check("what cannot be stored is taken out of what a port printed", judged.verdict == "failed"
      and not {"\0", "\ud800"} & set("".join(filter(None, judged.first_mismatch.values()))), judged)
check("a command saves at a full minute after it began to read", [owner._until_full(x) for x in (0, 1, 59.5, 60, 61)]
      == [60, 59, 0.5, 60, 59])


def interrupted() -> None:
    with owner._saving("the verdicts"):
        raise KeyboardInterrupt


def said_by_main(command: str, exc: BaseException) -> str:
    def fails(_: object) -> int:
        raise exc
    with swapped(owner, f"_main_{command}", fails), contextlib.redirect_stderr(io.StringIO()) as said:
        code = owner.main([command] if command == "judge" else [command, "f", "g", "--language", "python3", "--returns", "int"])
    return said.getvalue() if code == 1 else f"exit {code}"


for command in ("judge", "record"):
    check(f"`{command}` says that nothing was saved when the database is gone", "Nothing was saved" in said_by_main(
        command, Unavailable("the project's database cannot be reached")))
    check("... and not when nobody can know", "Nothing was saved" not in said_by_main(
        command, Unavailable("it is not known whether this was saved", outcome_unknown=True)))
    check("... nor for a Ctrl-C while it saves", "may be saved or not" in (said := said_by_main(
        command, raised(interrupted))), said)


def saves_first(exc: BaseException):
    def work(_: object) -> int:
        with owner._saving("the verdicts"):
            owner._saved.append("the verdicts")
        raise exc
    return work


for exc in (KeyboardInterrupt(), Unavailable("the connection was lost"), RuntimeError("x")):
    with swapped(owner, "_main_judge", saves_first(exc)), contextlib.redirect_stderr(io.StringIO()) as said:
        code = owner.main(["judge"])
    check(f"stopped after it saved, by {type(exc).__name__}: it does not deny that", code == 1 and "the verdicts had been saved" in said.getvalue()
          and "saved nothing" not in said.getvalue() and "Nothing was saved" not in said.getvalue(), said.getvalue())


def refused_and_stopped(*results: object) -> str:
    """What `judge` says that gets these answers from the record, and is stopped at the first line about them."""
    works = [owner._Work(waiting("in/port.py"), {"name": f"f{n}", "file_path": "f.py"}, None, "ann") for n in range(len(results))]
    answers = iter([(uuid.uuid4(), works, [], 0), list(results)])

    class Fake:
        languages: ClassVar = {"node": "22"}

        def run(self, _: object) -> object:
            return next(answers)

        def disconnect(self) -> None:
            pass

    def say(text: str) -> None:
        if not text.startswith("Nothing is saved"):
            raise KeyboardInterrupt
    with swapped(owner, "_judge_one", lambda *_: (owner.Judged("passed", 1, 1, 0, True, False, None, False), "", None)), \
            swapped(owner, "_until_full", lambda _: 0), \
            swapped(owner, "_main_judge", lambda _: owner.judge(Fake(), Fake(), folder, say=say)), \
            contextlib.redirect_stderr(io.StringIO()) as said:  # fmt: skip
        owner.main(["judge"])
    return said.getvalue()


MATCHED = claims.CheckResult("settled", "matched")
for results, wanted in (((MATCHED, MATCHED), "the verdicts had been saved"), ((MATCHED, "no such job"), "1 of 2 verdicts had been saved"),
                        (("no such job", "no such job"), "saved nothing")):  # fmt: skip
    said = refused_and_stopped(*results)
    check(f"stopped after the record took {sum(r is MATCHED for r in results)} of 2 runs: {wanted}", wanted in said
          and ("had been saved" in said) == ("saved nothing" not in said), said)
check("... and the next command starts afresh", "saved nothing" in said_by_main("judge", KeyboardInterrupt()))


def finish() -> None:
    print(f"{COUNT[0]} checks, {len(FAILS)} failed: {FAILS or 'none'}")
    raise SystemExit(1 if FAILS else 0)


# ---- refused before the key is asked for ---------------------------------------

def never(*_: object, **__: object):
    raise AssertionError("it went on")


@contextlib.contextmanager
def nothing_missing():
    with swapped(confined, "missing", lambda: None), \
            swapped(owner, "_can_become_root", lambda: None):  # fmt: skip
        yield


with nothing_missing():
    check("where nothing is in the way, neither command is refused", owner.refusals() is None)
sudo = pathlib.Path(tempfile.mkdtemp()) / "sudo"
sudo.write_text("#!/bin/sh\nexit 0\n")
sudo.chmod(0o755)
real = owner._can_become_root
for what, name, value, word in (
    (confined, "missing", lambda: "no Landlock here", "Landlock"),
    (owner, "_can_become_root", real, "sudo"),
):  # fmt: skip
    path = os.environ["PATH"]
    os.environ["PATH"] = f"{sudo.parent}:{path}"
    with nothing_missing(), swapped(what, name, value), swapped(confined, "start", never), \
            swapped(owner.keys, "owner_key", never):  # fmt: skip
        exc = raised(lambda: owner._opened().__enter__())
    os.environ["PATH"] = path
    check(f"refused before anything starts and before the key: {word}", isinstance(exc, owner.NotHere) and word in str(exc), exc)
class Started:
    """A runner that found these languages."""

    def __init__(self, *languages: str) -> None:
        self.languages = dict.fromkeys(languages, "1")
        self.unable = {"node": "node is not installed"}

    def __enter__(self):
        return self

    def __exit__(self, *_: object) -> None:
        pass


for what, started, wanted in (("the language of `record` does not run here", Started("python3"), "node"), ("no language does", Started(), None)):
    with nothing_missing(), swapped(confined, "start", lambda started=started: started), swapped(owner.keys, "owner_key", never):
        exc = raised(lambda wanted=wanted: owner._opened(language=wanted).__enter__())
    check(f"refused before the key: {what}", isinstance(exc, owner.NotHere) and "not installed" in str(exc), exc)
with nothing_missing(), swapped(confined, "start", lambda: Started("python3")), swapped(owner.keys, "owner_key", never), \
        contextlib.redirect_stderr(io.StringIO()) as said:  # fmt: skip
    code = owner.main(["judge", "--repo", ".", "--language", "node"])
check("... the language that `judge` was given does not run here", code == 1 and "not installed" in said.getvalue(), said.getvalue())
import socket

place = pathlib.Path(tempfile.mkdtemp()) / "docker.sock"
with socket.socket(socket.AF_UNIX) as listening:
    listening.bind(str(place))
    os.environ["DOCKER_HOST"], path = f"unix://{place}", os.environ["PATH"]
    os.environ["PATH"] = "/nowhere"
    said = real()
    os.environ["PATH"] = path
    del os.environ["DOCKER_HOST"]
check("refused where this user can start containers", said and "containers" in said, said)

# ---- the commands as a person gives them ------------------------------------------

repo = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-repo-"))
home = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-home-"))
ORIGINAL = "def twice_or_zero(n):\n    if n < 0:\n        return 0\n    return n * 2\n"
(repo / "src").mkdir()
(repo / "src/twice.py").write_text(ORIGINAL)
(repo / "inputs.jsonl").write_text("".join(f"[{n}]\n" for n in (-70001, -50023, 30011, 41057, 90007, 20249)))


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout.strip()


git("init", "-q")
git("add", "src")
git("commit", "-qm", "original")
# On a computer for tests this user may well become root, and full minutes take long.
# Nothing else is changed.
COMMAND = [sys.executable, "-c", ("import sys; from codecalc.project import owner; owner._can_become_root = lambda: None; owner._FULL = 2; "
           "sys.exit(owner.main(sys.argv[1:]))")]
# This user's toolchain stays the same, though the home folder is another one.
RUSTUP = {"RUSTUP_HOME": str(pathlib.Path.home() / ".rustup")} if (pathlib.Path.home() / ".rustup").is_dir() else {}
ENV = RUSTUP | os.environ | {"PYTHONPATH": os.pathsep.join(sys.path), "HOME": str(home), "CODECALC_TEST_MARK": "mark-" + secrets.token_hex(8)}
RECORD = ["record", "src/twice.py", "twice_or_zero", "--repo", str(repo), "--language", "python3", "--param", "int",
          "--returns", "int", "--inputs", str(repo / "inputs.jsonl"), "--generated", "4"]


def at_terminal(args: list[str], says: list[tuple[str, object]]) -> tuple[int, str]:
    """Give the command at a terminal, and type each answer once its question is there.
    An answer that is a function is called first, for what happens in that moment."""
    pid, window = pty.fork()
    if pid == 0:
        os.execve(COMMAND[0], [*COMMAND, *args], ENV)  # noqa: S606
    seen, start, until, says = "", 0, time.monotonic() + 300, list(says)
    with contextlib.suppress(OSError):      # what a closed terminal reads as
        while time.monotonic() < until:
            if select.select([window], [], [], 1)[0]:
                part = os.read(window, 65536)
                if not part:
                    break
                seen += part.decode(errors="replace")
            if says and says[0][0] in seen[start:]:
                start = len(seen)
                answer = says.pop(0)[1]
                os.write(window, ((answer() if callable(answer) else answer) + "\n").encode())
        else:
            os.kill(pid, signal.SIGKILL)
    os.close(window)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), seen


ASKED, SAVE = "Full key of the project", "Save this?"
lacks = confined.missing()
if not lacks:
    try:
        confined.start().close()
    except confined.CannotConfine as exc:
        lacks = str(exc)
if os.environ.get("CODECALC_TEST_CONFINED") == "refused":
    if not lacks:
        required = os.environ.get("CODECALC_TEST_RESTRICTED") == "required"
        print(f"{'FAIL' if required else 'SKIP'} {pathlib.Path(__file__).name}: this computer does not restrict namespaces")
        raise SystemExit(1 if required else 0)
    check("it is the namespaces that are missing", "namespaces" in lacks, lacks)
    code, said = at_terminal(RECORD, [])
    check("`record` refuses before it asks for the key, and says why", code == 1 and "namespaces" in said and ASKED not in said, said)
    code, said = at_terminal(["judge", "--repo", str(repo)], [])
    check("`judge` refuses before it asks for the key, and says why", code == 1 and "namespaces" in said and ASKED not in said, said)
    finish()
if lacks:
    required = os.environ.get("CODECALC_TEST_CONFINED") == "required"
    print(f"{'FAIL' if required else 'SKIP'} the rest of {pathlib.Path(__file__).name}: {lacks}")
    if required:
        FAILS.append("required")
    finish()
require_postgres()

# ---- a project, and the commands as a person gives them ------------------------

url = new_database()
db = Database(Address.parse(url))
KEY, TAIL = url, password_of(url)[-8:]
with db.transaction() as tx:
    project = record.create_project(tx, name="p", source_language="python3")
    guest_name = platform.node()
    tx.execute("insert into codecalc.members (project_id, name, kind, access, system, codecalc_version, languages) "
               "values (%s, %s, 'machine', 'guest', 's', '0', '{}')", project, guest_name)

def piped(*args: str) -> tuple[int, str]:
    done = subprocess.run([*COMMAND, *args], input=KEY, capture_output=True, text=True, env=ENV, timeout=600, check=False)
    return done.returncode, done.stdout + done.stderr


def judge(*args: str) -> tuple[int, str]:
    return piped("judge", "--repo", str(repo), "--key-from-stdin", *args)


def tables() -> tuple:
    return query(url, "select (select count(*) from codecalc.cases), (select count(*) from codecalc.hidden_cases)")[0]


code, said = piped(*RECORD)
check("`record` shows hidden cases, so it works only at a terminal", code == 1 and "terminal" in said and tables() == (0, 0), said)
code, said = at_terminal(RECORD, [(ASKED, KEY), (SAVE, "no")])
check("a no saves nothing", code == 1 and "nothing was saved" in said and tables() == (0, 0), said[-2000:])
check("the key is not shown", TAIL not in said and KEY not in said)
(repo / "src/twice.py").write_text(ORIGINAL + "# more\n")
code, said = at_terminal(RECORD, [])
check("a file that is not committed as it is here is refused, before the key", code == 1 and "Commit it first" in said
      and ASKED not in said, said[-2000:])
(repo / "src/twice.py").write_text(ORIGINAL)
code, said = at_terminal(RECORD, [(ASKED, KEY), (SAVE, "what"), (SAVE, "mask 1"), (SAVE, "drop 1"), (SAVE, "yes")])
visible, hidden = tables()
check("a yes saves what was shown last", code == 0 and "saved:" in said and visible and hidden > 1, said[-2000:])
check("... after a mask that is no list, and help that says what one looks like", "has to be a JSON list" in said and 'mask [0, "user"' in said, said)
check("... and a case that was left out is not there", encode([-70001]) not in {row[0] for row in query(
    url, "select input from codecalc.cases union all select input from codecalc.hidden_cases")})
check("... with the commit", query(url, "select git_commit from codecalc.units") == [(git("rev-parse", "HEAD"),)])
cases = query(url, "select input, expected from codecalc.cases union all select input, expected from codecalc.hidden_cases where origin <> 'trap'")
check("... and what the original answers", all(decode(o) == max(0, 2 * decode(i)[0]) for i, o in cases), cases)
code, said = at_terminal(RECORD, [(ASKED, KEY), (SAVE, "drop 3"), (SAVE, "yes")])
check("a recorded case is not removed without being told", code == 1 and "--replace" in said and tables() == (visible, hidden),
      said[-2000:])

check("... but it is shown which one that would be", "RECORDED, and not in this list" in said and "twice_or_zero(" in said.split("RECORDED, and")[-1], said)
# Somebody else records a case while the question is there.
main_unit = query(url, "select id from codecalc.units")[0][0]


def meanwhile() -> str:
    with db.transaction() as tx:
        record._insert_cases(tx, main_unit, [record.NewCase([123456], 246912, "real")])
    return "yes"


code, said = at_terminal([*RECORD, "--replace"], [(ASKED, KEY), (SAVE, "drop 3"), (SAVE, meanwhile)])
check("cases that came while the question was there are not removed by the yes", code == 1 and "somebody else recorded" in said
      and tables() == (visible + 1, hidden), said[-2000:])
for what, column, value in (("the commit", "git_commit", "'" + "b" * 40 + "'"), ("a type", "returns", "'float'"), ("the types", "params", "'[\"float\"]'")):
    before = query(url, f"select {column}::text from codecalc.units")[0][0]  # noqa: S608
    code, said = at_terminal([*RECORD, "--replace"], [(ASKED, KEY), (SAVE, lambda column=column, value=value: query(
        url, f"update codecalc.units set {column} = {value} returning 'yes'")[0][0])])  # noqa: S608
    check(f"nor is {what} written over that somebody else recorded meanwhile", code == 1 and "somebody else recorded" in said, said[-2000:])
    query(url, f"update codecalc.units set {column} = '{before}' returning 1")  # noqa: S608
LONG = 10**2999 + 7
with db.transaction() as tx:
    record._insert_cases(tx, main_unit, [record.NewCase([LONG], 2 * LONG, "real")])
    helper = record.put_unit(tx, project, name="helper", params=["int"], returns="int", float_rule=FloatRule(), file_path="src/h.py",
                             git_commit="a" * 40, source_hash="sha256:" + "1" * 64)
    tx.execute("insert into codecalc.unit_dependencies (unit_id, depends_on) values (%s, %s)", main_unit, helper)
    tx.execute("update codecalc.units set position = 7, float_rule = '{\"ulps\": 2}' where id = %s", main_unit)


def settings() -> list[tuple]:
    return query(url, "select position, float_rule->>'ulps', (select count(*) from codecalc.unit_dependencies d where d.unit_id = u.id) "  # noqa: S608
                      f"from codecalc.units u where id = '{main_unit}'")


code, said = at_terminal([*RECORD, "--replace"], [(ASKED, KEY), (SAVE, "drop 1"), (SAVE, "yes")])
check("--replace shows what goes, and removes it", code == 0 and "REMOVED FROM THE PROJECT" in said and "twice_or_zero(123456) returns 246912" in said
      and encode([123456]) not in {row[0] for row in query(url, "select input from codecalc.cases")}, said[-2000:])
check("... the whole of it, however long", f"twice_or_zero({LONG}) returns {2 * LONG}" in said, said[-2000:])
check("recording again keeps what it calls, its position and its rule for floats", settings() == [(7, "2", 1)], settings())
code, said = at_terminal([*RECORD, "--replace", "--no-calls", "--position", "0", "--ulps", "0"], [(ASKED, KEY), (SAVE, "drop 1"), (SAVE, "yes")])
check("... unless it is told otherwise", code == 0 and settings() == [(0, "0", 0)], (settings(), said[-2000:]))
query(url, "delete from codecalc.units where name = 'helper' returning 1")
visible, hidden = tables()
cases = query(url, "select input, expected from codecalc.cases union all select input, expected from codecalc.hidden_cases where origin <> 'trap'")
again = ["./src//twice.py" if part == "src/twice.py" else part for part in RECORD]
code, said = at_terminal(again, [(ASKED, KEY), (SAVE, "drop 3"), (SAVE, "yes")])
check("another spelling of the same path is the same function", code == 1 and "--replace" in said and tables() == (visible, hidden)
      and query(url, "select file_path from codecalc.units") == [("src/twice.py",)], said[-2000:])
code, said = at_terminal(["twise_or_zero" if part == "twice_or_zero" else part for part in RECORD], [])
check("a function that is not in the file is refused, before the key", code == 1 and "twise_or_zero" in said
      and ASKED not in said, said[-2000:])
(repo / "wrong.jsonl").write_text("[1]\n[2\n")
code, said = at_terminal([*RECORD, "--inputs", str(repo / "wrong.jsonl")], [])
check("a line of inputs that is not JSON is named", code == 1 and "wrong.jsonl:2" in said and ASKED not in said, said[-2000:])

# Settings of the repository that name a program, in a copy that lacks a file's text.
planted = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-planted-"))
git("config", "uploadpack.allowFilter", "true")
subprocess.run(["git", "clone", "-q", "--no-checkout", "--filter=blob:none", f"file://{repo}", str(planted / "copy")],
               check=True, capture_output=True)
(planted / "program").write_text(f"#!/bin/sh\necho ran > {planted}/ran\nexit 1\n")
(planted / "program").chmod(0o755)
for name, value in (("remote.origin.uploadpack", str(planted / "program")), ("protocol.file.allow", "always"),
                    ("core.fsmonitor", str(planted / "program")), ("core.pager", str(planted / "program"))):
    subprocess.run(["git", "-C", str(planted / "copy"), "config", name, value], check=True)
(planted / "copy/src").mkdir()
(planted / "copy/src/twice.py").write_text(ORIGINAL)
exc = raised(lambda: owner._commit_of(planted / "copy", "src/twice.py", ORIGINAL.encode()))
check("a repository's settings start no program", isinstance(exc, owner.CodeNotHere) and not (planted / "ran").exists(), exc)
subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(planted / "copy/inside")], check=True, capture_output=True)
exc = raised(lambda: owner._commit_of(planted / "copy/inside", "src/twice.py", ORIGINAL.encode()))
check("a repository without a work folder, inside another one, does not count as one", isinstance(exc, owner.CodeNotHere)
      and "not a git repository" in str(exc), exc)
check("... and the usual one does", owner._commit_of(repo, "src/twice.py", ORIGINAL.encode()) == git("rev-parse", "HEAD"))

code, said = judge()
check("with nothing to do `judge` says so", code == 0 and "nothing waits" in said, said)
check("... and leaves no trace of when it was", query(url, "select count(*) from codecalc.members") == [(1,)])

# ---- ports that wait -----------------------------------------------------------

unit = query(url, "select id from codecalc.units")[0][0]
hidden_inputs = [row[0] for row in query(url, "select input from codecalc.hidden_cases where origin <> 'trap'")]
hidden_numbers = [decode(text)[0] for text in hidden_inputs]
secret_texts = {str(abs(n)) for n in hidden_numbers if abs(n) > 999}
check("one of the given inputs is held back, and none of those is there by chance", secret_texts, hidden_numbers)
with db.transaction() as tx:
    jobs = {language: record.add_job(tx, unit, language) for language in ("python3", "node")}
    people = {language: record.join(tx, project, name=f"ann {language}", kind="machine", languages={language: "1"}) for language in jobs}


def send(language: str, code: str, path: str | None = None, *, write: str | None = None) -> None:
    """A port that passed the visible cases, by what its sender says."""
    path = path or f"ports/{language}/twice.{'py' if language == 'python3' else 'js'}"
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(code if write is None else write)
    if query(url, f"select status from codecalc.jobs where id = '{jobs[language]}'") != [("open",)]:  # noqa: S608
        query(url, f"update codecalc.jobs set status = 'open', matched_run_id = null, needs_person_reason = null, "  # noqa: S608
                   f"tries_used = 0 where id = '{jobs[language]}' returning 1")
    got = claims.claim_next(db, people[language])

    def work(tx):
        given = record.case_set(tx, unit, scope="visible")
        run = claims.Run(uuid.uuid4(), "visible", "passed", "s", "1", "0", given.source_hash, given.case_set_hash,
                         given.float_rule, given.rules_version, len(given.cases), len(given.cases), 0, False)
        attempt = claims.Attempt(uuid.uuid4(), "direct", record.source_hash(code), file_path=path, git_commit="d" * 40)
        return claims.submit(tx, people[language], got.job_id, got.claim_number, attempt, run)
    sent = db.run(work)
    assert sent.job_status == "checking", sent


def status(language: str) -> str:
    return query(url, f"select status from codecalc.jobs where id = '{jobs[language]}'")[0][0]  # noqa: S608


def alive(pid: int) -> bool:
    """Not one that has ended, and that only nobody has asked about yet."""
    with contextlib.suppress(OSError):
        return pathlib.Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()[0] != b"Z"
    return False


def quiet(said: str) -> bool:
    """No case, no count and no key in what an agent could read."""
    return not any(text in said for text in (*secret_texts, *hidden_inputs, TAIL, KEY)) and " of " not in said


GOOD = {"python3": "def twice_or_zero(n):\n    return max(0, n * 2)\n",
        # Exact also where a Number is not.
        "node": "function twiceOrZero(n) { return n < 0 ? 0 : BigInt(n) * 2n; }\n"}
for language, text in GOOD.items():
    send(language, text)
code, said = judge()
members = query(url, "select name, access from codecalc.members")
check("the command does not make an owner of this computer's guest", (guest_name, "guest") in members
      and (f"{guest_name} (owner commands)", "owner") in members, members)
check("two verdicts of one command have one time", len({row[0] for row in query(url, "select updated_at from codecalc.jobs")}) == 1)
check("right ports are matched", code == 0 and [status(x) for x in jobs] == ["matched"] * 2, said)
check("... and only the verdict is said", quiet(said) and said.count("passed") == 2, said)
runs = query(url, "select cases_total, cases_matched, trap_caught, language_version from codecalc.runs where scope = 'full'")
check("... by a run of every case that is not a trap", all(t == m == len(cases) and trap for t, m, trap, _ in runs), runs)

send("python3", "import sys\ndef twice_or_zero(n):\n    print('given', n, file=sys.stderr)\n"
     f"    return -1 if n in {hidden_numbers!r} else max(0, n * 2)\n")
code, said = judge()
check("a port that is wrong in hidden cases only fails", code == 0 and status("python3") == "open" and "failed" in said, said)
check("... and nothing of a case is said, whatever the port prints", quiet(said), said)
mine = query(url, "select first_mismatch from codecalc.full_run_mismatches")
check("... but is kept for owners", len(mine) == 1 and mine[0][0]["input"] in hidden_inputs
      and query(url, "select count(*) from codecalc.runs where scope = 'full' and first_mismatch is not null") == [(0,)], mine)

send("node", "function twiceOrZero(n) { while (true) {} }\n")
code, said = judge("--timeout", "1")
check("a port that hangs does not pass", code == 0 and status("node") == "open" and "inconclusive" in said, said)

send("node", GOOD["node"], write="function twiceOrZero(n) { return 1; }\n")
code, said = judge()
check("code that is not the code that was sent is not judged, and the commit is named", code == 1 and "d" * 40 in said
      and "ann node" in said and status("node") == "checking", said)
send("python3", GOOD["python3"])
code, said = judge()
check("... and does not keep another port from its check", code == 1 and status("python3") == "matched"
      and status("node") == "checking", said)
(repo / "ports/node/twice.js").write_text(GOOD["node"])
code, said = judge()
check("... and is judged once it is there", code == 0 and status("node") == "matched", said)
# One that prints what no database takes does not hold up the others.
send("python3", """
import os, re, sys
def twice_or_zero(n):
    marker = re.search(r"codecalc-[0-9a-f]{32}", open(sys.argv[0]).read())[0]
    sys.stdout.write(marker + " 0 exact \\0\\n")
    sys.stdout.flush()
    os._exit(0)
""")
send("node", GOOD["node"])
code, said = judge()
check("a port that prints a NUL fails, and the others are judged", code == 0 and status("python3") == "open"
      and status("node") == "matched", said)
OTHER = GOOD["node"].replace("twiceOrZero", "double")
send("node", OTHER)
code, said = judge()
check("a function by another name is asked for, not failed", code == 1 and "--function" in said and status("node") == "checking", said)
code, said = judge("--function", "wrong")
check("... nor is one that does not load by the name that was given", code == 1 and status("node") == "checking", said)
code, said = judge("--function", "double")
check("... and found by the name that was given", code == 0 and status("node") == "matched", said)
send("node", OTHER + "function twiceOrZero(n) { return -1; }\n")
send("python3", GOOD["python3"] + "def double(n):\n    return -1\n")
code, said = judge("--function", "double")
check("a name is refused while several ports wait, and nothing is judged", code == 1 and "--only" in said
      and status("python3") == status("node") == "checking", said)
code, said = judge("--only", "src/none.py:x")
check("... and choosing one that does not wait is no success", code == 1 and "no port that you chose" in said, said)
code, said = judge("--function", "double", "--only", "./src/twice.py:twice_or_zero", "--language", "node")
check("... and for the one that is chosen it wins over the usual name", code == 0 and status("node") == "matched"
      and status("python3") == "checking", said)
code, said = judge("--language", "python3")
check("... and the other is judged by its own", code == 0 and status("python3") == "matched", said)
# A function that calls another one, in a loop, so that neither has to be matched first.
send("node", GOOD["node"])
with db.transaction() as tx:
    helper = record.put_unit(tx, project, name="helper", params=["int"], returns="int", float_rule=FloatRule(), file_path="src/h.py",
                             git_commit="a" * 40, source_hash="sha256:" + "1" * 64)
    for one, other in ((unit, helper), (helper, unit)):
        tx.execute("insert into codecalc.unit_dependencies (unit_id, depends_on) values (%s, %s)", one, other)
code, said = judge()
check("a port that was not run with the ports of what it calls gets no verdict", code == 1 and "it calls helper" in said
      and status("node") == "checking", said)
query(url, "delete from codecalc.units where name = 'helper' returning 1")

send("node", GOOD["node"])
query(url, f"update codecalc.units set source_hash = 'sha256:{'0' * 64}' returning 1")  # noqa: S608
code, said = judge()
check("a port that cannot be judged now is not passed over in silence, nor as a success", "port(s) wait that this computer cannot judge now" in said and code == 1, said)
query(url, "update codecalc.units set source_hash = cases_source_hash returning 1")
code, said = at_terminal(["judge", "--repo", str(repo)], [(ASKED, KEY)])
check("at a terminal it says what it is doing", code == 0 and said.index("Checking that") < said.index(ASKED) < said.index("judging 1 of ")
      < said.index("All are judged"), said)

# ---- who can look while a port runs ----------------------------------------------

send("python3", "import time\ndef twice_or_zero(n):\n    time.sleep(1)\n    return max(0, n * 2)\n")
query(url, "update codecalc.members set last_seen_at = 'epoch' where name like '%(owner commands)' returning 1")
command = subprocess.Popen([*COMMAND, "judge", "--repo", str(repo), "--key-from-stdin"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
command.stdin.write(KEY)
command.stdin.close()
command.stdin = None        # or `communicate` closes it again, which some versions of Python refuse
# Said after the key was read, so what runs from here on is the port.
while "Nothing is saved before" not in (line := command.stdout.readline()) and line:
    pass
check("it says first that nothing is saved yet", line)
until, running = time.monotonic() + 60, []
while not running and time.monotonic() < until:
    time.sleep(0.02)
    for pid in confined._below(command.pid):
        with contextlib.suppress(OSError):
            if b"codecalc-owner-" in pathlib.Path(f"/proc/{pid}/cmdline").read_bytes():
                running.append(pid)
db.close()      # this test's own
others = query(url, "select count(*) from pg_stat_activity where datname = current_database() and pid <> pg_backend_pid() "
                    "and backend_type = 'client backend'")
check("nobody can see a connection while a port runs", others == [(0,)], others)
opened, told = [], []
for pid in (command.pid, *confined._below(command.pid)):
    with contextlib.suppress(OSError):
        told.append(pathlib.Path(f"/proc/{pid}/cmdline").read_bytes())
    with contextlib.suppress(OSError):
        environment = pathlib.Path(f"/proc/{pid}/environ").read_bytes()
        opened.append((pid, ENV["CODECALC_TEST_MARK"].encode() in environment))
check("a port was running", running)
check("no process of the command shows its environment to another program, and the port's own does not have it",
      opened and not any(mark for _, mark in opened), opened)
check("the key is in no process's arguments", told and not any(TAIL.encode() in line for line in told))
said = command.communicate(timeout=300)[0]
check("... and the command went on", command.returncode == 0 and status("python3") == "matched", said)
check("nobody can see when the command began", query(
    url, "select extract(epoch from last_seen_at)::int from codecalc.members where name like '%(owner commands)'") == [(0,)])

send("python3", "import time\ndef twice_or_zero(n):\n    time.sleep(1)\n    return max(0, n * 2)\n# again\n")
command = subprocess.Popen([*COMMAND, "judge", "--repo", str(repo), "--key-from-stdin"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
command.stdin.write(KEY)
command.stdin.close()
command.stdin = None
while "Nothing is saved before" not in (line := command.stdout.readline()) and line:
    pass
time.sleep(1)
below = confined._below(command.pid)
command.send_signal(signal.SIGINT)
command.wait(60)
# At once: whoever gives the next command must find nothing of this one.
still = [pid for pid in below if alive(pid)] + list(pathlib.Path(tempfile.gettempdir()).glob("codecalc-owner-*"))
check("one that is stopped ends only when its programs and their folder are gone", len(below) > 2 and not still, (below, still))
said = command.communicate(timeout=60)[0]
check("one that is stopped saves nothing, and says so", command.returncode == 1 and "saved nothing" in said
      and status("python3") == "checking", said)

command = subprocess.Popen([*COMMAND, "judge", "--repo", str(repo), "--key-from-stdin"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=ENV)
command.stdin.write(KEY)
command.stdin.close()
command.stdin = None
while "Nothing is saved before" not in (line := command.stdout.readline()) and line:
    pass
query(url, f"update codecalc.jobs set status = 'open' where id = '{jobs['python3']}' returning 1")  # noqa: S608
said = command.communicate(timeout=300)[0]
check("a job that changed meanwhile: no verdict is named, and it does not end as if all were done", command.returncode == 1
      and "changed meanwhile" in said and "passed" not in said and status("python3") == "open", said)

other = Database(Address.parse(new_database()))
with other.transaction() as tx:
    second = record.create_project(tx, name="q", source_language="python3")
    plain = f"{platform.node()[:80]} (owner commands)"
    tx.execute("insert into codecalc.members (project_id, name, kind, access, system, codecalc_version) "
               "values (%s, %s, 'machine', 'guest', 's', '0')", second, plain)
    ours = [owner._owner_member(tx, second, {}) for _ in range(2)]
    found = {row["name"]: row["access"] for row in tx.rows("select name, access from codecalc.members where project_id = %s", second)}
check("a guest that has the name of these commands stays a guest", found == {plain: "guest", f"{plain} 2": "owner"} and ours[0] == ours[1], found)
other.close()

code, said = piped("judge", "--repo", str(repo / "none"), "--key-from-stdin")
check("a folder that is not there is said, without a traceback", code == 1 and "Traceback" not in said, said)
code, said = piped("nonsense")
check("another command is refused", code == 2 and "judge" in said, said)
usage = subprocess.run([sys.executable, "-m", "codecalc.server", "project", "judge", "--help"], capture_output=True, text=True,
                       env=ENV, stdin=subprocess.DEVNULL, timeout=60, check=False)
check("`codecalc project` leads there", usage.returncode == 0 and "--key-from-stdin" in usage.stdout, usage)
left = [str(p) for p in pathlib.Path(tempfile.gettempdir()).glob("codecalc-owner-*") if p.stat().st_uid == os.getuid()]
check("no folder of a command is left", not left, left)
finish()
