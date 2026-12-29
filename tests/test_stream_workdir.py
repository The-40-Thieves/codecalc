"""Native streaming honours the caller's workdir (issue #352).

`execution_service.execute_stream` installs per-run dependencies into a
`codecalc-deps-*` directory and hands the provider a spec whose `workdir` is
that directory. The native branch of `executor.execute_stream` used to ignore
it: it always ran in a fresh `codecalc-stream-*` directory, so a dependency
installed for the run was invisible to a native streaming program. The Python
fallback forwarded the workdir, so the two backends disagreed.

The contract these checks pin:
  - a supplied, non-empty `spec.workdir` is the `--workdir` the native binary
    gets, progress is read from `<workdir>/.codecalc-run/run.out`, and the
    directory survives the call (its owner removes it, not the stream)
  - with no supplied workdir, the adapter allocates one, and removes ONLY that
    owned directory on success, on exception and on cancellation
  - the Python fallback still forwards the supplied workdir
  - end to end, through the execution service with `install_dependencies`
    stubbed to write a module into the dependency directory, a streamed native
    program can import it (skipped when the native binary is not built)
  - `streamed_partial` keeps at most the output cap, progress counts everything,
    and both come from the one plain file that was opened first

Standalone runner (check()/FAILS/sys.exit), no pytest: the repo convention.
The native binary is never spawned here except in the integration case, and
that case only runs when `executor._rust` already resolves to a real binary.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import dependencies, execution_service, executor, providers

FAILS: list[str] = []
CHECKS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def _result_json(**extra) -> bytes:
    body = {"ok": True, "verdict": "OK", "stdout": "hello\n", "stderr": "",
            "exit_code": 0, "unenforced": []}
    body.update(extra)
    return json.dumps(body).encode()


async def _native_ok(workdir: str) -> bytes:
    """Plays the native binary: writes progress into <workdir>/.codecalc-run/
    the way main.rs does, in two chunks so the progress loop sees both."""
    scratch = pathlib.Path(workdir) / ".codecalc-run"
    scratch.mkdir(exist_ok=True)
    (scratch / "run.out").write_bytes(b"he")
    await asyncio.sleep(0.6)
    (scratch / "run.out").write_bytes(b"hello\n")
    await asyncio.sleep(0.3)
    return _result_json()


async def _native_raise(workdir: str) -> bytes:
    raise RuntimeError("boom")


async def _native_hang(workdir: str) -> bytes:
    await asyncio.sleep(60)
    return _result_json()


class _FakeStdin:
    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeProc:
    def __init__(self, workdir: str, behaviour) -> None:
        self.stdin = _FakeStdin()
        self.returncode = None
        self._workdir = workdir
        self._behaviour = behaviour

    async def communicate(self) -> tuple[bytes, bytes]:
        return await self._behaviour(self._workdir), b""

    def kill(self) -> None:
        self.returncode = -9

    terminate = kill

    async def wait(self) -> int | None:
        return self.returncode


class _Spawn:
    """Records the argv of every spawn and returns a scripted fake process."""

    def __init__(self, behaviour) -> None:
        self.behaviour = behaviour
        self.args: list[str] = []
        self.proc: _FakeProc | None = None
        self.started = asyncio.Event()

    async def __call__(self, *args, **kwargs) -> _FakeProc:
        self.args = list(args)
        self.proc = _FakeProc(_workdir_arg(self.args), self.behaviour)
        self.started.set()
        return self.proc


def _workdir_arg(args: list[str]) -> str:
    return args[args.index("--workdir") + 1]


@contextlib.contextmanager
def _fake_native(behaviour):
    saved_rust = executor._rust
    saved_spawn = asyncio.create_subprocess_exec
    spawn = _Spawn(behaviour)
    executor._rust = "/nonexistent/codecalc-exec"
    asyncio.create_subprocess_exec = spawn
    try:
        yield spawn
    finally:
        executor._rust = saved_rust
        asyncio.create_subprocess_exec = saved_spawn


def _spec(code: str = "print('hello')", **kwargs) -> providers.ComputationSpec:
    return providers.ComputationSpec(language="python3", code=code, **kwargs)


def _collector():
    seen: list[tuple[int, str]] = []

    async def on_progress(value: int, message: str) -> None:
        seen.append((value, message))

    return seen, on_progress


# ── 1. native stream + supplied workdir ─────────────────────────────────────
supplied = tempfile.mkdtemp(prefix="stream-workdir-supplied-")
try:
    pathlib.Path(supplied, "fixture.txt").write_text("kept")
    seen, on_progress = _collector()
    with _fake_native(_native_ok) as spawn:
        result = asyncio.run(executor.execute_stream(_spec(workdir=supplied),
                                                     on_progress=on_progress))
    argv_workdir = _workdir_arg(spawn.args) if spawn.args else None
    check("native stream + supplied workdir: --workdir is the supplied directory",
          argv_workdir == supplied, f"-> --workdir={argv_workdir!r} supplied={supplied!r}")
    check("native stream + supplied workdir: progress is read from <workdir>/.codecalc-run/run.out",
          bool(seen) and seen[-1][0] == len(b"hello\n"), f"-> progress={seen}")
    check("native stream + supplied workdir: the result is the native result",
          result.get("ok") is True and result.get("streamed") is True,
          f"-> ok={result.get('ok')} streamed={result.get('streamed')}")
    check("native stream + supplied workdir: the supplied directory survives the call",
          pathlib.Path(supplied, "fixture.txt").read_text() == "kept",
          f"-> exists={pathlib.Path(supplied).is_dir()}")
finally:
    shutil.rmtree(supplied, ignore_errors=True)


# ── 2. native stream + no workdir: the owned directory, on every exit path ──
def _owned_dir(spawn: _Spawn) -> str:
    return _workdir_arg(spawn.args)


with _fake_native(_native_ok) as spawn:
    result = asyncio.run(executor.execute_stream(_spec()))
owned = _owned_dir(spawn)
check("native stream, no workdir: a fresh codecalc-stream-* directory is allocated",
      pathlib.Path(owned).name.startswith("codecalc-stream-"), f"-> {owned}")
check("native stream, no workdir: the owned directory is removed on success",
      result.get("ok") is True and not pathlib.Path(owned).exists(), f"-> exists={pathlib.Path(owned).exists()}")

with _fake_native(_native_raise) as spawn:
    result = asyncio.run(executor.execute_stream(_spec()))
owned = _owned_dir(spawn)
check("native stream, no workdir: the owned directory is removed on exception",
      result.get("ok") is False and not pathlib.Path(owned).exists(),
      f"-> result={result.get('error')!r} exists={pathlib.Path(owned).exists()}")


async def _cancel_midstream(spawn: _Spawn):
    task = asyncio.create_task(executor.execute_stream(_spec()))
    await spawn.started.wait()
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return True
    return False


with _fake_native(_native_hang) as spawn:
    cancelled = asyncio.run(_cancel_midstream(spawn))
owned = _owned_dir(spawn)
check("native stream, no workdir: CancelledError still propagates",
      cancelled is True, f"-> cancelled={cancelled}")
check("native stream, no workdir: the owned directory is removed on cancellation",
      not pathlib.Path(owned).exists(), f"-> exists={pathlib.Path(owned).exists()}")


# ── 3. Python fallback still forwards the supplied workdir ──────────────────
fallback_calls: list[dict] = []


def _fake_execute(language, code, **kwargs):
    fallback_calls.append(kwargs)
    return {"ok": True, "verdict": "OK", "stdout": "", "stderr": "", "exit_code": 0,
            "unenforced": []}


supplied_fb = tempfile.mkdtemp(prefix="stream-workdir-fallback-")
saved_execute = executor.execute
saved_rust = executor._rust
executor.execute = _fake_execute
executor._rust = None
try:
    fallback_result = asyncio.run(executor.execute_stream(_spec(workdir=supplied_fb)))
finally:
    executor.execute = saved_execute
    executor._rust = saved_rust
    shutil.rmtree(supplied_fb, ignore_errors=True)
check("fallback stream + supplied workdir: forwarded to execute() unchanged",
      bool(fallback_calls) and fallback_calls[0].get("workdir") == supplied_fb,
      f"-> {fallback_calls}")
check("fallback stream: still reports streamed=False",
      fallback_result.get("streamed") is False, f"-> streamed={fallback_result.get('streamed')}")


# ── 4. integration: per-run dependency importable by a native streamed run ──
if executor._rust is None:
    print("SKIP integration: native executor binary not found "
          "(build executor/ or set CODECALC_EXEC_BIN)")
else:
    def _install_fixture(language, specs, *, session_id=None, workdir=None,
                         audit=None, **kwargs):
        pathlib.Path(workdir, "fixturemod.py").write_text("VALUE = 'from-deps'\n")
        return [{"spec": s, "language": language, "ok": True, "installer": "stub"}
                for s in specs], None

    saved_install = dependencies.install_dependencies
    dependencies.install_dependencies = _install_fixture
    try:
        registry = providers.ProviderRegistry(default_provider_id="local")
        registry.register(providers.LocalExecutionProvider())
        service = execution_service.ExecutionService(registry)
        seen, on_progress = _collector()
        integ = asyncio.run(service.execute_stream(
            _spec(code="import fixturemod\nprint(fixturemod.VALUE)\n"),
            dependencies=["fixturemod"], on_progress=on_progress))
    finally:
        dependencies.install_dependencies = saved_install
    check("integration: native streamed program imports the per-run dependency",
          integ.get("ok") is True and "from-deps" in (integ.get("stdout") or ""),
          f"-> ok={integ.get('ok')} stdout={integ.get('stdout')!r} error={integ.get('error')!r}")


# ── 5. what `streamed_partial` keeps, and which file it is read from ────────
def _writes(*steps):
    """A native program whose output file gets each step's bytes in turn, with a
    pause long enough for the progress loop to see every one of them."""
    async def behaviour(workdir: str) -> bytes:
        scratch = pathlib.Path(workdir) / ".codecalc-run"
        scratch.mkdir(exist_ok=True)
        for step in steps:
            if callable(step):
                step(scratch / "run.out")
            else:
                with (scratch / "run.out").open("ab") as fh:
                    fh.write(step)
            await asyncio.sleep(0.6)
        return _result_json()
    return behaviour


def _streamed(*steps, slow: float = 0, **spec):
    seen, collect = _collector()

    async def on_progress(value: int, message: str) -> None:
        await collect(value, message)
        await asyncio.sleep(slow)
    with _fake_native(_writes(*steps)):
        result = asyncio.run(executor.execute_stream(_spec(**spec), on_progress=on_progress))
    return result, [value for value, _ in seen]


MARKER = "\n...[truncated]"  # the native executor's spelling, as in `stdout`
result, progress = _streamed(b"x" * 200_000, b"x" * 100_000, max_output_kb=8)
partial = result.get("streamed_partial", "")
check("streamed_partial holds max_output_kb and says that it was cut",
      partial == "x" * 8192 + MARKER, f"-> {len(partial)} characters, ends {partial[-16:]!r}")
check("  ...while progress counts everything the program printed",
      progress == [200_000, 300_000], f"-> {progress}")

result, progress = _streamed(b"x" * 200_000)
partial = result.get("streamed_partial", "")
check("streamed_partial holds the default cap when none is given",
      partial == "x" * executor.MAX_OUTPUT_BYTES + MARKER, f"-> {len(partial)} characters")

result, _ = _streamed(b"x" * 1000, b"y" * 24, max_output_kb=1)
check("output of exactly the cap is whole and carries no marker",
      result.get("streamed_partial") == "x" * 1000 + "y" * 24,
      f"-> {result.get('streamed_partial', '')[-20:]!r}")

result, _ = _streamed(b"a\xe2\x82", b"\xacb")
check("a character written in two parts is read as one character",
      result.get("streamed_partial") == "a\u20acb", f"-> {result.get('streamed_partial')!r}")

result, progress = _streamed(b"one\n", b"two\n", slow=2)
check("what is printed while progress is reported is not left out at the end",
      result.get("streamed_partial") == "one\ntwo\n" and progress == [4, 8],
      f"-> {result.get('streamed_partial')!r} {progress}")


def _new_file(path: pathlib.Path) -> None:
    fresh = path.with_name("fresh")
    fresh.write_bytes(b"new\n")
    path.unlink()
    fresh.rename(path)


# The first step does nothing: the executor has not yet cleared the folder.
supplied = tempfile.mkdtemp(prefix="stream-workdir-used-")
try:
    old = pathlib.Path(supplied, ".codecalc-run", "run.out")
    old.parent.mkdir()
    old.write_bytes(b"earlier run\n")
    result, progress = _streamed(lambda path: None, _new_file, workdir=supplied)
finally:
    shutil.rmtree(supplied, ignore_errors=True)
check("the output file of an earlier run is not taken for this one's",
      result.get("streamed_partial") == "new\n" and progress == [4],
      f"-> {result.get('streamed_partial')!r} {progress}")

for what, change in (("removed", lambda path: path.unlink()),
                     ("renamed", lambda path: path.rename(path.with_name("moved")))):
    result, _ = _streamed(b"first\n", change)
    check(f"a program's output file can be {what} while it is read",
          result.get("ok") is True and result.get("streamed_partial") == "first\n",
          f"-> {result.get('streamed_partial')!r} {result.get('error')!r}")

if executor.IS_WINDOWS:
    print("SKIP output file replaced or not a plain file: needs POSIX file types")
else:
    def _replace(path: pathlib.Path) -> None:
        other = path.with_name("other")
        other.write_bytes(b"another file, and a longer one")
        other.replace(path)

    result, progress = _streamed(b"first\n", _replace)
    check("the stream stays with the file it opened first",
          result.get("streamed_partial") == "first\n" and progress == [6],
          f"-> {result.get('streamed_partial')!r} {progress}")

    outside = tempfile.mkdtemp(prefix="stream-outside-")
    try:
        target = pathlib.Path(outside, "elsewhere.txt")
        target.write_bytes(b"elsewhere")
        result, progress = _streamed(lambda path: path.symlink_to(target))
        check("a link in place of the output file is not followed",
              result.get("ok") is True and result.get("streamed_partial") == "" and not progress,
              f"-> {result.get('streamed_partial')!r} {progress}")
    finally:
        shutil.rmtree(outside, ignore_errors=True)

    # Frees a reader that did wait on the pipe, so that a failure here is a
    # failed check and not a test that never ends.
    def _pipe(path: pathlib.Path) -> None:
        os.mkfifo(path)

        def _free() -> None:
            with contextlib.suppress(OSError):
                writer = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                path.unlink()
                os.close(writer)
        timer = threading.Timer(3, _free)
        timer.daemon = True
        timer.start()

    async def _longest_pause():
        """The longest time the event loop stood still during the run."""
        longest = 0.0

        async def _tick() -> None:
            nonlocal longest
            while True:
                before = time.monotonic()
                await asyncio.sleep(0.05)
                longest = max(longest, time.monotonic() - before)
        ticker = asyncio.create_task(_tick())
        outcome = await executor.execute_stream(_spec())
        ticker.cancel()
        return outcome, longest

    with _fake_native(_writes(_pipe)):
        result, longest = asyncio.run(_longest_pause())
    check("a named pipe in place of the output file does not hold up the event loop",
          result.get("ok") is True and result.get("streamed_partial") == "" and longest < 1.5,
          f"-> longest pause {longest:.2f}s partial={result.get('streamed_partial')!r}")


print(f"\n{CHECKS} checks, {len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
