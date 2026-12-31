"""The process one solver call runs in. Started by `solver_process`, never imported
by the server.

It limits itself, loads z3, reads one JSON request from stdin, writes one JSON
reply and exits. The reply goes to a private copy of stdout, and stdout itself is
pointed at nothing, so whatever else is printed here cannot pass for a reply.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from . import errors, guarded
from .solver_process import (
    CEILING_MB,
    EXIT_MEMORY,
    EXIT_NO_LIMITS,
    EXIT_TIME,
    MEMORY_MB,
    SOLVING,
)

_WATCH_SECONDS = 0.1


def _limit_memory() -> bool:
    """Apply the operating system's memory limit. False if it did not take."""
    ceiling = CEILING_MB * 1024 * 1024
    if os.name == "nt":
        # From in here rather than by the server: a virtual environment's
        # python.exe starts the real interpreter as a process of its own, which
        # could be running before the server had put it in a job.
        import ctypes

        kernel32 = guarded._win_kernel32()
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)  # no crash dialogs
        job = guarded._create_windows_job(CEILING_MB)  # the handle stays open until exit
        return bool(job and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()))
    import resource

    def lower(kind: int, value: int) -> None:
        hard = resource.getrlimit(kind)[1]
        value = value if hard == resource.RLIM_INFINITY else min(value, hard)
        resource.setrlimit(kind, (value, value))

    with contextlib.suppress(ValueError, OSError):
        lower(resource.RLIMIT_CORE, 0)
    try:
        lower(resource.RLIMIT_AS, ceiling)
    except (ValueError, OSError):
        # macOS does not honour this limit; `_watch` stands in for it there.
        return sys.platform == "darwin"
    return True


def _footprint() -> int:
    """This process's memory as macOS counts it, compressed pages included, or 0
    if the system will not say. Resident memory leaves those out, so a process
    could outgrow its limit under memory pressure without ever showing it."""
    import ctypes

    try:
        ask = ctypes.CDLL(None).proc_pid_rusage
    except (AttributeError, OSError):
        return 0
    # struct rusage_info_v0: a 16-byte id, then ten 64-bit numbers.
    info = (ctypes.c_uint64 * 12)()
    ask.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    return info[9] if ask(os.getpid(), 0, ctypes.byref(info)) == 0 else 0


def _used_bytes() -> int:
    """Memory in use where it has to be watched (macOS), else 0."""
    if sys.platform != "darwin":
        return 0
    import resource

    return max(_footprint(), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def _watch(deadline: float, server_pid: int) -> None:
    """End this process at the deadline, over the memory limit, or once the server
    is gone. The server enforces the deadline too; this covers its absence."""
    ceiling = max(CEILING_MB * 1024 * 1024, _used_bytes())
    while True:
        time.sleep(_WATCH_SECONDS)
        if time.monotonic() >= deadline:
            os._exit(EXIT_TIME)
        if _used_bytes() > ceiling:
            os._exit(EXIT_MEMORY)
        # On Windows the server's job object does this.
        if os.name != "nt" and os.getppid() != server_pid:
            os._exit(1)


def _z3_check(arguments: dict[str, Any], solving: Callable[[], None]) -> dict[str, Any]:
    from . import logic

    return logic._z3_check(**arguments, solving=solving)


def _branch_reachability(arguments: dict[str, Any], solving: Callable[[], None]) -> dict[str, Any]:
    from . import branch_reachability

    return branch_reachability._analyze(**arguments)


def _plan_order(arguments: dict[str, Any], solving: Callable[[], None]) -> dict[str, Any]:
    from . import plan_order

    return plan_order._search(**arguments)


#: Everything the server may ask for.
OPERATIONS: dict[str, Callable[[dict[str, Any], Callable[[], None]], dict[str, Any]]] = {
    "z3_check": _z3_check,
    "branch_reachability": _branch_reachability,
    "plan_order": _plan_order,
}


def _answer(request: dict[str, Any], solving: Callable[[], None]) -> bytes:
    try:
        return json.dumps(OPERATIONS[request["operation"]](request["arguments"], solving)).encode()
    except MemoryError:
        os._exit(EXIT_MEMORY)  # building an answer could fail the same way
    except (RecursionError, ImportError) as exc:
        failure = errors.error_result(errors.classify(exc), f"{type(exc).__name__}: {exc}"[:2000])
    except Exception as exc:
        # Not `classify`: the operations refuse bad input themselves, so what
        # gets here is a defect, and must not be reported as the caller's.
        failure = errors.error_result(errors.INTERNAL, f"{type(exc).__name__}: {exc}"[:2000])
    return json.dumps(failure).encode()


def main() -> None:
    seconds, server_pid = float(sys.argv[1]), int(sys.argv[2])
    replies = os.fdopen(os.dup(1), "wb", buffering=0)
    nothing = os.open(os.devnull, os.O_WRONLY)
    os.dup2(nothing, 1)

    def send(data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[replies.write(view):]

    if not _limit_memory():
        os._exit(EXIT_NO_LIMITS)
    if os.name != "nt":
        import resource

        with contextlib.suppress(ValueError, OSError):
            cpu = math.ceil(seconds) + 1
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    threading.Thread(target=_watch, args=(time.monotonic() + seconds, server_pid), daemon=True).start()

    from . import optional

    with contextlib.suppress(optional.MissingExtra):  # the operation reports it
        optional.require("z3").set_param("memory_max_size", MEMORY_MB)
    request = json.loads(sys.stdin.buffer.readline())
    send(_answer(request, lambda: send(SOLVING)) + b"\n")
    # Nothing here needs tidying up, and z3 takes a while to.
    os._exit(0)


if __name__ == "__main__":
    main()
