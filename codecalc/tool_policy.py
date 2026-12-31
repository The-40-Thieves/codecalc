"""What each tool does with the network, and what the capability policy makes of it.

`server.py` passes every tool through `gate()` as it is registered. A tool that
is not in `NETWORK_USE` cannot be registered, so a new one has to be classified
before the server starts. The other half is in `executor.execute`: under a policy
that withholds the network it blocks it for every program it starts, whoever
calls, unless a service has decided about the run (`capabilities.decided`). On a
host that cannot block it the result says so in `unenforced`, and with
`strict` the call is refused. What cannot block it on a host that can (a session's
worker, a provider without network control) is refused either way.

With `CODECALC_CAPABILITY_POLICY` unset nothing here changes a call.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
from collections.abc import Callable, Iterator
from enum import StrEnum
from typing import Any

from . import audit as audit_module
from . import capabilities, dependencies, executor


class NetworkUse(StrEnum):
    #: Starts no program that it was given and contacts nobody.
    NONE = "none"
    #: Contacts only the execution provider that the operator has configured.
    PROVIDER = "provider"
    #: Hands a request to `execution_service.broker_run`, which asks the policy
    #: with the provider, the session and the caller's own `no_net` at hand.
    BROKERED = "brokered"
    #: Starts programs through `executor.execute`.
    RUNS = "runs"
    #: Needs the network for its own work.
    FETCHES = "fetches"


_N, _P, _B, _R, _F = NetworkUse

#: tool name -> its use of the network. Every registered tool is in here.
NETWORK_USE: dict[str, NetworkUse] = {
    # calculator
    "evaluate_expression": _N, "truth_table": _N, "matrix": _N, "convert_units": _N,
    "physical_constants": _N, "list_units": _N, "calc_exact": _N, "compare_threshold": _N,
    "percentage": _N, "percent_change": _N, "calc_stats": _N, "percentiles": _N,
    "collision_probability": _N, "data_sizes": _N, "human_duration": _N, "epoch_time": _N,
    "bits": _N, "radix_convert": _N, "float_repr": _N, "symbolic": _N,
    # verification
    "z3_check": _N, "algebraic_equiv": _N, "plan_order": _N,
    "verify_translation": _R, "compare_edge_cases": _R, "verify_optimization": _R,
    # execution
    "list_languages": _N, "list_execution_providers": _P, "branch_reachability": _N,
    "execute_code": _B, "execute_code_stream": _B,
    "trace_execution": _R, "compare_execution": _R,
    "runtimes_status": _F,
    # sessions
    "session_start": _N, "session_stop": _N, "session_list": _N, "session_files": _N,
    "session_write_file": _N, "session_delete_file": _N, "session_artifacts": _N,
    "session_snapshot": _N, "session_read_file": _N,
    "session_run": _R, "run_submit": _B, "run_inspect": _P, "run_cancel": _P,
    # analysis
    "analyze_complexity": _N, "benchmark": _R, "extract_function": _R,
    # admin
    "install_package": _F, "update_runtimes": _F,
}


#: How the refusal names a tool that fetches; else by its name.
_FETCH = {"install_package": "package install", "runtimes_status": "a runtime version check",
          "update_runtimes": "a runtime update"}


def _ask(name: str, use: NetworkUse, audit: audit_module.AuditLog,
         no_net: bool) -> tuple[dict | None, Callable[[], dict | None] | None]:
    """The answer to a call that the policy does not allow, or None; and what gives
    the one for a program that `executor.execute` refused. That one waits, because the
    call may start no program, or be refused for the packages it declares."""
    if use not in (NetworkUse.RUNS, NetworkUse.FETCHES):
        return None, None
    policy = capabilities.policy_from_env()
    if policy is None:
        return None, None
    if use is NetworkUse.FETCHES:
        if not dependencies.network_refused(no_net=False, policy=policy):
            return None, None
        refused = dependencies.refusal_result(False, policy, what=_FETCH.get(name, name), who="this server")
        audit.emit(audit_module.CAPABILITY_REJECTED, decision="rejected", tool=name,
                   reason=refused["error"], provider_error=refused["provider_error"],
                   requested=refused["requested_capabilities"], policy=policy.source or None)
        return refused, None
    decision = capabilities.broker(
        frozenset() if no_net else frozenset({capabilities.NETWORK}), policy=policy,
        provider_supported=(frozenset({capabilities.NETWORK})
                            if executor.network_can_be_blocked() else frozenset()))

    def answer() -> dict | None:
        event = (audit_module.CAPABILITY_REJECTED if decision.rejected
                 else audit_module.CAPABILITY_DENIED if decision.denied
                 else audit_module.CAPABILITY_APPROVED)
        audit.emit(event, tool=name, reason=decision.reason, provider_error=decision.provider_error,
                   decision=("rejected" if decision.rejected
                             else "denied" if decision.denied else "approved"),
                   provider_id="local", requested=sorted(decision.requested),
                   approved=sorted(decision.approved), denied=sorted(decision.denied),
                   policy=policy.source or None)
        return capabilities.rejection_result(decision, provider_id="local") if decision.rejected else None

    if decision.provider_error == capabilities.CAPABILITY_UNENFORCEABLE:
        return None, answer
    return answer(), None


def _settled(result: Any, seen: executor.NetworkOfCall, if_refused: Callable[[], dict | None] | None) -> Any:
    """`result`, after what `executor.execute` did with the programs of the call. A
    list with artifacts holds the result of its one run as JSON, and
    `executor.execute` has said in there that the network was open."""
    if seen.refused is not None:
        return if_refused() if if_refused is not None else seen.refused
    if seen.open and isinstance(result, dict):
        return capabilities.disclose_open_network(result)
    return result


@contextlib.contextmanager
def _watched(use: NetworkUse) -> Iterator[executor.NetworkOfCall]:
    """What `executor.execute` does with the programs of one call. The first one that
    it refuses ends the call. Not for a brokered tool, whose own path answers."""
    seen = executor.NetworkOfCall()
    if use is not NetworkUse.RUNS:
        yield seen
        return
    token = executor.network_of_call.set(seen)
    try:
        with contextlib.suppress(executor.RunRefused):
            yield seen
    finally:
        executor.network_of_call.reset(token)


def gate(name: str, fn: Callable[..., Any], audit: Callable[[], audit_module.AuditLog]) -> Callable[..., Any]:
    """`fn`, asking the capability policy first. ValueError for a tool that is
    not classified."""
    use = NETWORK_USE.get(name)
    if use is None:
        raise ValueError(
            f"tool {name!r} is not in codecalc.tool_policy.NETWORK_USE. Every tool "
            f"says there what it does with the network: {', '.join(NetworkUse)}.")

    takes_no_net = "no_net" in inspect.signature(fn).parameters

    def ask(args, kwargs):
        no_net = takes_no_net and inspect.signature(fn).bind(*args, **kwargs).arguments.get("no_net", False)
        return _ask(name, use, audit(), no_net)

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def gated(*args, **kwargs):
            refused, if_refused = ask(args, kwargs)
            if refused is not None:
                return refused
            result = None
            with _watched(use) as seen:
                result = await fn(*args, **kwargs)
            return _settled(result, seen, if_refused)
    else:
        @functools.wraps(fn)
        def gated(*args, **kwargs):
            refused, if_refused = ask(args, kwargs)
            if refused is not None:
                return refused
            result = None
            with _watched(use) as seen:
                result = fn(*args, **kwargs)
            return _settled(result, seen, if_refused)
    # `functools.wraps` hands it on, so a registered tool shows that it came by.
    gated.network_use = use
    return gated
