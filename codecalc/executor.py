"""Sandboxed multi-language executor.

Primary backend: the Rust `codecalc-exec` binary (memory-safe, no eval in the
host, rlimits + timeout + process-group kill in the sandbox). Falls back to a
pure-Python implementation when the binary isn't built yet.

Binary selection is architecture-aware so the right artifact is picked on both
arm64 and x86_64 hosts (including the static musl builds for older machines).

Set `CODECALC_REQUIRE_NATIVE=1` to turn that fallback into a startup failure
instead of a silent downgrade. The check runs once, at IMPORT time: this
module resolves the binary at module scope (`_rust = _rust_binary()` below),
so the earliest point a missing/unusable binary can be known is also the
earliest point to refuse — which, since `codecalc/server.py` imports this
module before calling `mcp.run()`, makes "at import" and "at server start"
the same moment for the MCP server, without a second check living in
server.py. A raised `RuntimeError` names the variable and what was missing
rather than leaving an operator to notice later that `no_net` was never
enforced.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import errno
import json
import math
import os
import platform
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

from . import capabilities, contract, errors, registry, rlimits

#: POSIX-only stdlib. `resource` does not exist on Windows at all, so importing
#: it unconditionally made `import codecalc` fail there before any code ran.
IS_WINDOWS = os.name == "nt"
if not IS_WINDOWS:
    import resource
else:  # pragma: no cover - exercised on the Windows CI runner
    resource = None

MAX_OUTPUT_BYTES = 64 * 1024
AS_LIMIT_BYTES = 2048 * 1024**3      # 2 TiB VA — V8/JVM/tcmalloc reserve huge VA
FSIZE_LIMIT_BYTES = 256 * 1024**2    # 256 MiB output files
NFILE_LIMIT = 256
# ── fork-bomb guard ─────────────────────────────────────────────────────────
# RLIMIT_NPROC is not a per-sandbox limit: the kernel compares it against the
# real uid's TOTAL task count, machine-wide, and it counts THREADS. Any fixed
# constant is therefore a bet on how busy the rest of the box is, and this one
# lost — 1024 was picked from a process count of ~120 while the kernel was
# counting 1009 tasks, leaving ~15 threads of headroom and killing every
# runtime with a thread pool. Measured per execution instead; see
# executor/src/main.rs for the full note. scripts/check_parity.py gates that
# the two backends keep the same env vars and defaults.
DEFAULT_PROCESS_HEADROOM = 512
FALLBACK_NPROC_LIMIT = 4096
MAX_PROCESSES_ENV = "CODECALC_MAX_PROCESSES"
PROCESS_HEADROOM_ENV = "CODECALC_PROCESS_HEADROOM"
CPU_GRACE_SECONDS = 8

#: Fail-closed switch: refuse to start on the weaker Python fallback rather
#: than silently downgrade. See _require_native_or_die() below.
REQUIRE_NATIVE_ENV = "CODECALC_REQUIRE_NATIVE"


def _binary_candidates() -> list[str]:
    """Ordered candidate paths for the Rust executor, arch-aware."""
    machine = platform.machine().lower()
    exe_name = "codecalc-exec.exe" if os.name == "nt" else "codecalc-exec"
    # Two roots, package-local FIRST.
    #
    # An installed wheel puts the executor at `<site-packages>/codecalc/bin/`,
    # inside the namespace this distribution owns. It used to land at
    # `<site-packages>/bin/` — a top-level directory shared with every other
    # distribution in the environment, which is nobody's to own and which two
    # packages could each believe they installed. Playwright and Zig both ship
    # their bundled binaries inside their own package directory for the same
    # reason. See issue #59.
    #
    # A source checkout keeps built binaries at `<repo>/bin/`, which is where
    # README's build instructions, .gitignore and CI all put them, so that root
    # stays supported rather than being migrated in the same change. The two
    # never both exist in practice: a checkout has no `codecalc/bin/`, and an
    # installed package has no repo above it. Package-local is checked first so
    # that if they ever DID coexist, the installed artifact wins over whatever
    # happens to be lying in a working copy.
    pkg = Path(__file__).resolve().parent
    roots = [pkg / "bin", pkg.parent / "bin"]
    if machine in ("x86_64", "amd64"):
        names = [exe_name, "codecalc-exec-x86_64-musl"]
    elif machine in ("aarch64", "arm64"):
        names = [exe_name, "codecalc-exec-native-aarch64", "codecalc-exec-aarch64-musl"]
    else:
        names = [exe_name]
    return [str(root / n) for root in roots for n in names]


def _usable_binary(path: str) -> bool:
    """`os.access` FIRST: it answers False for a path inside a folder this user
    may not read, where `Path.is_file` RAISES before Python 3.14. This runs at
    import, so that took doctor down with it."""
    return os.access(path, os.X_OK) and Path(path).is_file()


def _rust_binary() -> str | None:
    env = os.environ.get("CODECALC_EXEC_BIN")
    if env and _usable_binary(env):
        return env
    return next(filter(_usable_binary, _binary_candidates()), None)


# ── Python fallback (used only when the Rust binary is absent) ─────────────
# preexec_fn (rlimits) is not thread-safe; serialize fallback spawns.
_FALLBACK_SPAWN_LOCK = threading.Lock()

#: env allowlist for executed code. SECURITY: user code must NEVER inherit API
#: keys/tokens from the host env — only what a runtime needs to function.
#: Environment variables executed code is allowed to see. Everything else is
#: dropped — the CRITICAL-02 fix against secret leakage.
#:
#: The Windows names are here because their absence made Windows a second-class
#: platform rather than a secured one: a process started without SystemRoot
#: fails inside winsock and crypto initialisation, and `node` returned empty
#: output with ok=false through the sandbox on Windows while probing as
#: available. These are OS plumbing, not credentials — SystemRoot and windir
#: locate the OS itself, COMSPEC and PATHEXT are how Windows resolves a command
#: at all, and USERPROFILE/APPDATA are the Windows spelling of HOME, which this
#: list has always allowed.
#:
#: The list is shared by both platforms rather than branched: a name that does
#: not exist in the environment is simply not copied, so the Windows entries are
#: inert on POSIX and scripts/check_parity.py can keep comparing the two
#: backends as one set.
_ENV_ALLOWLIST = {
    "PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "PYTHONUNBUFFERED",
    "JAVA_HOME", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOMODCACHE",
    # Windows
    "SystemRoot", "SYSTEMROOT", "windir", "COMSPEC", "PATHEXT",
    "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
}


#: The allowlist as Windows spells it. `os.environ` UPPERCASES every key on nt —
#: CPython's os.py does `data[encodekey(key)] = value` with `encodekey = upper`
#: — so a membership test against the list above compares an upper-cased key to
#: a mixed-case entry and silently drops it.
#:
#: Measured against the real list: exactly one name was affected, `windir`, and
#: it is one of the two the comment above says were added because "node returned
#: empty output with ok=false through the sandbox on Windows". `SystemRoot`
#: survived only because `SYSTEMROOT` happens to be listed as well. So the fix
#: that made node work on Windows was half-applied on this backend, and the
#: Rust one has always passed both — `std::env::var` is case-insensitive on
#: Windows, because the OS itself is.
#:
#: Upper-cased ONLY on nt. On POSIX environment variables are genuinely
#: case-sensitive, and matching case-insensitively there would let a variable
#: named `path` through alongside `PATH` — a widening of a list that exists as
#: the CRITICAL-02 secret-leak boundary. The platform that is case-insensitive
#: gets case-insensitive matching; the platform that is not, does not.
_ENV_ALLOWLIST_NT = {k.upper() for k in _ENV_ALLOWLIST}


def _env(pythonpath: str | None = None, extra: dict[str, str] | None = None) -> dict:
    """The environment a sandboxed step runs with.

    `pythonpath`, when given, is always the workdir root, regardless of
    which directory the step's cwd actually is (mirrors main.rs's
    `run_step`'s own `pythonpath` parameter — see its doc comment for the
    full reasoning). In short: a python3 entry file used to live directly
    at the workdir root, so `sys.path[0]` (set by the interpreter to the
    directory containing the SCRIPT, independent of cwd) put a sibling
    module written via `session_write_file` on the import path for free.
    The entry file's runner-owned copy now lives inside
    `registry.RUN_SCRATCH_DIRNAME` instead, which holds nothing a caller
    ever wrote — silently breaking every such import. Setting `PYTHONPATH`
    to the workdir root restores the same resolution (Python appends
    `PYTHONPATH` entries to `sys.path` after `sys.path[0]`) without moving
    the runner's own copy back to a caller-visible path. `_execute_python`
    passes it on every step (compile and run, every language) rather than
    threading a python3-specific branch through the generic `_run_step`:
    no other language's runtime consults the variable, so it is inert
    everywhere it is not python3.

    Optional (default None, meaning "unset") because `_env()` has other
    callers with no such workdir to offer — `packages.py`'s installer
    subprocess, `doctor.py`'s runtime probe, `sessions._worker_env`'s
    persistent-worker spawn (which never runs a script FILE at all, so the
    `sys.path[0]` gap this parameter closes does not apply to it) — and
    none of them should gain a new environment variable they never asked
    for.

    `extra`, when given, is layered on top of everything else — the seam
    `_execute_python` uses for `NODE_OPTIONS`/`CODECALC_WORKDIR_ROOT` (see
    `NODE_SIBLING_SHIM_JS`), kept generic here rather than adding a second
    named parameter for every future language-specific env need.
    """
    if IS_WINDOWS:
        env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_ALLOWLIST_NT}
    else:
        env = {k: v for k, v in os.environ.items() if k in _ENV_ALLOWLIST}
    env["PATH"] = registry.search_path()
    env["PYTHONUNBUFFERED"] = "1"
    # Force UTF-8 stdio on Python subprocesses (Windows console code pages
    # otherwise crash on non-ASCII writes via UnicodeEncodeError; THE-1012).
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    if extra:
        env.update(extra)
    if IS_WINDOWS:
        env[registry.NO_CURRENT_FOLDER] = "1"
    return env


def current_uid_tasks() -> int | None:
    """Total tasks (THREADS, not processes) owned by this real uid, machine-wide
    — the number the kernel actually compares RLIMIT_NPROC against.

    Linux only. Returns None where it cannot be measured (Windows has no uid and
    no RLIMIT_NPROC; macOS has no cheap /proc equivalent), which the caller
    treats as "unknown" rather than zero.
    """
    proc = Path("/proc")
    if IS_WINDOWS or not proc.is_dir() or not hasattr(os, "getuid"):
        return None
    uid = os.getuid()
    total = 0
    seen_any = False
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # errors="replace", not strict. A task Name: may hold bytes that
            # are not valid UTF-8, and read_text() raises UnicodeDecodeError —
            # which is NOT an OSError, so a single such process aborted the
            # whole measurement and dropped the count to the fixed fallback.
            # Found by cross-vendor review while checking why the Rust and
            # Python walks had diverged; the Rust side reads bytes and decodes
            # lossily, so it counted the process the Python side choked on.
            status = (entry / "status").read_text(errors="replace")
        except OSError:
            continue  # exited between listing and reading
        this_uid = threads = None
        for line in status.splitlines():
            if line.startswith("Uid:"):
                parts = line.split()
                this_uid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            elif line.startswith("Threads:"):
                val = line.split()[-1]
                threads = int(val) if val.isdigit() else None
            if this_uid is not None and threads is not None:
                break
        if this_uid == uid:
            seen_any = True
            total += threads if threads is not None else 1
    # This process is itself a task owned by this uid, so a zero total means the
    # walk found nothing usable.
    return total if seen_any else None


def nproc_limit() -> int:
    """RLIMIT_NPROC for one execution: measured ambient tasks + headroom.

    CODECALC_MAX_PROCESSES pins an absolute value and skips the measurement.
    """
    override = os.environ.get(MAX_PROCESSES_ENV)
    if override and override.isdigit():
        return int(override)
    headroom_env = os.environ.get(PROCESS_HEADROOM_ENV)
    headroom = int(headroom_env) if headroom_env and headroom_env.isdigit() \
        else DEFAULT_PROCESS_HEADROOM
    tasks = current_uid_tasks()
    return tasks + headroom if tasks is not None else FALLBACK_NPROC_LIMIT


def _limits(timeout: float, max_memory_mb: int = 0, max_cpu: int = 0, *,
            builds: bool = False):
    """preexec_fn applying rlimits, or None where there are no rlimits to apply.
    Its `unenforced()` says afterwards what the program did not get.

    Windows has no setrlimit and no fork, so there is nothing to hook: the
    fallback executor there gets a wall-clock timeout and a process-tree kill
    and nothing else. The Rust executor is the one that carries real limits on
    Windows (a Job Object), which is why `backend()` matters more there.

    `builds` also takes out of the child's umask what it takes from the owner.
    """
    if IS_WINDOWS:
        return None

    # Measured in the PARENT, before fork: _apply runs after fork in the child
    # via preexec_fn, where walking /proc is not something to be doing.
    nproc = nproc_limit()

    # `timeout` is the budget left for this step, which can be fractional
    # (#353). RLIMIT_CPU takes whole seconds, and the grace stays on top so the
    # wall clock, not SIGXCPU, is what ends a program that merely spins.
    cpu = max_cpu if max_cpu > 0 else math.ceil(timeout) + CPU_GRACE_SECONDS
    mem = max_memory_mb * 1024 * 1024 if max_memory_mb > 0 else AS_LIMIT_BYTES

    return rlimits.ChildLimits(
        keep_owner_rights=builds, cpu_seconds=cpu, memory_bytes=mem, file_bytes=FSIZE_LIMIT_BYTES,
        open_files=NFILE_LIMIT, processes=nproc, core_bytes=0)


def session_worker_limits():
    """preexec_fn for a LONG-LIVED session worker, or None on Windows.

    Deliberately not `_limits()`: RLIMIT_CPU is CUMULATIVE, so a per-call
    ceiling applied to a worker that lives for hours would kill the session
    partway through an unrelated call. Wall-clock is enforced per call by
    `Worker.run`'s read deadline instead, and the worker is killed if it blows
    it.

    Everything that IS meaningful for a long-lived process is applied. It was
    applying none of them: measured, a worker session ran with RLIMIT_AS,
    RLIMIT_CPU and RLIMIT_FSIZE all unlimited and RLIMIT_NPROC at the system
    default of 95498, against 1559 on the sandboxed path. Passing `session_id=`
    to the same tool dropped every resource ceiling it documents.
    """
    if IS_WINDOWS:
        return None

    return rlimits.ChildLimits(
        memory_bytes=AS_LIMIT_BYTES, file_bytes=FSIZE_LIMIT_BYTES,
        open_files=NFILE_LIMIT, processes=nproc_limit(), core_bytes=0)


#: The umask the programs we run start with. A server that changes its own sets
#: this to the one it was started with (`server._keep_owner_rights`); -1 leaves
#: a program the one of this process.
program_umask = -1


def _popen_group(argv: list[str]) -> subprocess.Popen:
    """Spawn with the child at the head of its own process group/job.

    So a timeout can kill the child AND its descendants. Without this, killing
    the executor orphans every sandboxed process it started.
    """
    kwargs: dict = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, umask=program_umask, **kwargs)


def _flat(text: str) -> str:
    """`text` with every Windows path in it written one way, as `pathlib` does:
    one kind of slash, none doubled, and no `.` folder. `..` stays."""
    text = text.replace("/", "\\")
    while "\\\\" in text or "\\.\\" in text:
        text = text.replace("\\\\", "\\").replace("\\.\\", "\\")
    return text


def _same_case(text: str) -> str:
    """`text` for a comparison as Windows compares names: without regard to case,
    character by character, so a position in it is the same one in `text`. A
    character whose capital does not lead back to it stays as it is."""
    return "".join(up if len(up := c.upper()) == 1 and up.lower() == c else c for c in text)


def _without(text: str, folder: str) -> str:
    """`text` with `folder` (as `_flat` writes it) taken out of every path in it."""
    short = _flat(text)
    while (at := _same_case(short).find(_same_case(folder))) >= 0:
        short = short[:at] + short[at + len(folder):]
        text = short
    return text


def batch_command(argv: list[str], shell: str, cwd: str | None = None) -> str:
    """The command line that runs the batch file `argv[0]` through `shell` in
    `cwd`, or an OSError when it would not get what `argv` says.

    A path inside `cwd` is passed relative to it, also behind an option
    (`-I<cwd>/..`), so the name of the work folder does not matter. The binary's
    side is `batch_command_tail` in platform/mod.rs, with the reason for each switch.
    """
    inside = _flat(cwd + "\\") if cwd else ""
    if cwd and cwd.replace("/", "\\").startswith("\\\\"):
        # cmd.exe would go on in the Windows folder instead.
        raise OSError(errno.EINVAL, f"{argv[0]} is a batch file, and Windows cannot "
                                    f"start one in the network folder {cwd!r}")
    words = []
    for nr, word in enumerate(argv):
        if nr and inside:
            word = _without(word, inside)
        bad = registry.unsafe_for_batch(word)
        if bad:
            raise OSError(errno.EINVAL, f"{argv[0]} is a batch file, and Windows cannot "
                                        f"safely pass it {word!r}, which contains {bad!r}")
        slashes = len(word) - len(word.rstrip("\\"))
        words.append(f'"{word}{chr(92) * slashes}"')
    return f'"{shell}" /d /e:on /v:off /s /c "{" ".join(words)}"'


def _system_folder() -> str:
    """Windows' own folder of system programs, as Windows names it. What codecalc
    starts from there is named by its whole path."""
    import ctypes
    folder = ctypes.create_unicode_buffer(260)
    if not 0 < ctypes.windll.kernel32.GetSystemDirectoryW(folder, 260) < 260:
        raise OSError("the Windows system folder has no name")
    return folder.value


def startable(argv: list[str], cwd: str, env: dict) -> dict:
    """The arguments of subprocess that start `argv` in `cwd` with `env`."""
    if not IS_WINDOWS or not registry.is_batch_file(argv[0]):
        return {"args": argv, "cwd": cwd, "env": env}
    shell = _system_folder() + "\\cmd.exe"
    # COMSPEC: a batch file starts its own helpers through it (`for /f`).
    return {"args": batch_command(argv, shell, cwd), "executable": shell,
            "cwd": cwd, "env": {**env, "COMSPEC": shell}}


def has_exited(proc: subprocess.Popen, timeout: float | None = None) -> bool:
    """Whether the child has ended, waiting up to `timeout` seconds for that
    (None: however long it takes), WITHOUT collecting it.

    Collecting a child frees its number, which is also its group's. Once the
    group is empty the system may give that number to another process, so a
    group is signalled between this and `proc.wait()`, never after. Where the
    child cannot be watched, or something else collects it, `returncode` is set
    on return and what it left running has been ended here. On Windows the open
    handle keeps the number, so there it may be collected here.
    """
    if IS_WINDOWS or proc.returncode is not None:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return True
    try:
        if hasattr(select, "kqueue"):
            return _exit_seen_by_kqueue(proc.pid, timeout)
        if hasattr(os, "waitid"):
            return _exit_seen_by_waitid(proc.pid, timeout)
    except ChildProcessError:
        # The system collected it, as where SIGCHLD is ignored, or the program
        # that uses this package did.
        _kill_leftovers(proc.pid)
        proc.poll()  # notes that it is gone, so nothing signals the number later
        return True
    except OSError:
        pass  # no watch to be had, as on a Python that has neither
    # Collecting it is the only other way to know.
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    _kill_leftovers(proc.pid)
    return True


def _kill_leftovers(pgid: int) -> None:
    """SIGKILL what is left of a group whose first process is already collected.

    The system gives no process a number that a group still uses. So while no
    process has it, a group that does is the one the collected child left. One
    case remains: a host program that collects children itself, and a new group
    with this number whose own first process has ended too.
    """
    try:
        os.kill(pgid, 0)
    except ProcessLookupError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
    except PermissionError:
        pass  # somebody else's process has it by now


def _exit_seen_by_waitid(pid: int, timeout: float | None) -> bool:
    options = os.WEXITED | os.WNOWAIT
    if timeout is None:
        os.waitid(os.P_PID, pid, options)
        return True
    deadline, nap = time.monotonic() + timeout, 0.0005
    while os.waitid(os.P_PID, pid, options | os.WNOHANG) is None:
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        nap = min(nap * 2, left, 0.05)
        time.sleep(nap)
    return True


def _still_uncollected(pid: int) -> None:
    """kqueue says ESRCH both for a child that has ended and for a number that
    nobody has. Only the first answers signal 0."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        raise ChildProcessError(errno.ECHILD, os.strerror(errno.ECHILD)) from None


def _exit_seen_by_kqueue(pid: int, timeout: float | None) -> bool:
    """For macOS, where Python has no `os.waitid` before 3.13. Raises
    ChildProcessError, as `waitid` does, if the child was collected."""
    watch = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                          flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                          fflags=select.KQ_NOTE_EXIT)
    with contextlib.closing(select.kqueue()) as queue:
        try:
            events = queue.control([watch], 1, timeout)
        except ProcessLookupError:
            _still_uncollected(pid)
            return True
    for event in events:
        if event.flags & select.KQ_EV_ERROR and event.data == errno.ESRCH:
            _still_uncollected(pid)
        elif event.flags & select.KQ_EV_ERROR and event.data:
            raise OSError(event.data, os.strerror(event.data))
    return bool(events)


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the child AND anything it spawned.

    Leaves the child uncollected on POSIX, so that `_reap_group` may follow:
    the caller collects it. Does nothing there to one already collected.

    Killing only the direct child orphans its tree, which is how a "timed out"
    run leaves work running on the host. There is no portable primitive for
    this: POSIX has process groups, Windows has `taskkill /T`.
    """
    # SIGTERM first: the executor catches it and kills its child's process
    # GROUP, which is the only way to reach grandchildren (the child is a group
    # leader in a different group from ours, so our killpg cannot see them).
    # SIGKILL follows as the backstop, and PR_SET_PDEATHSIG covers the child
    # itself if we never get to send anything.
    if not IS_WINDOWS:
        ended = has_exited(proc, 0)
        if proc.returncode is not None:
            return
        try:
            if not ended:  # else what it left running gets SIGKILL at once
                os.killpg(proc.pid, signal.SIGTERM)
                if has_exited(proc, 3):
                    return
        except (ProcessLookupError, PermissionError, OSError):
            # Group may already have exited; fall through to unconditional SIGKILL below.
            pass
    if IS_WINDOWS:
        # /T kills the tree, /F forces it. Spawned with CREATE_NEW_PROCESS_GROUP
        # so the child is the root of its own tree rather than ours.
        try:
            subprocess.run([_system_folder() + "\\taskkill.exe", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            # Fall back to direct proc.kill() below if taskkill fails or times out.
            pass
        try:
            proc.kill()
        except Exception:
            # Process already terminated.
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # Nothing in the group to signal; the process itself is signalled below.
        pass
    try:
        # By its own pid as well. Not `proc.kill()`, which may collect it.
        os.kill(proc.pid, signal.SIGKILL)
    except OSError:
        # Process already terminated.
        pass


def _reap_group(proc: subprocess.Popen) -> None:
    """SIGKILL the child's whole process group/job, unconditionally.

    Called after the payload has already finished, on EVERY exit path —
    normal or timeout — so a descendant it left running does not
    outlive the run (#207: `subprocess.Popen(['sleep', '1000'])` then
    `sys.exit(0)` used to leave `sleep` alive with no clock on it at all,
    because `_kill_group` above was only ever reached from the timeout
    branch, never after a normal exit).

    `_kill_group` escalates from SIGTERM because it targets a still-RUNNING
    process it wants to shut down cleanly. By the time THIS runs there is
    nothing left to be graceful with — proc has already exited — so it goes
    straight to SIGKILL rather than reusing `_kill_group`'s TERM-then-wait
    dance, which ends as soon as proc has exited: a descendant that ignored
    SIGTERM would survive. After `_kill_group` (the timeout path) it is needed
    for the same reason, and harmless where nothing is left.

    `proc.pid` IS the process group id: `start_new_session=True` at spawn (or
    `CREATE_NEW_PROCESS_GROUP` on Windows) makes this child a new session/job
    leader, so pgid == pid by construction. The number is only ours until the
    leader is collected, so call this BEFORE `proc.wait()`, once `has_exited`
    says that it has ended. After it, this does nothing on POSIX.
    """
    if IS_WINDOWS:
        try:
            subprocess.run([_system_folder() + "\\taskkill.exe", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            # Tree reap after exit is best-effort; child already terminated.
            pass
        return
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # Nothing left in the group; macOS says so with PermissionError.
        pass


# ── identity-checked workdir deletion (mirrors executor/src/main.rs) ───────
#
# The Rust executor's cleanup guard used to key on how the pathname
# ORIGINATED — "we created it, so we may delete it". That is a claim about
# the past, and the executed program can invalidate it: it runs with the
# workdir as its cwd, so
#
#     os.rename(work, work + ".held")                 # move ours aside
#     os.rename("/tmp/something-i-want-gone", work)   # put a victim there
#
# leaves an unconditional rmtree(work) deleting a directory this process
# never made. Recording the identity at creation and re-checking it
# immediately before removal keys on what the path IS at the moment of the
# delete instead of on where it came from. This pair ports that guard to the
# three places the Python side deletes a workdir it created: the pure-Python
# fallback executor, execute_code_stream's --workdir, and session teardown.
def _dir_identity(path: str | Path) -> tuple[int, int] | None:
    """Identity (device, inode) of a directory, on platforms that have one.

    Attempted on EVERY platform, not just POSIX. The first version of this
    returned None on Windows outright, on the reasoning that Windows has no
    cheap stable (dev, ino) — and CI disproved it the only way that counts: the
    rename-swap regression ran on windows-latest and reported

        FAIL a directory swapped in by rename is NOT deleted (python fallback)
             -> C:\\Users\\...\\codecalc-r7oiykyq DELETED

    A guard that returns None on a platform, feeding a caller that treats None
    as "delete unconditionally", is not a recorded gap. It is the guard being
    inert exactly where nobody looks, while the README states the guarantee
    flatly.

    `os.stat` on Windows does populate st_ino (the NTFS file index) and st_dev
    (the volume serial number); the docs call st_ino "inode number or file
    index" for precisely this reason. Where a filesystem cannot supply an index
    it comes back as 0, which is not an identity and must not be compared as
    one — hence the explicit rejection below rather than trusting a zero.
    """
    try:
        # lstat, not stat: a symlink swapped into the path must not be
        # followed to the directory it points at.
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    if not st.st_ino:
        # 0 means the filesystem did not supply an index. Two different
        # directories would both compare equal on it, so returning it would
        # produce a check that always passes: the shape of defect this repo
        # keeps finding, in the one place where passing means deleting.
        return None
    return (st.st_dev, st.st_ino)


def _rmtree_checked(path: str | Path, created: tuple[int, int] | None) -> bool:
    """Delete a directory this process created, refusing if it is no longer
    the same directory that was created.

    Mirrors `remove_own_workdir` in executor/src/main.rs. `created` is the
    identity recorded at creation time.

    `created is None` means no identity could be obtained, and this REFUSES
    rather than deleting. That is the opposite of the first version, which
    deleted unconditionally in that case, and the reversal is deliberate: this
    is a delete path reached with executed code's cwd as its target, so
    "I could not verify" has to mean "I do not delete". Failing open here
    turns an unmeasurable filesystem into a silent loss of the guarantee the
    README states flatly.

    The cost is real and is stated rather than hidden: on a filesystem that
    supplies no file index, temp directories accumulate instead of being
    cleaned up. A visible leak is recoverable; deleting a directory someone
    renamed into place is not.

    Returns whether the directory was actually removed, so callers report the
    real outcome instead of an assumed one.
    """
    if created is None:
        print(f"codecalc: refusing to delete {path} — no directory identity "
              "was available on this filesystem, so ownership cannot be "
              "verified", file=sys.stderr)
        return False
    if _dir_identity(path) != created:
        print(f"codecalc: refusing to delete {path} — it is not the "
              "directory this run created", file=sys.stderr)
        return False
    shutil.rmtree(path, ignore_errors=True)
    # ignore_errors=True swallows EVERY removal failure, so `return True` after
    # it was a claim about what was attempted, not about what happened: an
    # unreadable descendant on POSIX, or an open handle on Windows, left the
    # directory in place while sessions.stop() reported `deleted: true`. That
    # is the same "reported success it had not earned" defect this function was
    # written to end, one layer down. Measured: returned True with the
    # directory still on disk. Ask the filesystem instead of assuming.
    # lexists, not exists: exists() FOLLOWS symlinks, so a dangling symlink
    # left at the path would report False — i.e. "successfully deleted" — for a
    # path that still has something on it. The whole point of this function is
    # that something else may have put a different object where our directory
    # was, so the absence check must not be the one that resolves it.
    removed = not os.path.lexists(path)
    if not removed:
        print(f"codecalc: could not fully delete {path}", file=sys.stderr)
    return removed


def _feed_stdin(proc: subprocess.Popen, data: bytes) -> None:
    """Write stdin and close it, in its own thread.

    So a large stdin payload can never block the caller: with the read side
    drained by _BoundedDrain threads running concurrently, the child is free
    to consume stdin while producing output, but nothing here assumes that —
    a write that blocks on a full pipe just blocks THIS thread, same as an
    unread stdout/stderr pipe blocking _BoundedDrain.drain would.
    """
    try:
        if data:
            proc.stdin.write(data)
    except (BrokenPipeError, OSError, ValueError):
        # Child exited or closed stdin early; close write end in finally.
        pass
    finally:
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            # Stream already closed on early exit.
            pass


class _Seen(NamedTuple):
    """How much a program printed. A stream's own count is exact, or None if it
    was not read to its end; `at_least` is what was read of both by then."""

    stdout: int | None
    stderr: int | None
    at_least: int


class _BoundedDrain:
    """Reads one pipe, in a background thread, into a buffer capped at
    cap+1 bytes — never more, regardless of how much the child writes.

    This is the fix for #25: `communicate()` reads a pipe to EOF before
    anything looks at how much came back, so max_output_kb was a truncation
    applied after the fact, not a ceiling — a child writing far more than the
    cap made THIS process allocate proportionally to total output before the
    result could even be classified OLE. Reading incrementally and refusing
    to retain past the cap bounds that allocation to the cap itself, and nothing is killed at the cap: the child runs on to its exit or its
    wall-clock timeout (owner decision 2026-10-27), as the Rust executor's
    capture does, so output printed after a flood is still produced.

    +1, not `cap`: `split_output_budget()` detects a cut by checking
    `len(bytes) > budget`, and retaining one byte
    past the cap keeps that check meaningful without keeping anywhere near
    the full output in memory.

    Keeps reading — and discarding anything past the cap — until EOF
    regardless of overflow, so an unread pipe can never deadlock the child.
    This is the same hazard sessions.py's _drain_stderr/_drain_stdout guard
    against for the long-lived REPL workers; a bounded buffer that stopped
    reading at the cap would reintroduce it here.
    """

    def __init__(self, stream, cap: int):
        self._stream = stream
        self._cap = cap
        self._retain = cap + 1
        self._buf = bytearray()
        self._seen = 0
        #: Why the drain stopped early, if it did. The except clause below used
        #: to be a bare `pass`, so a pipe that failed mid-read returned whatever
        #: had arrived so far and nobody was told — output that looks complete
        #: and is not. Same defect the Rust backend had in read_capture (#80),
        #: which is why both were fixed together: check_parity.py gates that the
        #: two backends do not diverge on behaviour like this.
        self.error: str | None = None

    def drain(self) -> None:
        try:
            while True:
                chunk = self._stream.read1(65536)  # `read` would wait for all 64 KiB
                if not chunk:
                    return
                self._seen += len(chunk)
                room = self._retain - len(self._buf)
                if room > 0:
                    self._buf.extend(chunk[:room])
                # Past the cap the chunk is counted and discarded. Nothing is
                # signalled: a flood alone never ends the run early.
        except (OSError, ValueError) as exc:
            # Recorded, not swallowed. A partial read is worse than an empty
            # one: it is indistinguishable from the program's real output.
            self.error = (f"{type(exc).__name__}: {exc} "
                          f"(after {self._seen} bytes)")

    def data(self) -> bytes:
        return bytes(self._buf)

    @property
    def read_so_far(self) -> int:
        """Bytes read by now, whether or not the pipe was read to its end."""
        return self._seen

    @property
    def seen(self) -> int | None:
        """Bytes read from the pipe, INCLUDING those discarded past the cap.

        Already tracked — the drain counts past the cap — and now
        exposed, because it is the only number in this process that answers
        "how much did the program print". `len(data())` cannot: the buffer stops
        at cap+1 by design, which is the whole point of this class.

        `None` when the drain failed part-way. `self._seen` is still an integer
        in that case and returning it would present a PREFIX as an exact total —
        and a failure before the first byte would report 0, which reads as
        "measured: the program printed nothing". That is the same
        could-not-measure/measured-zero conflation `output_error` and
        `peak_memory_kb` already exist to avoid in this file, so this one
        answers it the same way.
        """
        return None if self.error else self._seen


def _remaining_run_budget(deadline: float, now: float) -> float | None:
    """Seconds left before `deadline`, or None when nothing is left (#353).

    None, not 0.0, at the boundary: a phase that would start with no time to
    run must not start at all, and a caller testing `if budget:` must not read
    a zero as "no limit".
    """
    remaining = deadline - now
    return remaining if remaining > 0 else None


def _run_step(argv: list[str], cwd: str, timeout: float, stdin: str,
              max_memory_mb: int = 0, max_cpu: int = 0,
              max_output_bytes: int = MAX_OUTPUT_BYTES,
              pythonpath: str | None = None,
              extra_env: dict[str, str] | None = None,
              limit_notes: list[str] | None = None,
              builds: bool = False) -> tuple[int, bytes, bytes, bool, int]:
    """`limit_notes` gets what the limits of this step add to `unenforced`."""
    # `builds`: this is the compiler. The program it makes is started next, so
    # its files keep the owner's rights whatever the umask.
    # NOTE: preexec_fn is unsafe under threads (PLW1509) — this is the PYTHON
    # FALLBACK path only, used when the Rust binary is absent. It serializes
    # spawns with a lock to avoid concurrent fork+preexec races; the production
    # path (Rust executor) never uses preexec_fn.
    with _FALLBACK_SPAWN_LOCK:
        # Both rusage samples are taken INSIDE the lock. Taking the first one at
        # the call site meant another fallback thread could reap its child in
        # the window before this one read the end value, charging its CPU to
        # this run. Still not exact — RUSAGE_CHILDREN is process-global, so a
        # child reaped elsewhere in the host process during this window is
        # counted here too — which is why the docstring says approximate rather
        # than claiming a per-process measurement this path cannot make.
        cpu_before = _children_cpu_seconds()
        # Same platform split as _popen_group above, and for the same reason:
        # `start_new_session` is POSIX-only and is silently a no-op on
        # Windows (CPython's Windows _execute_child never reads it), so
        # without CREATE_NEW_PROCESS_GROUP here the payload was never
        # actually made the root of its own process tree there at all.
        limits = _limits(timeout, max_memory_mb, max_cpu, builds=builds)
        popen_kwargs: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "preexec_fn": limits,
        }
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(**startable(argv, cwd, _env(pythonpath, extra_env)),
                                umask=program_umask, **popen_kwargs)
        if limits is not None and limit_notes is not None:
            # `_unmeasured` has the macOS note for a ceiling the caller asked for.
            said = {rlimits.MEMORY_NOT_ENFORCED_ON_MACOS} if max_memory_mb > 0 else set()
            limit_notes += [n for n in limits.unenforced() if n not in said.union(limit_notes)]
        out_reader = _BoundedDrain(proc.stdout, max_output_bytes)
        err_reader = _BoundedDrain(proc.stderr, max_output_bytes)
        # The two drain threads are held separately as well as in `threads`.
        # Whether a stream's byte count is trustworthy depends on THAT stream's
        # reader having finished, and nothing else: the first version of this
        # check tested every thread in the list, so a stdin feeder still blocked
        # on a child that had stopped reading would have nulled both counts
        # while both drains had run cleanly to EOF.
        threads = [
            threading.Thread(target=_feed_stdin, args=(proc, stdin.encode()), daemon=True),
            threading.Thread(target=out_reader.drain, daemon=True),
            threading.Thread(target=err_reader.drain, daemon=True),
        ]
        # A thread blocks on the child and this one waits for the thread, so the
        # end of the run is noticed when it happens. This was a 20 ms polling
        # loop, which rounded every short run up to the next tick, and
        # `proc.wait(timeout=...)` is itself a polling loop on POSIX before
        # Python 3.15. The only kill here is still the wall-clock timeout.
        # It does not collect the child: the group is signalled first, below.
        waiter = threading.Thread(target=has_exited, args=(proc,), daemon=True)
        try:
            for t in (*threads, waiter):
                t.start()
        except BaseException:
            # "can't start new thread": the program is already running, and with
            # this frame gone nothing would hold its clock or drain its pipes.
            _kill_group(proc)
            _reap_group(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # Killed but not gone yet; the caller is not kept waiting.
                pass
            raise
        waiter.join(min(timeout, threading.TIMEOUT_MAX))
        timed_out = waiter.is_alive()
        if timed_out:
            _kill_group(proc)
            # Bounded: if it is killed but not gone yet, the caller is not kept
            # waiting.
            waiter.join(timeout=5)

        # #207: reap the whole group here, unconditionally, covering the
        # NORMAL-exit case the timeout above never touches: a payload that
        # just backgrounds a child and returns 0 ends the wait at once.
        #
        # Placed BEFORE the thread joins below, not after: a descendant that
        # does not redirect its own stdout/stderr inherits proc's pipe fds
        # (that is what subprocess.Popen does by default), so a drain thread's
        # blocking BufferedReader.read() cannot see EOF — and therefore cannot
        # return the bytes it already buffered — until that descendant exits
        # on its own or this SIGKILL closes its fd. Measured before this fix:
        # a payload that backgrounded a 30s sleep and returned instantly took
        # ~10s end to end (two drain threads each hitting their own 5s join
        # cap in turn) and reported completely EMPTY stdout despite having
        # printed something, because the buffered read that would have
        # returned it was still blocked when the 5s cap gave up on it.
        _reap_group(proc)
        # Only now is it collected, which ends our claim to its number.
        try:
            proc.wait(timeout=5 if timed_out else None)
        except subprocess.TimeoutExpired:
            # Killed but not gone yet; the caller is not kept waiting.
            pass

        # After a timeout the output is dropped and only its size is reported,
        # so the caller waits less for it: 2 seconds in all.
        join_deadline = time.monotonic() + 2
        for t in threads:
            t.join(timeout=max(0.0, join_deadline - time.monotonic()) if timed_out else 5)
        # A drain thread that did not finish is still reading, so its running
        # total is a sample of a moving number rather than a measurement. The
        # join has always had a bound; what is new is checking it, because the
        # byte counts are the first thing to be REPORTED from
        # these threads rather than merely collected. `_seen` would look like an
        # exact figure and be a snapshot of an unfinished read.
        _out_thread, _err_thread = threads[1], threads[2]
        cpu_ms = _children_cpu_ms_since(cpu_before)

        def _seen_of(reader, thread) -> int | None:
            return None if thread.is_alive() else reader.seen
        seen = _Seen(_seen_of(out_reader, _out_thread), _seen_of(err_reader, _err_thread),
                     out_reader.read_so_far + err_reader.read_so_far)
        if timed_out:
            # The byte counts are still REAL here, and are the drains' own
            # totals rather than zero: a program killed at the wall clock had
            # usually printed something first, and discarding that count would
            # make a timeout look like a silent program. `data()` is dropped on
            # this path — the stderr below is ours — but what the child produced
            # was still measured.
            return (-1, b"", b"<killed: exceeded wall-clock timeout>", True, cpu_ms, None,
                    seen)
        # The drains' failures ride out with their data. Same reasoning as the
        # Rust backend's read_capture (#80): output that could not be fully read
        # is indistinguishable from output that was simply short, so the caller
        # has to be told which stream and why.
        drain_error = None
        parts = [f"{stream}: {r.error}"
                 for stream, r in (("stdout", out_reader), ("stderr", err_reader))
                 if r.error]
        if parts:
            drain_error = "; ".join(parts)
        return (proc.returncode, out_reader.data(), err_reader.data(), False, cpu_ms,
                drain_error, seen)


#: Appended, outside the budget, to each stream the cap cut. The Rust executor
#: spells its marker "\n...[truncated]" (three dots); the Python backends use
#: this one. Both spellings are documented in the README and the contract.
TRUNCATION_MARKER = "\n…[truncated]"


def _cut_utf8(data: bytes, keep: int) -> int:
    """Length of the longest prefix of `data`, at most `keep` bytes, that does
    not end inside a multibyte UTF-8 character. A character is at most four
    bytes, so the back-off is at most three bytes. Bytes that are not UTF-8 are
    kept as they are; the back-off only moves the cut, it never drops bytes."""
    if keep >= len(data):
        return len(data)
    cut = keep
    while cut > 0 and keep - cut < 3 and 0x80 <= data[cut] <= 0xBF:
        cut -= 1
    return cut


def split_output_budget(cap: int, out: bytes, err: bytes) -> tuple[bytes, bytes, bool]:
    """Apply ONE combined stdout+stderr budget of `cap` bytes to two streams.

    Truncated iff `len(out) + len(err) > cap`; exactly `cap` is not. When it is,
    each stream is guaranteed min(its own length, cap // 2) bytes, and whatever
    one stream leaves unused goes to the other, so a stdout flood cannot push a
    short stderr traceback out of the result. A cut lands on a UTF-8 character
    boundary, which can leave a stream up to three bytes under its share. A
    stream that was cut gets TRUNCATION_MARKER after its budget, not inside it,
    so the kept bytes total at most `cap` plus one marker per cut stream.

    Pure: the answer depends only on the arguments, never on thread timing. The
    fallback calls it once, after both drains have finished. Its inputs may be
    the drains' capped buffers rather than the full streams: a buffer is cut
    only when the stream is over its share, and that is the same test it gets
    on the full stream.
    """
    if len(out) + len(err) <= cap:
        return out, err, False
    out_keep = min(len(out), cap // 2)
    err_keep = min(len(err), cap // 2)
    spare = cap - out_keep - err_keep
    grow = min(spare, len(out) - out_keep)
    out_keep += grow
    spare -= grow
    err_keep += min(spare, len(err) - err_keep)
    marker = TRUNCATION_MARKER.encode()

    def _keep(data: bytes, budget: int) -> bytes:
        if len(data) <= budget:
            return data
        return data[:_cut_utf8(data, budget)] + marker

    return _keep(out, out_keep), _keep(err, err_keep), True


def _capped_streams(cap: int, out: bytes, err: bytes) -> tuple[str, str, bool]:
    """split_output_budget, decoded for a result dict. Every fallback path that
    reports captured output goes through this, so none can apply the cap a
    different way."""
    kept_out, kept_err, truncated = split_output_budget(cap, out, err)
    return (kept_out.decode(errors="replace"), kept_err.decode(errors="replace"),
            truncated)


def _over_cap(cap: int, seen: _Seen) -> bool:
    """Whether the two streams together are known to be over the combined cap."""
    return seen.at_least > cap


def _fallback_verdict(rc: int, timed_out: bool, truncated: bool) -> str:
    """Same classification the Rust executor applies, in the same order.

    MLE is deliberately absent: the Rust path infers it from a signal plus an
    RSS reading near the cap, and this path has neither, so claiming it would be
    a guess. An OOM here lands in RTE, which is at least true.
    """
    if timed_out:
        return "TLE"
    if truncated:
        return "OLE"
    if rc != 0:
        return "RTE"
    return "OK"


#: Sandbox features the pure-Python fallback cannot provide, reported rather
#: than left for a caller to discover. `--no-net` needs the native (Rust)
#: executor to be present at all — it enforces the block via a seccomp-bpf
#: filter where the Linux kernel supports it, or the LD_PRELOAD/dyld symbol
#: shim otherwise (macOS, or a Linux kernel without seccomp) — and peak
#: RSS needs per-child rusage this path has no way to attribute.
_FALLBACK_UNMEASURED: list[str] = [
    "peak_memory_kb: ru_maxrss is a high-water mark and cannot be attributed to one run",
]

#: `no_net` disclosure on the fallback path, where there is no native executor
#: at all to apply either of its two mechanisms. A module-level constant
#: (rather than a literal at each of the three call sites) so the three
#: cannot drift from each other the way a copy-pasted string would.
#:
#: "seccomp where the Linux kernel supports it" — NOT "seccomp on Linux" —
#: because a Linux kernel that refuses a seccomp filter mode also falls back
#: to the symbol shim (executor/src/platform/unix.rs's `seccomp::available()`
#: gate); an earlier version of this string said "seccomp on Linux, a symbol
#: shim elsewhere", which read as if every Linux run got seccomp. Caught by
#: cross-vendor review.
_NO_NET_NATIVE_MISSING = (
    "no_net: needs the native executor (seccomp where the Linux kernel "
    "supports it, a symbol shim otherwise)"
)

#: Full best-effort disclosure for `no_net` on the SHIM path — the bypassable
#: LD_PRELOAD/dyld symbol interposition (macOS, or a Linux kernel without
#: seccomp). The Rust binary flags that path with a terse `no_net_best_effort_shim`
#: marker, expanded into this sentence by the sender below. When a seccomp-bpf
#: filter enforces `no_net` in the kernel (Linux), the binary emits NO
#: no_net marker and this disclosure is correctly ABSENT — the guarantee is real.
#: Verified live (E-1): with only the shim loaded, `socket.socket(AF_INET)` gets
#: EACCES but `ctypes.CDLL(find_library("c")).socket(2, 1, 0)` returns a working
#: fd — a raw symbol lookup the shim never sees, and exactly what the seccomp
#: filter now closes at the syscall boundary.
_NO_NET_BEST_EFFORT = (
    "no_net: best-effort LD_PRELOAD/dyld symbol shim — a dynamically-linked "
    "ctypes/dlsym or raw-syscall network call bypasses it, and on macOS a "
    "SIP-protected or hardened interpreter drops the DYLD insert entirely so "
    "even an ordinary socket is unblocked; use the strict (gVisor) backend, or "
    "run on a Linux kernel with seccomp, for a real egress block"
)

#: RLIMIT_NPROC does not bind a process whose EFFECTIVE uid is 0. The kernel
#: exempts privileged processes, so as root the ceiling is computed, set, and
#: has no effect — while the result said nothing about it, which reads as "the
#: process ceiling was applied".
#:
#: Running the server as root is a deployment error and the kernel behaviour is
#: documented, so this is not a sandbox escape. It is a reporting-fidelity
#: defect, and SECURITY.md puts "anything that makes the server report a
#: guarantee it did not apply" in scope. Reported rather than fixed, because
#: the fix for running as root is to not run as root.
_UID0_PROCESS_CEILING = (
    "max_processes: RLIMIT_NPROC does not bind a process running as uid 0"
)


#: Ceilings the fallback CANNOT apply on a given platform. `_limits()` has
#: always said so in its own docstring — "the fallback executor there gets a
#: wall-clock timeout and a process-tree kill and nothing else" — but the
#: RESULT never did, so a Windows caller asking for a 64MB ceiling got a
#: successful run that allocated 400MB and an empty `unenforced`. The code knew
#: and the output did not, which is the exact class SECURITY.md puts in scope.
#:
#: macOS is the subtler one: setrlimit(RLIMIT_AS) SUCCEEDS there and is then
#: ignored, so nothing raises and the ceiling looks applied. The Rust backend
#: has carried `memory_limit_not_enforced_on_macos` for this reason; the
#: fallback never did.
_NO_RLIMITS_AT_ALL = "the Python fallback applies no {} ceiling on Windows"
_MACOS_AS_IGNORED = (
    "max_memory_mb: setrlimit(RLIMIT_AS) is accepted and then ignored on macOS")

STRICT_PROFILE_NOT_REQUESTED = "strict_profile_not_requested"


def _strict_profile_requested() -> bool:
    """Whether a strict OS-level isolation profile is active locally."""
    return IS_WINDOWS and _appcontainer_flag()


def _appcontainer_flag() -> bool:
    """The setting, read as the binary reads it: `1`, or `true` in any case."""
    return os.environ.get("CODECALC_WIN_APPCONTAINER", "").lower() in {"1", "true"}


def _ensure_strict_profile_disclosure(result: dict) -> dict:
    """Append `strict_profile_not_requested` on non-strict local envelopes."""
    if not _strict_profile_requested() and "verdict" in result:
        unenforced = result.get("unenforced")
        if not isinstance(unenforced, list):
            unenforced = []
            result["unenforced"] = unenforced
        if STRICT_PROFILE_NOT_REQUESTED not in unenforced:
            unenforced.append(STRICT_PROFILE_NOT_REQUESTED)
    return result


def _unmeasured(max_memory_mb: int = 0, max_cpu: int = 0) -> list[str]:
    """`unenforced` entries for the pure-Python fallback, for THIS process.

    Computed per call rather than at import: the euid check is one syscall, a
    module-level constant would be wrong for anything that drops privileges
    after import, and the ceilings depend on what this particular call asked
    for.

    A ceiling is only disclaimed when it was REQUESTED, in the same way `no_net`
    is. Naming a limit the caller never asked for would put permanent noise in
    every result, and a field that always says something is a field callers
    stop reading.
    """
    out = list(_FALLBACK_UNMEASURED)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        out.append(_UID0_PROCESS_CEILING)

    if IS_WINDOWS:
        # No setrlimit and no fork, so there is no hook to apply anything
        # through. The process ceiling is unconditional because the fork-bomb
        # guard is always meant to be on — the caller never asks for it, which
        # is precisely why its absence has to be stated.
        out.append("max_processes: " + _NO_RLIMITS_AT_ALL.format("process"))
        if max_memory_mb > 0:
            out.append("max_memory_mb: " + _NO_RLIMITS_AT_ALL.format("memory"))
        if max_cpu > 0:
            out.append("max_cpu: " + _NO_RLIMITS_AT_ALL.format("CPU"))
    elif sys.platform == "darwin" and max_memory_mb > 0:
        out.append(_MACOS_AS_IGNORED)
    out.append(STRICT_PROFILE_NOT_REQUESTED)
    return out


def _fallback_compile_failure(name: str, *, stdout: str, stderr: str,
                              exit_code: int | None, timed_out: bool,
                              truncated: bool, elapsed_ms: int, workdir: str,
                              output_error: str | None, no_net: bool,
                              max_memory_mb: int, max_cpu: int,
                              limit_notes: list[str], seen: _Seen) -> dict:
    """A failed compile, in the SAME shape as every other result.

    The run path already carries the note explaining why this matters — it once
    omitted verdict, cpu_ms, peak_memory_kb, output_truncated, unenforced,
    total_ms, compile_ms and platform, and "CI never noticed because
    contract_check only exercises the binary". The COMPILE path was left with
    exactly that defect, and survived for the same reason plus one more:
    `scripts/check_parity.py` diffs the two backends' key sets using
    `python3` — an INTERPRETED language — so no comparison this repo makes ever
    compiles anything, and the compile branch of the fallback was never held
    against the Rust one at all.

    Measured before this: an invalid C program on the fallback returned 9 keys
    where the native executor returns 19. A caller switching on `verdict` got
    KeyError on one backend and "RTE" on the other, for the same source.

    The Rust compile-failure return carries its own comment saying its key set
    must match its success return; this is that rule applied on the side that
    had no gate to enforce it.
    """
    return {"ok": False, "language": name, "phase": "compile",
            "stdout": stdout, "stderr": stderr, "exit_code": exit_code,
            "duration_ms": elapsed_ms, "workdir": workdir,
            "compile_ms": elapsed_ms,
            "total_ms": elapsed_ms,
            "timed_out": timed_out,
            "output_truncated": truncated,
            "verdict": _fallback_verdict(exit_code if exit_code is not None else -1,
                                         timed_out, truncated),
            # Not measured on this path rather than measured as zero. _run_step
            # returns cpu_ms for the RUN step; the compile step's is not
            # attributed, and 0 would read as "the compiler used no CPU".
            "cpu_ms": 0,
            "peak_memory_kb": None,
            "platform": sys.platform,
            "unenforced": ([_NO_NET_NATIVE_MISSING] if no_net else []) +
                          _unmeasured(max_memory_mb, max_cpu) + limit_notes,
            "output_error": output_error,
            "stdout_bytes": seen[0],
            "stderr_bytes": seen[1],
            "backend": "python"}


def _fallback_budget_exhausted(name: str, *, compile_ms: int, total_ms: int,
                               workdir: str, no_net: bool,
                               max_memory_mb: int, max_cpu: int,
                               limit_notes: list[str]) -> dict:
    """Compile finished with no wall-clock budget left, so run never started.

    The same shape as the Rust executor's own return for this case (main.rs
    ~1712-1767): phase "run", a timeout, and null exit code and byte counts,
    because nothing was run to measure. duration_ms is 0 for the same reason.
    """
    return {"ok": False, "language": name, "phase": "run",
            "stdout": "", "stderr": "<killed: exceeded wall-clock timeout>",
            "exit_code": None, "duration_ms": 0, "workdir": workdir,
            "compile_ms": compile_ms, "total_ms": total_ms,
            "timed_out": True, "output_truncated": False,
            "verdict": "TLE", "cpu_ms": 0, "peak_memory_kb": None,
            "platform": sys.platform,
            "unenforced": ([_NO_NET_NATIVE_MISSING] if no_net else []) +
                          _unmeasured(max_memory_mb, max_cpu) + limit_notes,
            "output_error": None,
            "stdout_bytes": None, "stderr_bytes": None,
            "backend": "python"}


#: `error` when codecalc fails to set up a run's own input and output. Kept equal
#: to main.rs's `runner_error`, and worded to match none of errors.py's message
#: hints, so it classifies as `internal`. The reason is in `stderr`: "Too many
#: open files" would match one and tell the caller to raise a ceiling.
_RUNNER_IO_ERROR = ("codecalc could not set up its own I/O for the {phase} phase; "
                    "stderr has the reason")


def _runtime_unavailable_result(name: str, phase: str, argv: list[str], exc: OSError,
                                workdir: str, started: float, no_net: bool) -> dict:
    """The documented result shape for a runtime/compiler that failed to spawn.

    The Rust executor never needs this: `Command::spawn()` failing there flows
    through the SAME StepResult -> JSON envelope as any other outcome, so a
    missing binary still comes back with the full shape a caller can inspect.
    This path did not have that for free — `subprocess.Popen` raising OSError
    (FileNotFoundError for a missing executable, PermissionError for one that
    is not executable) went uncaught and escaped `execute()` entirely, so
    asking the fallback for an uninstalled runtime raised an exception instead
    of returning a result. Same keys as the run-phase success path (see the
    comment there): a caller switching on `verdict` or reading `platform`
    should not need a different code path for this failure than for any other.
    """
    missing = argv[0] if argv else "?"
    detail = f"runtime unavailable for the {phase} phase of {name!r}: {missing!r} ({exc})"
    error = detail
    if exc.errno in (errno.EMFILE, errno.ENFILE):
        # Popen could not open its pipes, so the runtime was never looked at.
        detail = f"cannot create I/O pipes: {exc}"
        error = _RUNNER_IO_ERROR.format(phase=phase)
    return _not_started_result(name, phase, detail, error, workdir, started, no_net)


def _stdin_not_stored_result(language: str, exc: OSError, workdir: str | None,
                             started: float) -> dict:
    """The native backend reads stdin from a file, and that file could not be
    written: a full disk, no free descriptor. Nothing was started."""
    name = registry.canonical(language) or language
    result = _not_started_result(
        name, "run", f"cannot store stdin: {exc}", _RUNNER_IO_ERROR.format(phase="run"),
        workdir or "", started, no_net=False)
    result["backend"] = "rust"
    result["unenforced"] = []  # what it names is the fallback's, which is not used here
    return result


def _not_started_result(name: str, phase: str, detail: str, error: str,
                        workdir: str, started: float, no_net: bool) -> dict:
    """The full result shape for a run in which no program was started."""
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {
        "ok": False, "language": name, "phase": phase,
        "stdout": "", "stderr": detail, "exit_code": None,
        "duration_ms": elapsed_ms, "workdir": workdir,
        "compile_ms": elapsed_ms if phase == "compile" else 0,
        "total_ms": elapsed_ms,
        "timed_out": False,
        "output_truncated": False,
        # None, not "no problem": no stream was ever opened, so there is
        # nothing to report a read failure ABOUT — the same reasoning as
        # `stdout_bytes`/`stderr_bytes` below, and a gap this function had
        # even before this fix (ENVELOPE_KEYS has required this since #120;
        # nothing had run both this path and the parity check together to
        # notice it was missing).
        "output_error": None,
        "verdict": "RTE",
        "cpu_ms": 0,
        "peak_memory_kb": None,
        "platform": sys.platform,
        # No ceilings are named here: nothing spawned, so there is nothing
        # that could have been enforced or not. Disclaiming a limit for a run
        # that never happened is noise, not honesty.
        "unenforced": ([_NO_NET_NATIVE_MISSING] if no_net else []) + _unmeasured(),
        # None, not 0, for the same reason as `peak_memory_kb` above and the
        # Rust backend's spawn-failure return: nothing ran, so there is no
        # program output to have counted, and the `stderr` here is OUR sentence
        # rather than the child's. Zero would be a measurement of something that
        # never happened.
        "stdout_bytes": None,
        "stderr_bytes": None,
        "backend": "python",
        "error": error,
    }


def _children_cpu_seconds() -> float:
    """Cumulative CPU of reaped children, or 0.0 where rusage is unavailable."""
    if IS_WINDOWS:
        return 0.0
    ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    return ru.ru_utime + ru.ru_stime


def _children_cpu_ms_since(before: float) -> int:
    """CPU consumed since `before`. APPROXIMATE.

    Sampled inside _FALLBACK_SPAWN_LOCK, so no other run through this path can
    reap a child inside the window. RUSAGE_CHILDREN is process-global, though,
    so a child reaped elsewhere in the host process during the same window is
    counted here as well. Unlike ru_maxrss it is at least additive, which is why
    differencing it is meaningful at all — but it is an upper bound, not a
    per-process measurement.
    """
    if IS_WINDOWS:
        return 0
    return max(0, int((_children_cpu_seconds() - before) * 1000))


#: Symlink-refusing open flags shared by every write this module makes
#: directly into a session's `.codecalc-run/` scratch subdirectory. Mirrors
#: `sessions._O_NOFOLLOW`/`_write_nofollow`'s own flag set (`O_WRONLY |
#: O_CREAT | O_EXCL | O_NOFOLLOW`, sessions.py's `_write_spill`) rather than
#: redefining a different one — one convention, not two that can drift.
#: `O_NOFOLLOW` is redundant with `O_EXCL` here (`O_EXCL` alone already
#: refuses ANY existing entry at the final path component, symlink or not,
#: atomically — there is no separate check-then-open window for it to lose
#: a race in) but costs nothing and matches this codebase's established
#: belt-and-suspenders style for exactly this class of write.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SCRATCH_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW


def _write_scratch_nofollow(target: Path, content: str) -> None:
    """Write `target` — a file THIS module is about to create fresh inside a
    just-reset `.codecalc-run/` (see `_reset_run_scratch_dir`) — refusing to
    write through a pre-existing entry of ANY kind at that exact path.

    CRITICAL, reported by adversarial review and reproduced end to end on
    both backends: `_execute_python` used to write the entry source via a
    plain `Path.write_text()`, which FOLLOWS a symlink at the final
    component. `_reset_run_scratch_dir` (below) makes the DIRECTORY itself
    symlink-safe, but that alone does not protect a file written INSIDE
    it — a session's own executed code, from a PRIOR call, can plant
    `.codecalc-run/main.py -> <workdir>/important.txt` (the program runs
    with the workdir as its cwd, so it can reach both names) and the NEXT
    call's plain write would follow that link and overwrite
    `important.txt` with whatever entry file is executing next — including,
    via a session_list-disclosed absolute workdir path, a DIFFERENT
    session's file. `O_EXCL` closes this: the directory was just wiped and
    recreated by `_reset_run_scratch_dir` moments before this call, so
    nothing legitimate is ever already there, and an `OSError` here (rather
    than a silent write-through) is exactly the right outcome if something
    is.
    """
    fd = os.open(target, _SCRATCH_WRITE_FLAGS, 0o600)
    # newline="": the code as it was given, also on Windows.
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        if not IS_WINDOWS:
            os.fchmod(fd, 0o600)  # whatever the umask took away
        fh.write(content)


#: HIGH, reported by adversarial review: node's CommonJS `require("./sibling")`
#: resolves relative to the REQUIRING FILE's own directory — the same class of
#: gap `PYTHONPATH` above closes for python3, but `NODE_PATH` does NOT reach it
#: (it only affects BARE module specifiers, never a relative `./`/`../` one).
#: A sibling `helper.js` written via `session_write_file` at the workdir root,
#: importable before the entry file's runner-owned copy moved into
#: `registry.RUN_SCRATCH_DIRNAME`, now fails with `Cannot find module
#: './helper'` — measured end to end on both backends before this existed.
#:
#: Written fresh into the scratch directory alongside the entry source on
#: EVERY node run (unconditionally, on both backends, mirroring how
#: `PYTHONPATH` is set unconditionally regardless of language) and loaded via
#: `NODE_OPTIONS=--require=<absolute path>`: it patches `Module._resolveFilename`
#: to retry a failed RELATIVE lookup against `CODECALC_WORKDIR_ROOT` (the
#: workdir root) before giving up, restoring the exact resolution a sibling
#: module had before the entry copy's directory changed. Absolute paths and
#: bare package specifiers are untouched — this only widens the relative-path
#: fallback, it does not change what `require("lodash")` or `require("/abs")`
#: already resolved to.
#:
#: Mirrored in executor/src/main.rs (`NODE_SIBLING_SHIM_JS`) rather than
#: shared as one file: the Rust binary embeds its own copy at compile time
#: (`include_str!` would need a build-time path relative to that crate, and a
#: shared asset file crossed the Python/Rust boundary for no benefit a
#: byte-identical string constant does not already give).
NODE_SIBLING_SHIM_JS = """\
// Auto-generated by codecalc on every node run — see executor.py's
// NODE_SIBLING_SHIM_JS / main.rs's NODE_SIBLING_SHIM_JS for why this exists.
const Module = require("module");
const path = require("path");
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, parent, isMain, options) {
  try {
    return originalResolve.call(this, request, parent, isMain, options);
  } catch (err) {
    const root = process.env.CODECALC_WORKDIR_ROOT;
    if (root && (request.startsWith("./") || request.startsWith("../"))) {
      try {
        const alt = path.resolve(root, request);
        return originalResolve.call(this, alt, parent, isMain, options);
      } catch (_fallbackErr) {
        // fall through to the original error below — the fallback failed too
      }
    }
    throw err;
  }
};
"""

#: Filename the shim above is written under, inside the scratch directory —
#: never a name a compiled/interpreted entry itself could collide with (no
#: registry extension is `.js` for a name starting with `_`, and it is never
#: read back by anything but node's own `--require`).
_NODE_SIBLING_SHIM_NAME = "_codecalc_node_sibling_shim.js"


#: For the folders that hold a run's or a session's files: the user's own, whatever
#: the umask. Windows folders keep the rights they inherit, as before.
PRIVATE_DIR_MODE = 0o777 if IS_WINDOWS else 0o700


def _mkdir_private(d: Path) -> None:
    """Make one folder. FileExistsError if the name is taken."""
    d.mkdir(mode=PRIVATE_DIR_MODE)
    # A umask can take the owner's rights away as well; only then is it changed.
    if not IS_WINDOWS and d.lstat().st_mode & 0o700 != 0o700:
        d.chmod(PRIVATE_DIR_MODE)


def make_private_dir(d: Path, *, exist_ok: bool = True) -> None:
    """Create a folder, and each missing one above it, for the current user only.
    `parents=True` would give the ones above the default mode. A folder that
    exists keeps its mode."""
    for parent in reversed(d.parents):
        if not parent.is_dir():
            with contextlib.suppress(FileExistsError):
                _mkdir_private(parent)
    try:
        _mkdir_private(d)
    except FileExistsError:
        if not (exist_ok and d.is_dir()):
            raise


def _reset_run_scratch_dir(workdir: str) -> Path:
    """`workdir`/`registry.RUN_SCRATCH_DIRNAME`, WIPED AND RECREATED FRESH on
    every call — never reused across executions. Mirrors main.rs's own reset
    of the same directory; see `registry.RUN_SCRATCH_DIRNAME`'s docstring
    for what lives in it and why.

    A session workspace persists across calls and the code it runs is
    adversarial. An earlier version of this function REUSED an existing
    `.codecalc-run/`, refusing only when the directory ITSELF was not a
    plain directory (a `mkdir()`-then-`lstat()`-on-`FileExistsError`
    pattern) — which left every file WRITTEN INSIDE it exposed: see
    `_write_scratch_nofollow`'s docstring for the exact reproduced attack.
    Recreating the directory from empty every time removes the attack
    surface at its root instead of trying to out-race it file by file:
    there is no "already there" left for a symlink to have been planted as,
    by the time this run's own writes happen — which is also what makes
    `_write_scratch_nofollow`'s `O_EXCL` a guarantee rather than a
    best-effort probably-fine.

    `.codecalc-run` existing as a symlink (or any other non-directory) is
    refused outright, the same as before. A pre-existing REAL directory is
    not silently wiped past, either: everything inside it (at any depth) is
    scanned first, and the WHOLE RUN is refused with a coded error if
    anything there is not a plain file or a plain directory — a symlink,
    FIFO, device or socket planted between two calls in the same session is
    treated as tampering worth surfacing, not debris worth quietly cleaning
    up before proceeding. Only once that scan comes back clean is the
    directory recursively removed via the same IDENTITY-CHECKED
    `_rmtree_checked` every other workdir deletion in this module already
    goes through (scripts/check_parity.py gates against an UNCHECKED direct
    call here, for exactly this reason) — (device, inode) recorded right
    after the taint scan above, re-verified
    immediately before the actual delete, so a directory renamed into
    `.codecalc-run`'s place in the gap between the scan and the delete is
    refused rather than removed. `_rmtree_checked`'s own internal walk is
    additionally safe against a symlink PLANTED INSIDE the directory it
    does delete: on POSIX it walks by directory file descriptor where the
    platform supports it (Linux does) and never opens through a nested
    symlink, only `unlink`s it; where that is unavailable it falls back to
    a path-based walk that still checks `os.path.islink()` per entry and
    unlinks rather than recurses, carrying the same accepted
    parent-component TOCTOU `sessions._write_nofollow`'s own docstring
    already documents for this codebase, pending `openat2`.
    """
    d = Path(workdir) / registry.RUN_SCRATCH_DIRNAME
    try:
        st = d.lstat()
    except FileNotFoundError:
        _mkdir_private(d)
        return d
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(
            f"refusing to use {d} as the runner scratch directory: it "
            "already exists and is not a plain directory")
    for entry in d.rglob("*"):
        est = entry.lstat()
        if not (stat.S_ISREG(est.st_mode) or stat.S_ISDIR(est.st_mode)):
            raise OSError(
                f"refusing to run: {entry} inside the runner scratch "
                "directory is not a plain file or directory (symlink, "
                "device, FIFO or socket) — this session's own workspace "
                "may have been tampered with between calls")
    identity = _dir_identity(d)
    if not _rmtree_checked(d, identity):
        raise OSError(
            f"refusing to reset the runner scratch directory {d}: its "
            "identity changed between being scanned and being removed")
    _mkdir_private(d)
    return d


def _resolve_argv0(cmd: str) -> str | None:
    """Resolve `cmd` against the SANDBOX's own PATH convention
    (`registry.search_path()`) rather than leaving it to the OS loader.

    `subprocess.Popen` raising `FileNotFoundError` when `cmd` is not on
    `env["PATH"]` gives the same answer for free on POSIX — but not on
    Windows. Python's own `subprocess` docs say so directly: "On Windows
    with shell=False, cwd does not override the current working directory
    and env cannot override the PATH environment variable. Using a full
    path avoids all of these variations." (docs.python.org/3/library/
    subprocess.html, Popen constructor; verified against the current
    documentation before writing this, not from memory.) `env["PATH"]` —
    set from `registry.search_path()` in `_env()` below — is therefore
    INERT for RESOLUTION purposes on Windows, even though it correctly
    becomes the child's own PATH once the process has actually started.

    Reproduced: `CODECALC_RUNTIME_PATH` pointed at an empty scratch
    directory does not hide an ALREADY-INSTALLED compiler on Windows — a
    runner that happens to ship one (several bundle a MinGW `gcc`) went on
    to actually spawn it, which then failed for an unrelated reason (its
    OWN linker/assembler sub-processes could not resolve on the now-emptied
    PATH) rather than reporting the missing-runtime shape this whole path
    exists to produce: a genuine compile failure with no `error` key,
    misclassified `internal` instead of `runtime_unavailable`.

    Resolving here, ourselves, against the SAME path string `_env()` will
    hand the child, makes this decision independent of which PATH the
    host OS's own loader happens to consult: `shutil.which` splits on
    `os.pathsep` for the CURRENT platform, so it agrees with `_env()`'s
    `PATH` value on every OS this backend runs on, rather than only on
    the ones whose native search rules happen to consult that same value.

    The RESOLVED path is what both call sites then spawn, not the bare
    name. Checking existence and still passing `cmd` through to `Popen`
    was measured insufficient on the same platform: a fake `gcc` placed
    FIRST on `CODECALC_RUNTIME_PATH` passed this check, and CreateProcess
    then ran the runner's own MinGW `gcc` from the calling process's PATH
    anyway (a fast compile failure where a timeout was expected). With
    the absolute path in `argv[0]`, the loader has nothing left to search.
    """
    return registry.which(cmd)


def _execute_python(language: str, code: str, stdin: str = "", timeout: int = 10,
                    workdir: str | None = None, max_memory_mb: int = 0,
                    max_output_kb: int = 0, max_cpu: int = 0,
                    no_net: bool = False) -> dict:
    name = registry.canonical(language)
    if name is None:
        known = ", ".join(sorted(registry.LANGUAGES))
        return {"ok": False, "error": f"unknown language '{language}'. Available: {known}"}
    if not registry.plan_supported(name, windows=IS_WINDOWS):
        # A structured refusal, not an exit-127 from a shell that is not
        # there. Mirrors the Rust executor's own check; the fallback needs its
        # own copy because it is the backend that runs where the binary was
        # never built — which includes Windows dev boxes.
        return {"ok": False,
                "error": f"'{name}' is unsupported on this platform: its plan "
                         "needs a POSIX shell to scaffold a project"}

    entry = registry.LANGUAGES[name]
    ext = registry.EXTENSIONS[name]
    # A caller-supplied workdir is a SESSION directory and must be used as-is,
    # and never deleted. This path ignored it entirely: a workspace session
    # running on the fallback backend wrote its files into a throwaway tempdir
    # that was then removed, so the session looked successful and stayed empty.
    # Truthiness, not `is not None`: workdir="" falls through to a fresh
    # tempdir on the next line, so treating it as caller-supplied would leave
    # that tempdir undeleted. The two tests must agree on what "supplied" means.
    caller_workdir = bool(workdir)
    workdir = workdir or tempfile.mkdtemp(prefix="codecalc-")
    # Recorded BEFORE the source is written or anything runs in the directory,
    # exactly like main.rs's created_identity: the code about to execute has
    # this directory as its cwd and can rename another one into its place
    # before the `finally` below gets to clean up. None for a caller-supplied
    # workdir, which this function never deletes.
    created_identity = None if caller_workdir else _dir_identity(workdir)
    cap = max_output_kb * 1024 if max_output_kb > 0 else MAX_OUTPUT_BYTES
    started = time.monotonic()
    # ONE wall-clock budget for compile and run together (#353). Computed once
    # here; each phase is handed what is left of it, never the full `timeout`.
    deadline = started + timeout
    try:
        try:
            run_dir = _reset_run_scratch_dir(workdir)
        except OSError as exc:
            # Not a runtime-unavailable shape (no argv was ever built to
            # report) — a plain refusal, same as the Rust backend's own
            # "failed to write source to ..." return below for the sibling
            # failure mode.
            return {"ok": False, "error": str(exc)}
        run_dir_s = str(run_dir)
        src = run_dir / f"main.{ext}"
        try:
            _write_scratch_nofollow(src, code)
        except OSError as exc:
            return {"ok": False, "error": f"failed to write source to {src}: {exc}"}
        # Written and set unconditionally, regardless of language — see
        # NODE_SIBLING_SHIM_JS's own docstring for why this is inert for
        # every runtime but node, the same shape as `pythonpath` above.
        node_shim = run_dir / _NODE_SIBLING_SHIM_NAME
        try:
            _write_scratch_nofollow(node_shim, NODE_SIBLING_SHIM_JS)
        except OSError as exc:
            return {"ok": False, "error": f"failed to write {node_shim}: {exc}"}
        node_extra_env = {
            "NODE_OPTIONS": f"--require={node_shim}",
            "CODECALC_WORKDIR_ROOT": workdir,
        }
        # Windows needs the .exe extension on the compiled artifact.
        exe_name = "a.exe" if IS_WINDOWS else "a.out"
        # `{file}` is rendered per-language: a runtime that re-parses the raw
        # Windows command line gets a scratch-relative path with no
        # backslash in it (registry.source_arg).
        # `{exe}` stays absolute — it is spawned, not read, and a bare name
        # would be looked up on PATH rather than in the scratch directory.
        # `{work}` is the scratch directory itself, not `workdir` — see
        # registry.RUN_SCRATCH_DIRNAME's docstring.
        fmt = {"file": registry.source_arg(name, str(src), windows=IS_WINDOWS),
               "exe": str(run_dir / exe_name), "work": run_dir_s}

        compile_ms = 0
        limit_notes: list[str] = []
        if entry["compile"]:
            argv = [a.format(**fmt) for a in entry["compile"]]
            resolved = _resolve_argv0(argv[0])
            if resolved is None:
                # See `_resolve_argv0`'s doc comment: resolved OURSELVES,
                # against the sandbox's own PATH, rather than left to the
                # OS loader — Windows' CreateProcess searching the CALLING
                # process's own PATH (never the child's) would otherwise
                # let an already-installed compiler slip past this check.
                exc = FileNotFoundError(
                    f"[Errno 2] No such file or directory: {argv[0]!r}")
                return _runtime_unavailable_result(name, "compile", argv, exc,
                                                   workdir, started, no_net)
            # ...and SPAWN what was resolved, not the bare name: the
            # existence check alone still let CreateProcess pick the
            # caller's-PATH compiler (see the docstring's second paragraph).
            argv[0] = resolved
            try:
                # Compile-step cwd is the scratch directory, not `workdir`:
                # compiling is not the user's own program running, so any
                # incidental compiler byproduct belongs in scratch, never at
                # the workdir root.
                rc, out, err, to, _, compile_drain_error, compile_seen = _run_step(
                    argv, run_dir_s, timeout, "", max_memory_mb, max_cpu, cap,
                    pythonpath=workdir, extra_env=node_extra_env,
                    limit_notes=limit_notes, builds=True)
            except OSError as exc:
                # The compiler binary itself is missing or not executable.
                # Unhandled, this escaped as a raised exception instead of the
                # documented result shape every other failure path returns.
                return _runtime_unavailable_result(name, "compile", argv, exc,
                                                   workdir, started, no_net)
            if to:
                _, timeout_err, timeout_cut = _capped_streams(cap, b"", err)
                timeout_cut = timeout_cut or _over_cap(cap, compile_seen)
                return _fallback_compile_failure(
                    name, stdout="", stderr=timeout_err, exit_code=None,
                    timed_out=True, truncated=timeout_cut,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    workdir=workdir, output_error=compile_drain_error,
                    no_net=no_net, max_memory_mb=max_memory_mb, max_cpu=max_cpu,
                    limit_notes=limit_notes, seen=compile_seen)
            compile_ms = int((time.monotonic() - started) * 1000)
            if rc != 0:
                compile_out, compile_err, compile_cut = _capped_streams(cap, out, err)
                return _fallback_compile_failure(
                    name, stdout=compile_out, stderr=compile_err, exit_code=rc,
                    timed_out=False, truncated=compile_cut,
                    elapsed_ms=compile_ms, workdir=workdir,
                    # A compile that failed AND whose output we could not fully
                    # read is two problems; reporting only the first would leave
                    # the caller reading a truncated reason.
                    output_error=compile_drain_error,
                    no_net=no_net, max_memory_mb=max_memory_mb, max_cpu=max_cpu,
                    limit_notes=limit_notes, seen=compile_seen)

        argv = [a.format(**fmt) for a in entry["run"]]
        # Mirrors the Rust executor: a run that has no budget left is reported
        # as a timeout in phase "run" and never spawned (main.rs ~1712-1767).
        run_budget = _remaining_run_budget(deadline, time.monotonic())
        if run_budget is None:
            return _fallback_budget_exhausted(
                name, compile_ms=compile_ms,
                total_ms=int((time.monotonic() - started) * 1000),
                workdir=workdir, no_net=no_net,
                max_memory_mb=max_memory_mb, max_cpu=max_cpu,
                limit_notes=limit_notes)
        run_started = time.monotonic()
        resolved = _resolve_argv0(argv[0])
        if resolved is None:
            # Same reasoning as the compile step above — a single-command
            # (interpreted) language's `run` step IS its only spawn.
            exc = FileNotFoundError(
                f"[Errno 2] No such file or directory: {argv[0]!r}")
            return _runtime_unavailable_result(name, "run", argv, exc,
                                               workdir, started, no_net)
        argv[0] = resolved
        try:
            # Run-step cwd is `workdir` itself (the session/workdir root),
            # NOT the scratch directory — this is the actual program running,
            # and a program's own relative file access must resolve where a
            # caller can see it (registry.RUN_SCRATCH_DIRNAME's docstring).
            rc, out, err, to, cpu_ms, drain_error, run_seen = _run_step(
                argv, workdir, run_budget, stdin, max_memory_mb, max_cpu, cap,
                pythonpath=workdir, extra_env=node_extra_env,
                limit_notes=limit_notes)
        except OSError as exc:
            # The interpreter/runtime binary itself is missing or not
            # executable — same shape gap as the compile phase above.
            return _runtime_unavailable_result(name, "run", argv, exc,
                                               workdir, started, no_net)
        duration_ms = int((time.monotonic() - run_started) * 1000)
        # out/err are already capped at cap+1 bytes by _run_step's incremental
        # drain (see _BoundedDrain), which reads to EOF and keeps at most
        # cap+1 bytes per stream. This split applies
        # the combined cap once, to the finished buffers, and decides the
        # truncation flag and the markers.
        run_out, run_err, truncated = _capped_streams(cap, out, err)
        # A timeout hands back none of the output, so only the counts can say
        # that it was over the cap. The Rust backend reports that cut too.
        truncated = truncated or (to and _over_cap(cap, run_seen))
        # The documented return shape is the SAME on both backends. It was not:
        # this path omitted verdict, cpu_ms, peak_memory_kb, output_truncated,
        # unenforced, total_ms, compile_ms and platform — eight fields, one of
        # them (`verdict`) named in execute_code's own docstring. A caller
        # switching on verdict could not tell a timeout from a crash here, and
        # CI never noticed because contract_check only exercises the binary.
        # `ok` accounts for the read, not just the exit status — the same rule
        # the Rust backend now applies. Output we could not fully read is not a
        # successful result, however cleanly the process exited.
        return {"ok": rc == 0 and drain_error is None,
                "language": name, "phase": "run",
                "stdout": run_out, "stderr": run_err, "exit_code": rc,
                "duration_ms": duration_ms, "workdir": workdir,
                "compile_ms": compile_ms,
                "total_ms": int((time.monotonic() - started) * 1000),
                "timed_out": to,
                "output_truncated": truncated,
                "verdict": _fallback_verdict(rc, to, truncated),
                "cpu_ms": cpu_ms,
                # A high-water mark across every child this process has reaped,
                # not this run's peak — ru_maxrss is a maximum, so it cannot be
                # differenced. None means "not measured", never zero, because a
                # zero here would read as "used no memory".
                "peak_memory_kb": None,
                "platform": sys.platform,
                "unenforced": ([_NO_NET_NATIVE_MISSING] if no_net else []) +
                              _unmeasured(max_memory_mb, max_cpu) + limit_notes,
                "output_error": drain_error,
                # What each stream actually produced, before the response cap.
                # Taken from the drain's own running total, which it already
                # kept past the cap — `len(out)` cannot answer this,
                # because the buffer stops at cap+1 by design.
                "stdout_bytes": run_seen[0],
                "stderr_bytes": run_seen[1],
                "backend": "python"}
    finally:
        # Only a directory this function created, and only if it is STILL
        # that directory. "Caller-supplied workdir belongs to the caller" is
        # the ownership rule and was the only one enforced here; the Rust
        # executor enforces a second one — identity, re-checked right before
        # removal — because the code that just ran had this directory as its
        # cwd and could have renamed a victim into its place. See
        # _rmtree_checked.
        if not caller_workdir:
            _rmtree_checked(workdir, created_identity)


# ── public API ─────────────────────────────────────────────────────────────

_rust = _rust_binary()


def _require_native_or_die() -> None:
    """Fail loudly, at import time, if CODECALC_REQUIRE_NATIVE=1 and no usable
    Rust binary was found.

    Without this, an operator who sets the variable gets nothing: `_rust` is
    simply None and every call quietly runs `_execute_python` instead — the
    same fallback whose own `unenforced` field admits it cannot apply `no_net`.
    "Require native" has to mean the process never answers a single call on
    the weaker backend, and the only way to guarantee that is to refuse to
    come up at all rather than gate it per-call: a per-call check would still
    let `list_languages` or `probe()` succeed and look like a healthy server.

    Any value other than unset/"0" counts as enabled, matching the informal
    truthy convention this repo's own env vars already use elsewhere
    (CODECALC_MAX_PROCESSES, CODECALC_PROCESS_HEADROOM are "set means use it").
    """
    if os.environ.get(REQUIRE_NATIVE_ENV, "0") == "0":
        return
    if _rust is not None:
        return
    raise RuntimeError(
        f"{REQUIRE_NATIVE_ENV} is set, but no usable codecalc-exec binary was "
        f"found (checked $CODECALC_EXEC_BIN ({os.environ.get('CODECALC_EXEC_BIN') or 'not set'}) "
        f"and {_binary_candidates()}). "
        "The Python fallback cannot enforce no_net and is not the sandbox this "
        "variable asks for, so codecalc refuses to start rather than downgrade "
        "silently. Build the Rust executor (README: 'Build the Rust core'), "
        "point CODECALC_EXEC_BIN at a working binary, or unset "
        f"{REQUIRE_NATIVE_ENV} to accept the weaker fallback."
    )


_require_native_or_die()


def backend() -> str:
    """'rust' when the native binary is in use, else 'python'."""
    return "rust" if _rust else "python"


def _probe_no_net_kernel_enforcement(*, timeout: float = 15,
                                     drain_timeout: float = 5) -> bool:
    """Ask the Rust binary's `--capabilities` whether THIS host can enforce
    `no_net` in the kernel (Linux seccomp), independent of any run.

    `timeout`/`drain_timeout` default to production's 15s/5s; a test passes
    smaller values to exercise the timeout branch itself against a real
    (fast) subprocess instead of waiting out the production timeout or
    reimplementing this function's logic against a mock.

    `backend() == "rust"` alone is not that answer: the same binary falls back
    to the bypassable LD_PRELOAD/dyld symbol shim on macOS and on a Linux
    kernel without seccomp, and does not enforce `no_net` at all on Windows.
    A caller that needs to advertise `network_control` truthfully (see
    `providers.LocalExecutionProvider.describe`) needs THIS fact, not the
    weaker "a native binary happens to be present" one.

    False on any failure — missing binary, a build too old to know
    `--capabilities`, a malformed response, a NONZERO exit code even with
    well-formed output on stdout — matching `probe()`'s own
    fail-quiet-to-the-weaker-answer shape: an executor that cannot say it
    enforces `no_net` in the kernel is treated exactly like one that doesn't.
    This is a fail-SAFE check, not a fail-quiet one: `data.get(...) is True`
    is an identity comparison, not `bool(...)` — `bool("false")` and
    `bool(1)` are both `True` in Python, so a probe that answered with the
    JSON string `"false"`, or any other non-boolean truthy value, must not
    be read as an affirmative "yes, enforce". Found by cross-vendor review:
    a probe binary printing a truthy-but-wrong value, or exiting nonzero
    after printing `true`, was silently trusted.

    Spawned with `_popen_group`/`_kill_group`, not a bare `subprocess.run`:
    `--capabilities` exits almost immediately on a well-behaved binary, but a
    wrapped or faulty one could spawn descendants before answering, and
    `subprocess.run(timeout=...)` on `TimeoutExpired` kills only the direct
    child — exactly the leak `_kill_group` exists to close everywhere else
    this module spawns the executor. See `_execute_uncontracted`'s rust path
    for the same pattern.
    """
    if not _rust:
        return False
    try:
        proc = _popen_group([_rust, "--capabilities"])
    except OSError:
        return False
    try:
        out, _err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # `_kill_group` alone is not enough here: it SIGTERMs the whole
        # group but only `proc.wait()`s on the DIRECT child, so it returns
        # the instant that one process exits — even if a descendant that
        # ignores SIGTERM is still alive holding the pipes this function
        # captured open. The `communicate()` right after it would then
        # block forever waiting for an EOF that never comes (reproduced:
        # direct child exits -15, grandchild alive, drain hangs). SIGKILL
        # cannot be ignored, so `_reap_group`'s unconditional killpg closes
        # that gap regardless of what `_kill_group` managed to reach, and
        # the final drain is bounded so nothing outside this process's
        # control — an fd held by something no longer even in the group —
        # can wedge the probe indefinitely.
        _kill_group(proc)
        _reap_group(proc)
        try:
            proc.communicate(timeout=drain_timeout)
        except subprocess.TimeoutExpired:
            # Grandchild may hold pipe fd open; treat probe as unsuccessful.
            pass
        return False
    if proc.returncode != 0:
        return False
    try:
        data = json.loads(out.decode())
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    return data.get("no_net_kernel_enforcement") is True


def _binary_identity(path: str) -> tuple[int, int, int, float] | None:
    """(device, inode, size, mtime) of the file at `path`, or None if it
    cannot be stat'd.

    What `no_net_kernel_enforcement_available()`'s cache below is bound to.
    A probe result is a claim about a SPECIFIC binary; caching it against the
    path alone, as the first version of this did, left the cache trusting a
    stale `True` for the rest of the server's life if that path were ever
    replaced (same-UID/deploy write access) with a weaker build — nothing
    would re-probe. Comparing identity on every read is one `os.stat`, far
    cheaper than the subprocess launch it guards against re-running.
    """
    try:
        st = Path(path).stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime)


# Probed once, at import — same convention as `_rust` above — and re-probed
# below whenever `_binary_identity(_rust)` no longer matches what was probed.
# `_NO_NET_KERNEL_ENFORCEMENT_LOCK` guards both globals TOGETHER; see
# `no_net_kernel_enforcement_available` for why the identity and the answer
# it produced must be published as one atomic step, not two.
_NO_NET_KERNEL_ENFORCEMENT_LOCK = threading.Lock()
_NO_NET_KERNEL_ENFORCEMENT = _probe_no_net_kernel_enforcement()
_NO_NET_KERNEL_ENFORCEMENT_IDENTITY = _binary_identity(_rust) if _rust else None


def no_net_kernel_enforcement_available() -> bool:
    """Whether this host can enforce `no_net` in the kernel right now.

    Re-probes when the Rust binary's on-disk identity (device, inode, size,
    mtime) has changed since the last probe, rather than trusting the
    import-time answer for the rest of the process's life — see
    `_binary_identity`'s docstring for why a path-only cache is not enough.

    The identity comparison-and-update and the re-probe it triggers run
    under `_NO_NET_KERNEL_ENFORCEMENT_LOCK`, and the new identity is
    published together with the answer it produced, inside that same lock —
    not the identity first and the answer once the probe finishes. The first
    version of this cache did that two-step publish, and it opened a window:
    the probe subprocess call releases the GIL for the whole time it blocks
    on I/O, so a second thread's read could land in that window, see the
    ALREADY-updated identity, conclude the cache still matches, and hand
    back the OLD (possibly wrong) cached answer while the fresh probe for
    that very identity was still in flight — a concurrent reader could
    observe a stale `True` at the exact moment the real answer was `False`.
    Holding the lock across the whole probe forces a concurrent reader
    hitting a changed identity to wait for the SAME fresh answer instead of
    racing past it.
    Cheap in the common case: the lock is only ever contended while a probe
    is actually running, which happens once per binary replacement, not
    once per read.

    A function, not a bare module constant, so a test can monkeypatch it to
    fake a shim-only host (`executor.no_net_kernel_enforcement_available =
    lambda: False`) without needing a second Linux kernel to prove the
    strict-policy refusal path.
    """
    global _NO_NET_KERNEL_ENFORCEMENT, _NO_NET_KERNEL_ENFORCEMENT_IDENTITY
    if not _rust:
        return False
    identity = _binary_identity(_rust)
    with _NO_NET_KERNEL_ENFORCEMENT_LOCK:
        # Re-check under the lock: two threads can both observe a changed
        # identity from the unlocked stat above and both arrive here, but
        # only the first should actually spawn a probe — by the time the
        # second acquires the lock, the first has already published a fresh
        # answer for this same identity.
        if identity != _NO_NET_KERNEL_ENFORCEMENT_IDENTITY:
            _NO_NET_KERNEL_ENFORCEMENT = _probe_no_net_kernel_enforcement()
            _NO_NET_KERNEL_ENFORCEMENT_IDENTITY = identity
        return _NO_NET_KERNEL_ENFORCEMENT


def network_can_be_blocked() -> bool:
    """Whether `no_net` holds for a local run on this host, and is not best effort.

    The answer that the local provider gives as `network_control`.
    """
    return _rust is not None and no_net_kernel_enforcement_available()


class RunRefused(Exception):
    """The policy refused a run of a tool call that `tool_policy.gate` watches. An
    exception, so that the tool stops there and reports nothing as run."""


@dataclasses.dataclass(slots=True)
class NetworkOfCall:
    """What the policy did to the local runs of one tool call, for its gate: only
    here is it known that there was a program to run."""

    open: bool = False  # one ran and could reach the network
    refused: dict | None = None


network_of_call: contextvars.ContextVar[NetworkOfCall | None] = contextvars.ContextVar(
    "network_of_call", default=None)


def _under_policy(no_net: bool, code: str = "", stdin: str = "") -> tuple[bool, bool, dict | None]:
    """What the capability policy makes of one local run: its `no_net`, whether the
    result has to say that the network was open, and the refusal of the run or None.

    Not asked for a run that a service has decided, nor for text that no program can
    be given: that is refused for itself, and starts nothing."""
    if capabilities.is_decided():
        return no_net, False, None
    policy = capabilities.policy_from_env()
    if (policy is None or not capabilities.network_withheld(policy)
            or refuse_unencodable(code, stdin) is not None):
        return no_net, False, None
    if network_can_be_blocked():
        return True, False, None
    if not policy.strict:
        return no_net, True, None
    refused = contract.stamp(capabilities.unenforceable_result(
        policy, "strict policy: the network is withheld, and this host cannot keep a run from it",
        no_net=no_net))
    seen = network_of_call.get()
    if seen is not None:
        seen.refused = refused
        raise RunRefused(refused["error"])
    return no_net, False, refused


def refused_by_policy(no_net: bool) -> dict | None:
    """The refusal that `execute` would give, for a caller with something to prepare first."""
    return _under_policy(no_net)[2]


def _say_open(result: dict) -> dict:
    seen = network_of_call.get()
    if seen is not None:
        seen.open = True
    return capabilities.disclose_open_network(result)


def _name_the_failure(result: dict) -> None:
    """Give a native result that says nothing was started its `error`, for a
    binary older than this package. Both native paths use it.
    """
    # A spawn failure (a missing/uninstalled runtime or compiler)
    # populated `stderr` on this backend and never an `error`
    # key, so `errors.ensure_code` — which classifies a failing
    # result by matching TEXT IN `error`, never `stderr` — had
    # nothing to match and the result came back `internal`
    # instead of `runtime_unavailable`. The pure-Python fallback
    # never had this gap: `_runtime_unavailable_result` always
    # set `error` for the identical failure.
    #
    # A binary built after this fix sets `error` itself (see
    # `spawn_error` on `executor/src/main.rs`'s `StepResult`), so
    # this is a FALLBACK for one built before it — reached only
    # when the binary answered but left `error` unset.
    #
    # GATED ON `exit_code == -2` AND `"spawn_error" not in
    # result` — NOT on stderr text, and, since `exit_code_json`
    # in main.rs started emitting `-N` (the POSIX signal number)
    # for a process killed by a signal, NOT on `exit_code == -2`
    # alone either: SIGINT is signal 2, so a program killed by
    # SIGINT (`raise(SIGINT)` in C, `os.kill(os.getpid(),
    # signal.SIGINT)` under the default handler in python) now
    # legitimately reports `exit_code: -2` too — reproduced by
    # cross-vendor review, which is exactly the "no process that
    # actually ran and exited can produce it" invariant this
    # comment used to state, now false. `-2` is no longer a safe
    # sentinel on its own.
    #
    # `spawn_error` (a THIRD, always-present JSON key on every
    # binary built after this fix — `null` when nothing spawned
    # wrong, the message otherwise; see `exit_code_json`'s
    # sibling in main.rs) is what restores an unambiguous
    # signal: its ABSENCE is what proves the answering binary
    # predates this fix and never emits it at all, which is the
    # only case `exit_code == -2` was ever a safe sentinel for.
    # A binary built after this fix carries the key on EVERY
    # result (`null` far more often than not), so this branch
    # can never fire against one, regardless of what `exit_code`
    # says — a SIGINT-killed run on a new binary has `exit_code:
    # -2` AND `spawn_error: null` (verified by test), so the key
    # being PRESENT at all is what disqualifies it here, not its
    # value.
    #
    # A first draft (before this) matched any `stderr` starting
    # with "runtime unavailable", and a program that RAN,
    # printed "Runtime unavailable: my custom database is down"
    # to its OWN stderr and exited 7 came back classified
    # `runtime_unavailable` with the install remedy — the
    # program's own message overwriting `error` and a genuine
    # exit status silently reclassified as a Rust internal
    # detail. `error`/`phase` unset is the same "answered but
    # pre-fix" shape check as before, now secondary to the two
    # gates above rather than load-bearing on their own.
    #
    # `spawn_error` is popped below regardless of which branch
    # fires: it is a wire-level marker between this function and
    # the Rust binary, never part of the published envelope —
    # the fallback backend has no such key, so leaving it in
    # would break `scripts/check_parity.py`'s "both backends
    # return the same keys" gate and would need a schema entry
    # it does not deserve.
    #
    # One failure needs a second test: a binary from between the two fixes does
    # carry the key, as null, when it could not create its own I/O files. The
    # byte counts are what a program killed by SIGINT always has and a run that
    # never started never does.
    stderr_text = str(result.get("stderr") or "")
    io_failed = (stderr_text.startswith("cannot create I/O files")
                 and result.get("stdout_bytes") is None
                 and result.get("stderr_bytes") is None)
    if (result.get("ok") is False and not result.get("error")
            and "phase" in result
            and result.get("exit_code") == -2
            and ("spawn_error" not in result or io_failed)):
        # `exit_code == -2` ALONE already proved this is a spawn
        # failure — see the block comment above — so `error` is
        # set from `stderr` unconditionally whenever it has
        # content (the binary's own worded explanation; every
        # binary since #280 has one) and a synthesized fallback
        # only for a binary old enough to have neither (pre-#280,
        # a bare, wordless spawn failure). The `"runtime
        # unavailable"`/`"spawn failed"` wording this docstring
        # used to GATE on is a fact about which binary answered,
        # not a condition this branch still needs: it holds for
        # every binary built after main.rs first reported a
        # spawn failure at all, and stopped being load-bearing
        # the moment `exit_code == -2` became the real gate.
        if io_failed:
            result["error"] = _RUNNER_IO_ERROR.format(phase=result["phase"])
        else:
            result["error"] = stderr_text or (
                f"runtime unavailable for the {result['phase']} phase")
        # The Rust-internal spawn sentinel carries no meaning to
        # a caller, who has no way to know it is not a real exit
        # status. This backend's own payload no longer uses it
        # (see `spawn_error`'s comment), but a binary built
        # before that fix still does; normalize it here too, so
        # the documented convention (`null` — see
        # docs/contract/README.md) holds regardless of which
        # binary answered.
        result["exit_code"] = None
    # Never part of the published envelope: see above.
    result.pop("spawn_error", None)


def refuse_unencodable(code: str, stdin: str) -> dict | None:
    """The refusal for text that no program can be given, or None.

    A lone surrogate is legal in a Python str and in JSON and has no UTF-8 form,
    so writing it out raises. Asked before anything is spawned or written: it
    used to raise out of the fallback after its child had started.
    """
    for name, text in (("code", code), ("stdin", stdin)):
        try:
            text.encode()
        except UnicodeEncodeError as exc:
            return errors.error_result(
                errors.VALIDATION,
                f"{name} is invalid Unicode text: it has a lone surrogate at character {exc.start}")
    return None


def _execute_uncontracted(language: str, code: str, stdin: str = "", timeout: int = 10,
                          workdir: str | None = None, max_memory_mb: int = 0,
                          max_output_kb: int = 0, max_cpu: int = 0,
                          no_net: bool = False) -> dict:
    """The real work. Wrapped by `execute` below, which stamps the contract.

    Split out rather than stamping at each `return`: this function has six exit
    points across two backends and an exception path, and a version attached at
    five of six is worse than none — a caller would read its absence as "an
    older server" on exactly the failure paths where knowing the contract
    matters most.
    """
    refused = refuse_unencodable(code, stdin)
    if refused is not None:
        return refused
    if _rust:
        stdin_path = None
        try:
            # stdin via a file: argv has ~2MB E2BIG limit; programs may read
            # large inputs. Also avoids any shell-quoting concerns entirely.
            if stdin:
                import tempfile as _tf
                # utf-8 by name: the binary reads this file as UTF-8, and the
                # default here is the locale's encoding (cp1252 on Windows).
                # newline="": the default there also turns every "\n" into
                # "\r\n", which the program then read.
                started = time.monotonic()
                try:
                    with _tf.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                                prefix="codecalc-stdin-",
                                                suffix=".txt", delete=False) as f:
                        stdin_path = f.name  # first: a write that fails leaves a file to remove
                        f.write(stdin)
                except OSError as exc:
                    return _ensure_strict_profile_disclosure(
                        _stdin_not_stored_result(language, exc, workdir, started))
                stdin_args = ["--stdin-file", stdin_path]
            else:
                stdin_args = []
            args = [_rust, "--lang", language, "--timeout", str(timeout)]
            if workdir:
                args += ["--workdir", workdir]
            if max_memory_mb > 0:
                args += ["--max-memory-mb", str(max_memory_mb)]
            if max_output_kb > 0:
                args += ["--max-output-kb", str(max_output_kb)]
            if max_cpu > 0:
                args += ["--max-cpu", str(max_cpu)]
            if no_net:
                args += ["--no-net"]
            # Popen + kill the GROUP, not subprocess.run. On TimeoutExpired
            # subprocess.run kills only the direct child — the executor — and
            # the sandboxed processes it spawned are in their own process group
            # (the executor calls process_group(0)), so they survive. Verified:
            # killing the executor left `sleep` running with no parent to reap
            # it and no wall clock on it at all.
            #
            # start_new_session puts the executor at the head of its own group so
            # killpg here reaches the executor AND everything under it.
            proc = _popen_group(args + stdin_args)
            try:
                out, err = proc.communicate(input=code.encode(), timeout=timeout + 30)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                try:
                    _, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired as exc:
                    err = exc.stderr  # what was read by then, if anything
                return {"ok": False, "error": "executor timed out",
                        "timed_out": True, "exit_code": None,
                        "stderr": (err or b"").decode(errors="replace")[:400]}
            result = json.loads(out.decode(errors="replace"))
            if isinstance(result, dict) and "ok" in result:
                # The binary's own JSON carries no "backend" key — it has no
                # concept of the Python fallback to distinguish itself from,
                # and scripts/contract_check.py asserts its shape directly
                # against the binary, so that shape must not change. Added
                # HERE instead: this is the one place both backends' results
                # pass through before a caller sees them, so it is the one
                # place that can make them agree. Without it, an absent
                # "backend" key on this path was indistinguishable from an
                # older build that never reported the field at all — a caller
                # could not tell "rust, unreported" from "rust, not present".
                result["backend"] = "rust"
                _name_the_failure(result)
                # `no_net` disclosure keys off the Rust binary's own verdict.
                # The binary emits `no_net_best_effort_shim` when only
                # the bypassable LD_PRELOAD/dyld symbol shim held (macOS, or a
                # Linux kernel without seccomp); it emits NOTHING when a seccomp
                # filter enforced no_net in-kernel, where a raw syscall cannot
                # bypass it. So the full best-effort disclosure is expanded from
                # that terse marker only on the shim path — and is correctly
                # ABSENT when the guarantee is real, rather than inferred from
                # `unenforced == []` (which used to read the seccomp-enforced and
                # the silently-unenforced cases as the same thing).
                if no_net:
                    unenforced = result.get("unenforced")
                    if not isinstance(unenforced, list):
                        unenforced = []
                        result["unenforced"] = unenforced
                    if "no_net_best_effort_shim" in unenforced:
                        unenforced[:] = [u for u in unenforced
                                         if u != "no_net_best_effort_shim"]
                        unenforced.append(_NO_NET_BEST_EFFORT)
                return _ensure_strict_profile_disclosure(result)
            return {"ok": False, "error": f"executor produced invalid output: {err[:200]!r}"}
        except Exception as exc:
            return {"ok": False, "error": f"executor failed: {exc}"}
        finally:
            if stdin_path:
                Path(stdin_path).unlink(missing_ok=True)
    return _execute_python(language, code, stdin=stdin, timeout=timeout,
                           workdir=workdir, max_memory_mb=max_memory_mb,
                           max_output_kb=max_output_kb, max_cpu=max_cpu,
                           no_net=no_net)


def execute(language: str, code: str, stdin: str = "", timeout: int = 10,
            workdir: str | None = None, max_memory_mb: int = 0,
            max_output_kb: int = 0, max_cpu: int = 0, no_net: bool = False) -> dict:
    """Run `code` and return a result carrying the contract version.

    The stamp goes here for the same reason `backend` does: this is the one
    place both backends' results pass through before a caller sees them, so it
    is the one place that can make them agree. Doing it inside either backend
    would put the version on one of them and leave `check_parity`'s key-set
    diff to discover the asymmetry later.

    The capability policy is asked here as well as in the tools, so that no local
    run is started past it: where it withholds the network, the program runs with
    `no_net`. On a host that cannot enforce that, the result says so, or with
    `strict` nothing runs. A service that has decided says so with
    `capabilities.decided`, and is not asked again.
    """
    no_net, is_open, refused = _under_policy(no_net, code, stdin)
    if refused is not None:
        return refused
    result = contract.stamp(_execute_uncontracted(
        language, code, stdin=stdin, timeout=timeout, workdir=workdir,
        max_memory_mb=max_memory_mb, max_output_kb=max_output_kb,
        max_cpu=max_cpu, no_net=no_net))
    # Also without a verdict: the program of a run that broke off may have started.
    return _say_open(result) if is_open else result


def execute_own(language: str, code: str, timeout: int) -> dict:
    """Run a fixed program of codecalc's own, for `doctor` and `setup`. The policy
    is about programs that a caller sends, so it is not asked."""
    return contract.stamp(_execute_uncontracted(language, code, timeout=timeout))


def _open_to_read(path: Path) -> int:
    """Open a file that a program can replace: only to read, without waiting for
    anything, and not through a link."""
    if not IS_WINDOWS:
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    # `os.open` would keep the program from removing or renaming the file.
    import ctypes
    import msvcrt
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                     ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                     ctypes.c_void_p)
    # GENERIC_READ; share read, write and delete; OPEN_EXISTING;
    # FILE_FLAG_OPEN_REPARSE_POINT, which opens a link itself.
    handle = kernel32.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)


def open_plain_file(path: Path) -> int | None:
    """A descriptor for reading `path`, or None if it is not a plain file.
    OSError if it is missing or cannot be opened."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return None
    fd = _open_to_read(path)
    st = os.fstat(fd)
    link = getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if stat.S_ISREG(st.st_mode) and not link:
        return fd
    os.close(fd)
    return None


#: Ends a cut stream of the native executor (`bounds.rs`, TRUNCATION_MARKER).
_NATIVE_TRUNCATION_MARKER = "\n...[truncated]"


class _StreamedOutput:
    """What a running program has printed so far, read from its output file.

    The file is opened once and every later look goes through that one
    descriptor, so the text and the size always describe the same file. Only a
    plain file is read; anything else in its place gives no partial output, and
    the result's own `stdout` is unaffected. It keeps at most `cap` bytes (and
    one more, which shows that there was more), while `size` goes on counting.
    Made before the program starts: a file that is there by then belongs to an
    earlier run in the same folder and is passed over.
    """

    def __init__(self, path: Path, cap: int):
        self._path = path
        self._cap = cap
        self._fd: int | None = None
        self._refused = False
        self._kept = bytearray()
        self.size = 0
        self._earlier: tuple[int, int, int] | None = None
        with contextlib.suppress(OSError):
            fd = open_plain_file(path)
            if fd is not None:
                self._earlier = self._identity(fd)
                os.close(fd)

    @staticmethod
    def _identity(fd: int) -> tuple[int, int, int]:
        # The time as well: a new file can get the number of a deleted one.
        st = os.fstat(fd)
        return st.st_dev, st.st_ino, st.st_ctime_ns

    def _open(self) -> None:
        try:
            self._fd = open_plain_file(self._path)
        except OSError:
            return  # not there yet; the next look tries again
        self._refused = self._fd is None
        if self._fd is not None and self._identity(self._fd) == self._earlier:
            self.close()

    def grew(self) -> bool:
        """Read what is new. Whether there was anything."""
        if self._fd is None and not self._refused:
            self._open()
        if self._fd is None:
            return False
        while (room := self._cap + 1 - len(self._kept)) > 0:
            chunk = os.read(self._fd, room)
            if not chunk:
                break
            self._kept += chunk
        size = os.fstat(self._fd).st_size
        if size <= self.size:
            return False
        self.size = size
        return True

    def text(self) -> str:
        """What was kept, cut and marked the way the executor does `stdout`."""
        kept = bytes(self._kept)
        text = kept[:_cut_utf8(kept, self._cap)].decode(errors="replace")
        return text + _NATIVE_TRUNCATION_MARKER if len(kept) > self._cap else text

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


async def execute_stream(spec, on_progress=None) -> dict:
    """Execute a canonical request and report protocol-neutral progress.

    Asks the capability policy as `execute` does, unless a service has decided."""
    no_net, is_open, refused = _under_policy(spec.no_net, spec.code, spec.stdin)
    if refused is not None:
        return refused
    if no_net != spec.no_net:
        spec = dataclasses.replace(spec, no_net=no_net)
    result = await _execute_stream(spec, on_progress)
    return _say_open(result) if is_open else result


async def _execute_stream(spec, on_progress) -> dict:
    """The work of `execute_stream`."""
    import asyncio

    if _rust is None:
        result = execute(
            spec.language, spec.code, stdin=spec.stdin, timeout=spec.timeout,
            workdir=spec.workdir, max_memory_mb=spec.max_memory_mb,
            max_output_kb=spec.max_output_kb, max_cpu=spec.max_cpu,
            no_net=spec.no_net,
        )
        result["streamed"] = False
        result["note"] = ("no native executor binary; ran without streaming. "
                          "Build it for progress updates.")
        return result

    refused = refuse_unencodable(spec.code, spec.stdin)
    if refused is not None:
        return contract.stamp(refused)

    # A supplied workdir (the execution service's per-run dependency directory,
    # issue #352) is the one the program must run in, and its owner removes it.
    # Only a directory allocated here is ours to delete. Same truthiness test as
    # execute()'s fallback branch, so the two backends agree on "supplied".
    owned = not spec.workdir
    workdir = (Path(tempfile.mkdtemp(prefix="codecalc-stream-")) if owned
               else Path(spec.workdir))
    created_identity = _dir_identity(workdir) if owned else None
    stdin_path = None
    proc = None
    communicate_task = None
    try:
        args = [_rust, "--lang", spec.language, "--timeout", str(spec.timeout),
                "--workdir", str(workdir)]
        if spec.max_memory_mb > 0:
            args += ["--max-memory-mb", str(spec.max_memory_mb)]
        if spec.max_output_kb > 0:
            args += ["--max-output-kb", str(spec.max_output_kb)]
        if spec.max_cpu > 0:
            args += ["--max-cpu", str(spec.max_cpu)]
        if spec.no_net:
            args += ["--no-net"]
        if spec.stdin:
            started = time.monotonic()
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8",  # as the binary reads it
                    newline="",  # and the caller's own line breaks, on Windows too
                    prefix="cc-stdin-", suffix=".txt", delete=False
                ) as stdin_file:
                    stdin_path = stdin_file.name
                    stdin_file.write(spec.stdin)
            except OSError as exc:
                unstored = _stdin_not_stored_result(spec.language, exc, str(workdir), started)
                unstored["streamed"] = False
                return contract.stamp(_ensure_strict_profile_disclosure(unstored))
            args += ["--stdin-file", stdin_path]

        # The Rust backend now writes `run.out` inside its own scratch
        # subdirectory, not directly under `workdir` — see
        # registry.RUN_SCRATCH_DIRNAME's docstring.
        output = _StreamedOutput(
            workdir / registry.RUN_SCRATCH_DIRNAME / "run.out",
            spec.max_output_kb * 1024 if spec.max_output_kb > 0 else MAX_OUTPUT_BYTES)
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            umask=program_umask,
        )
        if proc.stdin is None:
            raise RuntimeError("streaming executor stdin pipe was not created")
        proc.stdin.write(spec.code.encode())
        await proc.stdin.drain()
        proc.stdin.close()

        # `proc.communicate()` is started HERE, as a background task, not
        # after the progress loop below finishes. The old code called
        # `proc.wait()` in the loop and only drained stdout/stderr once that
        # returned — but `wait()` never reads a byte, and the Rust binary's
        # final JSON (the sandboxed program's captured stdout, up to
        # `max_output_kb`) goes out over the same pipe `wait()` was watching.
        # Once that JSON exceeds the OS pipe buffer (64 KiB, `F_GETPIPE_SZ`'s
        # default) or asyncio's own `StreamReader` backpressure limit (also
        # 64 KiB), the child blocks inside `write()` with room left to fill —
        # and nothing was ever going to drain it, because the loop's own exit
        # condition (`proc.returncode` becoming set) is the thing that write()
        # blocks forever. Confirmed live: a 240 KiB-capped stream sat for
        # >500s in `wchan anon_pipe_write` with an already-finished child and
        # a workdir that had already written the full output to `run.out`.
        # Starting the drain concurrently, before the loop even begins
        # polling, means the pipe is never left unread regardless of how
        # large the result is.
        communicate_task = asyncio.create_task(proc.communicate())

        try:
            done = False
            while not done:
                # `asyncio.wait`, not `wait_for` — `wait_for` cancels the awaited
                # future on its own timeout, which would tear down the very
                # drain this loop depends on after the first 0.25s tick.
                await asyncio.wait({communicate_task}, timeout=0.25)
                # Asked before the look, so that one look follows the end.
                done = communicate_task.done()
                if output.grew() and on_progress is not None:
                    await on_progress(output.size, f"stdout so far: {output.size} bytes")
        finally:
            # Before the clean-up below: Windows cannot delete an open file.
            output.close()

        stdout_bytes, stderr_bytes = communicate_task.result()
        result = json.loads(stdout_bytes.decode(errors="replace"))
        if not isinstance(result, dict) or "ok" not in result:
            return {"ok": False,
                    "error": f"executor invalid output: {stderr_bytes[:200]!r}"}
        result["streamed_partial"] = output.text()
        result["streamed"] = True
        result["backend"] = "rust"
        _name_the_failure(result)
        return contract.stamp(_ensure_strict_profile_disclosure(result))
    except Exception as exc:
        return contract.stamp({"ok": False, "error": f"stream failed: {exc}"})
    finally:
        # Runs on EVERY exit from the try block above, including
        # `asyncio.CancelledError` — a `BaseException` since Python 3.8, so
        # the `except Exception` above never sees it and this cleanup used
        # to live there ONLY, meaning cancellation skipped it entirely. The
        # realistic trigger is an MCP client cancelling `execute_code_stream`
        # mid-stream, not a raised exception: reproduced live with a
        # `time.sleep(15)` program, cancelled ~1s in — codecalc-exec was
        # still alive 2.5s later, and its workdir was already gone, because
        # `_rmtree_checked` below ran with nothing having killed the process
        # first and nothing having cancelled the drain task either. Placed
        # BEFORE `_rmtree_checked`, not after, for exactly that reason: a
        # still-running executor must lose its process before it loses its
        # workdir, never the other way round. Guarded on "not already done/
        # exited" so the normal-return and ordinary-exception paths (which
        # already drove both to completion) do nothing extra here. The
        # CancelledError itself is never caught anywhere above, so it keeps
        # propagating to the caller once this block finishes — cancellation
        # must never come back as a `stream failed:` result.
        try:
            if proc is not None and proc.returncode is None:
                # SIGTERM first: the executor ends the program's whole process
                # group on it, which nobody can do for it after a SIGKILL. On
                # Windows this is a kill, and its job object ends the rest.
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                # Confirms that it is gone before the workdir it was writing
                # into is removed. Its pipes are read meanwhile: asyncio reports
                # a process as ended only after both are at their end, which a
                # large result nobody reads would prevent. Bounded and
                # best-effort. Shielded, because an anyio cancel scope, which is
                # how a client's cancel arrives, ends every further await at once.
                if communicate_task is None or communicate_task.done():
                    communicate_task = asyncio.create_task(proc.communicate())
                import anyio
                with anyio.CancelScope(shield=True):
                    ended, _ = await asyncio.wait({communicate_task}, timeout=3)
                    if not ended:
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                        await asyncio.wait({communicate_task}, timeout=5)
        finally:
            if communicate_task is not None and not communicate_task.cancel():
                # Done: take its error, if any, or asyncio logs it as unseen.
                with contextlib.suppress(asyncio.CancelledError):
                    communicate_task.exception()
            if stdin_path:
                Path(stdin_path).unlink(missing_ok=True)
            if owned:
                _rmtree_checked(workdir, created_identity)


def catalog() -> list[dict]:
    """The `list_languages` payload: the registry plus what was measured here.

    `available` used to be the whole answer, and it was computed from
    RESOLUTION — `shutil.which` (or the Rust `--probe`) finding the command on
    PATH. That is a weaker fact than the name promises: on a desktop
    Git-for-Windows install `bash` resolved, was reported available, and failed
    100% of the time. A model consults this tool before choosing a language, so
    a runtime advertised as usable that never works is worse than one reported
    missing.

    So the claim now carries its own basis. `status` says which of the four
    states was reached and `status_basis` says which measurement decided it —
    `resolved` here, which is why `status` never reaches `available`. Promoting
    a runtime to `available` means RUNNING it, which is what `doctor --deep`
    is for; doing it on a tool call would turn a listing into 31 spawns.

    `available` is kept, unchanged, because clients read it. It is now the
    boolean shadow of `status` rather than the only thing on offer.

    each entry also carries `tier` (registry.RELIABILITY_TIERS),
    already attached by `registry.all_languages()`. `status` is what THIS
    machine resolved just now; `tier` is what codecalc's own CI has actually
    verified, project-wide. The two are orthogonal on purpose — `status`
    can read `installed` for a language whose `tier` is `best_effort` or
    worse, which is precisely the case a resolved-but-broken toolchain
    produces (see RELIABILITY_TIERS for why that gap matters).
    """
    langs = registry.all_languages()
    resolved = probe()
    for entry in langs:
        found = resolved.get(entry["name"], True)
        entry["available"] = found
        entry["status"] = "installed" if found else "supported"
        entry["status_basis"] = "resolved"
    return langs


def probe(timeout: float = 15, *, fallback: bool = True) -> dict:
    """Runtime availability per language (uses the Rust --probe when present, and
    waits `timeout` seconds for it). Without `fallback` the answer is empty when the
    binary gives none: PATH alone does not show what the AppContainer can read."""
    if _rust:
        try:
            proc = subprocess.run([_rust, "--probe"], capture_output=True, timeout=timeout)
            data = json.loads(proc.stdout.decode())
            if isinstance(data, dict):
                return data
        except Exception:
            # Native probe failed or unavailable; fall through to Python runtime probe.
            pass
    if not fallback:
        return {}
    # Python fallback: check the primary command of each language, on the SANDBOX
    # PATH — the one doctor and every real run use. This server's own PATH can
    # hold tools the sandbox cannot reach, and miss the ones it can.
    out = {}
    for name, entry in registry.LANGUAGES.items():
        # A plan the platform cannot run is unavailable regardless of what is
        # installed, and a shell-wrapped plan is available only when BOTH the
        # real tool and the shell resolve — probing bash alone advertised
        # gleam on machines that had never seen gleam.
        if not registry.plan_supported(name, windows=IS_WINDOWS):
            out[name] = False
            continue
        if name in registry.SHELL_WRAPPED:
            tool = registry.WRAPPED_TOOL[name]
            out[name] = (registry.which(tool) is not None
                         and registry.which("bash") is not None)
            continue
        # The compile tool when there is a compile step, otherwise what `run`
        # launches; `secondary_command` below is the second check.
        template = entry["compile"] or entry["run"]
        cmd = template[0] if template else "bash"
        if cmd.startswith("{"):
            cmd = "bash"
        if cmd.startswith(("bash", "sh")):
            cmd = "bash"
        resolved = registry.which(cmd) is not None
        # A plan whose `run` step needs a SECOND, different tool (kotlin:
        # `kotlinc` resolving says nothing about whether `java` is present)
        # is not available until THAT resolves too — see
        # registry.secondary_command's docstring. Mirrors doctor.report()'s
        # identical check; the two agreeing on what resolves is what
        # tests/test_platform_contract.py gates.
        secondary = registry.secondary_command(entry)
        if resolved and secondary is not None:
            resolved = registry.which(secondary) is not None
        out[name] = resolved
    return out
