"""Run ownership: a second codecalc recovers only runs whose owner is gone.

Several codecalc processes can share one CODECALC_RUN_STATE_DIR. Every import
of `codecalc.server` used to sweep that directory and "recover" every active
record in it, live runs of another process included. The first half here uses
real processes, because the thing under test is a lock the operating system
drops when a process dies; the second half pins the narrow windows two real
processes cannot be made to hit on demand.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILS: list[str] = []


def check(name: str, condition: object, detail: object = "") -> None:
    ok = bool(condition)
    print(f"{'PASS' if ok else 'FAIL':4} {name}" + ("" if ok else f"  {detail}"))
    if not ok:
        FAILS.append(name)


# Ends its process without any cleanup when stdin closes (or it is killed).
# Fills all eight workers, then queues one run that is already past its
# deadline. `helper` is a child that outlives this process, started with
# close_fds=False so only the lock handle's own non-inheritable flag keeps the
# lock from travelling with it.
OWNER = """
import json, os, subprocess, sys, tempfile, time
from codecalc import executor, providers, server
def submit(timeout):
    workdir = tempfile.mkdtemp(prefix="codecalc-deps-owner-")
    handle = server._run_supervisor.start(
        providers.ComputationSpec("python3", "pass", timeout=timeout),
        provider_id="local", runner=lambda: time.sleep(600) or {},
        workdir=workdir, workdir_identity=executor._dir_identity(workdir))
    return handle.run_id, workdir
runs = [submit(300) for _ in range(int(sys.argv[1]))] + [submit(0)]
helper = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(120)"], close_fds=False,
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(json.dumps({"runs": runs, "helper": helper.pid}), flush=True)
sys.stdin.read()
os._exit(9)
"""

RECOVERER = """
import json, sys
from codecalc import server
print("ready", flush=True)
sys.stdin.readline()
print(json.dumps(server._recover_on_start()), flush=True)
"""


def _env(state_dir: Path) -> dict[str, str]:
    return {**os.environ, "CODECALC_RUN_STATE_DIR": str(state_dir),
            "PYTHONPATH": str(ROOT)}


def _popen(script: str, state_dir: Path, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", script, *args], env=_env(state_dir), text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def _codecalc(state_dir: Path, *args: str) -> int:
    """Run the real entry point; stdin at EOF makes the stdio server exit."""
    return subprocess.run(
        [sys.executable, "-m", "codecalc", *args], env=_env(state_dir),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=120, check=False).returncode


def _kill(proc: subprocess.Popen) -> None:
    # On Windows a venv's python.exe is a launcher, so killing it can return
    # before the real interpreter is gone. Closing stdin makes the script
    # os._exit(), which is as abrupt and is waited for properly.
    if os.name == "nt":
        proc.stdin.close()
    else:
        proc.kill()
    proc.wait(60)


def _kill_pid(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except OSError:
        pass  # already gone


def _snapshot(state_dir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(state_dir.glob("*.json"))}


def test_real_processes() -> None:
    with _tmp() as root:
        state_dir = Path(root)

        def record(run_id: str) -> dict:
            return json.loads((state_dir / f"{run_id}.json").read_text(encoding="utf-8"))

        live = _popen(OWNER, state_dir, "8")
        live_info = json.loads(live.stdout.readline())
        doomed = None
        helpers = [live_info["helper"]]
        try:
            run_id, workdir = live_info["runs"][0]
            queued_id, queued_workdir = live_info["runs"][-1]

            before = _snapshot(state_dir)
            _codecalc(state_dir, "status")
            after = _snapshot(state_dir)
            check("codecalc status does not change the journal", before == after)

            _codecalc(state_dir)
            check("second server leaves a live run 'running'",
                  record(run_id)["state"] == "running", record(run_id))
            check("second server keeps a live run's folder", Path(workdir).exists())
            check("a live run past its deadline is left alone",
                  record(queued_id)["state"] == "running"
                  and record(queued_id)["deadline"] < time.time()
                  and Path(queued_workdir).exists(), record(queued_id))

            doomed = _popen(OWNER, state_dir, "0")
            doomed_info = json.loads(doomed.stdout.readline())
            helpers.append(doomed_info["helper"])
            dead_id, dead_workdir = doomed_info["runs"][0]
            _kill(doomed)

            first, second = (_popen(RECOVERER, state_dir) for _ in range(2))
            for proc in (first, second):
                proc.stdout.readline()
            for proc in (first, second):
                proc.stdin.write("go\n")
                proc.stdin.flush()
            a, b = (json.loads(p.communicate(timeout=120)[0] or "[]")
                    for p in (first, second))
            check("two servers at once recover it exactly once",
                  sorted(a + b) == [dead_id], (a, b))
            check("a killed owner's run is recovered, though its child lives on",
                  record(dead_id)["state"] == "recovered", record(dead_id))
            check("a killed owner's folder is removed", not Path(dead_workdir).exists())
            check("the live run survived that sweep too",
                  record(run_id)["state"] == "running" and Path(workdir).exists())
            left = [p.stem for p in (state_dir / "owners").glob("*.lock")]
            check("only the live owner's lock file remains",
                  left == [record(run_id).get("owner")], left)

            _kill(live)
            _codecalc(state_dir)
            check("a real server start recovers a dead owner's runs",
                  all(record(r)["state"] == "recovered" and not Path(w).exists()
                      for r, w in live_info["runs"]))
        finally:
            for proc in (live, doomed):
                if proc is not None and proc.poll() is None:
                    _kill(proc)
            for pid in helpers:
                _kill_pid(pid)


# ── in one process ──────────────────────────────────────────────────────────

from _helpers import run_state_dir
from _mcp_client import StdioTransport, data
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from codecalc import providers, run_supervisor


class FakeProvider(providers.LocalExecutionProvider):
    """Can cancel, and lets a test act in the middle of a recovery."""

    provider_id = "fake"

    def __init__(self) -> None:
        self.cancelled: list[str] = []
        self.on_cancel = None

    def describe(self) -> dict:
        result = super().describe()
        result["provider_id"] = self.provider_id
        result["capabilities"]["cancel"] = True
        return result

    def cancel(self, run_id: str) -> None:
        self.cancelled.append(run_id)
        if self.on_cancel:
            self.on_cancel()


def _supervisor(root: str, provider=None, **kwargs) -> run_supervisor.RunSupervisor:
    registry = providers.ProviderRegistry(default_provider_id="fake")
    registry.register(provider or FakeProvider())
    return run_supervisor.RunSupervisor(registry, state_dir=Path(root), **kwargs)


def _start(supervisor, runner=lambda: {"ok": True}):
    return supervisor.start(providers.ComputationSpec("python3", "pass"), runner=runner)


def _put(root: str, run_id: str, **fields) -> Path:
    path = Path(root) / f"{run_id}.json"
    path.write_text(json.dumps({
        "run_id": run_id, "provider_id": "fake", "state": "running", **fields,
    }), encoding="utf-8")
    return path


def _dead_owner(root: str, name: str) -> Path:
    """A lock file nobody holds, as a dead process leaves it."""
    lock = Path(root) / "owners" / f"{name}.lock"
    lock.parent.mkdir(exist_ok=True)
    lock.touch()
    return lock


def _state(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["state"]


def _tmp():
    return run_state_dir("codecalc-owner-")


def test_records_without_an_owner() -> None:
    now = time.time()
    with _tmp() as root:
        fresh = _put(root, "old_fresh", deadline=now - 60)
        stale = _put(root, "old_stale", deadline=now - 3700)
        bare = _put(root, "old_bare")
        odd = _put(root, "old_odd", deadline="soon")
        missing = _put(root, "lost_lock", owner="nobody", deadline=now - 9999)
        recovered = _supervisor(root).recover_orphans()
        check("no owner and a fresh deadline: left alone", _state(fresh) == "running")
        check("no owner and an old deadline: recovered", _state(stale) == "recovered")
        check("no owner and no deadline: recovered", _state(bare) == "recovered")
        check("no owner and an unreadable deadline: left alone", _state(odd) == "running")
        check("owner named but lock file missing: left alone", _state(missing) == "running")
        check("only the recovered runs are reported",
              sorted(recovered) == ["old_bare", "old_stale"], recovered)


def test_lock_is_held_before_the_first_record() -> None:
    with _tmp() as root:
        supervisor = _supervisor(root)
        check("no owner before the first start", supervisor.owner_id is None)
        seen: list[bool] = []
        original = supervisor._write

        def spy(run) -> None:
            lock = Path(root) / "owners" / f"{supervisor.owner_id}.lock"
            seen.append(run_supervisor._lock_dead_owner(lock) is None and lock.exists())
            original(run)

        supervisor._write = spy
        first = _start(supervisor)
        owner = supervisor.owner_id
        supervisor.wait(first.run_id, timeout=5)
        second = _start(supervisor)
        check("the lock exists and is held when the first record is written",
              seen and seen[0], seen)
        check("one supervisor keeps one owner id", supervisor.owner_id == owner)
        record = json.loads((Path(root) / f"{first.run_id}.json").read_text(encoding="utf-8"))
        check("a finished run's rewrite keeps the owner",
              record["state"] == "finished" and record["owner"] == owner, record)
        check("the owner stays out of the run_inspect status",
              "owner" not in supervisor.inspect(second.run_id))


def test_two_supervisors_in_one_process_see_each_other_as_live() -> None:
    import threading
    release = threading.Event()
    with _tmp() as root:
        one, two = _supervisor(root), _supervisor(root)
        handle = _start(one, lambda: release.wait(10) and {"ok": True})
        path = Path(root) / f"{handle.run_id}.json"
        check("another supervisor here leaves the run alone",
              two.recover_orphans() == [] and _state(path) == "running")
        check("a supervisor leaves its own run alone",
              one.recover_orphans() == [] and _state(path) == "running")
        release.set()
        one.wait(handle.run_id, timeout=5)


def test_overlapping_and_interrupted_recovery() -> None:
    with _tmp() as root:
        lock = _dead_owner(root, "dead")
        path = _put(root, "r1", owner="dead")
        old = _put(root, "r2")
        provider = FakeProvider()
        inner: list[list[str]] = []
        rival = _supervisor(root)
        provider.on_cancel = lambda: inner.append(rival.recover_orphans())
        recovered = _supervisor(root, provider).recover_orphans()
        check("a sweep during another sweep recovers nothing",
              sorted(recovered) == ["r1", "r2"] and inner == [[], []], (recovered, inner))
        check("recovery keeps the owner field",
              json.loads(path.read_text(encoding="utf-8")).get("owner") == "dead")
        check("the dead owner's lock file is deleted", not lock.exists())
        check("an ownerless record is swept once too", _state(old) == "recovered")

    with _tmp() as root:
        lock = _dead_owner(root, "dead")
        _put(root, "r1", owner="dead", state="recovered", cleaned=True)
        check("a crash before the lock file was deleted: nothing recovered twice",
              _supervisor(root).recover_orphans() == [])
        check("and the leftover lock file goes", not lock.exists())

    with _tmp() as root:
        lock = _dead_owner(root, "dead")
        paths = [_put(root, name, owner="dead") for name in ("r1", "r2")]
        provider = FakeProvider()

        def die() -> None:
            if len(provider.cancelled) == 2:
                raise SystemExit

        provider.on_cancel = die
        try:
            _supervisor(root, provider).recover_orphans()
        except SystemExit:
            pass
        check("a sweep that dies half way leaves the lock file",
              lock.exists() and [_state(p) for p in paths] == ["recovered", "running"])
        check("and the next sweep finishes the rest",
              _supervisor(root).recover_orphans() == ["r2"] and not lock.exists())


def test_lock_file_stays_while_a_record_is_unrecovered() -> None:
    with _tmp() as root:
        lock = _dead_owner(root, "dead")
        path = _put(root, "r1", owner="dead", provider_id="not-registered")
        _supervisor(root).recover_orphans()
        check("an unregistered provider's run keeps its owner's lock file",
              lock.exists() and _state(path) == "running")


def _owned(root: str, owner: str, *run_ids: str) -> Path:
    """A dead owner's lock file, naming its runs as a real one does."""
    lock = _dead_owner(root, owner)
    lock.write_text("".join(f"\n{r}" for r in run_ids), encoding="utf-8")
    return lock


def test_an_unread_record_keeps_its_owners_lock() -> None:
    real = Path.read_text
    for ledger in ((), ("r1",)):
        with _tmp() as root:
            lock = _owned(root, "dead", *ledger)
            path = _put(root, "r1", owner="dead")

            def failing(self, *args, path=path, **kwargs):
                if self == path:
                    raise OSError(24, "Too many open files")
                return real(self, *args, **kwargs)

            Path.read_text = failing
            try:
                first = _supervisor(root).recover_orphans()
            finally:
                Path.read_text = real
            kept = lock.exists()
            check(f"one failed read, then a sweep that recovers the run (ledger {ledger})",
                  first == [] and kept and _supervisor(root).recover_orphans() == ["r1"]
                  and not lock.exists(), (first, kept, _state(path)))

    with _tmp() as root:
        lock = _dead_owner(root, "dead")
        path = _put(root, "r1", owner="dead")
        real_iterdir, real_glob = Path.iterdir, Path.glob

        def unlisted(self, *args, **kwargs):
            if self == Path(root):
                raise OSError(24, "Too many open files")
            return real_iterdir(self)

        Path.iterdir, Path.glob = unlisted, lambda self, pattern: (
            iter(()) if self == Path(root) else real_glob(self, pattern))
        try:
            _supervisor(root).recover_orphans()
        finally:
            Path.iterdir, Path.glob = real_iterdir, real_glob
        check("a directory that cannot be listed deletes no lock", lock.exists())


def test_a_corrupt_record_holds_back_only_its_own_owner() -> None:
    with _tmp() as root:
        for text in ("{", "[]", '{"owner": ["o0"], "state": "running"}',
                     '{"owner": {}, "state": "running"}'):
            (Path(root) / "bad.json").write_text(text, encoding="utf-8")
            bad = _owned(root, "bad-owner", "bad")
            for n in range(5):
                _owned(root, f"o{n}", f"r{n}")
                _put(root, f"r{n}", owner=f"o{n}")
                _supervisor(root).recover_orphans()
            left = [p.name for p in (Path(root) / "owners").glob("*.lock")]
            check(f"a permanently corrupt record {text!r} leaves one lock, not a pile",
                  left == [bad.name], left)


def test_more_dead_owners_than_descriptors() -> None:
    count = 100
    with _tmp() as root:
        for n in range(count):
            _owned(root, f"o{n}", f"r{n}")
            _put(root, f"r{n}", owner=f"o{n}")
        supervisor = _supervisor(root)
        limits = None
        if os.name != "nt":
            import resource
            limits = resource.getrlimit(resource.RLIMIT_NOFILE)
            probe = os.open(os.devnull, os.O_RDONLY)
            os.close(probe)
            resource.setrlimit(resource.RLIMIT_NOFILE, (probe + 48, limits[1]))
        try:
            recovered = supervisor.recover_orphans()
        finally:
            if limits:
                resource.setrlimit(resource.RLIMIT_NOFILE, limits)
        left = len(list((Path(root) / "owners").glob("*.lock")))
        check("100 dead owners, 48 spare descriptors: all recovered, no lock left",
              len(recovered) == count and left == 0, (len(recovered), left))


def test_a_run_is_reported_only_once_written() -> None:
    with _tmp() as root:
        lock = _owned(root, "dead", "r1")
        _put(root, "r1", owner="dead")
        supervisor = _supervisor(root)

        def full(path, record) -> None:
            raise OSError(28, "No space left on device")

        supervisor._write_record = full
        check("a run whose record could not be written is not reported",
              supervisor.recover_orphans() == [] and lock.exists())


def test_locking_impossible() -> None:
    original = run_supervisor._try_lock

    def unsupported(fd: int) -> bool:
        raise OSError(95, "Operation not supported")

    with _tmp() as root:
        supervisor = _supervisor(root)
        run_supervisor._try_lock = unsupported
        raised = None
        try:
            _start(supervisor)
        except Exception as exc:
            raised = exc
        finally:
            run_supervisor._try_lock = original
        check("a filesystem without locks raises its own exception",
              type(raised).__name__ == "RunStateUnavailable", repr(raised))
        check("and leaves no lock file, record or run behind",
              not list((Path(root) / "owners").glob("*.lock"))
              and not list(Path(root).glob("*.json")) and not supervisor.known_run_ids())
        check("a later start works", bool(_start(supervisor).run_id))

    real_write = os.write

    def full(fd: int, data: bytes) -> int:
        raise OSError(28, "No space left on device")

    with _tmp() as root:
        supervisor = _supervisor(root)
        os.write = full
        message = ""
        try:
            _start(supervisor)
        except run_supervisor.RunStateUnavailable as exc:
            message = str(exc)
        finally:
            os.write = real_write
        check("a full disk is reported as one, not as a locking failure",
              "No space left on device" in message and "locking" not in message, message)


# A real stdio server with one more provider, whose execute_code calls go
# through the supervisor (as the strict remote provider's do).
MANAGED_SERVER = """
from codecalc import providers, server
class Managed(providers.LocalExecutionProvider):
    provider_id = "managed-fake"
    def describe(self):
        result = super().describe()
        result["provider_id"] = self.provider_id
        result["capabilities"]["managed_runs"] = True
        return result
server._provider_registry.register(Managed())
server.main()
"""


def test_both_callers_return_a_coded_error_over_mcp() -> None:
    async def calls(root: str) -> list[dict]:
        params = StdioServerParameters(
            command=sys.executable, args=["-c", MANAGED_SERVER], env=_env(Path(root)))
        async with Client(StdioTransport(params), mode="auto") as client:
            return [data(await client.call_tool(tool, {
                "language": "python3", "code": "print(1)", **extra})) for tool, extra in (
                    ("run_submit", {}), ("execute_code", {"provider": "managed-fake"}))]

    with _tmp() as root:
        # A file where the lock directory belongs: fails for root and on Windows too.
        (Path(root) / "owners").write_text("", encoding="utf-8")
        for tool, result in zip(("run_submit", "execute_code"),
                                asyncio.run(calls(root)), strict=True):
            message = str(result.get("error"))
            check(f"{tool}: a coded error naming the directory and its variable",
                  result.get("ok") is False and result.get("code") == "internal"
                  and result.get("provider_error") == "run_state_unavailable"
                  and root in message and "CODECALC_RUN_STATE_DIR" in message
                  and "defect" not in result.get("remedy", "defect"), result)


def test_start_survives_a_sweep_taking_its_new_lock_file() -> None:
    """A sweep may lock and delete a lock file no record names yet, in the
    instant between its creation and its owner's lock on it."""
    original = run_supervisor._try_lock
    for how in ("deleted", "held"):
        calls: list[int] = []

        def raced(fd: int, how=how, calls=calls) -> bool:
            calls.append(fd)
            if len(calls) > 1:
                return original(fd)
            if how == "held":
                return False
            for lock in (Path(root) / "owners").glob("*.lock"):
                lock.unlink()
            return original(fd)

        if how == "deleted" and os.name == "nt":
            continue  # an open file cannot be deleted there
        with _tmp() as root:
            supervisor = _supervisor(root)
            run_supervisor._try_lock = raced
            try:
                _start(supervisor)
            finally:
                run_supervisor._try_lock = original
            lock = Path(root) / "owners" / f"{supervisor.owner_id}.lock"
            check(f"new lock file {how} by a sweep: the owner takes another",
                  len(calls) == 2 and lock.exists()
                  and run_supervisor._lock_dead_owner(lock) is None)


def test_windows_branch_with_a_fake_msvcrt() -> None:
    calls: list[tuple] = []

    def locking(fd: int, mode: int, count: int) -> None:
        calls.append((fd, mode, count))
        if len(calls) > 1:
            raise PermissionError(13, "Permission denied")

    fake = types.SimpleNamespace(LK_NBLCK=2, locking=locking)
    real, windows = sys.modules.get("msvcrt"), run_supervisor._WINDOWS
    sys.modules["msvcrt"] = fake
    run_supervisor._WINDOWS = True
    try:
        got = [run_supervisor._try_lock(7), run_supervisor._try_lock(7)]
    finally:
        run_supervisor._WINDOWS = windows
        if real is None:
            del sys.modules["msvcrt"]
        else:
            sys.modules["msvcrt"] = real
    check("Windows: one byte, without waiting; a held lock is False",
          got == [True, False] and calls == [(7, 2, 1)] * 2, (got, calls))


def test_main_recovers_before_each_transport() -> None:
    from codecalc import server
    order: list[str] = []
    saved = server.mcp, server._recover_on_start, sys.argv
    server.mcp = types.SimpleNamespace(run=lambda **kw: order.append(kw["transport"]))
    server._recover_on_start = lambda: order.append("recover") or []
    try:
        for argv in (["codecalc"], ["codecalc", "serve-http"]):
            sys.argv = argv
            server.main()
    finally:
        server.mcp, server._recover_on_start, sys.argv = saved
    check("main() recovers before stdio and before HTTP",
          order == ["recover", "stdio", "recover", "streamable-http"], order)


if __name__ == "__main__":
    # Importing codecalc.server below must not touch the user's own journal.
    with _tmp() as state:
        os.environ["CODECALC_RUN_STATE_DIR"] = state
        test_real_processes()
        for test in (
            test_records_without_an_owner,
            test_lock_is_held_before_the_first_record,
            test_two_supervisors_in_one_process_see_each_other_as_live,
            test_overlapping_and_interrupted_recovery,
            test_lock_file_stays_while_a_record_is_unrecovered,
            test_an_unread_record_keeps_its_owners_lock,
            test_a_corrupt_record_holds_back_only_its_own_owner,
            test_more_dead_owners_than_descriptors,
            test_a_run_is_reported_only_once_written,
            test_locking_impossible,
            test_both_callers_return_a_coded_error_over_mcp,
            test_start_survives_a_sweep_taking_its_new_lock_file,
            test_windows_branch_with_a_fake_msvcrt,
            test_main_recovers_before_each_transport,
        ):
            try:
                test()
            except Exception as exc:
                check(f"{test.__name__} ran to its end", False, repr(exc))
    print(f"\n=== {len(FAILS)} failure(s) ===")
    raise SystemExit(1 if FAILS else 0)
