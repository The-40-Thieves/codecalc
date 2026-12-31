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
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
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


def _import_server(state_dir: Path) -> int:
    return subprocess.run(
        [sys.executable, "-c", "import codecalc.server"], env=_env(state_dir),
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

from codecalc import executor, providers, run_supervisor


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


class FailingProvider(providers.LocalExecutionProvider):
    """Raises whatever a test puts in `failures`, by method name."""

    provider_id = "broken"

    def __init__(self) -> None:
        self.failures: dict[str, Exception] = {}
        self.asked: list[str] = []

    def _maybe_fail(self, operation: str) -> None:
        if operation in self.failures:
            raise self.failures[operation]

    def describe(self) -> dict:
        self._maybe_fail("describe")
        result = super().describe()
        result["provider_id"] = self.provider_id
        result["capabilities"]["cancel"] = True
        result["capabilities"]["cleanup"] = True
        return result

    def cancel(self, run_id: str) -> None:
        self.asked.append(run_id)
        self._maybe_fail("cancel")

    def cleanup(self, run_id: str) -> None:
        self._maybe_fail("cleanup")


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

        def spy(run, **kwargs) -> None:
            lock = Path(root) / "owners" / f"{supervisor.owner_id}.lock"
            seen.append(run_supervisor._lock_dead_owner(lock) is None and lock.exists())
            original(run, **kwargs)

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
            pass  # the simulated death; what it left behind is checked below
        check("a sweep that dies half way leaves the lock file",
              lock.exists() and [_state(p) for p in paths] == ["recovered", "running"])
        check("and the next sweep finishes the rest",
              _supervisor(root).recover_orphans() == ["r2"] and not lock.exists())


def test_a_provider_that_fails_does_not_stop_recovery() -> None:
    """A remote that is down, or a credential that is gone, raises out of
    cancel() or cleanup(). That ended the sweep, and with it server startup."""
    for operation, failure in (
        ("cancel", providers.ProviderOperationFailure("broken", "cancel")),
        ("cleanup", providers.ProviderOperationFailure("broken", "cleanup")),
        ("cancel", providers.UnsupportedCapability("broken", "cancel")),
        ("cancel", RuntimeError("Bearer hunter2")),
        ("describe", RuntimeError("Bearer hunter2")),
    ):
        label = f"{operation} raises {type(failure).__name__}"
        with _tmp() as root:
            broken = FailingProvider()
            registry = providers.ProviderRegistry(default_provider_id="fake")
            registry.register(FakeProvider())
            registry.register(broken)
            broken.failures[operation] = failure  # after register(), which describes
            lock = _dead_owner(root, "dead")
            down = _put(root, "a_down", owner="dead", provider_id="broken")
            up = _put(root, "b_up", owner="dead")
            old = _put(root, "c_old", provider_id="broken")
            supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                recovered = supervisor.recover_orphans()
            check(f"{label}: the other run is still recovered",
                  recovered == ["b_up"] and _state(up) == "recovered", recovered)
            check(f"{label}: the failed runs stay active, with their owner's lock",
                  _state(down) == _state(old) == "running" and lock.exists())
            check(f"{label}: it says which run, without the failure's own text",
                  "a_down" in said.getvalue() and "hunter2" not in said.getvalue(),
                  said.getvalue())
            broken.failures.clear()
            again = supervisor.recover_orphans()
            check(f"{label}: a later sweep recovers them",
                  sorted(again) == ["a_down", "c_old"] and not lock.exists(), again)

    with _tmp() as root:
        path = Path(root) / "a_bare.json"
        path.write_text('{"state": "running"}', encoding="utf-8")
        _put(root, "b_up")
        with contextlib.redirect_stderr(io.StringIO()):
            recovered = _supervisor(root).recover_orphans()
        check("a record naming no provider is left, and the next one recovered",
              recovered == ["b_up"] and _state(path) == "running", recovered)


def test_an_unreachable_provider_is_asked_once_a_sweep() -> None:
    """Each call to a silent remote takes 10 s. One after another they kept a
    short session from ever reaching the records that came later."""
    for label, unreachable, expected in (("cannot be reached", True, ["a1"]),
                                         ("refuses a run", False, ["a1", "a2", "c_old"])):
        with _tmp() as root:
            broken = FailingProvider()
            broken.failures["cancel"] = providers.ProviderOperationFailure(
                "broken", "cancel", unreachable=unreachable)
            registry = providers.ProviderRegistry(default_provider_id="fake")
            registry.register(FakeProvider())
            registry.register(broken)
            lock = _dead_owner(root, "dead")
            for name in ("a1", "a2"):
                _put(root, name, owner="dead", provider_id="broken")
            workdir = Path(root) / "codecalc-deps-a2"
            workdir.mkdir()
            _put(root, "a2", owner="dead", provider_id="broken", workdir=str(workdir),
                 workdir_identity=executor._dir_identity(str(workdir)))
            up = _put(root, "b_up", owner="dead")
            _put(root, "c_old", provider_id="broken")  # ownerless: swept after the owners
            supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
            with contextlib.redirect_stderr(io.StringIO()), _temp_dir(root):
                supervisor.recover_orphans()
                asked = list(broken.asked)
                broken.asked.clear()
                supervisor.recover_orphans()
            check(f"a provider that {label}: asked about {expected}",
                  asked == expected, asked)
            check(f"a provider that {label}: and again at the next sweep",
                  broken.asked == expected, broken.asked)
            check(f"a provider that {label}: other providers' runs still come up",
                  _state(up) == "recovered" and lock.exists() and not workdir.exists())

    def refused(code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError("http://x", code, "no", {}, io.BytesIO(b"{}"))

    for label, failure, expected in (
        ("a refused connection", urllib.error.URLError("refused"), (True, False)),
        ("no reply in time", TimeoutError(), (False, True)),
        ("a gateway with nothing behind it", refused(503), (False, True)),
        ("a 409", refused(409), (False, False)),
        ("a reply that is not JSON", ValueError("no"), (False, False)),
        ("no credential", None, (True, False)),
    ):
        def transport(*_args, failure=failure):
            raise failure

        remote = providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url="http://127.0.0.1:1",
            authorization="Bearer x" if failure else None, transport=transport)
        for operation in (remote.cancel, remote.cleanup):
            try:
                operation("r1")
                got = None
            except providers.ProviderOperationFailure as exc:
                got = (exc.unreachable, getattr(exc, "no_reply", None))
                check(f"{operation.__name__}, {label}: only a missing credential is called one",
                      ("credential" in str(exc)) is (failure is None), str(exc))
            check(f"{operation.__name__}, {label}: (unreachable, no reply) is {expected}",
                  got == expected, got)


class Remote:
    """A strict service at the transport; `answers` names what to raise."""

    def __init__(self, authorization: str | None = "Bearer hunter2", **answers) -> None:
        self.answers = answers  # run id, or "health" -> exception
        self.calls: list[tuple[str, str]] = []
        self.timeouts: dict[str, int] = {}
        self.provider = providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url="https://one.example",
            authorization=authorization, transport=self._transport)

    def _transport(self, method, path, _headers, _payload, timeout):
        name = path.split("/")[3] if path.startswith("/v1/runs/") else "health"
        operation = {"POST": "cancel", "DELETE": "delete"}.get(method, "health")
        self.calls.append((operation, name))
        self.timeouts[operation] = timeout
        if name in self.answers:
            raise self.answers[name]
        return {}

    def about_runs(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] != "health"]

    def record(self, root: str, run_id: str, state: str = "running", **fields) -> Path:
        return _put(root, run_id, **{
            "state": state, "cleaned": False, "provider_id": "linux-strict",
            "provider_kind": "remote-strict",
            "provider_service": self.provider.service_identity, **fields})

    def recover(self, root: str, **kwargs) -> tuple[list[str], str]:
        registry = providers.ProviderRegistry(default_provider_id="linux-strict")
        registry.register(self.provider)
        registry.register(providers.LocalExecutionProvider())
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            got = run_supervisor.RunSupervisor(
                registry, state_dir=Path(root), **kwargs).recover_orphans()
        return got, said.getvalue()


def test_one_slow_answer_costs_one_record() -> None:
    """One slow Docker call timed out the request, and every other run of the
    service was left as if it were down."""
    with _tmp() as root:
        remote = Remote(a=TimeoutError(), b=ConnectionResetError())
        paths = [remote.record(root, name) for name in ("a", "b", "c")]
        got, said = remote.recover(root)
        check("a read timeout or a dropped connection costs its own record only",
              got == ["c"] and [_state(p) for p in paths] == ["running", "running", "recovered"],
              (got, said))
        check("cancel and cleanup outlast the Docker calls the service makes",
              remote.timeouts.get("cancel", 0) > 60 and remote.timeouts.get("delete", 0) > 30,
              remote.timeouts)
    with _tmp() as root:
        remote = Remote(health=TimeoutError())
        remote.record(root, "a")
        remote.record(root, "b")
        got, _said = remote.recover(root)
        check("a service that does not answer a health check is asked once",
              got == [] and remote.calls == [("health", "health")], remote.calls)
    with _tmp() as root:
        class Hangs(dict):
            """Answers the first health check, then nothing."""
            def __contains__(self, name):
                return name != "health" or ("cancel", "a") in remote.calls

            def __getitem__(self, name):
                return TimeoutError()

        remote = Remote()
        remote.answers = Hangs()
        remote.record(root, "a")
        remote.record(root, "b")
        remote.recover(root)
        check("one that stops answering during the sweep is left after one record",
              remote.about_runs() == [("cancel", "a")], remote.calls)
    saved = getattr(run_supervisor, "_SWEEP_LIMIT_S", None)
    run_supervisor._SWEEP_LIMIT_S = 0
    try:
        with _tmp() as root:
            remote = Remote()
            remote.record(root, "a")
            remote.record(root, "b")
            _put(root, "z", provider_id="local")
            got, said = remote.recover(root)
            check("past the limit no remote is asked, and local runs still recover",
                  got == ["z"] and remote.calls == [] and said.count("\n") == 1,
                  (got, remote.calls, said))
        run_supervisor._SWEEP_LIMIT_S = 0.5
        for slow, fails, expected in (
                ("health", False, ["health"]),
                ("cancel", False, ["health", "cancel"]),
                ("cancel", True, ["health", "cancel"])):
            with _tmp() as root:
                remote = Remote()
                real = remote.provider._transport

                def late(method, path, *rest, real=real, slow=slow, fails=fails):
                    answer = real(method, path, *rest)
                    if path.endswith(slow):
                        time.sleep(0.7)
                        if fails:
                            raise TimeoutError
                    return answer

                remote.provider._transport = late
                path = remote.record(root, "a")
                remote.recover(root)
                check(f"a {slow} that uses up the time is the last request"
                      f"{' though it failed' if fails else ''}",
                      [call[0] for call in remote.calls] == expected
                      and _state(path) == "running", remote.calls)
    finally:
        run_supervisor._SWEEP_LIMIT_S = saved


def test_a_run_is_cancelled_only_once() -> None:
    """A strict service from before `no_such_run` answers 409 to a cancel of a
    container that has stopped, so a second one could never lead to a cleanup."""
    with _tmp() as root:
        remote = Remote()
        real = remote.provider._transport
        failing = [True]

        def delete_fails(method, *rest):
            answer = real(method, *rest)
            if method == "DELETE" and failing[0]:
                raise TimeoutError
            return answer

        remote.provider._transport = delete_fails
        path = remote.record(root, "a")
        got, _said = remote.recover(root)
        check("a run whose cleanup failed is not recovered yet",
              got == [] and _state(path) == "running", got)
        failing[0] = False
        remote.calls.clear()
        got, _said = remote.recover(root)
        check("the next start cleans it up without a second cancel",
              got == ["a"] and remote.about_runs() == [("delete", "a")], remote.calls)

    with _tmp() as root:
        remote = Remote()
        real_first = remote.provider._transport

        def first_delete_fails(method, *rest):
            answer = real_first(method, *rest)
            if method == "DELETE":
                raise TimeoutError
            return answer

        remote.provider._transport = first_delete_fails
        path = _put(root, "old", state="running", cleaned=False, provider_id="linux-strict")
        remote.recover(root)
        other = Remote()
        other.provider = providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url="https://two.example",
            authorization="Bearer hunter2", transport=other._transport)
        got, _said = other.recover(root)
        check("an older record, once cancelled, belongs to the service that did it",
              got == [] and other.calls == [] and _state(path) == "running", other.calls)
        remote.provider._transport = real_first
        got, _said = remote.recover(root)
        check("and that service cleans it up later", got == ["old"], got)


def test_a_missing_credential_is_named() -> None:
    with _tmp() as root:
        remote = Remote(authorization=None)
        remote.record(root, "a")
        remote.record(root, "b")
        got, said = remote.recover(root)
        check("recovery says that the credential is missing, once, and asks nothing",
              got == [] and remote.calls == [] and said.count("\n") == 1
              and "credential" in said and "reach" not in said, said)


def test_a_finished_run_that_was_never_cleaned() -> None:
    """Its DELETE failed, or codecalc ended before it. No later start tried
    again, and pruning dropped the only record of the container."""
    with _tmp() as root:
        remote = Remote(stuck=TimeoutError())
        lock = _dead_owner(root, "dead")
        done = remote.record(root, "done", "finished", owner="dead")
        stuck = remote.record(root, "stuck", "finished", owner="dead")
        other = remote.record(root, "other", "finished", owner="dead",
                              provider_service="0" * 64)
        got, said = remote.recover(root, max_completed=0)
        check("its removal is tried again, without a cancel",
              remote.about_runs() == [("delete", "done"), ("delete", "stuck")], remote.calls)
        check("once cleaned it can be pruned", not done.exists())
        check("until then it is kept, with its owner's lock file",
              stuck.exists() and lock.exists(), said)
        check("so is one of another service, which is not asked", other.exists())
        check("a finished run is not reported as recovered", got == [], got)
        remote.answers.clear()
        remote.recover(root, max_completed=0)
        check("a later start cleans it", not stuck.exists())

    saved = getattr(run_supervisor, "_MAX_UNCLEANED", None)
    run_supervisor._MAX_UNCLEANED = 2
    try:
        with _tmp() as root:
            names = ("r1", "r2", "r3")
            remote = Remote(**{name: TimeoutError() for name in names})
            _dead_owner(root, "dead")
            paths = [remote.record(root, name, "finished", owner="dead") for name in names]
            for n, path in enumerate(paths):
                os.utime(path, (1000 + n, 1000 + n))
            _got, said = remote.recover(root)
            check("beyond the limit the oldest goes, and is named",
                  [p.exists() for p in paths] == [False, True, True]
                  and "gave up on cleaning" in said and "r1" in said.splitlines()[-1], said)
        with _tmp() as root:
            remote = Remote(**{name: TimeoutError() for name in names})
            _dead_owner(root, "dead")
            others = [remote.record(root, f"other{n}", "finished", owner="dead",
                                    provider_service="0" * 64) for n in range(4)]
            for path in others:
                os.utime(path, (500, 500))
            paths = [remote.record(root, name, "finished", owner="dead") for name in names]
            for n, path in enumerate(paths):
                os.utime(path, (1000 + n, 1000 + n))
            with _Refuse("unlink", "r1.json", float("inf")):
                _got, said = remote.recover(root)
            check("the limit neither counts nor drops the runs of another service",
                  all(p.exists() for p in others) and paths[1].exists() and paths[2].exists(),
                  said)
            check("a record that could not be deleted is not named as given up",
                  paths[0].exists() and "gave up" not in said, said)
    finally:
        run_supervisor._MAX_UNCLEANED = saved


def test_an_unreachable_remote_does_not_stop_the_server() -> None:
    """The real entry point and the real remote strict provider."""
    platform_name = providers.strict_host_platform()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    address = f"http://127.0.0.1:{closed}"
    for label, url, authorization in (("unreachable", address, "Bearer test"),
                                      ("no credential", address, ""),
                                      ("no address any more", "", "")):
        with _tmp() as root:
            path = _put(root, "r1", provider_id=f"{platform_name}-strict")
            saved = dict(os.environ)
            os.environ["CODECALC_STRICT_URL"] = url
            os.environ["CODECALC_STRICT_AUTHORIZATION"] = authorization
            try:
                code = _codecalc(Path(root))
            finally:
                os.environ.clear()
                os.environ.update(saved)
            check(f"remote {label}: the server starts and keeps the record",
                  code == 0 and _state(path) == "running", (code, _state(path)))


def test_only_the_kind_of_provider_that_ran_it_recovers_a_run() -> None:
    """Without CODECALC_STRICT_URL the native strict provider takes the remote
    one's id. It has nothing to cancel, and marked the remote run recovered."""
    native = providers.NativeStrictExecutionProvider("linux")
    remote = providers.RemoteStrictExecutionProvider(
        client_platform="linux", base_url="http://127.0.0.1:1",
        authorization="Bearer hunter2", transport=lambda *_args: {})

    def supervise(root: str, provider) -> run_supervisor.RunSupervisor:
        registry = providers.ProviderRegistry(default_provider_id=provider.provider_id)
        registry.register(provider)
        return run_supervisor.RunSupervisor(registry, state_dir=Path(root))

    with _tmp() as root:
        supervisor = supervise(root, remote)
        handle = supervisor.start(providers.ComputationSpec("python3", "pass"),
                                  runner=lambda: {"ok": True})
        supervisor.wait(handle.run_id, timeout=5)
        text = (Path(root) / f"{handle.run_id}.json").read_text(encoding="utf-8")
        check("a record names the kind of provider, not its address or credential",
              json.loads(text).get("provider_kind") == "remote-strict"
              and "hunter2" not in text and "127.0.0.1" not in text, text)

    for label, fields in (("marked remote", {"provider_kind": "remote-strict"}),
                          ("from before the mark", {})):
        with _tmp() as root:
            lock = _dead_owner(root, "dead")
            path = _put(root, "r1", owner="dead", provider_id="linux-strict", **fields)
            got = supervise(root, native).recover_orphans()
            check(f"a strict run {label}: the native provider leaves it",
                  got == [] and _state(path) == "running" and lock.exists(), got)
            got = supervise(root, remote).recover_orphans()
            check(f"a strict run {label}: the remote one recovers it",
                  got == ["r1"] and not lock.exists(), got)

    with _tmp() as root:
        _put(root, "r1", provider_id="linux-strict", provider_kind="native-strict")
        check("a run the native provider owned is recovered by it",
              supervise(root, native).recover_orphans() == ["r1"])


def test_only_the_service_that_ran_it_recovers_a_run() -> None:
    """Another strict service answers "no such run" for it, truthfully. The
    record was then marked recovered while the run went on at the first."""
    asked: list[str] = []

    def supervise(root: str, url: str, key: str = "hunter2") -> run_supervisor.RunSupervisor:
        def transport(_method, path, *_rest):
            asked.append(path)
            return {}

        remote = providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url=url, authorization=f"Bearer {key}",
            transport=transport)
        registry = providers.ProviderRegistry(default_provider_id=remote.provider_id)
        registry.register(remote)
        return run_supervisor.RunSupervisor(registry, state_dir=Path(root))

    with _tmp() as root:
        first = supervise(root, "https://one.example/strict")
        handle = first.start(providers.ComputationSpec("python3", "pass"),
                             runner=lambda: {"ok": True})
        first.wait(handle.run_id, timeout=5)
        path = Path(root) / f"{handle.run_id}.json"
        text = path.read_text(encoding="utf-8")
        check("a record identifies its service, without its address or credential",
              bool(json.loads(text).get("provider_service"))
              and "one.example" not in text and "hunter2" not in text, text)
        lock = _dead_owner(root, "dead")
        path.write_text(json.dumps({**json.loads(text), "owner": "dead",
                                    "state": "running"}), encoding="utf-8")
        for url in ("https://two.example/strict", "https://one.example/other",
                    "https://one.example:8443/strict"):
            got = supervise(root, url).recover_orphans()
            check(f"the service at {url} is not asked about it",
                  got == [] and asked == [] and _state(path) == "running"
                  and lock.exists(), (got, asked))
        got = supervise(root, "HTTPS://One.Example:443/strict/", "new-key").recover_orphans()
        check("its own service recovers it, also with a new key",
              got == [handle.run_id] and not lock.exists(), got)


def test_a_record_that_only_an_operator_can_settle_says_so() -> None:
    """Such records stay for ever: one kind was skipped without a word, the
    other promised a retry at every start."""
    def refuse(*_args):
        raise urllib.error.HTTPError(
            "http://x", 404, "no", {}, io.BytesIO(b'{"reason": "no_such_run"}'))

    remote = providers.RemoteStrictExecutionProvider(
        client_platform="linux", base_url="https://one.example",
        authorization="Bearer hunter2", transport=refuse)
    native = providers.NativeStrictExecutionProvider("linux")
    for label, provider, fields in (
        ("of another service", remote,
         {"provider_kind": "remote-strict", "provider_service": "0" * 64}),
        ("of a service, with none configured", native,
         {"provider_kind": "remote-strict", "provider_service": "0" * 64}),
        ("that names no service and is not known", remote, {}),
    ):
        with _tmp() as root:
            registry = providers.ProviderRegistry(default_provider_id=provider.provider_id)
            registry.register(provider)
            path = _put(root, "r1", provider_id="linux-strict", **fields)
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                got = run_supervisor.RunSupervisor(
                    registry, state_dir=Path(root)).recover_orphans()
            text = said.getvalue()
            check(f"a record {label} stays, and one line says when to delete it",
                  got == [] and _state(path) == "running" and text.count("\n") == 1
                  and "r1.json" in text and "can be deleted" in text
                  and "retry" not in text, text)


def test_what_identifies_a_service() -> None:
    def identity(url: str) -> str:
        return providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url=url).service_identity

    root = identity("https://one.example")
    check("a path of only a slash adds nothing", identity("https://one.example/") == root)
    check("any other path is part of it",
          identity("https://one.example/strict") != root)
    for url in ("https://one.example/?a=1", "https://one.example#x", "https://one.example?"):
        try:
            identity(url)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(f"an address that request paths cannot be added to is refused: {url}",
              "query" in refused, refused)


def test_an_unreadable_refusal_is_a_failed_cancel() -> None:
    for label, body in (("nested too deeply", b"[" * 200_000),
                        ("not JSON", b"<html>"), ("not an object", b"[]")):
        def transport(*_args, body=body):
            raise urllib.error.HTTPError("http://x", 404, "no", {}, io.BytesIO(body))

        remote = providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url="http://127.0.0.1:1",
            authorization="Bearer x", transport=transport)
        try:
            remote.cancel("r1")
            got = None
        except Exception as exc:
            got = exc
        check(f"a 404 {label} is a failed cancel",
              isinstance(got, providers.ProviderOperationFailure), type(got).__name__)


def test_a_service_without_docker_is_not_a_service_that_is_silent() -> None:
    """Told apart by a header: a gateway may never finish the body of its 503."""
    class Body(io.BytesIO):
        asked = False

        def read(self, size=-1):
            self.asked = True
            return super().read(size)

    for label, headers, silent in (
            ("the service's own 503", {"X-Codecalc-Reason": "docker_unavailable"}, False),
            ("a gateway's 503", {}, True),
            ("a 503 with another reason", {"X-Codecalc-Reason": "maintenance"}, True)):
        body = Body(b'{"reason": "docker_unavailable"}')

        def transport(*_args, body=body, headers=headers):
            raise urllib.error.HTTPError("http://x", 503, "no", headers, body)

        remote = providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url="http://127.0.0.1:1",
            authorization="Bearer x", transport=transport)
        try:
            remote.cancel("r1")
            got: tuple = ()
        except providers.ProviderOperationFailure as exc:
            got = (exc.unreachable, exc.no_reply, exc.no_such_run, "did not answer" in str(exc),
                   "could not use Docker" in str(exc))
        check(f"{label}: {'no answer' if silent else 'an answer, which names Docker'}",
              got == (False, silent, False, silent, not silent), got)
        check(f"{label}: its body is not read, and closed", not body.asked and body.closed,
              (body.asked, body.closed))


def test_a_refusal_is_read_up_to_a_limit() -> None:
    class Body(io.BytesIO):
        taken = 0

        def read(self, size=-1):
            data = super().read(size)
            self.taken += len(data)
            return data

    for label, padding, expected in (("a short", 10, True), ("a huge", 1 << 20, False)):
        body = Body(b'{"reason": "no_such_run", "pad": "' + b"x" * padding + b'"}')

        def transport(*_args, body=body):
            raise urllib.error.HTTPError("http://x", 404, "no", {}, body)

        remote = providers.RemoteStrictExecutionProvider(
            client_platform="linux", base_url="http://127.0.0.1:1",
            authorization="Bearer x", transport=transport)
        try:
            remote.cancel("r1")
            got = None
        except providers.ProviderOperationFailure as exc:
            got = exc.no_such_run
        check(f"{label} 404 body: at most 64 KiB read, and closed",
              got is expected and body.taken <= 65536 and body.closed,
              (got, body.taken, body.closed))


def _temporary(root: str, run_id: str, *, age: float = 0) -> Path:
    """A record's temporary file, left by a write that never finished."""
    path = Path(root) / f"{run_id}.{'0' * 32}.tmp"
    path.write_text("{", encoding="utf-8")
    then = time.time() - age
    os.utime(path, (then, then))
    return path


def test_leftover_temporary_files() -> None:
    release = threading.Event()
    with _tmp() as root:
        live = _supervisor(root)
        handle = _start(live, lambda: release.wait(30) and {"ok": True})
        _owned(root, "dead", "first", "later")
        _put(root, "later", owner="dead")
        _put(root, "ownerless", state="finished")
        _put(root, "lost", owner="nobody", state="finished")
        gone = {
            "a dead owner's, before its record was ever written": _temporary(root, "first"),
            "a dead owner's, beside its record": _temporary(root, "later"),
            "an old one with no record": _temporary(root, "pruned", age=7200),
            "an old one of an ownerless record": _temporary(root, "ownerless", age=7200),
            "an old one whose owner has no lock file": _temporary(root, "lost", age=7200),
        }
        other = Path(root) / "notes.tmp"
        other.write_text("not ours", encoding="utf-8")
        os.utime(other, (0, 0))
        kept = {
            "a live owner's, however old": _temporary(root, handle.run_id, age=7200),
            "a new one nothing vouches for": _temporary(root, "unknown"),
            "a file we did not name": other,
        }
        try:
            _supervisor(root).recover_orphans()
            for label, path in gone.items():
                check(f"temporary file removed: {label}", not path.exists())
            for label, path in kept.items():
                check(f"temporary file kept: {label}", path.exists())
        finally:
            release.set()
            live.wait(handle.run_id, timeout=30)


def test_a_slow_provider_does_not_hold_up_startup() -> None:
    from codecalc import server
    release = threading.Event()
    with _tmp() as root:
        path = _put(root, "r1")
        provider = FakeProvider()
        provider.on_cancel = lambda: release.wait(60)
        saved = server._run_supervisor, server._RECOVERY_WAIT_S
        server._run_supervisor = _supervisor(root, provider)
        server._RECOVERY_WAIT_S = 0.2
        try:
            began = time.monotonic()
            recovered = server._recover_on_start()
            took = time.monotonic() - began
            check("startup goes on while a provider has not answered",
                  took < 10 and recovered == [] and _state(path) == "running",
                  (took, recovered))
            release.set()
            for thread in threading.enumerate():
                if thread.name == "codecalc-recover":
                    thread.join(30)  # before the folder it works in is removed
            check("and that recovery still finishes", _state(path) == "recovered")
        finally:
            release.set()
            server._run_supervisor, server._RECOVERY_WAIT_S = saved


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
        _put(root, "r1", owner="dead")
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

        def full(path, record, **kwargs) -> None:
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
    async def calls(state_dir: Path) -> list[dict]:
        params = StdioServerParameters(
            command=sys.executable, args=["-c", MANAGED_SERVER], env=_env(state_dir))
        async with Client(StdioTransport(params), mode="auto") as client:
            return [data(await client.call_tool(tool, {
                "language": "python3", "code": "print(1)", **extra})) for tool, extra in (
                    ("run_submit", {}), ("execute_code", {"provider": "managed-fake"}))]

    # A file where a directory belongs fails for root and on Windows too, unlike
    # permissions. The last one stands for any parent that cannot hold a folder.
    for what, blocker, folder in (("lock directory", "owners", "."),
                                  ("run folder", "runs", "runs"),
                                  ("run folder's parent", "file", "file/runs")):
        with _tmp() as root:
            (Path(root) / blocker).write_text("", encoding="utf-8")
            state_dir = Path(root) / folder
            check(f"{what} is a file: importing the server still works",
                  _import_server(state_dir) == 0)
            try:
                results = asyncio.run(asyncio.wait_for(calls(state_dir), 120))
            except BaseException as exc:  # the server died, whatever the client makes of it
                check(f"{what} is a file: the server starts", False, repr(exc)[:300])
                continue
            for tool, result in zip(("run_submit", "execute_code"), results, strict=True):
                message = str(result.get("error"))
                check(f"{what} is a file: {tool} returns a coded error naming it",
                      result.get("ok") is False and result.get("code") == "internal"
                      and result.get("provider_error") == "run_state_unavailable"
                      and str(state_dir) in message and "CODECALC_RUN_STATE_DIR" in message
                      and "defect" not in result.get("remedy", "defect"), result)


def test_an_absent_run_folder_stays_absent() -> None:
    with _tmp() as root:
        parent = Path(root) / "new"
        state_dir = parent / "runs"
        for what, run in (("codecalc status", lambda: _codecalc(state_dir, "status")),
                          ("importing the server", lambda: _import_server(state_dir)),
                          ("a server with no runs", lambda: _codecalc(state_dir))):
            code = run()
            check(f"{what} leaves an absent run folder absent",
                  code == 0 and not parent.exists(), code)
            if parent.exists():
                shutil.rmtree(parent)
        supervisor = _supervisor(str(state_dir))
        check("recovery reads it as an empty journal",
              supervisor.recover_orphans() == [] and not parent.exists())
        handle = _start(supervisor)
        check("the first run creates it", (state_dir / f"{handle.run_id}.json").exists())


def test_pruning_keeps_records_that_still_name_a_folder() -> None:
    now = time.time()
    with _tmp() as root:
        folder = Path(root) / "codecalc-deps-left"
        folder.mkdir()
        identity = executor._dir_identity(folder)
        named = {"state": "finished", "workdir": str(folder), "workdir_identity": identity}
        # Too recent to be recovered; and another live server's.
        kept = [_put(root, "young", deadline=now, workdir_cleaned=False, **named),
                _put(root, "theirs", owner="other", deadline=now, **named)]
        gone = [
            _put(root, "cleaned", deadline=now, workdir_cleaned=True, **named),
            _put(root, "no_folder", deadline=now, state="finished"),
            _put(root, "lost_folder", deadline=now, state="finished",
                 workdir=str(Path(root) / "missing"), workdir_cleaned=False),
        ]
        for path in kept + gone:
            os.utime(path, (now - 100, now - 100))
        for who in ("this server", "a second server"):
            supervisor = _supervisor(root, max_completed=0)
            supervisor.recover_orphans()
            supervisor.wait(_start(supervisor).run_id, timeout=5)
            check(f"{who} keeps finished records whose folder is not cleaned",
                  all(p.exists() for p in kept) and folder.exists())
            check(f"{who} prunes cleaned, folderless and lost-folder records",
                  not any(p.exists() for p in gone), [p.name for p in gone if p.exists()])
        if kept[0].exists():
            record = json.loads(kept[0].read_text(encoding="utf-8"))
            kept[0].write_text(json.dumps({**record, "deadline": now - 3700}), encoding="utf-8")
        with _temp_dir(root):
            _supervisor(root, max_completed=0).recover_orphans()
        check("past the grace period the folder is cleaned and its record pruned",
              not folder.exists() and not kept[0].exists())


def test_a_record_that_cannot_be_deleted_does_not_stop_the_server() -> None:
    real = Path.unlink

    def refused(self, *args, **kwargs) -> None:
        raise PermissionError(13, "Permission denied")

    with _tmp() as root:
        _put(root, "old", state="finished", deadline=time.time())
        raised = None
        Path.unlink = refused
        try:
            _supervisor(root, max_completed=0).recover_orphans()
        except OSError as exc:
            raised = exc
        finally:
            Path.unlink = real
        check("a record that cannot be pruned does not stop the server", raised is None,
              repr(raised))


class _Refuse:
    """Make a Path method raise PermissionError `times` times for paths ending
    in `suffix`, as Windows does while another process has the file open."""

    def __init__(self, method: str, suffix: str, times: float) -> None:
        self.method, self.suffix, self.left = method, suffix, times
        self.real = getattr(Path, method)

    def __enter__(self):
        def refusing(path, *args, **kwargs):
            if path.name.endswith(self.suffix) and self.left > 0:
                self.left -= 1
                raise PermissionError(13, "Permission denied", str(path))
            return self.real(path, *args, **kwargs)

        setattr(Path, self.method, refusing)
        return self

    def __exit__(self, *exc) -> None:
        setattr(Path, self.method, self.real)


def _temporaries(root: str) -> list[str]:
    return [p.name for p in Path(root).iterdir() if p.suffix == ".tmp"]


def _wait(supervisor, run_id: str):
    try:
        return supervisor.wait(run_id, timeout=5)
    except OSError as exc:
        return exc


def test_a_file_another_server_has_open() -> None:
    with _tmp() as root:
        supervisor = _supervisor(root)
        handle = _start(supervisor)
        path = Path(root) / f"{handle.run_id}.json"
        with _Refuse("replace", ".tmp", 2):
            result = _wait(supervisor, handle.run_id)
        check("a record another server is reading is still replaced",
              isinstance(result, dict) and _state(path) == "finished"
              and not _temporaries(root), (result, _state(path), _temporaries(root)))

        old = _put(root, "old", state="finished")
        os.utime(old, (1, 1))
        with _Refuse("unlink", "old.json", 2):
            try:
                _supervisor(root, max_completed=0)._prune()
            except OSError:
                pass  # the check below reports it
        check("a record another server is reading is still pruned", not old.exists())


def test_a_result_whose_record_cannot_be_written() -> None:
    for how in ("inspect", "wait", "another start", "cleanup"):
        with _tmp() as root:
            supervisor = _supervisor(root)
            handle = _start(supervisor)
            path = Path(root) / f"{handle.run_id}.json"
            started = time.monotonic()
            with _Refuse("replace", ".tmp", float("inf")):
                result = _wait(supervisor, handle.run_id)
            took = time.monotonic() - started
            check(f"[{how}] the caller still gets the result, soon",
                  isinstance(result, dict) and result.get("ok") is True and took < 3,
                  (result, took))
            check(f"[{how}] the failed write leaves no temporary file",
                  _state(path) == "running" and not _temporaries(root), _temporaries(root))
            if how == "inspect":
                supervisor.inspect(handle.run_id)
            elif how == "wait":
                _wait(supervisor, handle.run_id)
            elif how == "another start":
                _start(supervisor)
            else:
                with _Refuse("replace", ".tmp", float("inf")):
                    try:
                        supervisor.cleanup(handle.run_id)
                    except OSError as exc:
                        check("cleanup does not fail over its record", False, repr(exc))
                supervisor.cleanup(handle.run_id)
            expected = "cleaned" if how == "cleanup" else "finished"
            check(f"[{how}] a later call writes the record", _state(path) == expected,
                  _state(path))


def test_a_failed_first_write_leaves_nothing_behind() -> None:
    class Unstartable(run_supervisor.RunSupervisor):
        failing = 0

        def _write_record(self, destination, payload, **kwargs) -> None:
            if self.failing:
                self.failing -= 1
                raise OSError(28, "No space left on device")
            super()._write_record(destination, payload, **kwargs)

    registry = providers.ProviderRegistry(default_provider_id="fake")
    registry.register(FakeProvider())
    with _tmp() as root:
        supervisor = Unstartable(registry, state_dir=Path(root), max_active_runs=2)
        folder = Path(root) / "codecalc-deps-start"
        folder.mkdir()
        supervisor.failing = 3
        raised = []
        for _ in range(3):
            try:
                supervisor.start(
                    providers.ComputationSpec("python3", "pass"), runner=lambda: {"ok": True},
                    workdir=str(folder), workdir_identity=executor._dir_identity(folder))
            except Exception as exc:
                raised.append(exc)
        check("a full disk at the first write is the coded error",
              [type(e).__name__ for e in raised] == ["RunStateUnavailable"] * 3
              and "No space left" in str(raised[0]), raised)
        check("failed starts leave no run, record or folder",
              not supervisor.known_run_ids() and not list(Path(root).glob("*.json"))
              and not folder.exists(), supervisor.known_run_ids())
        try:
            result = _wait(supervisor, _start(supervisor).run_id)
        except Exception as exc:
            result = exc
        check("starting works again once writing does",
              isinstance(result, dict) and result.get("ok") is True, result)

        def no_thread(*args) -> None:
            supervisor.failing = 1  # and then the undo's own write fails too
            raise RuntimeError("cannot start new thread")

        before = set(Path(root).glob("*.json"))
        real, supervisor._pool.submit = supervisor._pool.submit, no_thread
        error = None
        try:
            _start(supervisor)
        except Exception as exc:
            error = exc
        finally:
            supervisor._pool.submit = real
        check("an undo that cannot write keeps the first error and leaves no record",
              isinstance(error, RuntimeError) and "thread" in str(error)
              and set(Path(root).glob("*.json")) == before, repr(error))


@contextlib.contextmanager
def _undeletable():
    """Folders stay, as when a file in one is still open on Windows."""
    real = shutil.rmtree
    shutil.rmtree = lambda *args, **kwargs: None
    try:
        yield
    finally:
        shutil.rmtree = real


def _folder(root: str, name: str = "codecalc-deps-x") -> dict:
    folder = Path(root) / name
    folder.mkdir()
    return {"workdir": str(folder), "workdir_identity": executor._dir_identity(folder)}


def test_a_folder_that_could_not_be_deleted_is_tried_again() -> None:
    def load(path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    # Collected by a live server, which then dies (its lock, by hand).
    with _tmp() as root:
        named = _folder(root)
        supervisor = _supervisor(root, max_completed=0)
        spec = providers.ComputationSpec("python3", "pass")
        with _undeletable():
            handle = supervisor.start(spec, runner=lambda: {"ok": True}, **named)
            result = supervisor.wait(handle.run_id, timeout=5)
        path = Path(root) / f"{handle.run_id}.json"
        check("collect: the result is returned and the record still names the folder",
              result.get("ok") is True and load(path).get("state") == "finished"
              and load(path).get("workdir_cleaned") is False, load(path))
        run_supervisor._close_lock(supervisor._owner_fd)
        with _temp_dir(root):
            _supervisor(root, max_completed=0).recover_orphans()
        check("collect: the next recovery deletes the folder, then prunes the record",
              not Path(named["workdir"]).exists() and not path.exists())

    with _tmp() as root:
        named = _folder(root)
        lock = _owned(root, "dead", "r1")
        path = _put(root, "r1", owner="dead", **named)
        with _undeletable(), _temp_dir(root):
            first = _supervisor(root, max_completed=0).recover_orphans()
        check("recovery: the run is recovered, its folder still due, the lock file kept",
              first == ["r1"] and load(path).get("state") == "recovered"
              and not load(path).get("workdir_cleaned") and lock.exists(), load(path))
        with _temp_dir(root):
            again = _supervisor(root).recover_orphans()
        check("recovery: the next one deletes the folder and the lock file",
              again == [] and not Path(named["workdir"]).exists()
              and load(path).get("workdir_cleaned") is True and not lock.exists())

    with _tmp() as root:
        named = _folder(root)
        supervisor = _supervisor(root)

        def no_thread(*args) -> None:
            raise RuntimeError("cannot start new thread")

        supervisor._pool.submit = no_thread
        with _undeletable(), contextlib.suppress(RuntimeError):
            supervisor.start(spec, runner=lambda: {"ok": True}, **named)
        records = [load(p) for p in Path(root).glob("*.json")]
        check("undo of a failed start: the record still names the folder",
              [r.get("workdir_cleaned") for r in records] == [False], records)

    with _tmp() as root:
        lock = _owned(root, "dead", "r1")
        path = _put(root, "r1", owner="dead", **{**_folder(root), "workdir_identity": None})
        with _temp_dir(root):
            _supervisor(root).recover_orphans()
        check("a folder without an identity is refused once, for good",
              load(path).get("workdir_cleaned") is True and not lock.exists())


@contextlib.contextmanager
def _temp_dir(folder: str | Path):
    """Make `folder` this process's temporary directory."""
    real, tempfile.tempdir = tempfile.tempdir, str(folder)
    try:
        yield
    finally:
        tempfile.tempdir = real


def _recover_saying(root: str) -> tuple[list[str], str]:
    said = io.StringIO()
    with contextlib.redirect_stderr(said):
        recovered = _supervisor(root).recover_orphans()
    return recovered, said.getvalue()


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def test_recovery_removes_only_folders_that_codecalc_makes() -> None:
    def link(base: Path, temp: Path) -> Path | None:
        try:
            (temp / "link").symlink_to(base / "other", target_is_directory=True)
        except OSError:
            print("SKIP no symbolic links here")
            return None
        return temp / "link" / "codecalc-deps-far"

    cases = {
        # The folder, the path in the record, the temporary directory in it.
        "another name, elsewhere": ("other/data", None, None),
        "another name, elsewhere, with its parent as the temporary directory":
            ("other/data", None, "other"),
        "another name, in the temporary directory": ("temp/data", None, "temp"),
        "a longer path": ("other/data", "temp/codecalc-deps-a/../../other/data", None),
        "the right name one level too deep": ("temp/in/codecalc-deps-a", None, "temp"),
        "the right name behind a link": ("other/codecalc-deps-far", link, "temp"),
        "the temporary directory itself": ("temp", None, None),
    }
    for what, (folder, named, temp_field) in cases.items():
        with _tmp() as root, _tmp() as parent:
            base, temp = Path(parent), Path(parent) / "temp"
            (temp / "codecalc-deps-a").mkdir(parents=True)
            (base / "other").mkdir()
            target = base / folder
            target.mkdir(parents=True, exist_ok=True)
            (target / "kept.txt").write_text("kept", encoding="utf-8")
            path = named(base, temp) if callable(named) else base / (named or folder)
            if path is None:
                continue
            fields = {"workdir": str(path), "workdir_identity": executor._dir_identity(path),
                      "workdir_cleaned": False}
            if temp_field:
                fields["workdir_temp"] = str(base / temp_field)
            lock = _owned(root, "dead", "r1", "r2")
            record = _put(root, "r1", owner="dead", **fields)
            _put(root, "r2", owner="dead")
            with _temp_dir(temp):
                first, said = _recover_saying(root)
                again, said_again = _recover_saying(root)
            check(f"{what}: the folder stays", (target / "kept.txt").exists())
            check(f"{what}: said once", len(said.splitlines()) == 1 and not said_again,
                  (said, said_again))
            check(f"{what}: settled, and both runs are recovered",
                  first == ["r1", "r2"] and again == [] and not lock.exists()
                  and _load(record).get("workdir_cleaned") is True, (first, again))


def test_recovery_removes_a_left_over_dependency_folder() -> None:
    spec = providers.ComputationSpec("python3", "pass")
    for what in ("a new record", "a record without the temporary directory",
                 "a record with another path to it"):
        with _tmp() as root, _tmp() as temp, _tmp() as other:
            with _temp_dir(temp):
                folder = tempfile.mkdtemp(prefix="codecalc-deps-")
                supervisor = _supervisor(root)
                with _undeletable():
                    handle = supervisor.start(
                        spec, runner=lambda: {"ok": True}, workdir=folder,
                        workdir_identity=executor._dir_identity(folder))
                    supervisor.wait(handle.run_id, timeout=5)
                path = Path(root) / f"{handle.run_id}.json"
                record = _load(path)
                if what == "a new record":
                    check("a record names the temporary directory of its folder",
                          record.get("workdir_temp") == temp, record)
                elif what == "a record without the temporary directory":
                    record.pop("workdir_temp", None)
                else:
                    link = Path(other) / "link"
                    try:
                        link.symlink_to(temp, target_is_directory=True)
                    except OSError:
                        print("SKIP no symbolic links here")
                        continue
                    record.update(workdir=str(link / Path(folder).name), workdir_temp=str(link))
                path.write_text(json.dumps(record), encoding="utf-8")
                run_supervisor._close_lock(supervisor._owner_fd)
                said = _recover_saying(root)[1]
            check(f"{what}: the folder goes",
                  not Path(folder).exists() and _load(path).get("workdir_cleaned") is True, said)


def test_a_folder_in_another_temporary_directory_waits() -> None:
    for what in ("a new record", "a record without the temporary directory"):
        with _tmp() as root, _tmp() as mine, _tmp() as theirs:
            named = _folder(theirs)
            if what == "a new record":
                named["workdir_temp"] = theirs
            lock = _owned(root, "dead", "r1", "r2")
            path = _put(root, "r1", owner="dead", **named)
            _put(root, "r2", owner="dead")
            with _temp_dir(mine):
                first, said = _recover_saying(root)
                again, said_again = _recover_saying(root)
            check(f"{what}, another temporary directory: the folder stays, said once",
                  Path(named["workdir"]).exists() and len(said.splitlines()) == 1
                  and not said_again, (said, said_again))
            check(f"{what}, another temporary directory: every run is recovered",
                  first == ["r1", "r2"] and again == [], (first, again))
            with _temp_dir(theirs):
                _recover_saying(root)
            check(f"{what}: a codecalc with that temporary directory removes the folder",
                  not Path(named["workdir"]).exists() and not lock.exists()
                  and _load(path).get("workdir_cleaned") is True, _load(path))


def test_only_a_real_folder_waits_for_its_temporary_directory() -> None:
    for what in ("a file", "a symbolic link"):
        with _tmp() as root, _tmp() as mine, _tmp() as theirs:
            path = Path(theirs) / "codecalc-deps-a"
            if what == "a file":
                path.write_text("kept", encoding="utf-8")
            else:
                (Path(theirs) / "data").mkdir()
                try:
                    path.symlink_to(Path(theirs) / "data", target_is_directory=True)
                except OSError:
                    print("SKIP no symbolic links here")
                    continue
            lock = _owned(root, "dead", "r1")
            record = _put(root, "r1", owner="dead", workdir=str(path),
                          workdir_identity=[1, 1], workdir_cleaned=False)
            with _temp_dir(mine):
                said = _recover_saying(root)[1]
            check(f"{what} with a dependency folder's name is left, and does not keep the record",
                  os.path.lexists(path) and _load(record).get("workdir_cleaned") is True
                  and not lock.exists() and len(said.splitlines()) == 1, said)


def test_recovery_without_a_temporary_directory() -> None:
    def none() -> str:
        raise FileNotFoundError(2, "No usable temporary directory found")

    with _tmp() as root, _tmp() as temp:
        named = _folder(temp)
        _owned(root, "dead", "r1")
        _put(root, "r1", owner="dead", **named)
        real, tempfile.gettempdir = tempfile.gettempdir, none
        try:
            recovered = _recover_saying(root)[0]
        finally:
            tempfile.gettempdir = real
        check("no temporary directory: the run is recovered and the folder stays",
              recovered == ["r1"] and Path(named["workdir"]).exists(), recovered)


def test_one_reap_waits_once_however_many_runs_finished() -> None:
    for what, method, suffix in (("written", "replace", ".tmp"), ("pruned", "unlink", ".json")):
        with _tmp() as root:
            supervisor = _supervisor(root, max_active_runs=20, max_completed=0)
            handles = [_start(supervisor) for _ in range(20)]
            for run in supervisor._runs.values():
                run.future.result(timeout=5)
            for run in supervisor._runs.values():  # undo what the starts reaped
                run.state, run.result = "running", None
                supervisor._write(run)
            waits: list[float] = []
            real = run_supervisor.time
            run_supervisor.time = types.SimpleNamespace(time=time.time, sleep=waits.append)
            try:
                with _Refuse(method, suffix, float("inf")), supervisor._lock:
                    supervisor._reap_completed_locked()
            finally:
                run_supervisor.time = real
            check(f"records that cannot be {what}: one round of waits for 20 runs",
                  0 < len(waits) <= 4, len(waits))
            check(f"records that cannot be {what}: every run is collected",
                  all(supervisor.inspect(h.run_id)["state"] == "finished" for h in handles))


def test_one_unwritable_record_does_not_hold_back_the_others() -> None:
    with _tmp() as root:
        supervisor = _supervisor(root)
        handles = [_start(supervisor) for _ in range(3)]
        for handle in handles:
            supervisor.wait(handle.run_id, timeout=5)
        paths = [Path(root) / f"{h.run_id}.json" for h in handles]
        for run in supervisor._runs.values():
            run.saved = False
        for path in paths:
            path.write_text('{"state": "running"}', encoding="utf-8")
        real, tries = supervisor._write_record, []

        def refuse_first(destination, payload, *, wait=True) -> None:
            tries.append(wait)
            if destination == paths[0]:
                raise PermissionError(13, "Permission denied")
            real(destination, payload, wait=wait)

        supervisor._write_record = refuse_first
        with supervisor._lock:
            supervisor._save_behind()
        check("one record that cannot be written does not hold back the others",
              [_state(p) for p in paths] == ["running", "finished", "finished"],
              [_state(p) for p in paths])
        check("only the first refusal is waited out", tries == [True, False, False], tries)


def test_a_closed_stderr_does_not_cost_the_result() -> None:
    class Closed:
        def write(self, text) -> int:
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self) -> None:
            raise BrokenPipeError(32, "Broken pipe")

    with _tmp() as root:
        supervisor = _supervisor(root)
        handle = _start(supervisor)
        path = Path(root) / f"{handle.run_id}.json"
        real, sys.stderr = sys.stderr, Closed()
        try:
            with _Refuse("replace", ".tmp", float("inf")):
                result = _wait(supervisor, handle.run_id)
        finally:
            sys.stderr = real
        check("nobody reads stderr: the caller still gets the result",
              isinstance(result, dict) and result.get("ok") is True, repr(result))
        _wait(supervisor, handle.run_id)
        check("nobody reads stderr: a later call writes the record",
              _state(path) == "finished", _state(path))


def test_one_undeletable_record_does_not_stop_pruning() -> None:
    with _tmp() as root:
        now = time.time()
        paths = [_put(root, name, state="finished", deadline=now) for name in ("new", "mid", "old")]
        for age, path in enumerate(paths):
            os.utime(path, (now - age * 10, now - age * 10))
        supervisor = _supervisor(root, max_completed=0)
        with _Refuse("unlink", "new.json", float("inf")):
            pruned = supervisor._prune()
        check("one record that cannot be deleted does not keep the older ones",
              pruned is False and [p.exists() for p in paths] == [True, False, False],
              (pruned, [p.exists() for p in paths]))


def test_a_run_folder_deleted_under_a_live_server() -> None:
    import threading
    for what in ("the whole folder", "only the lock file"):
        if os.name == "nt":
            print("SKIP Windows does not delete an open lock file")
            return
        release = threading.Event()
        with _tmp() as parent:
            root = str(Path(parent) / "runs")
            supervisor = _supervisor(root)
            old = _start(supervisor, lambda release=release: release.wait(20) and {"ok": True})
            old_owner = supervisor.owner_id
            if what == "the whole folder":
                shutil.rmtree(root)
            else:
                (Path(root) / "owners" / f"{old_owner}.lock").unlink()
            try:
                new = _start(supervisor)
            except Exception as exc:
                check(f"{what} deleted: a later start works", False, repr(exc))
                release.set()
                continue
            paths = [Path(root) / f"{h.run_id}.json" for h in (old, new)]
            owners = [json.loads(p.read_text(encoding="utf-8"))["owner"] if p.exists() else None
                      for p in paths]
            check(f"{what} deleted: a later start works, under a new owner",
                  supervisor.owner_id != old_owner and owners == [supervisor.owner_id] * 2,
                  owners)
            check(f"{what} deleted: the live runs are still left alone",
                  _supervisor(root).recover_orphans() == [] and _state(paths[0]) == "running")
            lock = Path(root) / "owners" / f"{supervisor.owner_id}.lock"
            check(f"{what} deleted: the new lock file lists both runs",
                  set(lock.read_text(encoding="utf-8").split()) == {old.run_id, new.run_id})
            release.set()
            supervisor.wait(old.run_id, timeout=5)
            supervisor.wait(new.run_id, timeout=5)
            check(f"{what} deleted: the old run's result is recorded",
                  _state(paths[0]) == "finished")


def test_a_failed_start_releases_its_folder_once() -> None:
    from codecalc import server
    registry = providers.ProviderRegistry(default_provider_id="local")
    registry.register(providers.LocalExecutionProvider())
    for what in ("the first write fails", "locking fails", "something else fails"):
        with _tmp() as root:
            supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
            real, folders = supervisor.start, []

            def start(*args, real=real, folders=folders, what=what, **kwargs):
                folders.append(kwargs["workdir"])
                if what == "something else fails":
                    raise RuntimeError("no")
                return real(*args, **kwargs)

            def full(*args, **kwargs) -> None:
                raise OSError(28, "No space left on device")

            supervisor.start = start
            setattr(supervisor, "_write_record" if what == "the first write fails"
                    else "_claim_run", full)
            saved, server._run_supervisor = server._run_supervisor, supervisor
            said = io.StringIO()
            try:
                with contextlib.redirect_stderr(said), contextlib.suppress(RuntimeError, OSError):
                    server.run_submit(language="python3", code="print(1)", dependencies=["six"])
            finally:
                server._run_supervisor = saved
            check(f"{what}: the dependency folder is released, without a refusal message",
                  len(folders) == 1 and not Path(folders[0]).exists()
                  and "refusing" not in said.getvalue(), (folders, said.getvalue()))


# A server killed while a symbolic tool's forked child is still at work.
FORKING_OWNER = """
import os, sys, time
from codecalc import guarded, providers, server
handle = server._run_supervisor.start(
    providers.ComputationSpec("python3", "pass", timeout=300),
    provider_id="local", runner=lambda: time.sleep(600) or {})
def work():
    os.write(1, f"{handle.run_id} {os.getpid()}\\n".encode())
    time.sleep(60)
guarded.run_guarded(work, wall_seconds=60)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_a_forked_child_does_not_keep_the_lock() -> None:
    if not hasattr(os, "fork"):
        print("SKIP no fork on this platform")
        return
    with _tmp() as root:
        owner = _popen(FORKING_OWNER, Path(root))
        run_id, pid = owner.stdout.readline().split()
        child = int(pid)
        try:
            check("a live server with a forked child keeps its run",
                  _supervisor(root).recover_orphans() == [])
            _kill(owner)
            alive = _alive(child)
            registry = providers.ProviderRegistry(default_provider_id="local")
            registry.register(providers.LocalExecutionProvider())
            recovered = run_supervisor.RunSupervisor(
                registry, state_dir=Path(root)).recover_orphans()
            check("server killed, its forked child alive: the run is recovered",
                  alive and recovered == [run_id], (alive, recovered))
        finally:
            _kill_pid(child)
            _kill(owner)

    with _tmp() as root:
        supervisor = _supervisor(root)
        _start(supervisor)
        child = os.fork()
        if child == 0:
            os._exit(0)
        os.waitpid(child, 0)
        lock = Path(root) / "owners" / f"{supervisor.owner_id}.lock"
        check("a forked child's exit does not release a live server's lock",
              run_supervisor._lock_dead_owner(lock) is None)

    with _tmp() as root:
        # The lock file outlives the sweep, because "stuck" cannot be recovered.
        lock = _owned(root, "dead", "r1", "stuck")
        _put(root, "r1", owner="dead")
        _put(root, "stuck", owner="dead", provider_id="not-registered")
        children: list[int] = []

        def fork_now() -> None:
            ready, tell = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.write(tell, b"x")  # by now the fork hook has run in the child
                time.sleep(60)
                os._exit(0)
            children.append(pid)
            os.read(ready, 1)
            os.close(ready)
            os.close(tell)

        provider = FakeProvider()
        provider.on_cancel = fork_now
        try:
            _supervisor(root, provider).recover_orphans()
            fd = run_supervisor._lock_dead_owner(lock)
            check("nor does a child forked during a sweep keep the sweep's locks",
                  len(children) == 1 and fd is not None, (children, fd))
        finally:
            for pid in children:
                _kill_pid(pid)
                os.waitpid(pid, 0)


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
            test_a_provider_that_fails_does_not_stop_recovery,
            test_an_unreachable_provider_is_asked_once_a_sweep,
            test_one_slow_answer_costs_one_record,
            test_a_run_is_cancelled_only_once,
            test_a_missing_credential_is_named,
            test_a_finished_run_that_was_never_cleaned,
            test_a_refusal_is_read_up_to_a_limit,
            test_a_service_without_docker_is_not_a_service_that_is_silent,
            test_an_unreachable_remote_does_not_stop_the_server,
            test_a_slow_provider_does_not_hold_up_startup,
            test_only_the_kind_of_provider_that_ran_it_recovers_a_run,
            test_only_the_service_that_ran_it_recovers_a_run,
            test_a_record_that_only_an_operator_can_settle_says_so,
            test_what_identifies_a_service,
            test_an_unreadable_refusal_is_a_failed_cancel,
            test_leftover_temporary_files,
            test_lock_file_stays_while_a_record_is_unrecovered,
            test_an_unread_record_keeps_its_owners_lock,
            test_a_corrupt_record_holds_back_only_its_own_owner,
            test_more_dead_owners_than_descriptors,
            test_a_run_is_reported_only_once_written,
            test_locking_impossible,
            test_both_callers_return_a_coded_error_over_mcp,
            test_an_absent_run_folder_stays_absent,
            test_a_forked_child_does_not_keep_the_lock,
            test_a_file_another_server_has_open,
            test_a_result_whose_record_cannot_be_written,
            test_a_failed_first_write_leaves_nothing_behind,
            test_a_folder_that_could_not_be_deleted_is_tried_again,
            test_recovery_removes_only_folders_that_codecalc_makes,
            test_recovery_removes_a_left_over_dependency_folder,
            test_a_folder_in_another_temporary_directory_waits,
            test_only_a_real_folder_waits_for_its_temporary_directory,
            test_recovery_without_a_temporary_directory,
            test_one_reap_waits_once_however_many_runs_finished,
            test_one_unwritable_record_does_not_hold_back_the_others,
            test_a_closed_stderr_does_not_cost_the_result,
            test_one_undeletable_record_does_not_stop_pruning,
            test_a_run_folder_deleted_under_a_live_server,
            test_a_failed_start_releases_its_folder_once,
            test_pruning_keeps_records_that_still_name_a_folder,
            test_a_record_that_cannot_be_deleted_does_not_stop_the_server,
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
