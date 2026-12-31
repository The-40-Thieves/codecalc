"""Run one solver call in a process of its own, with memory and time limits.

WHY. z3 is native code: a deadline checked in Python cannot interrupt it, and
memory it takes belongs to whatever process it runs in. So the server never
loads z3. `z3_check`, `branch_reachability` and `plan_order` each start
`_solver_worker`, send it one request, read one reply and let it go; if it does
not answer, the server reports why and carries on.

WHY A NEW INTERPRETER PER CALL. Measured on Linux (4 cores, Python 3.13,
z3 5.5.0, median of 30): 71 ms for a `z3_check` in a new process against 2 ms
with z3 already loaded. That is small enough that nothing is kept between
calls: no state to leak from one caller to the next, no memory that adds up.
`guarded.py` forks instead because importing SymPy is much slower than that.

WHO ENFORCES WHAT. The worker limits its own memory before it reads the request
(see `_solver_worker`) and this module ends it at the deadline. If the worker
cannot be started or limited, the call fails with a coded error. It is never
run in the server instead.
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import json
import os
import subprocess  # nosec B404 -- starts the fixed internal codecalc._solver_worker only
import sys
import threading
import time
from collections.abc import Iterable
from typing import Any

from . import errors, guarded

#: z3's own allocation limit, and the operating system's limit behind it. The
#: second is higher so that the first, which z3 reports, is normally met first.
MEMORY_MB = 1024
CEILING_MB = 2048

#: Added to a call's solving time for starting up, reading the input and
#: writing the answer.
GRACE_SECONDS = 10

#: Solver processes at once. Each may use CEILING_MB, so this bounds the total.
MAX_PROCESSES = min(4, os.cpu_count() or 1)
#: How long a call waits for its turn. With the limits above this stays inside
#: the tool deadlines in mcp_middleware.py.
QUEUE_SECONDS = 10

_STDERR_TAIL_BYTES = 4096

#: Exit codes. z3 uses the first when its own memory limit is met.
EXIT_Z3_MEMORY = 101
EXIT_MEMORY = 102
EXIT_TIME = 103
EXIT_NO_LIMITS = 104

#: What a process that could not get memory leaves on stderr when it ends some
#: other way than the codes above. Read to choose the error, never passed on.
_MEMORY_SIGNS = (b"out of memory", b"bad_alloc", b"MemoryError")

#: Written before the reply once the input is read and solving starts.
SOLVING = b"solving\n"

#: 4 MB for the answer, and what the exchange itself adds.
_MAX_REPLY_BYTES = 4 * 1024 * 1024 + len(SOLVING) + 1

_RETRY = "reduce the work, or split it into smaller questions"
_SPLIT = ("the server is unaffected and other calls keep working; simplify the input, "
          "and report it if a simple one does this")

#: Variables the interpreter or the loader may need to find z3, on top of the
#: executor's allowlist. Everything else, the server's tokens included, stays here.
_EXTRA_ENV = ("PYTHONHOME", "PYTHONUSERBASE", "PYTHONNOUSERSITE", "LD_LIBRARY_PATH",
              "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH", "Z3_LIBRARY_PATH")

_SLOTS = threading.BoundedSemaphore(MAX_PROCESSES)
_LIVE: set[subprocess.Popen] = set()
#: Taken before `guarded.FORK_LOCK` where both are needed; `guarded` never takes it.
_LIVE_LOCK = threading.Lock()
_closing = False


class Caller:
    """Whoever waits for a call's result. `leave` ends the call's process.

    `leave` runs on the event loop, so it takes no lock: a start can hold one for
    as long as the system needs. It sets `gone` and then looks for the process;
    `_start` sets `process` and then looks at `gone`, so one of them sees the other.
    """

    def __init__(self) -> None:
        self.gone = False
        self.process: subprocess.Popen | None = None

    def leave(self) -> None:
        self.gone = True
        if self.process is not None:  # `kill` does nothing to one that has been reaped
            with contextlib.suppress(OSError):
                self.process.kill()


#: Set by mcp_middleware.py around a tool call; carried into its thread.
CALLER: contextvars.ContextVar[Caller | None] = contextvars.ContextVar("solver_caller", default=None)


def _command() -> list[str]:
    # -P keeps the server's current folder off the import path.
    return [sys.executable, "-P", "-c",
            guarded.FIND_PACKAGE + "from codecalc._solver_worker import main; main()", guarded._REPO_PARENT]


def _without_launcher(command: list[str], env: dict[str, str]) -> None:
    """Start the real interpreter, not the python.exe of a virtual environment.

    On Windows that one starts the interpreter as a process of its own, which
    could be running before the first is in the job, and so outlive it. The
    variable tells the interpreter which environment it belongs to;
    `multiprocessing` does the same.
    """
    base = getattr(sys, "_base_executable", None) or sys.executable
    if command[0] == sys.executable and os.path.normcase(base) != os.path.normcase(sys.executable):
        command[0] = base
        env["__PYVENV_LAUNCHER__"] = sys.executable


def _env() -> dict[str, str]:
    from . import executor

    extra = {k: os.environ[k] for k in _EXTRA_ENV if k in os.environ}
    paths = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    return executor._env(os.pathsep.join(paths) or None, extra)


def _fail(code: str, message: str, remedy: str) -> dict[str, Any]:
    return {**errors.error_result(code, message), "remedy": remedy}


def _close(streams: Iterable[Any]) -> None:
    for stream in streams:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def _answer_in(reply: bytes) -> dict[str, Any] | None:
    """The result in `reply`, or None if it is not one whole, valid answer."""
    if not reply.endswith(b"\n"):
        return None
    try:
        result = json.loads(reply.removeprefix(SOLVING))
    except (ValueError, RecursionError):
        return None
    return result if isinstance(result, dict) and isinstance(result.get("ok"), bool) else None


class _Pipes:
    """Moves the request in and the reply out without either side blocking the
    other. Each thread owns its stream, so none is closed under a reader."""

    def __init__(self, proc: subprocess.Popen, request: bytes) -> None:
        self.reply = bytearray()
        self.stderr = b""
        self.done = threading.Event()  # a whole reply, too much of one, or the end
        self._threads = [threading.Thread(target=target, args=args, daemon=True)
                         for target, args in ((self._write, (proc.stdin, request)),
                                              (self._read_reply, (proc.stdout,)),
                                              (self._read_stderr, (proc.stderr,)))]
        for i, thread in enumerate(self._threads):
            try:
                thread.start()
            except RuntimeError:  # no thread to spare
                _close((proc.stdin, proc.stdout, proc.stderr)[i:])
                raise

    def _write(self, stream: Any, request: bytes) -> None:
        with contextlib.suppress(OSError, ValueError):
            stream.write(request)
        with contextlib.suppress(OSError, ValueError):
            stream.close()

    def _read_reply(self, stream: Any) -> None:
        with contextlib.suppress(OSError, ValueError), stream:
            while len(self.reply) <= _MAX_REPLY_BYTES:
                chunk = stream.read1(65536)
                if not chunk:
                    break
                self.reply += chunk
                if self.reply.endswith(b"\n") and self.reply != SOLVING:
                    break
        self.done.set()

    def _read_stderr(self, stream: Any) -> None:
        with contextlib.suppress(OSError, ValueError), stream:
            while chunk := stream.read1(65536):
                self.stderr = (self.stderr + chunk)[-_STDERR_TAIL_BYTES:]

    def join(self) -> None:
        for thread in self._threads:
            thread.join(timeout=1)


def _start(seconds: float) -> tuple[subprocess.Popen, int | None]:
    """A running worker, and the Windows job that ends it with the server."""
    flags: dict[str, Any] = {"start_new_session": True}
    if os.name == "nt":
        flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    # Under the lock, so that `shutdown` sees every process or prevents it.
    with _LIVE_LOCK:
        caller = CALLER.get()
        if _closing or (caller and caller.gone):
            raise OSError("nobody is waiting for the answer")
        command, env = [*_command(), str(seconds), str(os.getpid())], _env()
        if os.name == "nt":
            _without_launcher(command, env)
        with guarded.FORK_LOCK:
            proc = subprocess.Popen(  # nosec B603  # nosemgrep
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                shell=False, env=env, **flags)
        _LIVE.add(proc)
        if caller:
            caller.process = proc
            if caller.gone:
                with contextlib.suppress(OSError):
                    proc.kill()
    job = None
    try:
        job = guarded._create_windows_job(0)
        if not guarded._assign_windows_job(job, proc) and os.name == "nt":
            raise OSError("Windows refused")  # these two report failure by their return value
    except Exception as exc:
        _stop(proc, job)
        _close((proc.stdin, proc.stdout, proc.stderr))
        raise OSError("the process could not be put in a job object") from exc
    return proc, job


def _stop(proc: subprocess.Popen, job: int | None) -> None:
    guarded._terminate_windows_job(job)
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)
    with _LIVE_LOCK:
        _LIVE.discard(proc)


def shutdown() -> None:
    """End every running worker and start no more."""
    global _closing
    with _LIVE_LOCK:
        _closing = True
        for proc in _LIVE:
            with contextlib.suppress(OSError):
                proc.kill()


atexit.register(shutdown)


def _exchange(proc: subprocess.Popen, pipes: _Pipes, deadline: float) -> bool:
    """Wait for a reply or for the worker's end; False if the deadline came first."""
    while not pipes.done.wait(max(0.0, min(0.25, deadline - time.monotonic()))):
        if proc.poll() is not None:
            # Dead, but the pipe is still open: another process forked from the
            # server at the wrong moment holds a copy. What has arrived is all.
            pipes.done.wait(0.25)
            break
        if time.monotonic() >= deadline:
            return False
    if _answer_in(bytes(pipes.reply)) is None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1)  # its exit code says what happened
    return True


def _timed_out(operation: str, seconds: float, reply: bytes) -> dict[str, Any]:
    doing = ""
    if operation == "z3_check":
        doing = " while solving" if reply.startswith(SOLVING) else " while reading the script"
    return _fail(errors.TIMEOUT,
                 f"{operation} exceeded its {seconds:g}s total limit{doing} and was stopped", _RETRY)


def _outcome(operation: str, seconds: float, answered: bool, code: int | None, reply: bytes,
             stderr: bytes) -> dict[str, Any]:
    if len(reply) > _MAX_REPLY_BYTES:
        return _fail(errors.RESOURCE_EXHAUSTED,
                     f"{operation}: the answer is larger than {_MAX_REPLY_BYTES >> 20} MB", _RETRY)
    result = _answer_in(reply)
    if result is not None:
        return result
    if not answered:
        return _timed_out(operation, seconds, reply)
    if code == 0:
        return errors.error_result(
            errors.INTERNAL, f"{operation}: the solver process returned no usable answer")
    if code == EXIT_TIME or (os.name != "nt" and code == -24):  # SIGXCPU
        return _timed_out(operation, seconds, reply)
    if code in (EXIT_Z3_MEMORY, EXIT_MEMORY) or any(sign in stderr for sign in _MEMORY_SIGNS):
        return _fail(errors.RESOURCE_EXHAUSTED,
                     f"{operation}: the input is too large or too deeply nested for the limits of a "
                     f"solver call ({MEMORY_MB} MB of memory)", _RETRY)
    if code == EXIT_NO_LIMITS:
        return _fail(errors.WORKER_FAILURE,
                     f"{operation} did not run: this host does not let the solver process "
                     "limit its own memory",
                     "allow the server to set resource limits on its own processes")
    return _fail(errors.WORKER_FAILURE,
                 f"{operation}: the solver process ended before it answered", _SPLIT)


def _wait_for_slot() -> bool:
    caller = CALLER.get()
    until = time.monotonic() + QUEUE_SECONDS
    while not _SLOTS.acquire(timeout=max(0.0, min(0.25, until - time.monotonic()))):
        if time.monotonic() >= until or _closing or (caller and caller.gone):
            return False
    return True


def run(operation: str, arguments: dict[str, Any], *, solving_seconds: float) -> dict[str, Any]:
    """The result of `operation` (a name in `_solver_worker.OPERATIONS`), or a
    coded failure. `arguments` and the result are JSON values."""
    seconds = solving_seconds + GRACE_SECONDS
    request = json.dumps({"operation": operation, "arguments": arguments}).encode() + b"\n"
    if not _wait_for_slot():
        return _fail(errors.RESOURCE_EXHAUSTED,
                     f"{operation}: {MAX_PROCESSES} solver calls are already running", "try again later")
    try:
        try:
            proc, job = _start(seconds)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            return _fail(errors.WORKER_FAILURE,
                         f"{operation} did not run: the solver process could not be started "
                         f"({type(exc).__name__})",
                         "allow the server to start its own Python interpreter")
        deadline = time.monotonic() + seconds
        try:
            pipes = _Pipes(proc, request)
            answered = _exchange(proc, pipes, deadline)
            code = proc.poll()
        except RuntimeError:
            return _fail(errors.RESOURCE_EXHAUSTED,
                         f"{operation} did not run: the server has no thread to spare", "try again later")
        finally:
            _stop(proc, job)
        pipes.join()
        return _outcome(operation, seconds, answered, code, bytes(pipes.reply), pipes.stderr)
    finally:
        _SLOTS.release()
