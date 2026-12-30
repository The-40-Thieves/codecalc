"""Each solver call runs in a process of its own, with memory and time limits:
whatever becomes of that process, the call returns a coded result and the server
keeps answering.

The failures are generic stand-ins. This file, run as `--worker`, is the real
worker with a `z3_check` that obeys a `; stand-in: NAME ARGUMENT` comment at the
top of the script (sleep, end, allocate, print rubbish, ...); run as `--server`
it is the real server using that worker. All limits are the real ones.

Standalone script, not pytest -- see tests/conftest.py.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

GOOD = "(declare-const x Int)(assert (> x 5))(assert (< x 7))(check-sat)"
SRC = "def f(x: int):\n    if x == 3:\n        return 1\n    return 0\n"
#: Five steps, each apart from the next: a plan that needs the solver.
RING = [{"id": str(i), "exclusive_with": [str((i + 1) % 5)]} for i in range(5)]
FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail if not cond else ''}", flush=True)
    if not cond:
        FAILS.append(name)


def script(stand_in: str, argument: str = "") -> str:
    return f"; stand-in: {stand_in} {argument}\n{GOOD}"


def worker_command() -> list[str]:
    return [sys.executable, "-P", str(pathlib.Path(__file__).resolve()), "--worker"]


# ── the stand-in worker ─────────────────────────────────────────────────────
def _raw(data: bytes) -> None:
    """Write to the reply pipe behind the worker's back, then end."""
    view = memoryview(data)
    while view:
        view = view[os.write(_raw.fd, view):]
    os._exit(0)


def _beat(path: str) -> None:
    """Append to a file for as long as this process lives."""
    while True:
        with pathlib.Path(path).open("ab") as f:
            f.write(b".")
        time.sleep(0.05)


def _allocate() -> None:
    kept = []
    while True:
        kept.append(bytearray(b"x") * (16 << 20))


def _worker() -> None:
    _raw.fd = os.dup(1)  # before the real worker points stdout at nothing
    del sys.argv[1]
    from codecalc import _solver_worker as worker

    real = worker.OPERATIONS["z3_check"]

    def z3_check(arguments, solving):
        first = arguments["smt2"].split("\n", 1)[0].split(None, 3)  # a path can hold spaces
        name, argument = (first[2], first[3] if len(first) > 3 else "") \
            if first[:2] == [";", "stand-in:"] else ("", "")
        if name == "sleep":
            time.sleep(600)
        elif name == "solve-forever":
            solving()
            time.sleep(600)
        elif name == "exit":
            os._exit(7)
        elif name == "abort":
            os.abort()
        elif name == "allocate":
            _allocate()
        elif name == "memory-error":
            raise MemoryError
        elif name == "slow-exit":
            os.write(_raw.fd, b'{"ok": true, "result": "slow"}\n')
            time.sleep(600)
        elif name == "raise":
            raise ValueError("a defect")
        elif name == "rubbish":
            _raw(b"\xff\x00 not json\n")
        elif name == "no-newline":
            _raw(b"not json")
        elif name == "wrong-shape":
            _raw(b'["ok"]\n')
        elif name == "nothing":
            _raw(b"")
        elif name == "too-much":
            _raw(b"x" * (64 << 20))
        elif name == "print":
            print('{"ok": true, "result": "printed"}', flush=True)
            os.write(1, b"noise on stdout\n")
            os.write(2, b"noise on stderr\n" * 100_000)
        elif name == "environment":
            return {"ok": True, "names": sorted(os.environ), "path": sys.path}
        elif name == "beat":
            _beat(argument)
        return real(arguments, solving)

    worker.OPERATIONS["z3_check"] = z3_check
    worker.main()


def _server() -> None:
    from codecalc import server, solver_process

    solver_process._command = worker_command
    solver_process._SLOTS = threading.BoundedSemaphore(4)  # on one core, too
    sys.argv = ["codecalc"]
    server.main()


# ── one process, called directly ────────────────────────────────────────────
def check_outcomes() -> None:
    from codecalc import logic, solver_process

    good = logic.z3_check(GOOD)
    check("a plain script is answered", good.get("result") == "sat" and good.get("model") == {"x": "6"},
          f"-> {good}")
    started = time.monotonic()
    for _ in range(10):
        logic.z3_check(GOOD)
    print(f"     one call takes {(time.monotonic() - started) * 100:.0f} ms (mean of 10)")

    solver_process._command = worker_command
    for name, code, words in (
        ("exit", "worker_failure", "ended before it answered"),
        ("abort", "worker_failure", "ended before it answered"),
        ("allocate", "resource_exhausted", "1024 MB"),
        ("memory-error", "resource_exhausted", "too deeply nested"),
        ("raise", "internal", "a defect"),
        ("rubbish", "internal", "no usable answer"),
        ("no-newline", "internal", "no usable answer"),
        ("wrong-shape", "internal", "no usable answer"),
        ("nothing", "internal", "no usable answer"),
        ("too-much", "resource_exhausted", "larger than 4 MB"),
    ):
        r = logic.z3_check(script(name))
        check(f"{name}: {code}", r.get("ok") is False and r.get("code") == code
              and words in r.get("error", "") and "session" not in r.get("remedy", ""), f"-> {str(r)[:300]}")
        check(f"{name}: the next call is answered", logic.z3_check(GOOD) == good)
    r = logic.z3_check(script("print"))
    check("what the worker prints is not taken for its answer", r == good, f"-> {str(r)[:300]}")

    started = time.monotonic()
    r = logic.z3_check(script("slow-exit"))
    took = time.monotonic() - started
    check("a worker that is slow to exit keeps its answer", r == {"ok": True, "result": "slow"} and took < 10,
          f"-> {took:.1f}s {r}")

    os.environ["CODECALC_HTTP_TOKEN"] = "stand-in"  # noqa: S105 -- not a secret
    try:
        r = logic.z3_check(script("environment"))
    finally:
        del os.environ["CODECALC_HTTP_TOKEN"]
    check("the worker does not get the server's tokens",
          r.get("ok") is True and "PATH" in r["names"] and "CODECALC_HTTP_TOKEN" not in r["names"], f"-> {r}")
    check("the server's current folder is not on the worker's import path",
          "" not in r.get("path", [""]), f"-> {r.get('path')}")
    check("nothing is left running", not solver_process._LIVE, f"-> {solver_process._LIVE}")


def check_time() -> None:
    from codecalc import branch_reachability, logic, solver_process

    grace, solver_process.GRACE_SECONDS = solver_process.GRACE_SECONDS, 1
    try:
        for name, words in (("sleep", "while reading the script"), ("solve-forever", "while solving")):
            started = time.monotonic()
            r = logic.z3_check(script(name), timeout_ms=1000)
            took = time.monotonic() - started
            check(f"{name}: stopped at its time limit",
                  r.get("code") == "timeout" and words in r["error"] and 1.5 < took < 10, f"-> {took:.1f}s {r}")
        # The worker above also ends itself, so each side is tried without the other.
        solver_process._command = lambda: [sys.executable, "-c", "import time; time.sleep(600)"]
        started = time.monotonic()
        r = logic.z3_check(GOOD, timeout_ms=1000)
        took = time.monotonic() - started
        check("the server stops a worker that ignores its deadline",
              r.get("code") == "timeout" and took < 10 and not solver_process._LIVE, f"-> {took:.1f}s {r}")
        proc = subprocess.Popen([*worker_command(), "1", str(os.getpid())], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, env=solver_process._env())
        request = {"operation": "z3_check", "arguments": {"smt2": script("sleep"), "timeout_ms": 1}}
        proc.communicate(json.dumps(request).encode() + b"\n", timeout=60)
        check("the worker ends itself at the deadline", proc.returncode == solver_process.EXIT_TIME,
              f"-> {proc.returncode}")
    finally:
        solver_process.GRACE_SECONDS = grace
        solver_process._command = worker_command
    r = branch_reachability.analyze("python3", SRC)
    check("branch_reachability is answered", r.get("reachable_count") == 1, f"-> {r}")


def check_never_in_the_server() -> None:
    """No worker, no answer: a coded error, and z3 is not loaded here."""
    from codecalc import branch_reachability, logic, plan_order, solver_process

    calls = {"plan_order": lambda: plan_order.plan_order(RING),
             "z3_check": lambda: logic.z3_check(GOOD),
             "branch_reachability": lambda: branch_reachability.analyze("python3", SRC)}
    kept = solver_process._command
    no_limits = [sys.executable, "-c", f"raise SystemExit({solver_process.EXIT_NO_LIMITS})"]
    try:
        for what, command in (("cannot be started", [str(REPO_ROOT / "no-such-program")]),
                              ("cannot be started", [""]), ("cannot be started", [None]),
                              ("cannot limit itself", no_limits)):
            solver_process._command = lambda command=command: command
            for tool, call in calls.items():
                r = call()
                check(f"{tool}: a worker that {what} is a coded error",
                      r.get("ok") is False and r.get("code") == "worker_failure"
                      and "did not run" in r["error"], f"-> {r}")
        solver_process._command = lambda: [sys.executable, "-c", "raise SystemExit(1)"]
        for tool, call in calls.items():
            r = call()
            check(f"{tool}: a worker that fails to load is a coded error",
                  r.get("code") == "worker_failure", f"-> {r}")
    finally:
        solver_process._command = kept
    check("this process never loaded z3", "z3" not in sys.modules)


def _descriptors() -> int:
    folder = pathlib.Path("/proc/self/fd")
    return len(list(folder.iterdir())) if folder.exists() else 0


def check_failed_start() -> None:
    """A start that fails halfway is a coded error and leaves nothing behind."""
    from codecalc import guarded, logic, solver_process

    logic.z3_check(GOOD)
    before = _descriptors()
    real_start, real_job = threading.Thread.start, guarded._create_windows_job
    real_assign = guarded._assign_windows_job

    def no_job(*_args):
        raise AttributeError("no job objects here")

    try:
        for allowed in range(3):
            left = [allowed]

            def start(thread, left=left):
                if not left[0]:
                    raise RuntimeError("can't start new thread")
                left[0] -= 1
                real_start(thread)

            threading.Thread.start = start
            r = logic.z3_check(GOOD)
            threading.Thread.start = real_start
            check(f"no thread to spare after {allowed}: a coded error", r.get("code") == "resource_exhausted"
                  and "thread" in r["error"], f"-> {r}")
        guarded._create_windows_job = no_job
        r = logic.z3_check(GOOD)
        check("no job object: a coded error", r.get("code") == "worker_failure" and "did not run" in r["error"],
              f"-> {r}")
        for what, create, assign in (("made", lambda _mb: None, real_assign), ("joined", real_job, lambda *_: False)):
            guarded._create_windows_job, guarded._assign_windows_job = create, assign
            r = logic.z3_check(GOOD)
            if os.name == "nt":
                check(f"a job object that cannot be {what}: a coded error", r.get("code") == "worker_failure"
                      and "did not run" in r["error"], f"-> {r}")
            else:
                check(f"a job object that cannot be {what} matters on Windows only", r.get("ok") is True, f"-> {r}")
    finally:
        threading.Thread.start, guarded._create_windows_job = real_start, real_job
        guarded._assign_windows_job = real_assign
    check("a failed start leaves no process and no open descriptor",
          not solver_process._LIVE and _descriptors() == before, f"-> {before} {_descriptors()}")


def check_memory_watch() -> None:
    """macOS has no limit to set, so the worker watches what it uses. Resident
    memory leaves compressed pages out; the footprint counts them."""
    from codecalc import _solver_worker as worker

    if sys.platform != "darwin":
        check("memory is watched on macOS only", worker._used_bytes() == 0)
        return
    before = worker._footprint()
    kept = bytearray(b"x") * (256 << 20)
    after = worker._footprint()
    check("the footprint is read", 1 << 20 < before < 4 << 30, f"-> {before}")
    check("the footprint grows with what is allocated", after - before > 200 << 20, f"-> {after - before}")
    check("...and is what the watch goes by", worker._used_bytes() >= after - (32 << 20))
    del kept


def check_launcher() -> None:
    """A virtual environment's python.exe is not what runs in the job on Windows."""
    from codecalc import solver_process

    kept = getattr(sys, "_base_executable", None)
    env: dict[str, str] = {}
    try:
        for base, want in ((sys.executable + "-base", sys.executable + "-base"), (sys.executable, sys.executable)):
            sys._base_executable = base
            command = [sys.executable, "-P"]
            solver_process._without_launcher(command, env)
            check(f"the interpreter that is started is {'the base one' if base != sys.executable else 'this one'}",
                  command == [want, "-P"], f"-> {command}")
        check("...and it is told its environment", env == {"__PYVENV_LAUNCHER__": sys.executable}, f"-> {env}")
    finally:
        sys._base_executable = kept


def check_import_path() -> None:
    """The folder codecalc is imported from must not come before the standard
    library, and the current folder must not count at all."""
    from codecalc import guarded, logic

    with tempfile.TemporaryDirectory() as folder:
        pathlib.Path(folder, "json.py").write_text("raise SystemExit('shadowed')\n", encoding="utf-8")
        pathlib.Path(folder, "only_here.py").write_text("", encoding="utf-8")
        proc = subprocess.run([sys.executable, "-P", "-c", guarded.FIND_PACKAGE
                               + "import json, only_here; print('found')", folder],
                              capture_output=True, text=True, timeout=60)
        # The worker `guarded` uses where it cannot fork, started from that folder.
        guarded._shutdown_spawn_worker()
        kept = pathlib.Path.cwd()
        os.chdir(folder)
        try:
            r = guarded._run_spawned(logic._evaluate_expression, ("2+2",), {}, 30, 2048, 60)
        finally:
            os.chdir(kept)
            guarded._shutdown_spawn_worker()
        check("the current folder cannot shadow it for guarded's worker either",
              (r.get("value") or {}).get("value") is not None, f"-> {r}")
    check("the package's folder cannot shadow the standard library", proc.stdout.strip() == "found",
          f"-> {proc.stdout}{proc.stderr[-300:]}")


def _nap() -> None:
    time.sleep(3)


def check_forks() -> None:
    """A process forked for `guarded` must not hold up a solver call starting at
    the same moment."""
    from codecalc import guarded, logic, solver_process

    results: list[dict] = []
    call = threading.Thread(target=lambda: results.append(logic.z3_check(GOOD)))
    with guarded.FORK_LOCK:
        call.start()
        time.sleep(1)
        waiting = not solver_process._LIVE and not results
    call.join()
    check("a worker does not start while a fork is under way", waiting and results[0].get("ok") is True,
          f"-> {waiting} {results}")
    if not guarded.CAN_FORK:
        return
    stop = threading.Event()

    def fork() -> None:
        while not stop.is_set():
            guarded.run_guarded(_nap)

    forking = [threading.Thread(target=fork) for _ in range(8)]
    for t in forking:
        t.start()
    slowest = 0.0
    for _ in range(60):
        started = time.monotonic()
        logic.z3_check(GOOD)
        slowest = max(slowest, time.monotonic() - started)
    stop.set()
    for t in forking:
        t.join()
    check("60 calls next to 8 forking threads: none waits for a fork", slowest < 2, f"-> {slowest:.1f}s")


def check_slots() -> None:
    from codecalc import logic, solver_process

    wait, solver_process.QUEUE_SECONDS = solver_process.QUEUE_SECONDS, 0.2
    try:
        for _ in range(solver_process.MAX_PROCESSES):
            solver_process._SLOTS.acquire()
        r = logic.z3_check(GOOD)
        check("no free slot is a coded error", r.get("code") == "resource_exhausted"
              and "already running" in r["error"], f"-> {r}")
    finally:
        for _ in range(solver_process.MAX_PROCESSES):
            solver_process._SLOTS.release()
        solver_process.QUEUE_SECONDS = wait
    check("a freed slot is usable again", logic.z3_check(GOOD).get("ok") is True)


def check_together() -> None:
    """Many calls at once, some of whose processes die."""
    from codecalc import logic, solver_process

    kinds = ["", "exit", "", "", "allocate", "", "too-much", "", "abort", "", "", ""]
    expected = {"": None, "exit": "worker_failure", "abort": "worker_failure",
                "allocate": "resource_exhausted", "too-much": "resource_exhausted"}
    results: list = [None] * len(kinds)
    wait, solver_process.QUEUE_SECONDS = solver_process.QUEUE_SECONDS, 120

    def work(i: int) -> None:
        results[i] = logic.z3_check(script(kinds[i]) if kinds[i] else GOOD)

    try:
        pool = [threading.Thread(target=work, args=(i,)) for i in range(len(kinds))]
        for t in pool:
            t.start()
        for t in pool:
            t.join()
    finally:
        solver_process.QUEUE_SECONDS = wait
    wrong = [(k, str(r)[:200]) for k, r in zip(kinds, results, strict=True)
             if (r or {}).get("code") != expected[k] or (not k and r.get("model") != {"x": "6"})]
    check("each of 12 calls at once gets its own outcome", not wrong, f"-> {wrong}")


# ── a real server over stdio ────────────────────────────────────────────────
class Server:
    """Raw JSON-RPC, so that every byte the server puts on stdout is seen."""

    def __init__(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        self.proc = subprocess.Popen(
            [sys.executable, str(pathlib.Path(__file__).resolve()), "--server"], env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.lines: list[bytes] = []
        self.answers: dict[int, dict] = {}
        self.changed = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0
        first = self.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "0"}})
        self.wait(first)
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        for line in self.proc.stdout:
            with self.changed:
                self.lines.append(line)
                try:
                    message = json.loads(line)
                    if "id" in message and "method" not in message:
                        self.answers[message["id"]] = message
                except (ValueError, TypeError):
                    pass  # `clean` reports it
                self.changed.notify_all()

    def _write(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        self.proc.stdin.flush()

    def send(self, method: str, params: dict) -> int:
        self.next_id += 1
        self._write({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        return self.next_id

    def call(self, tool: str, arguments: dict) -> int:
        return self.send("tools/call", {"name": tool, "arguments": arguments})

    def wait(self, request: int, seconds: float = 60) -> dict:
        with self.changed:
            if not self.changed.wait_for(lambda: request in self.answers, seconds):
                return {}
            result = self.answers[request].get("result") or self.answers[request]
        return result.get("structuredContent") or result

    def clean(self) -> list[bytes]:
        """Lines on stdout that are not protocol messages."""
        bad = []
        for line in self.lines:
            try:
                ok = json.loads(line).get("jsonrpc") == "2.0"
            except (ValueError, AttributeError):
                ok = False
            if not ok:
                bad.append(line[:200])
        return bad


def check_server() -> None:
    server = Server()
    try:
        slow = server.call("z3_check", {"smt2": script("sleep")})
        for name, code in (("exit", "worker_failure"), ("abort", "worker_failure"),
                           ("allocate", "resource_exhausted"), ("rubbish", "internal"),
                           ("too-much", "resource_exhausted"), ("print", None)):
            dying = server.call("z3_check", {"smt2": script(name)})
            other = server.wait(server.call("calc_exact", {"expr": "6*7"}))
            r = server.wait(dying)
            check(f"server: {name} gives {code or 'the answer'}, and other calls are answered",
                  "ok" in r and r.get("code") == code and "42" in str(other), f"-> {str(r)[:300]} / {str(other)[:200]}")
        r = server.wait(server.call("z3_check", {"smt2": '(echo "to stdout")' + GOOD}))
        check("server: a script that prints is answered", r.get("result") == "sat", f"-> {r}")
        r = server.wait(server.call("branch_reachability", {"language": "python3", "code": SRC}))
        check("server: branch_reachability is answered", r.get("reachable_count") == 1, f"-> {r}")
        r = server.wait(slow)
        check("server: a call that never answers is a timeout", r.get("code") == "timeout"
              and "15s" in r["error"], f"-> {r}")
        check("server: stdout carries protocol messages only", len(server.lines) > 8 and not server.clean(),
              f"-> {len(server.lines)} lines, {server.clean()[:3]}")
    finally:
        server.proc.kill()
        server.proc.wait()


def _size(path: str) -> int:
    try:
        return pathlib.Path(path).stat().st_size
    except OSError:
        return 0


def check_server_ends(how: str) -> None:
    """The worker of a call in progress does not outlive the server."""
    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder, "beat"))
        server = Server()
        server.call("z3_check", {"smt2": script("beat", path)})
        until = time.monotonic() + 30
        while not _size(path) and time.monotonic() < until:
            time.sleep(0.05)
        check(f"server {how}: the worker was running", _size(path) > 0)
        started = time.monotonic()
        if how == "is killed":
            server.proc.kill()
        elif how == "is terminated":
            server.proc.terminate()
        else:
            server.proc.stdin.close()
        try:
            server.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            server.proc.kill()
            server.proc.wait()
        took = time.monotonic() - started
        time.sleep(1.5)
        size = _size(path)
        time.sleep(1)
        check(f"server {how}: the worker ends with it", _size(path) == size, f"-> {size} {_size(path)}")
        check(f"server {how}: it does not wait for the call", took < 8, f"-> {took:.1f}s")


def check_client_cancels() -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder, "beat"))
        server = Server()
        request = server.call("z3_check", {"smt2": script("beat", path)})
        until = time.monotonic() + 30
        while not _size(path) and time.monotonic() < until:
            time.sleep(0.05)
        server._write({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": request}})
        time.sleep(1.5)
        size = _size(path)
        time.sleep(1)
        check("a cancelled call's worker ends", 0 < size == _size(path), f"-> {size} {_size(path)}")
        r = server.wait(server.call("z3_check", {"smt2": GOOD}))
        check("the server answers after a cancelled call", r.get("result") == "sat", f"-> {r}")
        server.proc.kill()
        server.proc.wait()


def check_response_deadline() -> None:
    """The tool deadline ends the worker, and still arrives as an MCPError."""
    import asyncio
    import types

    import anyio
    from mcp.shared.exceptions import MCPError

    from codecalc import logic, mcp_middleware, solver_process

    ctx = types.SimpleNamespace(method="tools/call", params={"name": "z3_check"})

    async def tool(_ctx):
        return await anyio.to_thread.run_sync(logic.z3_check, script("sleep"))

    async def call():
        return await mcp_middleware.timeout_middleware(
            ctx, lambda c: mcp_middleware.end_abandoned_solver_middleware(c, tool))

    limit, mcp_middleware.TOOL_TIMEOUTS["z3_check"] = mcp_middleware.TOOL_TIMEOUTS["z3_check"], 2
    started = time.monotonic()
    try:
        outcome = repr(asyncio.run(call()))
    except MCPError as exc:
        outcome = str(exc)
    finally:
        mcp_middleware.TOOL_TIMEOUTS["z3_check"] = limit
    while solver_process._LIVE and time.monotonic() - started < 10:
        time.sleep(0.05)  # its thread tidies up just after the caller is told
    took = time.monotonic() - started
    check("a call past the tool deadline ends its worker",
          "response deadline" in outcome and took < 10 and not solver_process._LIVE, f"-> {took:.1f}s {outcome}")


def check_slow_start() -> None:
    """While one worker is slow to start, the event loop keeps running, also when
    calls end or are cancelled; and the cancelled call's worker does not stay."""
    import asyncio
    import types

    import anyio

    from codecalc import logic, mcp_middleware, solver_process

    ctx = types.SimpleNamespace(method="tools/call", params={"name": "z3_check"})
    starting = threading.Event()
    real = subprocess.Popen

    def slow(*args, **kwargs):
        starting.set()
        time.sleep(4)
        return real(*args, **kwargs)

    async def hangs(_ctx):
        return await anyio.to_thread.run_sync(logic.z3_check, script("sleep"))

    async def returns(_ctx):
        return {}

    async def scenario() -> float:
        call = asyncio.create_task(mcp_middleware.end_abandoned_solver_middleware(ctx, hangs))
        await asyncio.to_thread(starting.wait, 30)
        longest = 0.0
        started = last = time.monotonic()
        for step in range(100):
            if step == 10:
                await mcp_middleware.end_abandoned_solver_middleware(ctx, returns)
            if step == 20:
                call.cancel()
            await asyncio.sleep(0.01)
            now = time.monotonic()
            longest, last = max(longest, now - last), now
        check("slow start: the checks ran while the worker was starting",
              time.monotonic() - started < 3 and not solver_process._LIVE)
        await asyncio.gather(call, return_exceptions=True)
        return longest

    solver_process.subprocess = types.SimpleNamespace(**{**vars(subprocess), "Popen": slow})
    began = time.monotonic()
    try:
        longest = asyncio.run(scenario())
    finally:
        solver_process.subprocess = subprocess
    check("slow start: the event loop is never held up", longest < 1, f"-> {longest:.1f}s")
    time.sleep(max(0.0, began + 6 - time.monotonic()))
    check("slow start: a call cancelled meanwhile leaves no worker", not solver_process._LIVE,
          f"-> {solver_process._LIVE}")


def main() -> int:
    check_outcomes()
    check_time()
    check_failed_start()
    check_memory_watch()
    check_launcher()
    check_import_path()
    check_forks()
    check_slots()
    check_together()
    check_never_in_the_server()
    check_server()
    check_client_cancels()
    check_response_deadline()
    check_slow_start()
    for how in ("is killed", "is terminated", "loses its client"):
        check_server_ends(how)
    print(f"=== {'FAILED: ' + ', '.join(FAILS) if FAILS else 'all passed'} ===")
    return 1 if FAILS else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        _worker()
    elif sys.argv[1:2] == ["--server"]:
        _server()
    else:
        sys.exit(main())
