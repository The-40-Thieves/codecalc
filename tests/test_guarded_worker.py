"""The process that symbolic work runs in: how it is ended, and its limits.
The limits of the fallback executor and of a session's worker are set by the same
code and are checked here too.

Run: python tests/test_guarded_worker.py
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import errors, exact, guarded

FAILS: list[str] = []
POSIX = os.name != "nt"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def _until(condition, seconds: float = 10) -> bool:
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


def _gone(pid: int) -> bool:
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat")
        if stat.exists():
            return stat.read_text().rpartition(")")[2].split()[0] == "Z"
        os.kill(pid, 0)
    except (OSError, IndexError):
        return True
    return False


def signal_order() -> None:
    """A process number belongs to somebody else once its process has been
    collected, so the group is signalled before that. A dead process that is not
    collected still answers signal 0."""
    signals: list[tuple[str, bool]] = []
    real = {"killpg": os.killpg, "kill": os.kill}

    def watched(name: str):
        def send(pid: int, sig: int) -> None:
            try:
                real["kill"](pid, 0)
                signals.append((name, True))
            except ProcessLookupError:
                signals.append((name, False))
            real[name](pid, sig)
        return send

    command = guarded._spawn_command
    for what, script in (
            ("a worker that ended by itself and left a child",
             "sleep 30 >/dev/null 2>&1 & echo $!; exit 0"),
            ("a worker that is running, with a child",
             "sleep 30 >/dev/null 2>&1 & echo $!; read line")):
        guarded._spawn_command = lambda script=script: ["/bin/sh", "-c", script]
        try:
            worker = guarded._SpawnWorker(256)
        finally:
            guarded._spawn_command = command
        child = int(worker._lines.get(timeout=10))
        if "itself" in what:
            check(f"{what}: seen to have ended", _until(lambda w=worker: not w.alive()))
        else:
            check(f"{what}: seen to be running", worker.alive())
        signals.clear()
        os.killpg, os.kill = watched("killpg"), watched("kill")
        try:
            worker.kill()
            check(f"{what}: its group is signalled before it is collected",
                  ("killpg", True) in signals and all(held for _, held in signals)
                  and worker.proc.returncode is not None,
                  f"-> {signals} returncode={worker.proc.returncode}")
            signals.clear()
            worker.kill()
            check(f"{what}: not signalled again once collected", not signals, f"-> {signals}")
        finally:
            os.killpg, os.kill = real["killpg"], real["kill"]
        check(f"{what}: the child is gone", _until(lambda c=child: _gone(c)), f"-> {child}")


MACOS = sys.platform == "darwin"
KINDS = ("CPU", "AS", "FSIZE", "NOFILE", "CORE")
#: Prints the limits it runs under, as JSON.
SHOW = ("import json, resource; print(json.dumps({k: resource.getrlimit(getattr(resource, 'RLIMIT_' + k)) "
        f"for k in {KINDS}}}))")
FSIZE, NOFILE = 256 * 1024**2, 256


def limits_seen() -> dict:
    import resource
    return {k: resource.getrlimit(getattr(resource, "RLIMIT_" + k)) for k in KINDS}


def under(kind: str, hard: int, what: str) -> dict:
    """What `what` (an expression) gives in a process that has a hard limit."""
    code = f"""
import json, pathlib, resource, sys, tempfile
sys.path[:0] = [{str(REPO_ROOT)!r}, {str(REPO_ROOT / 'tests')!r}]
from codecalc import executor, guarded, sessions
import test_guarded_worker as t
def fallback(**limits):
    executor._rust = None
    return executor.execute("python3", t.SHOW, timeout=1, **limits)
def session():
    sessions.SESSION_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-limits-"))
    sid = sessions.start("python3")["session_id"]
    try:
        return sessions.execute(sid, t.SHOW)
    finally:
        sessions.stop(sid)
resource.setrlimit(resource.RLIMIT_{kind}, ({hard}, {hard}))
print("@@" + json.dumps({what}))
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    lines = [line for line in done.stdout.splitlines() if line.startswith("@@")]
    return json.loads(lines[-1][2:]) if lines else {"error": done.stderr[-600:]}


def inherited_hard_limits() -> None:
    """A lower hard limit is kept, reported, and costs none of the others."""
    r = under("CPU", 5, "guarded.run_guarded(t.limits_seen, cpu_seconds=10, memory_mb=512)")
    seen = r.get("value") or {}
    check("symbolic work under a hard CPU limit: that limit, and the memory limit too",
          seen.get("CPU") == [5, 5] and (MACOS or seen.get("AS") == [512 * 1024**2] * 2), f"-> {r}")
    check("...and the result says so",
          "cpu_limit_clamped_to_hard_rlimit" in r.get("unenforced", []), f"-> {r.get('unenforced')}")

    r = under("CPU", 8, "fallback(max_memory_mb=512)")
    seen = json.loads(r.get("stdout") or "{}")
    check("fallback executor under a hard CPU limit: that limit, and all others too",
          seen.get("CPU") == [8, 8] and (MACOS or seen.get("AS") == [512 * 1024**2] * 2)
          and seen.get("FSIZE") == [FSIZE] * 2 and seen.get("NOFILE") == [NOFILE] * 2
          and seen.get("CORE") == [0, 0], f"-> {seen or r}")
    check("...and the result says so",
          "cpu_limit_clamped_to_hard_rlimit" in r.get("unenforced", []), f"-> {r.get('unenforced')}")

    if not MACOS:
        r = under("AS", 4 * 1024**3, "session()")
        seen = json.loads(r.get("stdout") or "{}")
        check("session worker under a hard memory limit: that limit, and all others too",
              seen.get("AS") == [4 * 1024**3] * 2 and seen.get("FSIZE") == [FSIZE] * 2
              and seen.get("NOFILE") == [NOFILE] * 2 and seen.get("CORE") == [0, 0], f"-> {seen or r}")
        check("...and the result says so",
              "memory_limit_clamped_to_hard_rlimit" in r.get("unenforced", []), f"-> {r.get('unenforced')}")

    r = under("CPU", 3600, "fallback()")
    # Only the CPU limit: a machine's own process limit can be below what is asked.
    check("a hard limit above what is asked is not reported",
          r.get("ok") is True and not [u for u in r["unenforced"] if u.startswith("cpu_limit")],
          f"-> {r}")


def limits_that_cannot_be_set() -> None:
    import resource

    real = resource.setrlimit

    def refusing(kind, value):
        if kind == refused:
            raise ValueError("not allowed")
        real(kind, value)

    resource.setrlimit = refusing
    try:
        for refused, token in ((resource.RLIMIT_CPU, "cpu_limit_not_set"),
                               (resource.RLIMIT_AS, "memory_limit_not_set")):
            if MACOS and refused == resource.RLIMIT_AS:
                continue
            r = guarded.run_guarded(limits_seen, cpu_seconds=10, memory_mb=512)
            other = ("AS", [512 * 1024**2] * 2) if refused == resource.RLIMIT_CPU else ("CPU", [10, 10])
            check(f"{token}: said in the result, and the other limit is set",
                  r["ok"] and token in r.get("unenforced", [])
                  and (MACOS or r["value"][other[0]] == other[1]), f"-> {r}")
            r = exact.simplify_expression("(x+1)**2 - x**2")
            check(f"{token}: reaches the tool's own result",
                  r.get("ok") is True and r.get("unenforced", []).count(token) == 1, f"-> {r}")
            r = guarded.guarded_call(int, "x")
            check(f"{token}: and a failure's", r.get("ok") is False and token in r.get("unenforced", []),
                  f"-> {r}")
    finally:
        resource.setrlimit = real
    r = exact.simplify_expression("(x+1)**2 - x**2")
    check("nothing is reported where every limit is set",
          r.get("ok") is True and ("unenforced" in r) is MACOS, f"-> {r}")

    platform, sys.platform = sys.platform, "darwin"
    try:
        r = exact.simplify_expression("x + x")
    finally:
        sys.platform = platform
    check("macOS: the result says that memory is not limited",
          r.get("ok") is True and r.get("unenforced") == ["memory_limit_not_enforced_on_macos"], f"-> {r}")

    real_eval = exact.eval_exact
    try:
        for value, a, op in (("3", "3", ">"), ("9" * 4000, "9" * 4000, ">"), ("x", "x", ">")):
            exact.eval_exact = lambda text, value=value, a=a: (
                {"ok": True, "value": value, "type": "rational", "unenforced": ["one", "both"]} if text == a
                else {"ok": True, "value": "1/" + "7" * 4000, "type": "rational", "unenforced": ["both", "other"]})
            r = exact.compare_threshold(a, op, "b")
            check(f"compare_threshold keeps what was not enforced for either side ({value[:5]})",
                  r.get("unenforced") == ["one", "both", "other"], f"-> {str(r)[:120]}")
    finally:
        exact.eval_exact = real_eval


def windows_start() -> None:
    """What is started there is the interpreter itself, which the job then holds."""
    real = (guarded.subprocess.Popen, getattr(sys, "_base_executable", None), guarded._needs_windows_job)
    started: list[tuple] = []

    def note(argv, **kwargs):
        started.append((argv[0], (kwargs.get("env") or {}).get("__PYVENV_LAUNCHER__")))
        raise OSError("only looking")

    guarded._shutdown_spawn_worker()
    guarded.subprocess.Popen, sys._base_executable = note, sys.executable + "-base"
    guarded._needs_windows_job = lambda: True
    try:
        r = guarded._run_spawned(exact._simplify_expression, ("x + x",), {}, 10, 2048, 60)
    finally:
        guarded.subprocess.Popen, sys._base_executable, guarded._needs_windows_job = real
    check("Windows: the worker is the environment's real interpreter, told where it belongs",
          r.get("ok") is False and started == [(sys.executable + "-base", sys.executable)], f"-> {started} {r}")


def windows_job() -> None:
    """Without its job a Windows worker has no memory limit, so it is not used."""
    names = ("_create_windows_job", "_assign_windows_job", "_needs_windows_job")
    real = {name: getattr(guarded, name, None) for name in names}
    for what, create, assign in (("cannot be created", None, True), ("does not take the worker", 1, False)):
        guarded._shutdown_spawn_worker()
        guarded._create_windows_job = lambda _mb, create=create: create
        guarded._assign_windows_job = lambda job, _proc, assign=assign: bool(job) and assign
        guarded._needs_windows_job = lambda: True
        try:
            r = guarded._run_spawned(exact._simplify_expression, ("x + x",), {}, 10, 2048, 60)
        finally:
            for name in names:
                setattr(guarded, name, real[name])
        check(f"a job that {what}: the call is refused",
              r.get("ok") is False and r.get("code") == errors.INTERNAL and "memory" in r.get("error", "")
              and guarded._SPAWN_WORKER is None, f"-> {r}")
    r = guarded._run_spawned(exact._simplify_expression, ("x + x",), {}, 10, 2048, 60)
    check("...and the next call starts a new worker", r.get("ok") is True, f"-> {r}")
    guarded._shutdown_spawn_worker()


if __name__ == "__main__":
    if POSIX:
        signal_order()
        inherited_hard_limits()
        limits_that_cannot_be_set()
    else:
        print("SKIP signal order and limits: Windows has no process groups or rlimits")
    windows_start()
    windows_job()
    print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL GUARDED WORKER TESTS PASS ===")
    sys.exit(1 if FAILS else 0)
