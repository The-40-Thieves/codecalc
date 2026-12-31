"""Deny-by-default network as a policy option (Residual 2).

`no_net` is opt-in and defaults False — a job reaches the network unless it asks
not to. This adds a policy that FLIPS that default: with the policy on, a job
that does not request network runs with `no_net` enforced; with the policy unset,
nothing changes.

Enforcement is proven with a RECORDING provider rather than a live socket, so the
test is deterministic on BOTH the native (network-controlling) backend and the
pure-Python fallback, and needs no external network. It captures the exact spec
the provider is handed, so "no_net was forced" is a fact about the wiring, not an
inference from a blocked connection. (A live end-to-end block on the Linux shim
is verified out of band; see the stream report.)

Standalone runner (check()/FAILS/sys.exit), no pytest — the repo convention.
"""

from __future__ import annotations

import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import capabilities, contract, execution_service, executor, providers
from codecalc.providers import UnsupportedCapability

FAILS = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


NET = capabilities.NETWORK


class RecordingProvider(providers.LocalExecutionProvider):
    """Captures the spec it is handed and honestly discloses no_net it cannot
    enforce, parameterised by whether it controls the network."""

    def __init__(self, *, network_control: bool) -> None:
        self.provider_id = "recording"
        self._network_control = network_control
        self.captured = None

    def describe(self) -> dict:
        descriptor = super().describe()
        descriptor["provider_id"] = self.provider_id
        descriptor["capabilities"] = dict(descriptor["capabilities"])
        descriptor["capabilities"]["network_control"] = self._network_control
        return descriptor

    def execute(self, spec: providers.ComputationSpec) -> dict:
        self.captured = spec
        unenforced = []
        if spec.no_net and not self._network_control:
            unenforced.append("no_net_unenforced_no_network_control")
        return contract.stamp({
            "ok": True, "verdict": "OK", "stdout": "", "stderr": "",
            "exit_code": 0, "unenforced": unenforced,
        })


def _service(provider, policy):
    registry = providers.ProviderRegistry(default_provider_id=provider.provider_id)
    registry.register(provider)
    return execution_service.ExecutionService(registry, policy=policy)


_DENY = capabilities.CapabilityPolicy(default_deny=frozenset({NET}), source="deny-network")

# ── A. policy ON + a network-controlling provider: no_net is ENFORCED ──────
prov_a = RecordingProvider(network_control=True)
res_a = _service(prov_a, _DENY).execute(
    providers.ComputationSpec(language="python3", code="print(1)", no_net=False))
check("deny-network forces no_net on a job that did not request network",
      prov_a.captured is not None and prov_a.captured.no_net is True)
caps_a = res_a["provider"]["capabilities"]
check("the receipt shows network requested but denied",
      caps_a["requested"] == ["network"] and caps_a["denied"] == ["network"]
      and caps_a["approved"] == [])
check("an ENFORCED denial leaves network out of the effective set",
      caps_a["effective"] == [])

# ── B. NON-strict policy + a provider that cannot control the network ──────
# Where a local run could be blocked, this provider is refused. Where nothing
# here can block, the run goes on as asked and `unenforced` says so. `no_net` is
# never forced on such a provider: one that ignores it would seem to have kept
# it, and one like Piston (section B2) raises on it.
_real_can = executor.network_can_be_blocked


def _under_deny(provider, *, host_can_block, no_net=False):
    executor.network_can_be_blocked = lambda: host_can_block
    try:
        return _service(provider, _DENY).execute(
            providers.ComputationSpec(language="python3", code="print(1)", no_net=no_net))
    finally:
        executor.network_can_be_blocked = _real_can


prov_b = RecordingProvider(network_control=False)
res_b = _under_deny(prov_b, host_can_block=False)
check("non-strict deny-network does NOT force no_net a provider cannot enforce",
      prov_b.captured is not None and prov_b.captured.no_net is False)
check("the unenforceable non-strict run completes (no hard-error)",
      res_b["ok"] is True)
check("  ...and `unenforced` names the network, in the result and in the receipt",
      any(e.startswith("no_net:") for e in res_b["unenforced"])
      and res_b["provider"]["limits"]["unenforced"] == res_b["unenforced"], f"-> {res_b['unenforced']}")
caps_b = res_b["provider"]["capabilities"]
check("the receipt shows network requested and denied-by-policy",
      caps_b["requested"] == ["network"] and caps_b["denied"] == ["network"]
      and caps_b["approved"] == [])
check("an UNENFORCEABLE denial discloses network as still effective",
      caps_b["effective"] == ["network"] and caps_b["provider_supported"] == [])
for _no_net in (False, True):
    prov_b = RecordingProvider(network_control=False)
    res_b = _under_deny(prov_b, host_can_block=True, no_net=_no_net)
    check(f"where the host can block it, such a provider is refused (no_net={_no_net})",
          res_b["ok"] is False and res_b.get("code") == "permission_denied"
          and res_b.get("provider_error") == capabilities.CAPABILITY_UNENFORCEABLE
          and "local provider" in res_b["error"] and prov_b.captured is None, f"-> {res_b}")

# ── B2. the same + a provider that RAISES on no_net (Piston shape) ─────────
class PistonShapedProvider(providers.LocalExecutionProvider):
    """A provider that, like the real Piston adapter, cannot enforce no_net and
    RAISES rather than silently ignoring it."""

    def __init__(self) -> None:
        self.provider_id = "piston-shaped"
        self.reached = False

    def describe(self) -> dict:
        d = super().describe()
        d["provider_id"] = self.provider_id
        d["capabilities"] = dict(d["capabilities"])
        d["capabilities"]["network_control"] = False
        return d

    def execute(self, spec: providers.ComputationSpec) -> dict:
        if spec.no_net:  # mirrors providers.py PistonExecutionProvider.execute
            raise UnsupportedCapability(self.provider_id, "network_control")
        self.reached = True
        return contract.stamp({"ok": True, "verdict": "OK", "stdout": "",
                               "stderr": "", "exit_code": 0, "unenforced": []})

prov_b2 = PistonShapedProvider()
res_b2 = _under_deny(prov_b2, host_can_block=False)
check("non-strict deny-network on a RAISING provider RUNS (not a hard-error)",
      res_b2["ok"] is True and prov_b2.reached is True)
check("  ...and says in `unenforced` that the network is open",
      any(e.startswith("no_net:") for e in res_b2["unenforced"]), f"-> {res_b2['unenforced']}")


class BrokenOffProvider(PistonShapedProvider):
    """Its run breaks off, as a stream does whose executor is gone."""

    def execute(self, spec: providers.ComputationSpec) -> dict:
        return contract.stamp({"ok": False, "error": "stream failed: gone"})


_broken = _under_deny(BrokenOffProvider(), host_can_block=False)
check("  ...also when the run broke off and has no verdict",
      _broken["ok"] is False and any(e.startswith("no_net:") for e in _broken.get("unenforced") or []),
      f"-> {_broken.get('unenforced')}")
caps_b2 = res_b2["provider"]["capabilities"]
check("the raising-provider receipt discloses the unenforced denial as effective",
      caps_b2["requested"] == ["network"] and caps_b2["denied"] == ["network"]
      and caps_b2["approved"] == [] and caps_b2["effective"] == ["network"])
prov_b2 = PistonShapedProvider()
res_b2 = _under_deny(prov_b2, host_can_block=True)
check("where the host can block it, the raising provider is refused by the policy",
      res_b2.get("provider_error") == capabilities.CAPABILITY_UNENFORCEABLE and not prov_b2.reached)

# ── C. strict + unenforceable denial: REJECTED, nothing runs ───────────────
prov_c = RecordingProvider(network_control=False)
strict = capabilities.CapabilityPolicy(default_deny=frozenset({NET}), strict=True,
                                       source="deny-network,strict")
res_c = _service(prov_c, strict).execute(
    providers.ComputationSpec(language="python3", code="print(1)"))
check("strict deny-network rejects when the denial cannot be enforced",
      res_c["ok"] is False
      and res_c.get("provider_error") == capabilities.CAPABILITY_UNENFORCEABLE)
check("a strict rejection never reaches the provider",
      prov_c.captured is None)

# ── D. policy UNSET: byte-for-byte the old behaviour ───────────────────────
prov_d = RecordingProvider(network_control=True)
res_d = _service(prov_d, None).execute(
    providers.ComputationSpec(language="python3", code="print(1)", no_net=False))
check("with no policy no_net is NOT forced (default stays False)",
      prov_d.captured is not None and prov_d.captured.no_net is False)
check("with no policy the receipt marks brokered:false, denies nothing",
      res_d["provider"]["capabilities"]["brokered"] is False
      and res_d["provider"]["capabilities"]["denied"] == [])

# A job that DID ask for isolation keeps it, policy on and no rejection: network
# was never requested, so deny-network has nothing to take and nothing to reject.
prov_e = RecordingProvider(network_control=True)
res_e = _service(prov_e, _DENY).execute(
    providers.ComputationSpec(language="python3", code="print(1)", no_net=True))
check("a job that requested isolation stays isolated under deny-network",
      prov_e.captured.no_net is True and res_e["ok"] is True)
check("  ...with nothing requested, nothing is denied",
      res_e["provider"]["capabilities"]["requested"] == []
      and res_e["provider"]["capabilities"]["denied"] == [])

# ── E. env parsing: the directives map to a policy ─────────────────────────
pol_env = capabilities.policy_from_env(
    {capabilities.POLICY_ENV: "deny-network, strict, "})
check("CODECALC_CAPABILITY_POLICY=deny-network,strict parses to the right policy",
      pol_env is not None and NET in pol_env.default_deny and pol_env.strict is True)
try:
    _said = str(capabilities.policy_from_env({capabilities.POLICY_ENV: "strict, bogus-token"}))
except ValueError as _exc:
    _said = f"ValueError: {_exc}"
check("an unknown directive is a ValueError that names it and the known ones",
      _said.startswith("ValueError") and all(
          word in _said for word in ("bogus-token", "deny-network", "allow-network", "strict")),
      f"-> {_said}")
pol_allow = capabilities.policy_from_env(
    {capabilities.POLICY_ENV: "deny-network,allow-network"})
check("allow-network parses to an explicit grant",
      pol_allow is not None and NET in pol_allow.grant and NET in pol_allow.default_deny)


# ── G. the LOCAL rust provider CAN enforce: deny-network BLOCKS egress ──────
# The counterpart to sections B/B2: where the provider genuinely controls the
# network — gated here on `backend() == "rust" and
# no_net_kernel_enforcement_available()`, which is what
# `LocalExecutionProvider.describe()`'s `network_control` (and so the
# capability broker) now keys on. NOT merely `backend() == "rust"`: that
# alone is also true on a Linux kernel without seccomp or on macOS, where
# `no_net` is only the bypassable LD_PRELOAD/dyld symbol shim, and running
# THIS section's assertions there would be wrong — a shim-only host takes the
# section-B/B2 disclose path instead once `network_control` is honestly
# False, not the enforced path this section checks (see section H, which
# exercises exactly that shim-only case with a faked probe result).
# deny-network is ENFORCED, not merely disclosed. This drives the REAL
# LocalExecutionProvider end to end so the "disclose where you can't" change
# did not weaken the "block where you can" path. Skipped when kernel
# enforcement is unavailable here (the shim/fallback path takes the
# section-B disclose path instead — its own suites cover that).
if executor.backend() == "rust" and executor.no_net_kernel_enforcement_available():
    _local = providers.LocalExecutionProvider()
    _registry_g = providers.ProviderRegistry(default_provider_id="local")
    _registry_g.register(_local)
    _svc_g = execution_service.ExecutionService(_registry_g, policy=_DENY)
    _egress_code = (
        "import socket\n"
        "try:\n"
        "    t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "    t.settimeout(4); t.connect(('1.1.1.1', 80))\n"
        "    print('EGRESS REACHED')\n"
        "except OSError as e:\n"
        "    print('EGRESS blocked', e.errno)\n"
    )
    res_g = _svc_g.execute(
        providers.ComputationSpec(language="python3", code=_egress_code, no_net=False))
    out_g = res_g.get("stdout", "")
    check("deny-network on the rust local provider BLOCKS network egress",
          "EGRESS blocked" in out_g and "EGRESS REACHED" not in out_g,
          f"-> {out_g[:80]!r}")
    caps_g = res_g["provider"]["capabilities"]
    check("an ENFORCED denial keeps network OUT of the effective set (no leak)",
          caps_g["denied"] == ["network"] and caps_g["effective"] == []
          and caps_g["provider_supported"] == ["network"])
else:
    check("rust-egress enforcement check ran (skipped: no kernel no_net enforcement here)",
          True, f"-> backend={executor.backend()!r} "
                f"kernel_enforcement={executor.no_net_kernel_enforcement_available()!r}")


# ── H. `strict` must key on what will ACTUALLY be enforced ─────────────────
# `network_control` used to be `backend() == "rust"` alone: True on ANY
# rust-backend host, including macOS (no_net there is only the best-effort
# DYLD symbol shim) and a Linux kernel without seccomp (same shim fallback).
# Under `strict` policy, a provider that CLAIMS network_control is trusted to
# enforce a denial without re-checking it (codecalc/capabilities.py `broker`);
# the over-claim let `strict` APPROVE a job on exactly the hosts where
# enforcement is weakest — the opposite of `strict`'s own contract ("refuse
# rather than run unenforced").
#
# H1 fakes that shim-only host with the REAL LocalExecutionProvider (not a
# RecordingProvider fake — the point is to exercise providers.py's own
# derivation) by monkeypatching `no_net_kernel_enforcement_available()`, the
# same reassign-and-restore convention `executor._rust` already uses in this
# file and across the suite. H2 is the flip side, run live and unfaked: on
# THIS host (this box IS seccomp-capable Linux — asserted, not assumed, as
# its own precondition below) strict must still APPROVE the job, and the
# disclosure-vs-broker consistency property must hold: an approved strict
# denial must never come back with a `no_net` marker in `unenforced` — the
# broker and the run's own disclosure must agree that the guarantee is real.
_strict = capabilities.CapabilityPolicy(default_deny=frozenset({NET}), strict=True,
                                        source="deny-network,strict")


class _RealNetworkControlProvider(providers.LocalExecutionProvider):
    """Unlike `RecordingProvider` above, does NOT override `network_control` —
    its descriptor is whatever `LocalExecutionProvider.describe()` actually
    derives, which is what section H needs to exercise the fix rather than a
    fake standing in for it. Tracks whether `execute` was ever reached, the
    same way `RecordingProvider.captured` does."""

    def __init__(self) -> None:
        self.provider_id = "real-network-control-probe"
        self.reached = False

    def describe(self) -> dict:
        d = super().describe()
        d["provider_id"] = self.provider_id
        return d

    def execute(self, spec: providers.ComputationSpec) -> dict:
        self.reached = True
        return super().execute(spec)


if executor.backend() == "rust":
    _old_kernel_enforcement = executor.no_net_kernel_enforcement_available
    executor.no_net_kernel_enforcement_available = lambda: False
    try:
        prov_h1 = _RealNetworkControlProvider()
        check("H1: a faked shim-only host makes network_control honestly False",
              prov_h1.describe()["capabilities"]["network_control"] is False)
        res_h1 = _service(prov_h1, _strict).execute(
            providers.ComputationSpec(language="python3", code="print(1)"))
        check("H1: strict REJECTS a network denial the (faked) provider cannot "
              "enforce, rather than approving it on a stale backend==rust check",
              res_h1.get("ok") is False
              and res_h1.get("provider_error") == capabilities.CAPABILITY_UNENFORCEABLE)
        check("H1: the rejected strict run never reached the provider (fail-closed)",
              prov_h1.reached is False)
    finally:
        executor.no_net_kernel_enforcement_available = _old_kernel_enforcement
else:
    check("H1: strict-refusal-on-shim-only-host check ran "
          "(skipped: not the rust backend)", True, f"-> backend={executor.backend()!r}")

if executor.backend() == "rust" and executor.no_net_kernel_enforcement_available():
    prov_h2 = _RealNetworkControlProvider()
    check("H2 precondition: this host genuinely has kernel no_net enforcement "
          "(the live positive control needs this to be true, not assumed)",
          prov_h2.describe()["capabilities"]["network_control"] is True)
    res_h2 = _service(prov_h2, _strict).execute(
        providers.ComputationSpec(language="python3", code="print(1)"))
    check("H2: strict APPROVES (does not reject) a network denial the provider "
          "genuinely enforces",
          res_h2.get("ok") is True and prov_h2.reached is True)
    caps_h2 = res_h2["provider"]["capabilities"]
    check("H2: the denial is enforced, not leaked (network out of effective)",
          caps_h2["denied"] == ["network"] and caps_h2["effective"] == [])
    unenforced_h2 = res_h2.get("unenforced") or []
    check("H2: disclosure-vs-broker consistency — a run the broker approved "
          "under strict does not come back with `no_net` in `unenforced`",
          not any(u.startswith("no_net") for u in unenforced_h2),
          f"-> {unenforced_h2}")
else:
    check("H2: strict-approval live positive control ran "
          "(skipped: no kernel no_net enforcement here)", True,
          f"-> backend={executor.backend()!r} "
          f"kernel_enforcement={executor.no_net_kernel_enforcement_available()!r}")


# ── F. the BACKGROUND path (run_submit) is brokered identically ────────────
# fix round, CRITICAL: run_submit used to call RunSupervisor.start
# directly, bypassing the broker entirely — a deny-network policy the sync
# execute_code path enforced was silently void on the background path (network
# reached), and a strict-unenforceable job ran to completion instead of being
# rejected. These drive the real server.run_submit / run_inspect tools against
# a recording provider registered into the server's own registry, so the fix is
# exercised end to end, not just the helper.
import os
import tempfile
import time

# Isolate the server's run-state and audit paths into throwaway dirs BEFORE the
# import that builds them, so this test's background-run journals and audit
# lines never touch the shared ~/.codecalc — a synthetic-provider journal left
# in the real state dir would make a later server import trip recover_orphans.
_state = tempfile.mkdtemp(prefix="codecalc-netpolicy-runs-")
os.environ["CODECALC_RUN_STATE_DIR"] = _state
os.environ["CODECALC_AUDIT_LOG"] = str(pathlib.Path(_state) / "audit.log")

from codecalc import server


class _ServerRecordingProvider(providers.LocalExecutionProvider):
    def __init__(self, provider_id: str, *, network_control: bool) -> None:
        self.provider_id = provider_id
        self._network_control = network_control
        self.captured = None

    def describe(self) -> dict:
        d = super().describe()
        d["provider_id"] = self.provider_id
        d["capabilities"] = dict(d["capabilities"])
        d["capabilities"]["network_control"] = self._network_control
        return d

    def execute(self, spec: providers.ComputationSpec) -> dict:
        self.captured = spec
        return contract.stamp({"ok": True, "verdict": "OK", "stdout": "",
                               "stderr": "", "exit_code": 0, "unenforced": []})


_bg = _ServerRecordingProvider("net-policy-bg", network_control=True)
_bg_strict = _ServerRecordingProvider("net-policy-bg-strict", network_control=False)
server._provider_registry.register(_bg)
server._provider_registry.register(_bg_strict)

# deny-network via the background path: no_net FORCED, receipt carries the block.
os.environ[capabilities.POLICY_ENV] = "deny-network"
try:
    _sub = server.run_submit(language="python3", code="print(1)", provider="net-policy-bg")
    check("run_submit under deny-network accepts and returns a run_id",
          _sub.get("ok") is True and bool(_sub.get("run_id")))
    _term = server.run_inspect(_sub["run_id"])
    for _ in range(50):  # let the background future settle
        if "provider" in _term:
            break
        time.sleep(0.02)
        _term = server.run_inspect(_sub["run_id"])
    check("run_submit FORCES no_net on the background provider (broker not bypassed)",
          _bg.captured is not None and _bg.captured.no_net is True)
    _bg_caps = _term.get("provider", {}).get("capabilities")
    check("the run_inspect terminal receipt carries the capabilities block",
          isinstance(_bg_caps, dict))
    check("the background receipt shows network requested but denied",
          _bg_caps and _bg_caps["denied"] == ["network"]
          and _bg_caps["approved"] == [] and _bg_caps["brokered"] is True)

    # PROVENANCE INVARIANT (fix round 2): the receipt must name the REQUEST as
    # written, not the enforced spec. run_submit built the spec with no_net=False
    # (network requested) and timeout defaulting to 30; deny-network narrowed it
    # to no_net=True for EXECUTION, but the receipt's spec_hash and
    # limits.requested must still describe what the caller ASKED. Otherwise a
    # background receipt cannot be reconciled to its request by hash, and it
    # falsely claims the caller requested isolation.
    _request = providers.ComputationSpec(
        language="python3", code="print(1)", stdin="", timeout=30,
        max_memory_mb=0, max_output_kb=0, max_cpu=0, no_net=False)
    _bg_provider_receipt = _term["provider"]
    check("the background receipt hashes the REQUEST, not the enforced spec",
          _bg_provider_receipt["spec_hash"] == _request.spec_hash())
    check("limits.requested reflects what the caller ASKED (no_net False)",
          _bg_provider_receipt["limits"]["requested"]["no_net"] is False)
    check("the enforced spec's hash is DIFFERENT (the bug would have reported it)",
          _request.spec_hash()
          != providers.ComputationSpec(
              language="python3", code="print(1)", stdin="", timeout=30,
              no_net=True).spec_hash())

    # And the invariant across paths: the SAME request produces the SAME
    # spec_hash and limits.requested whether run synchronously or in background.
    _sync = server.execute_code("python3", "print(1)", timeout=30,
                                provider="net-policy-bg")
    check("run_submit and execute_code share one spec_hash for one request",
          _sync["provider"]["spec_hash"] == _bg_provider_receipt["spec_hash"])
    check("both paths report the same requested limits",
          _sync["provider"]["limits"]["requested"]
          == _bg_provider_receipt["limits"]["requested"])
finally:
    os.environ.pop(capabilities.POLICY_ENV, None)

# strict + unenforceable denial via the background path: REJECTED PRE-START.
os.environ[capabilities.POLICY_ENV] = "deny-network,strict"
try:
    _runs_before = len(server._run_supervisor._runs)
    _rej = server.run_submit(language="python3", code="print(1)",
                             provider="net-policy-bg-strict")
    _runs_after = len(server._run_supervisor._runs)
    check("strict-unenforceable run_submit is REJECTED, not run",
          _rej.get("ok") is False
          and _rej.get("provider_error") == capabilities.CAPABILITY_UNENFORCEABLE)
    check("the rejection is PRE-start: no run was created",
          _runs_before == _runs_after)
    check("the rejected strict run never reached the provider",
          _bg_strict.captured is None)
finally:
    os.environ.pop(capabilities.POLICY_ENV, None)


print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else
      "\n=== ALL NETWORK-POLICY TESTS PASS ===")
sys.exit(1 if FAILS else 0)
