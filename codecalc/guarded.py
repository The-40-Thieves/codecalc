"""Run SymPy where it can be KILLED, rather than where it must be trusted.

`safe_expr` screens what reaches SymPy and bounds the shapes known to explode.
Both are denylists, and a denylist is a bet that the list is complete. SymPy's
own maintainers made and lost that bet: PR sympy/sympy#12524 added a `safe=`
flag built on an AST whitelist plus a name blacklist and was never merged,
abandoned since 2020, with the author calling it "security theater that leads
users into a false sense of security, because it can still be bypassed".

So the screen buys time and this buys a bound. The distinction that matters is
that a bound does not have to anticipate anything: whatever the expression
does, it does it in a process the parent can kill.

WHY FORK, AND NOT A FRESH INTERPRETER:
A spawned child re-imports SymPy, which is 437ms measured on this project and
the reason the import is already lazy — that would be paid on every symbolic
call. A forked child inherits the parent's already-imported SymPy through
copy-on-write and costs single-digit milliseconds. The work is CPU-bound and
short-lived, so there is nothing a fresh interpreter buys here except latency.

THE THREADING HAZARD, STATED PLAINLY:
`fork()` in a process with threads copies only the calling thread, so a lock
held by another thread at that instant is held forever in the child. Python
3.12 warns about exactly this. Two things bound the risk rather than removing
it: the fork is serialised under `FORK_LOCK` so this module never races
itself, and the child touches only SymPy and `os.write` before `os._exit`,
taking no path through logging, subprocess or the import system. It is the same
trade `executor.py` already makes for `preexec_fn`, which is likewise not
thread-safe and likewise serialised. A child that does deadlock is killed by
the parent's wall clock like any other overrun, which is the property this
module exists to provide.

WINDOWS HAS NO FORK.
The call runs in one warm worker process instead, held by a Job Object, and is
refused where the job cannot be had. Only a function that the worker may not run
(`_SPAWN_ALLOWED_MODULES`; none of the tools) runs in-process, and its result
says so in `unenforced`, in the same vocabulary the executor uses for a ceiling
it could not apply. Reporting a bound that is not there would be the failure
this repository keeps correcting.
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import ctypes.wintypes
import json
import os
import queue
import select
import signal
import subprocess  # nosec B404 -- spawns fixed internal codecalc._guarded_worker only
import sys
import threading
from pathlib import Path
from time import monotonic as _monotonic
from time import sleep as _sleep

from . import errors, rlimits

#: Serialises forks from this module. See the threading note above. Also held by
#: `solver_process` while it starts a worker: a child forked in the middle of that
#: would keep a copy of the pipe `Popen` waits on, and hold it up.
FORK_LOCK = threading.Lock()

#: The child's own ceilings. CPU is the one that stops a runaway computation;
#: RLIMIT_AS stops the other way an expression gets out of hand, which is by
#: allocating rather than by spinning.
DEFAULT_CPU_SECONDS = 10
DEFAULT_MEMORY_MB = 2048

#: Wall clock, enforced by the PARENT. RLIMIT_CPU alone is not enough: a child
#: blocked rather than computing burns no CPU and would never hit it.
DEFAULT_WALL_SECONDS = 15

#: A result is a small dict of strings. The cap is here so a child that decides
#: to emit something enormous cannot make the parent hold it.
_MAX_PAYLOAD_BYTES = 4 * 1024 * 1024

#: Allowlisted modules whose top-level worker helpers may execute in the
#: persistent spawn worker when fork() is unavailable (e.g. Windows).
_SPAWN_ALLOWED_MODULES = frozenset({"codecalc.logic", "codecalc.exact", "codecalc.linalg",
                                    "codecalc.comparison"})
_SPAWN_LOCK = threading.Lock()
_SPAWN_WORKER: _SpawnWorker | None = None
_REPO_PARENT = str(Path(__file__).resolve().parents[1])

#: Start of a worker's `-c` program. Makes the folder this package was imported from
#: (the first argument) importable: ahead of site-packages, so that the worker is
#: this copy of codecalc, and behind the standard library, which nothing in that
#: folder may replace.
FIND_PACKAGE = (
    "import sys; "
    "sys.path.insert(next((i for i, p in enumerate(sys.path) "
    "if p.endswith(('site-packages', 'dist-packages'))), len(sys.path)), sys.argv.pop(1)); ")

_JOB_KILL_ON_CLOSE = 0x00002000
_JOB_PROCESS_MEMORY = 0x00000100
_JOB_EXTENDED_LIMIT_INFO = 9


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64), ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64), ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64), ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobBasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.wintypes.DWORD),
        ("SchedulingClass", ctypes.wintypes.DWORD),
    ]


class _JobExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimit), ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _win_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [
        ctypes.wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, ctypes.wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = ctypes.wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = ctypes.wintypes.BOOL
    k32.TerminateJobObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
    k32.TerminateJobObject.restype = ctypes.wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    k32.CloseHandle.restype = ctypes.wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        ctypes.wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    k32.GetProcessTimes.restype = ctypes.wintypes.BOOL
    return k32


def _create_windows_job(memory_mb: int) -> int | None:
    if os.name != "nt":
        return None
    k32 = _win_kernel32()
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JobExtendedLimit()
    flags = _JOB_KILL_ON_CLOSE
    if memory_mb > 0:
        flags |= _JOB_PROCESS_MEMORY
        info.ProcessMemoryLimit = memory_mb * 1024 * 1024
    info.BasicLimitInformation.LimitFlags = flags
    if not k32.SetInformationJobObject(
        job, _JOB_EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info)
    ):
        k32.CloseHandle(job)
        return None
    return int(job)


def _assign_windows_job(job: int | None, proc: subprocess.Popen) -> bool:
    if os.name != "nt" or not job:
        return False
    return bool(_win_kernel32().AssignProcessToJobObject(job, int(proc._handle)))


def _needs_windows_job() -> bool:
    """Whether a worker without a job would have no memory limit."""
    return os.name == "nt"


def _terminate_windows_job(job: int | None) -> None:
    if os.name != "nt" or not job:
        return
    k32 = _win_kernel32()
    k32.TerminateJobObject(job, 1)
    k32.CloseHandle(job)


def _windows_proc_cpu_seconds(proc: subprocess.Popen) -> float | None:
    if os.name != "nt" or proc.poll() is not None:
        return None
    ct, et, kt, ut = (
        ctypes.wintypes.FILETIME(), ctypes.wintypes.FILETIME(),
        ctypes.wintypes.FILETIME(), ctypes.wintypes.FILETIME(),
    )
    if not _win_kernel32().GetProcessTimes(
        int(proc._handle), ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)
    ):
        return None
    k_ticks = (kt.dwHighDateTime << 32) | kt.dwLowDateTime
    u_ticks = (ut.dwHighDateTime << 32) | ut.dwLowDateTime
    return (k_ticks + u_ticks) / 10_000_000.0


def _is_spawnable(fn) -> bool:
    mod = getattr(fn, "__module__", "")
    name = getattr(fn, "__name__", "")
    if mod not in _SPAWN_ALLOWED_MODULES or not name or name.startswith("__"):
        return False
    return getattr(sys.modules.get(mod), name, None) is fn


def _spawn_command() -> list[str]:
    # -P keeps the server's current folder off the import path.
    return [sys.executable, "-P", "-c",
            FIND_PACKAGE + "from codecalc._guarded_worker import main; main()", _REPO_PARENT]


def without_launcher(command: list[str], env: dict[str, str]) -> None:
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


class _SpawnWorker:
    """Single warm subprocess worker with Job Object / process-group kill bounds."""

    def __init__(self, memory_mb: int) -> None:
        self.memory_mb = memory_mb
        argv, env = _spawn_command(), dict(os.environ)
        if _needs_windows_job():
            without_launcher(argv, env)
        if os.name == "nt":
            self.proc = subprocess.Popen(  # nosec B603  # nosemgrep
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                shell=False, env=env, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        else:
            self.proc = subprocess.Popen(  # nosec B603  # nosemgrep
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                shell=False, env=env, start_new_session=True,
            )
        self.job = _create_windows_job(memory_mb)
        if not _assign_windows_job(self.job, self.proc) and _needs_windows_job():
            _terminate_windows_job(self.job)
            self.job = None
            self._ended = threading.Event()
            self.kill()
            raise OSError(f"its memory limit of {memory_mb}MB could not be set")
        self._lines: queue.Queue[bytes] = queue.Queue()
        self._ended = threading.Event()
        self._reader = threading.Thread(target=self._drain_stdout, daemon=True)
        self._reader.start()

    def _drain_stdout(self) -> None:
        if self.proc.stdout is None:
            return
        try:
            with contextlib.suppress(Exception):
                for line in self.proc.stdout:
                    self._lines.put(line)
        finally:
            self._ended.set()
            self._lines.put(b"")

    def alive(self) -> bool:
        # Its output ending is the sign, not `poll()`: that collects a worker
        # that has ended, and `kill` still has to signal its group.
        return not self._ended.is_set() and self.proc.stdin is not None

    def kill(self) -> None:
        """End the worker and its process group, then collect it. In that order:
        once it is collected, the system may give its number to another process."""
        _terminate_windows_job(self.job)
        self.job = None
        if os.name != "nt" and self.proc.returncode is None:
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGKILL)
        for stream in (self.proc.stdin, self.proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self.proc.kill()
            self.proc.wait(timeout=5)


def _shutdown_spawn_worker() -> None:
    global _SPAWN_WORKER
    if _SPAWN_WORKER is not None:
        _SPAWN_WORKER.kill()
        _SPAWN_WORKER = None


atexit.register(_shutdown_spawn_worker)


def _get_spawn_worker(memory_mb: int) -> _SpawnWorker:
    global _SPAWN_WORKER
    if _SPAWN_WORKER is not None:
        if _SPAWN_WORKER.alive() and _SPAWN_WORKER.memory_mb == memory_mb:
            return _SPAWN_WORKER
        _shutdown_spawn_worker()
    _SPAWN_WORKER = _SpawnWorker(memory_mb)
    return _SPAWN_WORKER


def _run_spawned(fn, args: tuple, kwargs: dict, cpu_seconds: int,
                 memory_mb: int, wall_seconds: int) -> dict:
    """Run an allowlisted callable in the killable warm spawn worker."""
    req = json.dumps({
        "module": fn.__module__, "name": fn.__name__,
        "args": list(args), "kwargs": kwargs,
    }).encode("utf-8") + b"\n"
    with _SPAWN_LOCK:
        try:
            worker = _get_spawn_worker(memory_mb)
        except OSError as exc:
            return errors.error_result(errors.INTERNAL, f"the symbolic worker did not start: {exc}")
        cpu_start = _windows_proc_cpu_seconds(worker.proc)
        deadline = _monotonic() + wall_seconds
        try:
            if worker.proc.stdin is None:
                raise OSError("worker stdin closed")
            worker.proc.stdin.write(req)
            worker.proc.stdin.flush()
        except OSError:
            _shutdown_spawn_worker()
            return errors.error_result(errors.INTERNAL, "symbolic worker pipe closed unexpectedly")
        return _await_spawn_reply(worker, cpu_start, deadline, cpu_seconds, memory_mb, wall_seconds)


def _await_spawn_reply(worker: _SpawnWorker, cpu_start: float | None, deadline: float,
                       cpu_seconds: int, memory_mb: int, wall_seconds: int) -> dict:
    while True:
        rem = deadline - _monotonic()
        if rem <= 0:
            _shutdown_spawn_worker()
            return errors.error_result(
                errors.TIMEOUT,
                f"expression exceeded the {wall_seconds}s evaluation limit and was killed",
            )
        try:
            line = worker._lines.get(timeout=min(0.05, rem))
        except queue.Empty:
            if cpu_start is not None and cpu_seconds > 0:
                cur_cpu = _windows_proc_cpu_seconds(worker.proc)
                if cur_cpu is not None and (cur_cpu - cpu_start) >= cpu_seconds:
                    _shutdown_spawn_worker()
                    return errors.error_result(
                        errors.RESOURCE_EXHAUSTED,
                        f"expression exceeded the {cpu_seconds}s CPU limit "
                        f"(memory {memory_mb}MB) and was terminated",
                    )
            continue
        if not line:
            _shutdown_spawn_worker()
            return errors.error_result(
                errors.RESOURCE_EXHAUSTED,
                "expression was terminated by a resource limit "
                f"(CPU {cpu_seconds}s / memory {memory_mb}MB) before producing a result",
            )
        try:
            return json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            _shutdown_spawn_worker()
            return errors.error_result(errors.INTERNAL, "the guarded evaluation returned no usable result")

#: Reported when the platform cannot provide the bound, in the executor's own
#: style: a caller reading this knows the guarantee was not applied.
UNENFORCED_NO_FORK = "expression_bound_not_enforced_without_fork"

CAN_FORK = hasattr(os, "fork") and hasattr(os, "waitpid")

#: The only fields a failed guarded call passes on. Everything else the child
#: or the parent put in the outcome — `value` above all — stops here.
_CARRIED_ON_FAILURE = ("ok", "code", "error", "remedy", "code_inferred")

#: The out-of-memory answer, serialised AT IMPORT TIME.
#:
#: The OOM branch in `_child` cannot afford to build anything: under MemoryError
#: even formatting a message can raise again, which is why that branch answered
#: with a bare literal. The literal carried no `code`, so the one failure in the
#: taxonomy that is unambiguously `resource_exhausted` arrived at the server
#: boundary codeless and had its code guessed back out of the words "memory
#: ceiling" — the weak claim, for the case we are most certain about.
#:
#: Building the same JSON here costs nothing at failure time and keeps the
#: property that made the literal correct: by the time a child hits MemoryError,
#: this string has existed since import.
_OOM_PAYLOAD = json.dumps(errors.error_result(
    errors.RESOURCE_EXHAUSTED, "expression exhausted the memory ceiling"))


def _child(write_fd: int, fn, args: tuple, kwargs: dict, limits: rlimits.ChildLimits) -> None:
    """Run `fn` under `limits` and write its result back as JSON. Never returns.

    Every exception is caught, including the ones nobody predicted. That is the
    point of running here rather than in the parent: `nextprime(100)` raised
    `AttributeError: 'int' object has no attribute 'is_number'` out of
    evaluate_expression, because some SymPy functions return plain Python
    objects rather than expressions. A guard that only caught the failures
    already known would not have contained that one.
    """
    # One that could not be set is reported by the parent. Only the wall clock is
    # truly load-bearing, and that one is the parent's.
    limits()

    try:
        payload = json.dumps({"ok": True, "value": fn(*args, **kwargs)})
    except MemoryError:
        # Formatting the error can itself allocate, so this one is answered
        # with a constant — see _OOM_PAYLOAD, which is built at import time
        # precisely so that nothing is constructed here.
        payload = _OOM_PAYLOAD
    except (Exception, SystemExit, KeyboardInterrupt) as exc:  # containment is the job — every failure, known or not
        try:
            payload = json.dumps(errors.error_result(
                errors.classify(exc), f"{type(exc).__name__}: {exc}"[:2000]))
        except Exception:
            payload = '{"ok": false, "error": "evaluation failed"}'

    data = payload.encode("utf-8", "replace")[:_MAX_PAYLOAD_BYTES]
    try:
        os.write(write_fd, data)
    except OSError:
        # Parent may have timed out and closed read_fd; child exits immediately below.
        pass
    # _exit, not sys.exit: no atexit handlers, no buffered flushes, nothing
    # inherited from the parent that could run twice.
    os._exit(0)


def run_guarded(fn, *args, cpu_seconds: int = DEFAULT_CPU_SECONDS,
                memory_mb: int = DEFAULT_MEMORY_MB,
                wall_seconds: int = DEFAULT_WALL_SECONDS,
                **kwargs) -> dict:
    """Run `fn(*args, **kwargs)` in a killable child; return a result dict.

    Returns `{"ok": True, "value": ...}` or `{"ok": False, "error": ...}`, plus
    `"unenforced"` when the platform could not apply the bound. `fn` must return
    something JSON-serialisable, which every tool result in this project is.
    """
    if not CAN_FORK:
        if _is_spawnable(fn):
            return _run_spawned(fn, args, kwargs, cpu_seconds, memory_mb, wall_seconds)
        # Non-spawnable callable on a platform without fork: run in-process
        # and report it honestly in `unenforced`.
        try:
            return {"ok": True, "value": fn(*args, **kwargs),
                    "unenforced": [UNENFORCED_NO_FORK]}
        except (Exception, SystemExit, KeyboardInterrupt) as exc:  # containment is the job
            return errors.error_result(
                errors.classify(exc), f"{type(exc).__name__}: {exc}"[:2000],
                unenforced=[UNENFORCED_NO_FORK])

    wanted = {"cpu_seconds": cpu_seconds}
    if memory_mb > 0:
        wanted["memory_bytes"] = memory_mb * 1024 * 1024
    limits = rlimits.ChildLimits(**wanted)
    outcome = _run_forked(fn, args, kwargs, limits, cpu_seconds, memory_mb, wall_seconds)
    notes = limits.unenforced()
    if memory_mb > 0 and sys.platform == "darwin":
        notes.append(rlimits.MEMORY_NOT_ENFORCED_ON_MACOS)
    return {**outcome, "unenforced": notes} if notes else outcome


def _run_forked(fn, args: tuple, kwargs: dict, limits: rlimits.ChildLimits,
                cpu_seconds: int, memory_mb: int, wall_seconds: float) -> dict:
    """`run_guarded` in a forked child under `limits`. The other numbers are for
    the clock and the messages."""
    read_fd, write_fd = os.pipe()
    with FORK_LOCK:
        pid = os.fork()
        if pid == 0:
            os.close(read_fd)
            _child(write_fd, fn, args, kwargs, limits)
            # unreachable: _child always _exits

    os.close(write_fd)
    chunks: list[bytes] = []
    total = 0
    timed_out = False
    deadline = _monotonic() + wall_seconds
    try:
        while True:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                timed_out = True
                break
            ready, _, _ = select.select([read_fd], [], [], remaining)
            if not ready:
                timed_out = True
                break
            chunk = os.read(read_fd, 65536)
            if not chunk:
                break  # child closed the pipe: it is done
            total += len(chunk)
            if total > _MAX_PAYLOAD_BYTES:
                timed_out = False
                chunks.append(chunk)
                break
            chunks.append(chunk)
    finally:
        os.close(read_fd)
        if timed_out:
            # SIGKILL, not SIGTERM. The child may be inside a C loop in SymPy
            # with no opportunity to handle a catchable signal.
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                # Child may have already terminated before SIGKILL arrived.
                pass
        _reap(pid)

    # The three failures below are the PARENT's own diagnosis, not the child's.
    # Each one knows exactly what happened, so each names its code here rather
    # than leaving `ensure_code` to guess it back out of the sentence. A code
    # chosen where the failure is detected is the strong claim; one recovered
    # from prose is the weak one, and these are not cases where we have to
    # settle for the weak one.
    if timed_out:
        return errors.error_result(
            errors.TIMEOUT,
            f"expression exceeded the {wall_seconds}s evaluation limit and was killed")
    raw = b"".join(chunks)
    if not raw:
        # The child died without answering: RLIMIT_CPU (SIGXCPU) and the kernel
        # OOM killer both land here. Distinguishable from a timeout, which is
        # the parent's doing, and worth saying so rather than reporting a
        # generic failure.
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            "expression was terminated by a resource limit "
            f"(CPU {cpu_seconds}s / memory {memory_mb}MB) before producing a result")
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return errors.error_result(
            errors.INTERNAL, "the guarded evaluation returned no usable result")


def _reap(pid: int) -> None:
    """Wait for `pid`, without letting a stuck child block the caller forever."""
    for _ in range(100):
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if done:
            return
        _sleep(0.01)
    # Still alive after a second: it ignored the kill or is unkillable. Reaping
    # is abandoned rather than blocking the server; the process is already
    # SIGKILLed and init will collect it.
    try:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, os.WNOHANG)
    except OSError:
        # Child already exited or was reaped concurrently.
        pass


def guarded_call(fn, *args, **kwargs) -> dict:
    """Run a tool function under the bound and hand back its own result dict.

    Every symbolic tool in this project returns `{"ok": ..., ...}`, so the
    unwrapping is identical for all of them and lives here rather than being
    written out at each call site — six copies of this would be six chances to
    drop the `unenforced` passthrough, which is the part a caller cannot
    reconstruct.
    """
    outcome = run_guarded(fn, *args, **kwargs)
    if outcome.get("ok"):
        result = outcome["value"]
    else:
        # Carry the failure through whole. This used to rebuild a bare
        # `{"ok": False, "error": ...}`, which DISCARDED the `code` the child's
        # `errors.classify()` had chosen at the raise site — and `ensure_code`
        # at the server boundary then re-derived one from the message text and
        # stamped it `code_inferred: True`. Two things were wrong with that.
        #
        # It downgraded every guarded failure's provenance from "chosen where it
        # was raised" to "guessed from prose", which is the exact distinction
        # errors.py exists to preserve and which check_claims counts.
        #
        # And for one code in six it did not round-trip at all. Measured across
        # the taxonomy: FileNotFoundError classifies as `runtime_unavailable`
        # (the language is not installed — remedy: install it), while its
        # message "ghc" matches no hint and falls through to `internal` (remedy:
        # report a bug). A caller was told to file an issue about a missing
        # compiler. Wrong in the actionable direction, which is the failure mode
        # errors.py's own comments call out.
        # An explicit allowlist, not "everything except unenforced". The
        # blocklist form was the first fix and a cross-vendor review flagged it:
        # no current producer in run_guarded returns a `value` on the failure
        # path, so nothing leaks today, but the shape of the code invited one.
        # A future `{"ok": False, "value": ...}` — or a child payload shaped by
        # something other than error_result — would have been forwarded whole
        # into a tool result. Naming the four fields that belong to the error
        # contract costs nothing and cannot acquire a fifth by accident.
        result = {k: outcome[k] for k in _CARRIED_ON_FAILURE if k in outcome}
        result["ok"] = False
        result.setdefault("error", "evaluation failed")
    if outcome.get("unenforced"):
        # The platform could not apply the bound. Merged rather than replacing
        # any `unenforced` the tool itself reported.
        existing = list(result.get("unenforced") or [])
        result = {**result, "unenforced": existing + list(outcome["unenforced"])}
    return result
