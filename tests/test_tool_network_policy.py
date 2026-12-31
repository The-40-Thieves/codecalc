"""Every tool asks the capability policy about the network.

- Each registered tool is classified in `tool_policy.NETWORK_USE`, came through
  its gate, and one that is not classified cannot be registered.
- Under `deny-network` each tool that starts programs starts them without the
  network. Where this host cannot do that the result says so, and with `strict`
  the call is refused. A program that connects to a listener of this test shows
  it. A session's own worker is refused where another way could be blocked.
- An unknown directive stops the server.
- A tool that fetches refuses before it asks anybody or starts anything.
- `deny-network,allow-network` and no policy at all leave the runs as they are.

Everything stays on the loopback interface.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

# Before the import that reads them: nothing here may touch the user's own.
_STATE = tempfile.mkdtemp(prefix="codecalc-toolpolicy-")
os.environ["CODECALC_RUN_STATE_DIR"] = str(pathlib.Path(_STATE, "runs"))
os.environ["CODECALC_AUDIT_LOG"] = str(pathlib.Path(_STATE, "audit.log"))
os.environ["CODECALC_SESSION_ROOT"] = str(pathlib.Path(_STATE, "sessions"))
os.environ.pop("CODECALC_CAPABILITY_POLICY", None)

from codecalc import capabilities, executor, packages, providers, run_supervisor, runtimes, server, sessions, setup
from codecalc.execution_service import ExecutionService, SessionService
from codecalc.tool_policy import NETWORK_USE, NetworkUse

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


@contextlib.contextmanager
def policy(value: str | None):
    os.environ.pop(capabilities.POLICY_ENV, None)
    if value is not None:
        os.environ[capabilities.POLICY_ENV] = value
    try:
        yield
    finally:
        os.environ.pop(capabilities.POLICY_ENV, None)


# ── 1. the table and the registration ──────────────────────────────────────
registered = {tool.name: tool for tool in server.mcp._tool_manager.list_tools()}
check("every registered tool is classified", not (set(registered) - set(NETWORK_USE)),
      f"-> {sorted(set(registered) - set(NETWORK_USE))}")
check("every classified tool exists", not (set(NETWORK_USE) - set(server.TOOL_GROUPS)),
      f"-> {sorted(set(NETWORK_USE) - set(server.TOOL_GROUPS))}")
past = [name for name, tool in registered.items()
        if getattr(tool.fn, "network_use", None) is not NETWORK_USE.get(name)]
check("every registered tool came through the gate", len(registered) > 50 and not past, f"-> {past}")
OPEN = {NetworkUse.RUNS, NetworkUse.BROKERED, NetworkUse.FETCHES}
differ = [name for name, tool in registered.items()
          if tool.annotations.open_world_hint is not (NETWORK_USE.get(name) in OPEN)]
check("the class agrees with the tool's open_world_hint", not differ, f"-> {differ}")


def a_new_tool() -> dict:
    return {"ok": True}


try:
    server.mcp.tool(group="calculator")(a_new_tool)
    said = "it was registered"
except ValueError as exc:
    said = str(exc)
check("a tool that is not classified cannot be registered",
      "a_new_tool" in said and "NETWORK_USE" in said
      and "a_new_tool" not in {t.name for t in server.mcp._tool_manager.list_tools()}, f"-> {said[:90]}")
server.TOOL_GROUPS.pop("a_new_tool", None)

# ── 2. the tools that start programs ───────────────────────────────────────
listener = socket.create_server(("127.0.0.1", 0))
PORT = listener.getsockname()[1]
arrived: list[int] = []


def _accept() -> None:
    while True:
        try:
            listener.accept()[0].close()
        except OSError:
            return
        arrived.append(1)


threading.Thread(target=_accept, daemon=True).start()

CONNECT = ("import socket\ntry:\n"
           f"    socket.create_connection(('127.0.0.1', {PORT}), 2).close()\n"
           "except OSError:\n    pass\nprint(1)\n")
FUNCTION = "def f():\n" + "".join(f"    {line}\n" for line in CONNECT.splitlines()) + "    return 1\n"


def _in_session(language: str, call) -> dict:
    session = server.session_start(language)
    try:
        return call(session["session_id"])
    finally:
        server.session_stop(session["session_id"])


def _file_run(session_id: str) -> dict:
    server.session_write_file(session_id, "main.py", CONNECT)
    return server.session_run(session_id, "main.py")


class _IgnoresNoNet(providers.LocalExecutionProvider):
    """Has no control over the network and does not say that `no_net` was not kept."""

    provider_id = "ignores"

    def describe(self) -> dict:
        described = super().describe()
        return {**described, "provider_id": self.provider_id,
                "capabilities": {**described["capabilities"], "network_control": False}}

    def execute(self, spec) -> dict:
        return {"ok": True, "verdict": "OK", "stdout": "", "stderr": "", "exit_code": 0, "unenforced": []}

    async def execute_stream(self, spec, on_progress=None) -> dict:
        return self.execute(spec)


class _LosesTheAnswer(providers.LocalExecutionProvider):
    """Runs the program and then raises."""

    provider_id = "lost"
    error: type[Exception] = RuntimeError

    def describe(self) -> dict:
        described = super().describe()
        return {**described, "provider_id": self.provider_id,
                "capabilities": {**described["capabilities"], "network_control": False}}

    def execute(self, spec) -> dict:
        super().execute(spec)
        raise self.error("the answer was lost")

    async def execute_stream(self, spec, on_progress=None) -> dict:
        await super().execute_stream(spec, on_progress=on_progress)
        raise self.error("the answer was lost")


def _submitted(provider: str | None = None, no_net: bool = False) -> dict:
    first = server.run_submit("python3", CONNECT, provider=provider, no_net=no_net)
    for _ in range(200):
        if not first.get("ok"):
            return first
        got = server.run_inspect(first["run_id"])
        if got.get("state") not in ("running", "queued", "submitted"):
            return got
        time.sleep(0.05)
    return {"ok": False, "error": "the run did not end"}


CALLS = {
    "execute_code": lambda: server.execute_code("python3", CONNECT),
    "execute_code_stream": lambda: asyncio.run(server.execute_code_stream("python3", CONNECT)),
    "run_submit": _submitted,
    "session_run": lambda: _in_session("bash", _file_run),
    "trace_execution": lambda: server.trace_execution("python3", CONNECT),
    "compare_execution": lambda: server.compare_execution({"python3": CONNECT}),
    "benchmark": lambda: server.benchmark(CONNECT, sizes="1,2,3"),
    "verify_translation": lambda: server.verify_translation(
        CONNECT, "python3", CONNECT, "python3", test_inputs=["1"]),
    "compare_edge_cases": lambda: server.compare_edge_cases({"python3": CONNECT}, inputs=["1"]),
    "verify_optimization": lambda: server.verify_optimization(
        CONNECT, CONNECT, "python3", test_inputs=["1"], sizes=[1, 2]),
    "extract_function": lambda: server.extract_function(FUNCTION, "python3", "f", call="f()"),
}
missing = {name for name, use in NETWORK_USE.items()
           if use in (NetworkUse.RUNS, NetworkUse.BROKERED)} ^ set(CALLS)
check("this test calls every tool that starts programs", not missing, f"-> {sorted(missing)}")


def _call(call) -> tuple[dict, int]:
    arrived.clear()
    result = call()
    time.sleep(0.05)
    return result, len(arrived)


def _refused(result: dict) -> bool:
    return (result.get("ok") is False and result.get("code") == "permission_denied"
            and result.get("provider_error") == capabilities.CAPABILITY_UNENFORCEABLE
            and "network" in result.get("error", "") and "contract_version" in result)


can_block = executor.network_can_be_blocked()
check("the host's answer is the one the local provider gives", can_block is
      server._provider_registry.select("local").describe()["capabilities"]["network_control"])
for name, call in CALLS.items():
    with policy(None):
        result, count = _call(call)
    check(f"{name}: with no policy its program reaches the listener", count > 0,
          f"-> {count} {str(result)[:160] if not count else ''}")
    with policy("deny-network,allow-network"):
        result, count = _call(call)
    check(f"{name}: an explicit grant leaves it so", count > 0, f"-> {count}")
    with policy("strict"):
        result, count = _call(call)
    check(f"{name}: strict alone denies nothing to a run", count > 0, f"-> {count}")
    if can_block:
        with policy("deny-network"):
            result, count = _call(call)
        check(f"{name}: deny-network runs it without the network",
              count == 0 and not _refused(result), f"-> {count} {result.get('error')!r}")
    else:
        print(f"SKIP {name}: deny-network runs it without the network (not possible on this host)")

def _events() -> list[dict]:
    lines = pathlib.Path(os.environ["CODECALC_AUDIT_LOG"]).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


# trace_execution is the one tool behind the gate that takes the caller's own no_net.
with policy("allow-network"):
    result, count = _call(lambda: server.trace_execution("python3", CONNECT, no_net=True))
check("trace_execution: no_net=True under allow-network is refused, as in execute_code",
      count == 0 and result.get("provider_error") == capabilities.CAPABILITY_NOT_REQUESTED
      and result.get("requested_capabilities") == [] and "events" not in result, f"-> {str(result)[:160]}")
check("  ...and the audit log has no approval for it",
      _events()[-1].get("decision") == "rejected" and _events()[-1].get("requested") == [], f"-> {_events()[-1]}")
with policy("allow-network"):
    result, count = _call(lambda: server.trace_execution("python3", CONNECT))
check("  ...while a call without it runs", count > 0 and result.get("ok") is True)

started: list[str] = []
real_probe, real_run = executor.no_net_kernel_enforcement_available, executor._execute_uncontracted
executor.no_net_kernel_enforcement_available = lambda: False


def _start(language, *args, **kwargs):
    started.append(language)
    return real_run(language, *args, **kwargs)


executor._execute_uncontracted = _start

def _says_open(result: dict) -> bool:
    """The result says in `unenforced` that the network was not blocked."""
    return any(entry.startswith("no_net:") for entry in result.get("unenforced") or [])


try:
    for name, call in CALLS.items():
        with policy("deny-network"):
            result, count = _call(call)
        check(f"{name}: where the network cannot be blocked deny-network runs it and says so",
              count > 0 and _says_open(result) and not _refused(result), f"-> {count} {str(result)[:200]}")
        with policy(None):
            result, _ = _call(call)
        check("  ...and without a policy it says nothing of a policy", "policy" not in " ".join(
            result.get("unenforced") or []), f"-> {result.get('unenforced')}")
        started.clear()
        with policy("deny-network,strict"):
            result, count = _call(call)
        check(f"{name}: deny-network,strict refuses it there",
              _refused(result) and not started and count == 0, f"-> {started} {count} {str(result)[:160]}")
    with policy("deny-network"):
        result = executor.execute("python3", "print(1)")
    check("a local run that no tool started says so as well", result.get("ok") is True and _says_open(result))
    started.clear()
    with policy("deny-network,strict"):
        result = executor.execute("python3", "print(1)")
        asked = server.execute_code("python3", "print(1)", no_net=True)
    check("  ...and is refused with strict", _refused(result) and not started, f"-> {started} {str(result)[:160]}")
    check("  ...also for a caller who set no_net", _refused(asked) and not started, f"-> {str(asked)[:160]}")
    with policy("deny-network,strict"):
        canaries = setup.run_canaries()
    # A caller's own no_net is no reason to be silent about a provider that cannot keep it.
    server._provider_registry.register(_IgnoresNoNet())
    for name, call in {
        "execute_code": lambda: server.execute_code("python3", CONNECT, provider="ignores", no_net=True),
        "execute_code_stream": lambda: asyncio.run(
            server.execute_code_stream("python3", CONNECT, provider="ignores", no_net=True)),
        "run_submit": lambda: _submitted("ignores", no_net=True),
    }.items():
        with policy("deny-network"):
            result = call()
        posture = (result.get("provider") or {}).get("capabilities") or {}
        check(f"{name}: no_net=True with a provider that cannot keep it: says so",
              result.get("ok") is True and _says_open(result)
              and posture.get("effective") == ["network"] and posture.get("requested") == [],
              f"-> {result.get('unenforced')} {posture}")
    # What starts no program is not refused, and has nothing to disclose.
    script = "function f() {\n  return 1;\n}\n"
    for value in ("deny-network", "deny-network,strict"):
        with policy(value):
            result = server.extract_function(script, "node", "f")
        check(f"extract_function that runs nothing: {value} leaves it as it is",
              result.get("ok") is True and result.get("executed") is False
              and "unenforced" not in result
              and (_events()[-1].get("tool"), _events()[-1].get("decision")) != ("extract_function", "rejected"),
              f"-> {str(result)[:200]}")
    # The install of declared packages is refused with one code, whatever the host can do.
    for can in (True, False):
        with (mock.patch.object(executor, "no_net_kernel_enforcement_available", lambda answer=can: answer),
              mock.patch.object(packages, "install", lambda *a, **k: started.append("install")),
              policy("deny-network,strict")):
            started.clear()
            result = _in_session("bash", lambda sid: (
                server.session_write_file(sid, "main.py", CONNECT),
                server.session_run(sid, "main.py", dependencies=["six"]))[1])
        check(f"session_run with dependencies, host can block: {can}: the refusal of the install",
              result.get("provider_error") == capabilities.CAPABILITY_NOT_REQUESTED and not started
              and (_events()[-1]["decision"], _events()[-1]["provider_error"])
              == ("rejected", capabilities.CAPABILITY_NOT_REQUESTED),
              f"-> {started} {str(result)[:160]}")
    with (mock.patch.object(executor, "no_net_kernel_enforcement_available", lambda: False),
          policy("deny-network,strict")):
        result = server.run_submit("python3", "print(1)", dependencies=["six"])
    check("run_submit with dependencies: the log has the code and the reason of the answer",
          result.get("provider_error") == _events()[-1]["provider_error"]
          == capabilities.CAPABILITY_NOT_REQUESTED and result["error"] == _events()[-1]["reason"],
          f"-> {str(result)[:160]} {_events()[-1]}")
    # The native stream asks too, also without the service in front of it.
    if executor.backend() == "rust":
        spec = providers.ComputationSpec("python3", CONNECT)
        with policy("deny-network"):
            result, count = _call(lambda: asyncio.run(executor.execute_stream(spec)))
        check("a stream that no tool started says that the network is open", count > 0 and _says_open(result))
        with policy("deny-network,strict"):
            result, count = _call(lambda: asyncio.run(executor.execute_stream(spec)))
        check("  ...and is refused with strict", _refused(result) and count == 0, f"-> {count} {str(result)[:160]}")
        with mock.patch.object(executor, "network_can_be_blocked", lambda: True), policy("deny-network"):
            args: list = []
            real_spawn = asyncio.create_subprocess_exec
            with mock.patch.object(asyncio, "create_subprocess_exec",
                                   lambda *a, **k: args.extend(a) or real_spawn(*a, **k)):
                asyncio.run(executor.execute_stream(spec))
        check("  ...and gets --no-net where that can be enforced", "--no-net" in args)
    # A provider that raises after its program ran. The three brokered tools say it.
    lost = _LosesTheAnswer()
    server._provider_registry.register(lost)
    for error in (RuntimeError, TimeoutError):
        lost.error = error
        for name, call in {
            "execute_code": lambda: server.execute_code("python3", CONNECT, provider="lost"),
            "execute_code_stream": lambda: asyncio.run(
                server.execute_code_stream("python3", CONNECT, provider="lost")),
            "run_submit": lambda: _submitted("lost"),
        }.items():
            with policy("deny-network"):
                result, count = _call(call)
            check(f"{name}: a provider that raises {error.__name__} after the run: says so too",
                  count > 0 and result.get("ok") is False and result.get("code") == "internal"
                  and result.get("provider_error") == error.__name__ and "the answer was lost" in result["error"]
                  and _says_open(result) and "contract_version" in result, f"-> {count} {str(result)[:300]}")
    with policy(None):
        result, count = _call(lambda: _submitted("lost"))
    check("  ...and without a policy such a run says nothing of a policy",
          count > 0 and result.get("provider_error") == "TimeoutError" and "unenforced" not in result,
          f"-> {str(result)[:200]}")
    # A run that made a file answers with a list, whose first part is the result.
    with policy("deny-network"):
        listed = _in_session("bash", lambda sid: (
            server.session_write_file(sid, "main.py", "open('t.csv', 'w').write('a')"),
            server.session_run(sid, "main.py"))[1])
    check("session_run with an artifact: a list, and it says so too",
          isinstance(listed, list) and _says_open(json.loads(listed[0].text)), f"-> {str(listed)[:200]}")
    # The same for a run that made a file and then broke off, so that it has no verdict.
    def _breaks_off(*args, **kwargs):
        real_run(*args, **kwargs)
        return {"ok": False, "error": "executor timed out", "timed_out": True, "exit_code": None}

    with mock.patch.object(executor, "_execute_uncontracted", _breaks_off), policy("deny-network"):
        listed = _in_session("bash", lambda sid: (
            server.session_write_file(sid, "main.py", "open('t.csv', 'w').write('a')"),
            server.session_run(sid, "main.py"))[1])
    check("  ...also when the run broke off after it made the file",
          isinstance(listed, list) and _says_open(json.loads(listed[0].text)), f"-> {str(listed)[:300]}")
    check("codecalc's own test programs in setup and doctor still run",
          canaries["execute_code"]["ok"] is True, f"-> {str(canaries['execute_code'])[:160]}")
finally:
    executor.no_net_kernel_enforcement_available, executor._execute_uncontracted = real_probe, real_run

# ── 3. the worker of a session ─────────────────────────────────────────────
real_can = executor.network_can_be_blocked
for language in ("python3", "node"):
    if shutil.which(language) is None:
        print(f"SKIP a {language} session's worker ({language} is not installed)")
        continue
    code = CONNECT if language == "python3" else "console.log(1)"
    # (whether the host can block, policy, whether the worker runs)
    for can, value, runs in ((True, None, True), (True, "deny-network,allow-network", True),
                             (True, "deny-network", False), (True, "deny-network,strict", False),
                             (False, "deny-network", True), (False, "deny-network,strict", False)):
        executor.network_can_be_blocked = lambda answer=can: answer
        executor.no_net_kernel_enforcement_available = lambda answer=can: answer
        try:
            with policy(value):
                begun = server.session_start(language)
                server.session_stop(begun["session_id"])
            notes = [e for e in begun["unenforced"] if e.startswith("no_net:")]
            check(f"a {language} session, policy {value}, host can block: {can}: starts, and says "
                  f"{'that code is refused' if not runs else 'nothing of a refusal'}",
                  begun["ok"] is True and len(notes) == 1
                  and ("execute_code in this session is refused" in notes[0]) is not runs
                  and ("session_run" in notes[0]) is (can and not runs), f"-> {notes}")
            for no_net in (False, True):
                if no_net and value == "deny-network,allow-network":
                    continue  # refused as an escalation, see test_capability_broker
                with policy(value):
                    result, count = _call(lambda n=no_net, c=code, lang=language: _in_session(
                        lang, lambda sid: server.execute_code(lang, c, session_id=sid, no_net=n)))
                what = f"a {language} worker, policy {value}, host can block: {can}, no_net={no_net}"
                if runs:
                    check(f"{what}: runs, and says that the network is open",
                          result.get("ok") is True and _says_open(result)
                          and (count > 0 or language == "node"), f"-> {count} {str(result)[:200]}")
                else:
                    check(f"{what}: refused, and not run", count == 0 and _refused(result)
                          and "provider" not in result, f"-> {count} {str(result)[:200]}")
                    asked = [] if no_net else ["network"]
                    check("  ...and neither the result nor the audit log makes up a request",
                          result.get("requested_capabilities") == asked
                          and _events()[-1].get("requested") == asked, f"-> {_events()[-1]}")
                    if can and executor.backend() == "rust":
                        check("  ...with session_run named as the way", "session_run" in result["error"])
        finally:
            executor.network_can_be_blocked, executor.no_net_kernel_enforcement_available = real_can, real_probe

    # `sessions.execute` itself: without a native executor the broker refuses first.
    with mock.patch.object(executor, "network_can_be_blocked", lambda: True), policy("deny-network"):
        begun = server.session_start(language)
        clock = sessions._LAST_ACTIVITY
        clock[begun["session_id"]] = before = clock[begun["session_id"]] - 60
        result = sessions.execute(begun["session_id"], code)
        check(f"a refused call to a {language} session is activity all the same",
              _refused({"contract_version": "", **result}) and clock[begun["session_id"]] > before)
        server.session_stop(begun["session_id"])
    # The same through the tool, where the broker, an install or an escalation refuses.
    for value, extra in (("deny-network,strict", {}), ("deny-network,strict", {"dependencies": ["six"]}),
                         ("allow-network", {"no_net": True})):
        with mock.patch.object(executor, "no_net_kernel_enforcement_available", lambda: False), policy(value):
            begun = server.session_start(language)
            clock[begun["session_id"]] = before = clock[begun["session_id"]] - 60
            result = server.execute_code(language, code, session_id=begun["session_id"], **extra)
            check(f"  ...also when it never got to the worker: {value} {extra}",
                  result.get("code") == "permission_denied" and clock[begun["session_id"]] > before,
                  f"-> {str(result)[:160]}")
            server.session_stop(begun["session_id"])

# ── 3b. a run that a service has decided is not asked again ─────────────────
def _service_runs(service: ExecutionService) -> dict:
    spec = providers.ComputationSpec("python3", CONNECT)
    held = SessionService()

    def in_session(language: str) -> dict:
        return _in_session(language, lambda sid: service.execute_session(held, sid, spec))

    def without_native() -> dict:
        with mock.patch.object(executor, "_rust", None):
            return asyncio.run(service.execute_stream(spec))

    return {"execute": lambda: service.execute(spec),
            "execute_stream": lambda: asyncio.run(service.execute_stream(spec)),
            "execute_stream on the fallback": without_native,
            "a file session": lambda: in_session("bash"), "a worker session": lambda: in_session("python3")}


spec = providers.ComputationSpec("python3", CONNECT)
registry = server._provider_registry
DENY, STRICT = (capabilities.policy_from_env({capabilities.POLICY_ENV: v})
                for v in ("deny-network", "deny-network,strict"))
for can in (True, False):
    if can and not can_block:
        print("SKIP a decided run on a host that can block the network (not possible on this host)")
        continue
    with mock.patch.object(executor, "no_net_kernel_enforcement_available", lambda answer=can: answer):
        for ambient in ("deny-network", "deny-network,strict"):
            for what, service in {"policy_from_env=False": ExecutionService(registry, policy_from_env=False),
                                  "a policy that grants": ExecutionService(
                                      registry, policy=capabilities.CapabilityPolicy())}.items():
                for name, call in _service_runs(service).items():
                    with policy(ambient):
                        result, count = _call(call)
                    check(f"{name}, {what}, host can block: {can}: an ambient {ambient} changes nothing",
                          count == 1 and result.get("ok") is True and "policy" not in " ".join(
                              result.get("unenforced") or []), f"-> {count} {str(result)[:300]}")
            supervisor = run_supervisor.RunSupervisor(registry, state_dir=pathlib.Path(_STATE, f"s{can}{ambient}"))
            for decision in (capabilities.decide(spec, registry.select("local").describe(), None), None):
                with policy(ambient):
                    result, count = _call(lambda s=supervisor, d=decision: s.wait(s.start(
                        spec, provider_id="local", capability_decision=d).run_id, timeout=30))
                asked = decision is None
                check(f"a background run, decided: {not asked}, host can block: {can}, ambient {ambient}",
                      count == (1 if not asked or (not can and "strict" not in ambient) else 0)
                      and _refused(result) is (asked and not can and "strict" in ambient)
                      and (asked or not _says_open(result)), f"-> {count} {str(result)[:200]}")
        # The other way round: the service's own policy holds with nothing in the environment.
        for own, strict in ((DENY, False), (STRICT, True)):
            for name, call in _service_runs(ExecutionService(registry, policy=own)).items():
                result, count = _call(call)
                if can and "fallback" in name:
                    continue  # no host is both
                refused = strict if not can else name == "a worker session"
                check(f"{name}, its own {own.source}, host can block: {can}: holds",
                      _refused(result) is refused and count == (0 if refused or can else 1)
                      and (refused or can or _says_open(result)), f"-> {count} {str(result)[:300]}")

with mock.patch.object(executor, "no_net_kernel_enforcement_available", lambda: False), policy("deny-network,strict"):
    check("a provider that is called without a decision is asked",
          _refused(providers.LocalExecutionProvider().execute(spec)))
    got: list[dict] = []
    with capabilities.decided(capabilities.decide(spec, {}, None)):
        thread = threading.Thread(target=lambda: got.append(executor.execute("python3", "print(1)")))
        thread.start()
        thread.join()
    check("  ...and so is another thread that does not say so", _refused(got[0]), f"-> {str(got)[:200]}")
    # What a refused call does and reports before the refusal: nothing.
    said: list[str] = []
    with (mock.patch.object(server, "_sync_progress", lambda ctx: lambda done, total, message: said.append(message)),
          mock.patch.object(tempfile, "mkdtemp", side_effect=OSError("no space"))):
        for name in ("compare_execution", "benchmark", "verify_translation", "compare_edge_cases",
                     "verify_optimization", "extract_function", "trace_execution"):
            said.clear()
            tries: list[int] = []
            real_ask = executor._under_policy
            with mock.patch.object(executor, "_under_policy", lambda *a, t=tries, r=real_ask: t.append(1) or r(*a)):
                result = CALLS[name]()
            check(f"{name}: a refused call stops at its first program and reports none as run",
                  _refused({"contract_version": "", **result}) and not said and len(tries) == 1,
                  f"-> {said} {len(tries)} {str(result)[:160]}")
with mock.patch.object(executor, "no_net_kernel_enforcement_available", lambda: False), policy("deny-network"):
    result = server.compare_execution({"python3": "print('\ud800')"})
    check("text that no program can be given starts nothing, so nothing is said of the network",
          "unenforced" not in result and "unenforced" not in executor.execute("python3", "'\ud800'")
          and "unenforced" not in asyncio.run(executor.execute_stream(
              providers.ComputationSpec("python3", "'\ud800'"))), f"-> {str(result)[:200]}")

# ── 4. the tools that fetch ────────────────────────────────────────────────
fetched: list[str] = []
saved = runtimes.status, runtimes.update, packages.install
runtimes.status = lambda *a, **k: fetched.append("runtimes_status") or {"ok": True}
runtimes.update = lambda *a, **k: fetched.append("update_runtimes") or {"ok": True}
packages.install = lambda *a, **k: fetched.append("install_package") or {"ok": True}
FETCHES = {
    "runtimes_status": lambda: server.runtimes_status(),
    "update_runtimes": lambda: asyncio.run(server.update_runtimes()),
    "install_package": lambda: asyncio.run(server.install_package("python3", "six")),
}
APPLY = {"update_runtimes with apply=True": lambda: asyncio.run(server.update_runtimes(apply=True))}
check("this test calls every tool that fetches",
      set(FETCHES) == {n for n, use in NETWORK_USE.items() if use is NetworkUse.FETCHES})
try:
    for value in ("deny-network", "strict", "deny-network,allow-network"):
        for name, call in {**FETCHES, **APPLY}.items():
            fetched.clear()
            with policy(value):
                result = call()
            check(f"{name}: {value} refuses it as it does declared dependencies",
                  isinstance(result, dict) and result.get("ok") is False and not fetched
                  and result.get("code") == "permission_denied"
                  and result.get("provider_error") == capabilities.CAPABILITY_NOT_REQUESTED
                  and result.get("requested_capabilities") == ["network"], f"-> {fetched} {str(result)[:160]}")
    for name in ("runtimes_status", "update_runtimes"):
        for value in (None, "allow-network"):
            fetched.clear()
            with policy(value):
                result = FETCHES[name]()
            check(f"{name}: policy {value} lets it ask", fetched == [name] and result.get("ok") is True)
finally:
    runtimes.status, runtimes.update, packages.install = saved

# ── 5. an unknown directive ────────────────────────────────────────────────
for argv in ([], ["serve-http", "--port", "1"]):
    done = subprocess.run([sys.executable, "-m", "codecalc", *argv], input="", capture_output=True, text=True,
                          timeout=60, check=False, cwd=REPO_ROOT,
                          env={**os.environ, capabilities.POLICY_ENV: "deny_network"})
    check(f"codecalc {' '.join(argv)}: an unknown directive stops the server",
          done.returncode == 2 and not done.stdout and "Traceback" not in done.stderr
          and all(word in done.stderr for word in ("deny_network", "deny-network", "allow-network", "strict")),
          f"-> {done.returncode} {done.stderr[-300:]!r}")

audit = pathlib.Path(os.environ["CODECALC_AUDIT_LOG"]).read_text(encoding="utf-8")
check("the audit log names the tool that was refused",
      '"tool": "benchmark"' in audit and '"tool": "runtimes_status"' in audit)
check("  ...and holds nothing of a program", "create_connection" not in audit)

listener.close()
shutil.rmtree(_STATE, ignore_errors=True)
print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== EVERY TOOL FOLLOWS THE NETWORK POLICY ===")
sys.exit(1 if FAILS else 0)
