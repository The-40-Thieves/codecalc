"""Solver calls made from several threads at once: `z3_check` and
`branch_reachability` must answer what they answer alone.

"Answer" means what the question determines: verdicts, counts and boundary
values. WHICH satisfying model z3 hands back is not determined -- its choice
depends on the process's total memory use, not on anything two calls share -- so
every model and witness is checked against the constraints instead of against
the single-thread one.

Two other ways one call reaches another are covered too: model and core text,
and script commands that set process-wide z3 parameters or write files.

Each tool call runs in a process of its own (tests/test_solver_process.py). The
threaded checks of verdicts call the functions behind the tools, `INNER`, so that
the private context is tested without that second layer.

Each threaded check runs in a child process (`--child`), so that one check cannot
disturb the next, and the last section drives a real server over stdio.

Standalone script, not pytest -- see tests/conftest.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import pathlib
import subprocess
import sys
import tempfile
import threading

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import z3
from _mcp_client import data, over_stdio

from codecalc import branch_reachability, logic
from codecalc.smt_screen import screen
from codecalc.z3_isolated import IsolatedZ3

SMT = ("(declare-const x Int)(declare-const y Int)(assert (= (+ (* x x) (* y y)) 625))"
       "(assert (> x 0))(assert (> y x))(check-sat)")
SRC = ("def f(x: int, y: int):\n    if x > 10 and y < x:\n        return 1\n"
       "    elif x == 3:\n        return 2\n    if x*x + y*y == 625:\n        return 4\n    return 3\n")
#: branch header line -> the guard a witness for that line has to satisfy.
GUARDS = {
    2: lambda x, y: x > 10 and y < x,
    4: lambda x, y: not (x > 10 and y < x) and x == 3,
    6: lambda x, y: not (x > 10 and y < x) and x != 3 and x * x + y * y == 625,
}

#: boundary guard -> the value of its left side, which is what min/max bound.
LEFT = {
    "x > 10": lambda x, y: x,
    "y < x": lambda x, y: y,
    "x == 3": lambda x, y: x,
    "x * x + y * y == 625": lambda x, y: x * x + y * y,
}

CALLS = {
    "z3_check": lambda: logic.z3_check(SMT),
    "branch_reachability": lambda: branch_reachability.analyze("python3", SRC),
}

#: The same two, run in this process instead of one of their own.
INNER = {
    "z3_check": lambda: logic._z3_check(SMT, 5000, lambda: None),
    "branch_reachability": lambda: branch_reachability._analyze(SRC, None, 30, 64),
}

FAILS: list[str] = []


def answer(tool: str, result: dict):
    """The part of a result that must not vary, or None if the result is wrong:
    a failure, or a model or witness that does not satisfy its constraints.
    """
    if not result.get("ok"):
        return None
    if tool == "z3_check":
        model = result.get("model") or {}
        x, y = int(model.get("x", 0)), int(model.get("y", 0))
        if result.get("result") != "sat" or not (0 < x < y and x * x + y * y == 625):
            return None
        return {k: v for k, v in result.items() if k != "model"}
    branches = []
    for b in result["branches"]:
        guard = GUARDS.get(b["line"])
        if guard is None or b["verdict"] != "reachable" or not guard(**b["witness"]):
            return None
        bounds = []
        for entry in b["boundary_inputs"]:
            left = LEFT[entry["guard"]]
            inside = [entry.get("min_input"), entry.get("max_input")]
            if not all(w is None or guard(**w) for w in inside):
                return None
            points = [*inside, entry.get("equality_edge_input")]
            bounds.append((entry["guard"], [None if w is None else left(**w) for w in points]))
        branches.append((b["line"], b["kind"], bounds))
    if len(branches) != len(GUARDS):
        return None
    varies = ("branches", "suggested_test_inputs")
    return {k: v for k, v in result.items() if k not in varies} | {"branches": branches}


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}", flush=True)
    if not cond:
        FAILS.append(name)


#: Stands in the scripts below for the file they would write if they ever ran.
OUT = "@OUT@"


@contextlib.contextmanager
def _private(line: str):
    """`line` aimed at a file in a directory of its own, and that file's path."""
    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "written"
        yield line.replace(OUT, str(path)), path

#: Lines that, put in front of a good script, must be refused -- and must leave
#: the next calls in the same process exactly as they were.
BAD = {
    "rlimit": "(set-option :rlimit 5)",
    "model off": "(set-option :model false)",
    "memory_max_size": "(set-option :memory_max_size 1)",
    "timeout": "(set-option :timeout 1)",
    "error-behavior": "(set-option :error-behavior immediate-exit)(assert nope)",
    "verbosity": "(set-option :verbosity 10)",
    "print-warning": "(set-option :print-warning false)",
    "regular channel": f'(set-option :regular-output-channel "{OUT}")',
    "diagnostic channel": f'(set-option :diagnostic-output-channel "{OUT}")',
    "quoted head": "(|set-option| :rlimit 5)",
    "after an error": "(assert nope)(set-option :rlimit 5)",
    "nested": "(assert (and (set-option :rlimit 5)))",
    "after a string": '(echo "a "" ; b")(set-option :rlimit 5)',
    "after a block comment": "#| ; |#(set-option :rlimit 5)",
    "after a quoted symbol": "(declare-const |;| Int)(set-option :rlimit 5)",
    "no space": "(set-option:rlimit 5)",
    "tactic writing a file": f'(apply (using-params sat :drat.file "{OUT}"))',
    "check-sat-using": f'(check-sat-using (using-params smt :smt2_log "{OUT}"))',
    "NUL byte": "; a\x00\n(assert false)",
    "DIMACS": "p cnf 1 1\n1 0\n",
    "push count": "(push 1001)",
    "push count of 5000 digits": "(push " + "9" * 5000 + ")",
    "pop count": "(push 1000)(push 1)(pop 1001)",
    "push count after an error": "(assert nope)(push 1001)",
    "nesting": "(assert " + "(not " * 2000 + "true" + ")" * 2001,
}

#: Lines that must keep working, and must not change what later calls answer.
HARMLESS = [
    f"(set-option {o})" for o in (
        ":print-success true", ":produce-models true", ":produce-models false",
        ":produce-unsat-cores true", ":produce-proofs true", ":produce-assignments true",
        ":produce-unsat-assumptions true", ":numeral-as-real true",
        ":int-real-coercions false", ":random-seed 12345", ":expand-definitions true",
    )
] + [
    "(set-logic QF_NIA)", "(set-info :status sat)", '(echo "(set-option :rlimit 5)")',
    "; (set-option :rlimit 5)\n", "#| (set-option :rlimit 5) |#",
    "(declare-const |(set-option :rlimit 5)| Int)", "(declare-const apply Int)(assert (> apply 0))",
    "(push 1000)(pop 1000)", "(push " + "0" * 5000 + "1000)(pop 1000)",
]

#: A plain script whose answer each of the options above could disturb.
PLAIN = "(declare-const n Int)(declare-const r Real)(assert (= n 5))(assert (> (+ n r) 7.5))(check-sat)"


def _still_answers(alone: dict) -> bool:
    plain = logic.z3_check(PLAIN)
    return (plain.get("ok") is True and plain.get("result") == "sat"
            and (plain.get("model") or {}).get("n") == "5"
            and all(answer(name, call()) == alone[name] for name, call in CALLS.items()))


#: Declarations for the whole scripts below.
DECLS = "(declare-const p Bool)(declare-const x Int)"

#: Scripts that one check of the final state cannot answer as written, each with
#: words its refusal must contain.
UNANSWERABLE = {
    "check-sat-assuming": ("(assert p)(check-sat-assuming ((not p)))", "assert the assumption"),
    "check-sat with assumptions": ("(assert p)(check-sat (not p))", "assert the assumption"),
    "assert-soft": ("(assert-soft p)(check-sat)", "does not optimize"),
    "maximize": ("(assert (< x 10))(maximize x)(check-sat)", "does not optimize"),
    "minimize": ("(assert (> x 0))(minimize x)(check-sat)", "does not optimize"),
    "get-objectives": ("(check-sat)(get-objectives)", "does not optimize"),
    "two check-sat": ("(assert p)(check-sat)(check-sat)", "one script per question"),
    **{f"{name} after check-sat": (f"(assert false)(check-sat){line}", words) for words, lines in (
        ("remove it and everything after it", ("(push)", "(pop)", "(reset)", "(reset-assertions)")),
        ("otherwise send it in a separate script", ("(assert p)",)),
        ("move it before (check-sat)", (
            "(declare-const y Int)", "(declare-fun f (Int) Int)", "(declare-sort S 0)",
            "(declare-datatype C ((c)))", "(declare-datatypes ((D 0)) (((d))))",
            "(declare-type-var T)", "(define-const z Int 1)", "(define-fun g () Int 1)",
            "(define-fun-rec h ((n Int)) Int n)", "(define-funs-rec ((i ((n Int)) Int)) (n))",
            "(define-sort W () Int)")),
    ) for line in lines for name in [line.split()[0].strip("()")]},
    "assert-soft advice": ("(assert-soft p)(check-sat)", "use (assert ...) if it must hold, or remove it"),
    **{name: (f"(assert p)(check-sat)({name})", "remove it")
       for name in ("labels", "get-assignment", "get-assertions")},
    **{f"set-logic after {what}": (f"{line}(set-logic QF_LIA)(check-sat)", "move it to the top")
       for what, line in (
           ("an assertion", "(assert p)"), ("a declaration", "(declare-const y Int)"),
           ("a definition", "(define-fun g () Int 1)"), ("a push", "(push)"),
           ("reset-assertions", "(assert p)(reset-assertions)"))},
    "exit before the end": ("(exit)(assert false)(check-sat)", "last command"),
    "exit then check-sat": ("(assert false)(exit)(check-sat)", "last command"),
    "exit without check-sat": ("(assert false)(exit)", "last command"),
    "two exits": ("(check-sat)(exit)(exit)", "last command"),
    "no check-sat": ("(assert p)", "end the script with (check-sat)"),
    "check-sat in a comment": ("(assert false) ; (check-sat)", "has no (check-sat)"),
    "check-sat in a block comment": ("(assert false) #| (check-sat) |#", "has no (check-sat)"),
    "check-sat in a string": ('(assert false)(echo "(check-sat)")', "has no (check-sat)"),
    "check-sat as a name": ("(declare-const |(check-sat)| Int)", "has no (check-sat)"),
    "only a block comment": ("#| nothing |#", "empty SMT-LIB2 script"),
    "only a comment": ("; (check-sat)", "empty SMT-LIB2 script"),
}

#: Whole scripts that must still be answered, with the verdict.
ANSWERABLE = {
    "reading after check-sat": (
        ("(set-option :produce-unsat-cores true)(assert (! false :named a))(check-sat)"
         '(get-unsat-core)(get-info :name)(get-option :produce-models)(echo "done")'
         "(set-info :status unsat)"), "unsat"),
    "model commands after check-sat": ("(assert (> x 0))(check-sat)(get-model)(get-value (x))", "sat"),
    "exit at the end": ("(assert p)(check-sat)(exit)", "sat"),
    "exit at the end, then a comment": ("(assert false)(check-sat)(get-info :name)(exit) ; end\n", "unsat"),
    "set-logic after a reset": ("(assert false)(reset)(set-logic QF_LIA)(check-sat)", "sat"),
    "state changes before check-sat": ("(push)(assert false)(pop)(assert p)(check-sat)", "sat"),
}


def check_one_answer() -> None:
    """A script is answered only if checking its final state answers it."""
    for label, (body, words) in UNANSWERABLE.items():
        r = logic.z3_check(DECLS + body if not label.startswith("only") else body)
        check(f"z3_check refuses: {label}",
              r.get("ok") is False and "result" not in r and words in str(r.get("error"))
              and r.get("code") in ("permission_denied", "validation"), f"-> {r}")
    for label, (body, verdict) in ANSWERABLE.items():
        r = logic.z3_check(DECLS + body)
        check(f"z3_check answers: {label}", r.get("ok") is True and r.get("result") == verdict, f"-> {r}")


def check_advice() -> None:
    """Doing what a refusal says must not change the answer to the question."""
    false = "(declare-const p Bool)(push 1)(assert (and p (not p)))(check-sat)"
    for name, script in (("pop", false + "(pop 1)"), ("push", false + "(push)"),
                         ("reset", false + "(reset)"), ("reset-assertions", false + "(reset-assertions)")):
        text = str(logic.z3_check(script).get("error"))
        kept = script[:script.rindex(f"({name}")]  # the command and everything after it go
        r = logic.z3_check(kept)
        check(f"following the advice for {name} keeps the answer",
              "remove it and everything after it" in text and r.get("result") == "unsat", f"-> {text} / {r}")
    moved = "(set-logic QF_LIA)(declare-const x Int)(assert (< x x))(check-sat)"
    r = logic.z3_check(moved)
    check("a set-logic moved to the top is answered", r.get("result") == "unsat", f"-> {r}")


def _refused(result: dict) -> bool:
    return result.get("ok") is False and result.get("code") in (
        "permission_denied", "validation", "resource_exhausted")


def _run_limits() -> int:
    """Scripts at the nesting limit must run on a small thread stack, and a
    reset followed by new scopes must return a result.
    """
    threading.stack_size(512 * 1024)
    depth = 2000 - 1  # inside `declare-const`, itself one level
    scripts = [
        "(declare-const s " + "(Array Int " * depth + "Int" + ")" * depth + ")(assert (= s s))(check-sat)",
        "(declare-const b Bool)(assert " + "(not " * depth + "b" + ")" * depth + ")(check-sat)",
    ]
    if any(screen(s) for s in scripts):
        return 5
    results: list[dict] = []
    thread = threading.Thread(
        target=lambda: results.extend(logic._z3_check(s, 5000, lambda: None) for s in scripts))
    thread.start()
    thread.join()
    print([str(r)[:150] for r in results])
    after = logic.z3_check("(reset)(push)(check-sat)")
    print(str(after)[:150])
    if not (isinstance(after, dict) and isinstance(after.get("ok"), bool)):
        return 4
    return 0 if [r.get("result") for r in results] == ["sat", "sat"] else 3


def check_messages() -> None:
    """Each refusal says what to do, and claims no more than it knows."""
    def error(line: str) -> str:
        return str(logic.z3_check(line + SMT).get("error"))

    listed = ":produce-models"
    text = error("(set-option :rlimit 5)")
    check("refused option: the allowed ones are listed", listed in text, f"-> {text}")
    text = error("(set-option :timeout 100)")
    check("refused :timeout: says to remove the line and names the 5-second limit",
          "remove" in text and "5-second" in text, f"-> {text}")
    text = error("(simplify true)")
    check("refused command: only says it is not supported",
          "not supported" in text and listed not in text and "later calls" not in text, f"-> {text}")
    for line in ("(push 1001)", BAD["nesting"]):
        text = error(line)
        check("refused limit: both limits are stated", "1000" in text and "2000" in text, f"-> {text}")
    text = error(BAD["push count of 5000 digits"])
    check("very long push count: refused with the limits, not an int() message",
          "1000" in text and "2000" in text and "integer string" not in text, f"-> {text[:200]}")
    text = error(BAD["DIMACS"])
    check("refused DIMACS: names SMT-LIB2", "DIMACS" in text and "SMT-LIB2" in text, f"-> {text}")


def _run_bad(label: str) -> int:
    """One bad script in a fresh process, then the good calls again."""
    alone = {name: answer(name, call()) for name, call in CALLS.items()}
    with _private(BAD[label]) as (line, written):
        result = logic.z3_check(line + SMT)
        if not _still_answers(alone):
            print(f"later calls changed; the script returned {result}")
            return 3
        if written.exists():
            print("the script wrote a file")
            return 4
    if not _refused(result):
        print(f"not refused: {result}")
        return 5
    return 0


def _run_harmless() -> int:
    alone = {name: answer(name, call()) for name, call in CALLS.items()}
    wrong = []
    for line in HARMLESS:
        result = logic.z3_check(line + SMT)
        if not (result.get("ok") is True and result.get("result") == "sat"):
            wrong.append(f"{line} -> {result}")
        elif not _still_answers(alone):
            wrong.append(f"{line} changed later calls")
    print(wrong[:3])
    return 1 if wrong else 0


def _text_script(tag: int, size: int = 400) -> tuple[str, dict, str, list]:
    """A sat script and an unsat one whose model and core text belong to `tag`."""
    values = {f"v{tag}_{i}": str(1000 * tag + i) for i in range(size)}
    sat = "".join(f"(declare-const {n} Int)(assert (= {n} {v}))" for n, v in values.items())
    core = [f"c{tag}_{i}" for i in range(60)]
    ring = "".join(f"(declare-const k{i} Int)" for i in range(60))
    ring += "".join(f"(assert (! (> k{i} k{(i + 1) % 60}) :named {n}))" for i, n in enumerate(core))
    unsat = "(set-option :produce-unsat-cores true)" + ring
    return sat + "(check-sat)", values, unsat + "(check-sat)", sorted(core)


def _run_text(threads: int, calls: int) -> int:
    """Each thread has its own names and values; none may see another's text."""
    sys.setswitchinterval(1e-5)
    wrong: list[str] = []
    done: list[int] = []

    def work(tag: int) -> None:
        sat, values, unsat, core = _text_script(tag)
        for _ in range(calls):
            r = logic.z3_check(sat)
            if r.get("model") != values:
                wrong.append(f"model of thread {tag}: {str(r)[:200]}")
            u = logic.z3_check(unsat)
            if sorted((u.get("model") or {}).get("unsat_core") or []) != core:
                wrong.append(f"core of thread {tag}: {str(u)[:200]}")
            done.append(1)

    pool = [threading.Thread(target=work, args=(i + 1,)) for i in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    print(f"{len(wrong)} wrong of {2 * len(done)}: {wrong[:1]}")
    return 3 if wrong or len(done) != threads * calls else 0


def _run_child(tool: str, threads: int, calls: int) -> int:
    """Body of one child process. 0 = every threaded call gave the
    single-thread answer. With tool "both", the threads alternate between the two.
    """
    names = list(CALLS) if tool == "both" else [tool]
    alone = {name: answer(name, INNER[name]()) for name in names}
    if None in alone.values():
        print(alone)
        return 2
    wrong: list[str] = []
    done: list[int] = []

    def work(name: str) -> None:
        for _ in range(calls):
            result = INNER[name]()
            done.append(1)
            if answer(name, result) != alone[name]:
                wrong.append(f"{name}: {result}")

    pool = [threading.Thread(target=work, args=(names[i % len(names)],)) for i in range(threads)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    if wrong or len(done) != threads * calls:
        print(f"{len(wrong)} wrong, {len(done)}/{threads * calls} finished: {wrong[:1]}")
        return 3
    return 0


def child(*args: object) -> int:
    """Exit code of a child process."""
    tool = args[0] if args[0] != "bad" else args[1]
    cmd = [sys.executable, str(pathlib.Path(__file__).resolve()), "--child", *map(str, args)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        print(f"     child {tool} timed out")
        return 124
    if proc.returncode != 0:
        print(f"     child {tool} exit {proc.returncode}: {(proc.stdout + proc.stderr)[-400:]}")
    return proc.returncode


def check_answers() -> None:
    """The single-thread answers the threaded runs are compared against."""
    for tool, call in CALLS.items():
        r = call()
        check(f"{tool}: the single-thread answer is correct", answer(tool, r) is not None, f"-> {r}")


def check_wrapper_names() -> None:
    """A z3 name the wrapper does not know must not reach the global context."""
    wrapper = IsolatedZ3(z3)
    for name in ("Real", "BitVec", "Const", "main_ctx"):
        try:
            getattr(wrapper, name)
            refused = False
        except AttributeError as exc:
            refused = name in str(exc) and "IsolatedZ3" in str(exc)
        check(f"IsolatedZ3 refuses z3.{name}", refused)


def check_no_shared_context() -> None:
    """No solver tool may create z3's process-global context."""
    code = (
        "import z3\n"
        "from codecalc import branch_reachability, logic, plan_order\n"
        f"assert logic._z3_check({SMT!r}, 5000, lambda: None)['result'] == 'sat'\n"
        f"assert branch_reachability._analyze({SRC!r}, None, 30, 64)['reachable_count'] == 3\n"
        "s = 'def f(s: str, b: bool):\\n    if len(s) > 2 and b:\\n        return 1\\n'\n"
        "s += '    for i in range(40):\\n        if i > 3:\\n            return 2\\n'\n"
        "assert branch_reachability._analyze(s, None, 30, 64)['ok']\n"
        "ring = [[1, 4], [0, 2], [1, 3], [2, 4], [0, 3]]\n"
        "assert len(plan_order._search([[]] * 5, ring, 2, 2, 30)['waves']) == 3\n"
        "raise SystemExit(0 if z3.z3._main_ctx is None else 5)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True,
                          text=True, timeout=300)
    check("the global z3 context is never created", proc.returncode == 0,
          f"-> exit {proc.returncode} {proc.stderr[-300:]}")


async def check_server(rounds: int = 10) -> None:
    """4 + 4 solver calls at once against one stdio server with a session open."""
    async with over_stdio() as client:

        async def call(tool: str, args: dict) -> dict:
            return data(await asyncio.wait_for(client.call_tool(tool, args), 120))

        solver_calls = [("z3_check", {"smt2": SMT}),
                        ("branch_reachability", {"language": "python3", "code": SRC})]
        session_id = (await call("session_start", {"language": "python3"}))["session_id"]
        await call("session_write_file",
                   {"session_id": session_id, "path": "main.py", "content": "print(6 * 7)\n"})
        alone = [answer(tool, await call(tool, args)) for tool, args in solver_calls]
        check("server: single calls answer", None not in alone, f"-> {alone}")

        wrong: list[dict] = []
        finished = 0
        for _ in range(rounds):
            results = await asyncio.gather(*(call(*solver_calls[i % 2]) for i in range(8)))
            finished += 1
            wrong += [r for i, r in enumerate(results)
                      if answer(solver_calls[i % 2][0], r) != alone[i % 2]]
        check(f"server: {rounds} rounds of concurrent solver calls all give the single-call answer",
              finished == rounds and not wrong, f"-> {len(wrong)} wrong {wrong[:1]}")

        leaked: list[str] = []
        for label, bad in BAD.items():
            with _private(bad) as (line, written):
                refused = await call("z3_check", {"smt2": line + SMT})
                after = [answer(tool, await call(tool, args)) for tool, args in solver_calls]
                if not _refused(refused) or after != alone or written.exists():
                    leaked.append(f"{label}: {str(refused)[:100]}")
                    break
        check("server: every bad script is refused and later calls are unchanged",
              not leaked, f"-> {leaked}")

        ran = await call("session_run", {"session_id": session_id, "entry_file": "main.py"})
        check("server: the session still runs afterwards", "42" in str(ran.get("stdout")), f"-> {ran}")
        await call("session_stop", {"session_id": session_id})


def main() -> int:
    print(f"     z3 {z3.get_version_string()}")
    for tool, calls in (("z3_check", 50), ("branch_reachability", 12)):
        for attempt in range(5):
            check(f"{tool}: 4 threads give the single-thread answer, attempt {attempt}", child(tool, 4, calls) == 0)
    check("both tools together give the single-thread answers", child("both", 4, 12) == 0)
    check("model and core text stay with their own call", child("text", 4, 5) == 0)
    for label in BAD:
        check(f"z3_check refuses, later calls unchanged: {label}", child("bad", label) == 0)
    check("harmless options work and change nothing later", child("harmless") == 0)
    check("scripts at the limits run on a 512 KB thread stack", child("limits") == 0)
    check_messages()
    check_one_answer()
    check_advice()
    check_wrapper_names()

    check_answers()
    check_no_shared_context()
    try:
        asyncio.run(check_server())
    except Exception as exc:  # a lost connection is an exception, not a result
        check("server: answers throughout", False, f"-> {type(exc).__name__}: {exc}")

    print(f"=== {'FAILED: ' + ', '.join(FAILS) if FAILS else 'all passed'} ===")
    return 1 if FAILS else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        kind, rest = sys.argv[2], sys.argv[3:]
        if kind == "bad":
            sys.exit(_run_bad(rest[0]))
        if kind == "harmless":
            sys.exit(_run_harmless())
        if kind == "limits":
            sys.exit(_run_limits())
        if kind == "text":
            sys.exit(_run_text(int(rest[0]), int(rest[1])))
        sys.exit(_run_child(kind, int(rest[0]), int(rest[1])))
    sys.exit(main())
