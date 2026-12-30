"""Protocol-neutral execution service and MCP adapter parity."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from _helpers import run_state_dir
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import EmbeddedResource, ImageContent, ResourceLink

from codecalc import (
    contract,
    execution_service,
    executor,
    providers,
    registry,
    run_supervisor,
    server,
    sessions,
    spec_identity,
)

FAILS: list[str] = []


def check(name: str, condition: bool) -> None:
    print(f"{'PASS' if condition else 'FAIL':4} {name}")
    if not condition:
        FAILS.append(name)


def _service() -> execution_service.ExecutionService:
    registry = providers.ProviderRegistry(default_provider_id="local")
    registry.register(providers.LocalExecutionProvider())
    return execution_service.ExecutionService(registry)


def test_service_routes_a_canonical_spec_and_records_provider_identity() -> None:
    result = _service().execute(
        providers.ComputationSpec(language="python3", code='print("service")')
    )

    check("service executes successfully", result["ok"] is True)
    check("service preserves provider stdout", result["stdout"].strip() == "service")
    check("service preserves the result contract",
          result["contract_version"] == contract.CONTRACT_VERSION)
    check("service receipt identifies the provider",
          result["provider"]["provider_id"] == "local")
    check("service receipt identifies the provider interface",
          result["provider"]["interface_version"] == providers.PROVIDER_INTERFACE_VERSION)


def test_service_rejects_an_unknown_provider_without_falling_back() -> None:
    result = _service().execute(
        providers.ComputationSpec(language="python3", code='print("must not run")'),
        provider_id="missing",
    )

    check("unknown provider is rejected", result["ok"] is False)
    check("unknown provider is a request validation error", result["code"] == "validation")
    check("unknown provider keeps its provider-specific code",
          result["provider_error"] == "unknown_provider")
    check("unknown-provider errors carry the result contract",
          result["contract_version"] == contract.CONTRACT_VERSION)


def test_mcp_adapter_accepts_explicit_local_provider_selection() -> None:
    result = server.execute_code("python3", 'print("adapter")', provider="local")

    check("MCP adapter accepts explicit local selection", result["ok"] is True)
    check("MCP adapter preserves execution output", result["stdout"].strip() == "adapter")
    check("MCP adapter returns provider identity",
          result["provider"]["provider_id"] == "local")


def test_compact_results_keep_provider_identity() -> None:
    result = server.execute_code(
        "python3", 'print("compact")', provider="local", compact=True
    )

    check("compact execution succeeds", result["ok"] is True)
    check("compact result keeps provider identity",
          result.get("provider", {}).get("provider_id") == "local")


def test_mcp_adapter_publishes_provider_descriptors() -> None:
    descriptors = server.list_execution_providers()

    check("provider discovery returns a list", isinstance(descriptors, list))
    provider_ids = [item["provider_id"] for item in descriptors]
    check("provider discovery exposes local and host-strict providers",
          "local" in provider_ids
          and f"{providers.strict_host_platform()}-strict" in provider_ids)
    check("provider discovery exposes machine-readable capabilities",
          descriptors[0]["capabilities"]["execute"] is True)


def test_service_applies_policy_routing_when_selection_is_not_explicit() -> None:
    class RemoteProvider(providers.LocalExecutionProvider):
        provider_id = "remote"

        def describe(self) -> dict:
            descriptor = super().describe()
            descriptor["provider_id"] = self.provider_id
            return descriptor

    class RemotePolicy:
        def select_provider(self, spec: providers.ComputationSpec,
                            descriptors: list[dict]) -> str | None:
            return "remote"

    registry = providers.ProviderRegistry(
        default_provider_id="local", policy=RemotePolicy()
    )
    registry.register(providers.LocalExecutionProvider())
    registry.register(RemoteProvider())
    service = execution_service.ExecutionService(registry)

    result = service.execute(
        providers.ComputationSpec(language="python3", code='print("policy")')
    )

    check("service uses the provider selected by policy",
          result["provider"]["provider_id"] == "remote")


def test_service_verifies_one_workload_independently_across_two_providers() -> None:
    class RecordingProvider(providers.LocalExecutionProvider):
        def __init__(self, provider_id: str, stdout: str) -> None:
            self.provider_id = provider_id
            self.stdout = stdout
            self.calls: list[providers.ComputationSpec] = []

        def describe(self) -> dict:
            descriptor = super().describe()
            descriptor["provider_id"] = self.provider_id
            return descriptor

        def execute(self, spec: providers.ComputationSpec) -> dict:
            self.calls.append(spec)
            return contract.stamp({
                "ok": True,
                "verdict": "OK",
                "stdout": self.stdout,
                "stderr": "",
                "exit_code": 0,
            })

    left = RecordingProvider("left", "same\n")
    right = RecordingProvider("right", "same\n")
    registry = providers.ProviderRegistry(default_provider_id="left")
    registry.register(left)
    registry.register(right)
    service = execution_service.ExecutionService(registry)
    spec = providers.ComputationSpec(language="python3", code='print("same")')

    result = service.verify_across_providers(spec, "left", "right")

    check("cross-provider verification reports agreement",
          result["agreement"] is True)
    check("cross-provider verification runs each provider once",
          left.calls == [spec] and right.calls == [spec])
    check("cross-provider verification keeps both receipts",
          [item["provider"]["provider_id"] for item in result["results"]]
          == ["left", "right"])
    check("cross-provider verification carries the result contract",
          result["contract_version"] == contract.CONTRACT_VERSION)


def test_managed_execution_preserves_a_good_result_when_cleanup_fails() -> None:
    """F3 (cross-vendor): the synchronous managed path collected a good result,
    then let a ProviderOperationFailure from cleanup() REPLACE it with an
    internal error — stdout/verdict/receipt lost. run_inspect already treats
    cleanup as best-effort (appends `cleanup_error`); the sync path must mirror
    that: keep the collected result and disclose the cleanup failure."""
    class _CleanupFailsProvider(providers.LocalExecutionProvider):
        provider_id = "cleanup-fails"

        def describe(self) -> dict:
            descriptor = super().describe()
            descriptor["provider_id"] = self.provider_id
            descriptor["capabilities"]["managed_runs"] = True
            descriptor["capabilities"]["cleanup"] = True
            return descriptor

        def execute_managed(self, run_id: str,
                            spec: providers.ComputationSpec) -> dict:
            del run_id
            return contract.stamp({
                "ok": True, "verdict": "OK", "stdout": spec.code,
                "stderr": "", "exit_code": 0, "unenforced": [],
            })

        def cleanup(self, run_id: str) -> None:
            del run_id
            raise providers.ProviderOperationFailure(self.provider_id, "cleanup")

    provider = _CleanupFailsProvider()
    registry = providers.ProviderRegistry(default_provider_id=provider.provider_id)
    registry.register(provider)
    with run_state_dir("codecalc-cleanup-fail-") as root:
        supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
        service = execution_service.ExecutionService(registry, supervisor=supervisor)
        result = service.execute(providers.ComputationSpec("python3", "kept-output"))

    check("a cleanup failure does NOT discard the collected result",
          result.get("stdout") == "kept-output" and result.get("verdict") == "OK")
    check("the result still carries the execution receipt",
          isinstance(result.get("provider"), dict)
          and result["provider"].get("provider_id") == "cleanup-fails")
    check("the cleanup failure is disclosed rather than swallowed or fatal",
          bool(result.get("cleanup_error")))
    check("the preserved result still carries the contract version",
          result.get("contract_version") == contract.CONTRACT_VERSION)


def test_service_routes_streaming_through_the_selected_provider() -> None:
    progress: list[tuple[int, str]] = []

    class StreamingProvider(providers.LocalExecutionProvider):
        provider_id = "streaming"

        def describe(self) -> dict:
            descriptor = super().describe()
            descriptor["provider_id"] = self.provider_id
            descriptor["capabilities"]["stream"] = True
            return descriptor

        async def execute_stream(self, spec: providers.ComputationSpec,
                                 on_progress=None) -> dict:
            if on_progress is not None:
                await on_progress(4, "stdout so far: 4 bytes")
            return contract.stamp({
                "ok": True, "verdict": "OK", "stdout": spec.code,
                "stderr": "", "exit_code": 0, "unenforced": [],
            })

    async def record_progress(value: int, message: str) -> None:
        progress.append((value, message))

    registry = providers.ProviderRegistry(default_provider_id="streaming")
    registry.register(StreamingProvider())
    service = execution_service.ExecutionService(registry)
    spec = providers.ComputationSpec(language="python3", code="data")

    result = asyncio.run(service.execute_stream(spec, on_progress=record_progress))

    check("streaming routes through provider capability",
          result["provider"]["provider_id"] == "streaming")
    check("streaming preserves provider result contract",
          result["contract_version"] == contract.CONTRACT_VERSION)
    check("streaming forwards protocol-neutral progress",
          progress == [(4, "stdout so far: 4 bytes")])


def test_service_rejects_unsupported_streaming_without_fallback() -> None:
    registry = providers.ProviderRegistry(default_provider_id="local")
    registry.register(providers.LocalExecutionProvider())
    registry.register(providers.PistonExecutionProvider(
        base_url="http://piston.test", transport=lambda *_args: {}
    ))
    service = execution_service.ExecutionService(registry)

    result = asyncio.run(service.execute_stream(
        providers.ComputationSpec(language="python3", code="pass"),
        provider_id="piston",
    ))

    check("unsupported streaming is a normalized rejection", result["ok"] is False)
    check("unsupported streaming identifies provider and capability",
          result["provider_error"] == "unsupported_capability"
          and result["requested_provider"] == "piston"
          and result["capability"] == "stream")


def test_service_normalizes_unsupported_synchronous_capabilities() -> None:
    registry = providers.ProviderRegistry(default_provider_id="piston")
    registry.register(providers.PistonExecutionProvider(
        base_url="http://piston.test", transport=lambda *_args: {}
    ))
    service = execution_service.ExecutionService(registry)

    result = service.execute(providers.ComputationSpec(
        language="python3", code="pass", no_net=True
    ))

    check("unsupported synchronous capability is a normalized rejection",
          result["ok"] is False and result["code"] == "validation")
    check("synchronous rejection identifies provider and capability",
          result["provider_error"] == "unsupported_capability"
          and result["requested_provider"] == "piston"
          and result["capability"] == "network_control")


def test_service_receipt_reports_requested_and_provider_enforced_limits() -> None:
    class LimitProvider(providers.LocalExecutionProvider):
        provider_id = "limits"

        def describe(self) -> dict:
            descriptor = super().describe()
            descriptor["provider_id"] = self.provider_id
            return descriptor

        def execute(self, spec: providers.ComputationSpec) -> dict:
            del spec
            return contract.stamp({
                "ok": True,
                "verdict": "OK",
                "stdout": "",
                "stderr": "",
                "exit_code": 0,
                "unenforced": [
                    "max_output_kb_enforced_after_provider_response",
                    "no_net_unavailable_on_test_provider",
                ],
            })

    registry = providers.ProviderRegistry(default_provider_id="limits")
    registry.register(LimitProvider())
    service = execution_service.ExecutionService(registry)

    result = service.execute(providers.ComputationSpec(
        language="python3",
        code="pass",
        timeout=7,
        max_memory_mb=32,
        max_output_kb=4,
        max_cpu=2,
        no_net=True,
    ))
    limits = result["provider"]["limits"]

    check("receipt records every requested resource control",
          limits["requested"] == {
              "timeout_seconds": 7,
              "max_memory_mb": 32,
              "max_output_kb": 4,
              "max_cpu_seconds": 2,
              "no_net": True,
          })
    check("receipt names controls the provider reports as enforced",
          limits["provider_reported_enforced"] == [
              "timeout", "max_memory_mb", "max_cpu"
          ])
    check("receipt retains exact unenforced disclosures",
          limits["unenforced"] == [
              "max_output_kb_enforced_after_provider_response",
              "no_net_unavailable_on_test_provider",
          ])


# ═══ the receipt names WHAT ran and under WHICH conditions ═══════
#
# The limits half above answers "what did you ask for and what did the provider
# claim to enforce". It does not answer the two questions someone re-reading a
# result a week later actually has: WHICH request was this, and what did the
# environment look like. Content hashes answer the first; the determinism block
# answers the second, including — loudly — the parts codecalc cannot observe.


def _receipt_provider(**overrides: object):
    class ReceiptProvider(providers.LocalExecutionProvider):
        # Deliberately NOT "local": this provider stands in for anything that
        # runs its workload somewhere codecalc does not control.
        provider_id = "receipt"

        def describe(self) -> dict:
            descriptor = super().describe()
            descriptor["provider_id"] = self.provider_id
            descriptor.update(overrides)
            return descriptor

        def execute(self, spec: providers.ComputationSpec) -> dict:
            del spec
            return contract.stamp({"ok": True, "verdict": "OK", "stdout": "",
                                   "stderr": "", "exit_code": 0, "unenforced": []})

    return ReceiptProvider


def _receipt_for(spec: providers.ComputationSpec, **overrides: object) -> dict:
    registry = providers.ProviderRegistry(default_provider_id="receipt")
    registry.register(_receipt_provider(**overrides)())
    return execution_service.ExecutionService(registry).execute(spec)["provider"]


def test_receipt_names_the_request_and_the_source_by_content() -> None:
    spec = providers.ComputationSpec(language="python3", code='print("receipt")',
                                     stdin="1\n", timeout=7, no_net=True)
    receipt = _receipt_for(spec)

    check("the receipt is versioned so a reader can evolve",
          receipt["receipt_version"] == execution_service.RECEIPT_VERSION)
    check("the receipt version is semver",
          len(execution_service.RECEIPT_VERSION.split(".")) == 3)
    check("the receipt names the request by content hash",
          receipt["spec_hash"] == spec.spec_hash()
          and receipt["spec_hash"].startswith("sha256:"))
    check("the receipt names the canonical form the hash was taken under",
          receipt["spec_schema_version"] == providers.COMPUTATION_SPEC_VERSION)
    check("the receipt hashes the source that was actually executed",
          receipt["source_sha256"]
          == spec_identity.text_hash('print("receipt")'))
    check("the source hash is not the spec hash",
          receipt["source_sha256"] != receipt["spec_hash"])
    check("the requested-vs-enforced distinction is untouched",
          receipt["limits"]["requested"]["timeout_seconds"] == 7
          and "provider_reported_enforced" in receipt["limits"]
          and "unenforced" in receipt["limits"])


def test_receipt_is_stable_for_identical_inputs_and_moves_for_different_ones() -> None:
    spec = providers.ComputationSpec(language="python3", code="pass", timeout=3)
    first = _receipt_for(spec)
    second = _receipt_for(providers.ComputationSpec(
        timeout=3, code="pass", language="python3"))
    other = _receipt_for(providers.ComputationSpec(
        language="python3", code="pass", timeout=4))

    stable = ("receipt_version", "spec_hash", "spec_schema_version",
              "source_sha256", "determinism")
    check("two identical requests produce an identical receipt",
          {k: first[k] for k in stable} == {k: second[k] for k in stable})
    check("a different request produces a different spec hash",
          other["spec_hash"] != first["spec_hash"])
    check("the same source under a different request keeps one source hash",
          other["source_sha256"] == first["source_sha256"])


def test_receipt_records_the_determinism_inputs_it_can_observe() -> None:
    # The real local provider, because the determinism block describes the
    # environment codecalc's OWN sandbox forwards — which is a claim only the
    # provider that actually runs through that sandbox is entitled to make.
    determinism = _service().execute(providers.ComputationSpec(
        language="python3", code="pass"))["provider"]["determinism"]
    forwarded = executor._env()

    check("determinism names where its values came from",
          determinism["source"] == "env_allowlist")
    check("locale is what the env allowlist actually forwards",
          determinism["locale"] == {"LANG": forwarded.get("LANG"),
                                    "LC_ALL": forwarded.get("LC_ALL")})
    check("timezone is what the env allowlist actually forwards",
          determinism["timezone"] == forwarded.get("TZ"))
    check("TZ is not in the allowlist today, so timezone is unrecorded",
          "TZ" not in executor._ENV_ALLOWLIST
          and "timezone" in determinism["unrecorded"])
    check("codecalc has no seed concept, and the receipt says so rather than "
          "reporting a null nobody can interpret",
          determinism["seed"] is None and "seed" in determinism["unrecorded"])
    check("every unrecorded entry is genuinely null",
          all(_determinism_value(determinism, name) is None
              for name in determinism["unrecorded"]))
    # Imported, not spelled out: a fifth determinism input added to
    # providers.DETERMINISM_INPUTS would be silently exempt from this
    # assertion if the tuple lived here too. Same single-source rule the
    # `server._RUN_EXTRA_KEYS` check above follows.
    check("nothing is both recorded and unrecorded",
          all(_determinism_value(determinism, name) is not None
              for name in providers.DETERMINISM_INPUTS
              if name not in determinism["unrecorded"]))


def _determinism_value(determinism: dict, dotted: str) -> object:
    node: object = determinism
    for part in dotted.split("."):
        node = node[part]  # type: ignore[index]
    return node


def test_receipt_determinism_does_not_claim_a_remote_environment() -> None:
    """CodeCalc controls the local sandbox's environment. It does not control a
    remote provider's, and a receipt that reported the client's locale for a run
    that happened on someone else's host would be a confident lie."""
    remote = _receipt_for(
        providers.ComputationSpec(language="python3", code="pass"))["determinism"]

    check("a non-sandboxed provider does not borrow the client's environment",
          remote["source"] == "provider_owned")
    check("a remote run records nothing it did not observe",
          remote["locale"] == {"LANG": None, "LC_ALL": None}
          and remote["timezone"] is None and remote["seed"] is None)
    check("and says so, rather than leaving four bare nulls",
          sorted(remote["unrecorded"])
          == ["locale.LANG", "locale.LC_ALL", "seed", "timezone"])


def test_receipt_carries_no_secret_and_no_machine_specific_path() -> None:
    """A receipt travels: it is logged, pasted into tickets, and returned to a
    caller. It must be portable JSON with nothing in it that identifies a host."""
    # THE REAL LOCAL PROVIDER, not the stand-in. An earlier version of this test
    # used the stand-in and therefore exercised the `provider_owned` branch,
    # which reads no environment at all — so it passed with the entire forwarded
    # environment spliced into the determinism block. Found by seeding exactly
    # that defect and watching nothing go red.
    with tempfile.TemporaryDirectory() as workdir:
        spec = providers.ComputationSpec(language="python3", code="pass",
                                         workdir=workdir)
        receipt = _service().execute(spec)["provider"]
        serialized = json.dumps(receipt)
        check("the workdir path never reaches the receipt, only its hash",
              workdir not in serialized)

    check("the receipt is JSON-serializable", isinstance(serialized, str))
    check("the determinism block came from the sandbox, so this is the branch "
          "that could leak",
          receipt["determinism"]["source"] == "env_allowlist")
    check("no absolute home-directory path appears anywhere in the receipt",
          str(Path.home()) not in serialized)
    forwarded = executor._env()
    check("the forwarded PATH does not leak through the determinism block",
          forwarded["PATH"] not in serialized)
    check("HOME does not leak through the determinism block",
          not forwarded.get("HOME") or forwarded["HOME"] not in serialized)
    check("the determinism block carries only the three named inputs",
          set(receipt["determinism"])
          == {"source", "locale", "timezone", "seed", "unrecorded"})


def test_every_receipt_bearing_path_carries_the_same_receipt() -> None:
    """A receipt on one path and not another is worse than none: a reader cannot
    tell "no hash" from "this path forgot". execute, execute_stream and session
    execution all attach it."""
    spec = providers.ComputationSpec(language="python3", code='print("paths")')
    service = _service()

    plain = service.execute(spec)["provider"]
    streamed = asyncio.run(service.execute_stream(spec))["provider"]
    session = server.session_start("python3")
    try:
        in_session = execution_service.ExecutionService(
            service.registry).execute_session(
                execution_service.SessionService(), session["session_id"], spec
            )["provider"]
    finally:
        server.session_stop(session["session_id"])

    required = {"receipt_version", "spec_hash", "spec_schema_version",
                "source_sha256", "determinism", "limits"}
    check("execute() attaches the full receipt", required <= set(plain))
    check("execute_stream() attaches the full receipt", required <= set(streamed))
    check("execute_session() attaches the full receipt", required <= set(in_session))
    check("all three agree on the request identity",
          plain["spec_hash"] == streamed["spec_hash"] == in_session["spec_hash"]
          == spec.spec_hash())
    check("all three agree on the source identity",
          plain["source_sha256"] == streamed["source_sha256"]
          == in_session["source_sha256"])


def test_receipt_distinguishes_two_sessions_running_the_same_spec() -> None:
    """F6 (cross-vendor): execute_code builds the SAME ComputationSpec whatever
    the session_id, and the receipt recorded neither the session nor any
    workspace-state marker — so `print(x)` with x=1 in session A and x=2 in
    session B produced different output yet byte-identical spec_hash/
    source_sha256/receipt. The receipt now records session_id, so identical
    receipts cannot mask runs in different sessions."""
    spec = providers.ComputationSpec(language="python3", code='print("same source")')
    service = _service()
    a = server.session_start("python3")
    b = server.session_start("python3")
    try:
        ra = execution_service.ExecutionService(service.registry).execute_session(
            execution_service.SessionService(), a["session_id"], spec)["provider"]
        rb = execution_service.ExecutionService(service.registry).execute_session(
            execution_service.SessionService(), b["session_id"], spec)["provider"]
    finally:
        server.session_stop(a["session_id"])
        server.session_stop(b["session_id"])

    check("the receipt records the session a run happened in",
          ra.get("session_id") == a["session_id"]
          and rb.get("session_id") == b["session_id"])
    check("two sessions running the identical spec get DISTINGUISHABLE receipts",
          ra != rb and ra.get("session_id") != rb.get("session_id"))
    check("a session receipt still names the request by content",
          ra.get("spec_hash") == spec.spec_hash())
    check("the receipt version reflects the added session_id field",
          ra.get("receipt_version") == execution_service.RECEIPT_VERSION)

    plain = service.execute(spec)["provider"]
    check("a session-LESS run records session_id as null, not a fake one",
          plain.get("session_id") is None)


def test_compact_mode_keeps_the_actionable_half_of_the_receipt() -> None:
    """A receipt that doubles a compact reply defeats the mode it rides in.

    Copied wholesale, the receipt's additions took a compact result from 603 to
    1019 bytes — measured, and past the bar server.py already set when it called
    a 171-of-199-token disclosure a defect. What a caller must ACT on stays;
    what is descriptive and one call away is named and dropped.
    """
    full = server.execute_code("python3", 'print("c")', provider="local")["provider"]
    terse = server.execute_code(
        "python3", 'print("c")', provider="local", compact=True)["provider"]

    check("compact keeps the request identity", terse["spec_hash"] == full["spec_hash"])
    check("compact keeps the receipt version",
          terse["receipt_version"] == execution_service.RECEIPT_VERSION)
    check("compact keeps provider identity", terse["provider_id"] == "local")
    check("compact keeps the whole limits receipt", terse["limits"] == full["limits"])
    check("compact drops the descriptive half",
          "determinism" not in terse and "source_sha256" not in terse)
    check("compact names every key it dropped rather than truncating silently",
          all(key in terse["receipt_detail"]
              for key in set(full) - set(terse) - {"receipt_detail"}))
    check("the compact receipt is smaller than the full one",
          len(json.dumps(terse)) < len(json.dumps(full)))


def test_session_service_owns_protocol_neutral_lifecycle_and_artifacts() -> None:
    service_type = getattr(execution_service, "SessionService", None)
    check("protocol-neutral session service is available", service_type is not None)
    if service_type is None:
        return

    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-session-service-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            service = service_type()
            started = service.start("bash")
            session_id = started["session_id"]
            written = service.write_file(session_id, "data/value.txt", "42")
            files = service.list_files(session_id, "data")
            artifacts = service.artifacts(session_id)
            active = service.list_sessions()
            stopped = service.stop(session_id)
        finally:
            sessions.SESSION_ROOT = old_root

    check("session service starts a real workspace session",
          started["ok"] is True and started["stateful"] is False)
    check("session service writes within the workspace", written["ok"] is True)
    check("session service lists workspace files",
          files["ok"] is True and files["files"][0]["path"] == "value.txt")
    check("session service exposes generated artifacts",
          artifacts["artifacts"] == [{"path": "data/value.txt", "size": 2}])
    check("session service lists active sessions",
          active["sessions"][0]["session_id"] == session_id)
    check("session service cleans up its workspace",
          stopped["ok"] is True and stopped["deleted"] is True)


def test_artifact_filter_excludes_only_the_runner_scratch_subdirectory() -> None:
    """The runner's own scratch files (main.<ext>, a.out/a.exe, the Rust
    backend's run.out/run.err/run.in/compile.out/compile.err/compile.in,
    Kotlin's out.jar) now live INSIDE `registry.RUN_SCRATCH_DIRNAME`
    (`.codecalc-run/`), never at the session root — verified against
    executor.py's `_execute_python`, executor/src/main.rs's
    `execute()`/`run_step()`, and registry.py's Kotlin compile command
    (`a.exe` is that same compiled-output slot on Windows —
    `exe_name = "a.exe" if IS_WINDOWS else "a.out"` / `if cfg!(windows) {
    "a.exe" } else { "a.out" }`, checked on every OS here since which
    directory a session excludes must not depend on which platform runs
    the test).

    `session_artifacts` excludes that ONE directory prefix (at any depth
    under it), never a basename match anywhere in the tree — the shape
    the earlier `_RUNNER_INTERNAL_NAMES` root-level-basename design (and,
    before that, a tree-wide basename match) both replaced. So a user's
    OWN file sharing one of those names, even a `main.py` written via
    `session_write_file` and sitting directly at the session ROOT, is a
    real artifact and is reported; only the runner's actual scratch copy,
    inside `.codecalc-run/`, is hidden — the two no longer share a
    directory, let alone a path, so they cannot collide at all any more.
    This test simulates the file layout directly (no real execution);
    `test_a_real_compiled_run_on_the_rust_backend_reports_only_user_artifacts`
    below covers the same claim against an ACTUAL Rust-backend run.

    The session lock file (`_LOCK_FILE_NAME`) is the one exception,
    excluded by exact name AT THE SESSION ROOT — `_write_lock_file` writes
    it there, not into the scratch subdirectory."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-scope-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = sessions.start("bash")["session_id"]
            d = sessions._session_dir(session_id)
            scratch_names = (
                "a.out", "a.exe", "main.py", "run.out", "run.err", "run.in",
                "compile.out", "compile.err", "compile.in", "out.jar",
            )
            scratch = d / sessions._RUNNER_SCRATCH_DIRNAME
            scratch.mkdir()
            for name in scratch_names:
                # the user's own file, same basename — EVEN at the session root
                (d / name).write_bytes(f"user {name}".encode())
                # the runner's own scratch copy, inside .codecalc-run/
                (scratch / name).write_bytes(f"runner {name}".encode())
            (d / sessions._LOCK_FILE_NAME).write_bytes(b"12345")

            listed = {e["path"] for e in sessions.artifacts(session_id)["artifacts"]}
        finally:
            sessions.SESSION_ROOT = old_root

    for name in scratch_names:
        check(f"a user file named {name} at the session root IS reported",
              name in listed)
        check(f"the runner's own {name} under {sessions._RUNNER_SCRATCH_DIRNAME}/ "
              "is NOT reported",
              f"{sessions._RUNNER_SCRATCH_DIRNAME}/{name}" not in listed)
    check("the session lock file is not reported",
          sessions._LOCK_FILE_NAME not in listed)


def test_a_real_compiled_run_on_the_rust_backend_reports_only_user_artifacts() -> None:
    """Live proof, not a simulated file layout: compiling and running an
    ACTUAL C program through the REAL Rust executor binary writes
    `main.c`/`a.out` and — on the Rust backend specifically —
    `compile.out`/`compile.err`/`compile.in`/`run.out`/`run.err`/`run.in`
    into `registry.RUN_SCRATCH_DIRNAME` (`.codecalc-run/`) inside the
    session, never at the session root. Verified directly against
    `executor/src/main.rs`'s `run_step()`, which redirects every
    compile/run step's stdout/stderr/stdin to `{tag}.{out,err,in}` in that
    scratch directory, unconditionally, on every call — called once with
    `tag="compile"` and once with `tag="run"`. The user's OWN output
    (`result.txt`, written by the compiled program to its cwd — the
    session root, not the scratch directory) is reported; nothing under
    the scratch subdirectory is.

    A prior version of this fix verified the exclusion set by grepping
    both backends' SOURCE for these literal strings and found none in the
    Rust binary — wrongly: the Rust code builds them with a runtime
    `format!("{tag}.out")`, invisible to a literal-string grep. This test
    instead runs the real binary and inspects what `artifacts_created`
    actually reports, which is the only way this class of bug is caught.

    Skips LOUDLY (a printed SKIP line, not a silent pass) when no Rust
    binary is resolved in this environment — see executor.py's
    `_rust_binary()`/`CODECALC_EXEC_BIN` — rather than passing vacuously
    because the Python fallback backend (which never writes these six
    files at all) was exercised instead.
    """
    if executor._rust is None:
        print("SKIP test_a_real_compiled_run_on_the_rust_backend_reports_only_user_artifacts "
              "(no codecalc-exec binary resolved; build executor/ with "
              "`cargo build --release --manifest-path executor/Cargo.toml` or set "
              "CODECALC_EXEC_BIN before this module is imported)")
        return

    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-real-c-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = sessions.start("bash")["session_id"]
            code = (
                '#include <stdio.h>\n'
                'int main(void) {\n'
                '    FILE *f = fopen("result.txt", "w");\n'
                '    fprintf(f, "hello-from-c\\n");\n'
                '    fclose(f);\n'
                '    printf("compiled and ran\\n");\n'
                '    return 0;\n'
                '}\n'
            )
            result = sessions.execute(session_id, code, language="c")
            created = {a["path"] for a in (result.get("artifacts_created") or [])}
            listed = {e["path"] for e in sessions.artifacts(session_id)["artifacts"]}
        finally:
            sessions.SESSION_ROOT = old_root

    check("the real C program actually compiled and ran on the Rust backend",
          result.get("ok") is True and result.get("backend") != "python"
          and "compiled and ran" in result.get("stdout", ""))
    check("the real user output file IS in artifacts_created",
          "result.txt" in created)
    check("artifacts_created names ONLY the user's own output, nothing runner-internal "
          f"(got {sorted(created)})",
          created == {"result.txt"})
    check("session_artifacts agrees — no runner-internal file listed either "
          f"(got {sorted(listed)})",
          listed == {"result.txt"})


def _codecalc_exec_pids() -> set[int] | None:
    """PIDs currently running the resolved `codecalc-exec` binary.

    `None` on a platform with no `/proc` (Windows, macOS) — a fixed `set()`
    fallback there would read as "confirmed clean" when it is really
    "unmeasured", the same gap `executor.current_uid_tasks()`'s docstring
    calls out for the same reason. Matched by `/proc/<pid>/exe`'s resolved
    target rather than `cmdline` text: a `pgrep`-style substring match on the
    argv has already produced a false alarm in this suite once (see
    test_executor_sweep.py's orphan-reaping test, which matched its own shell
    invocation) and readlink is exact where a substring is not.
    """
    proc_root = Path("/proc")
    if not proc_root.is_dir() or not executor._rust:
        return None
    target = Path(executor._rust).resolve()
    pids: set[int] = set()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            exe = (entry / "exe").readlink()
        except OSError:
            continue  # exited between listing and reading, or not ours to read
        if exe == target:
            pids.add(int(entry.name))
    return pids


def _run_stream_with_watchdog(coro, timeout: float) -> tuple[dict | None, bool]:
    """Drive `coro` (an `executor.execute_stream(...)` awaitable) to completion
    on its own event loop, in a background thread, without ever letting a hang
    inside it wedge this test file.

    Before the fix this regression test exists to catch, `execute_stream`'s
    progress loop called `proc.wait()` and never read a byte of stdout/stderr
    until after the child exited — so a result whose JSON exceeded the pipe
    buffer left the child blocked in `write()` forever, and the loop's own
    exit condition (`proc.returncode` becoming set) could never fire. A
    `pytest.mark.timeout`-style wrapper around `asyncio.run()` would have hung
    right along with it: the coroutine itself never returns control to
    `asyncio.run()`, so nothing back on the calling thread would even get a
    chance to raise. Running it on a `daemon=True` thread and joining with a
    wall-clock bound is what makes a regression here a reported FAILURE
    instead of a wedged test suite — the thread (and, pre-fix, the orphaned
    codecalc-exec it left blocked) is simply abandoned when the join times out.
    """
    box: dict = {}

    def runner() -> None:
        try:
            box["result"] = asyncio.run(coro)
        except (Exception, SystemExit, KeyboardInterrupt) as exc:  # re-raised by the caller, not swallowed
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        return None, True
    if "error" in box:
        raise box["error"]
    return box.get("result"), False


def test_execute_code_stream_drains_output_larger_than_the_pipe_buffer() -> None:
    """`execute_stream`'s progress loop used to poll `proc.wait()` and only
    drain stdout/stderr afterward, via
    `proc.communicate()`. A result whose JSON exceeds the OS pipe buffer
    (64 KiB, `F_GETPIPE_SZ`'s default) or asyncio's own `StreamReader`
    backpressure limit (also 64 KiB) left the child blocked inside `write()`
    with the loop's own exit condition — the write it was blocked on —
    unreachable. Reproduced live: a `--max-output-kb 240` stream sat for
    >500s in `wchan anon_pipe_write` with an already-finished child and a
    workdir whose `run.out` already held the full 960 KiB the program had
    printed. `execute_stream` now starts `proc.communicate()` as a background
    task BEFORE the progress loop begins polling, so the pipe is never left
    unread regardless of the result's size.

    Two shapes, both over the 64 KiB buffer and reported separately so a
    truncation-logic regression cannot hide behind a hang-logic one:
      - 200 KiB: under the 240 KiB ceiling, so NOT truncated.
      - 983_040 bytes (960 KiB): the exact live-incident shape, well over the
        ceiling, so truncated.
    A watchdog bounds the whole call — see `_run_stream_with_watchdog` — so a
    reintroduced deadlock FAILS this test rather than hanging the suite.
    """
    if executor._rust is None:
        print("SKIP test_execute_code_stream_drains_output_larger_than_the_pipe_buffer "
              "(no codecalc-exec binary resolved; build executor/ with "
              "`cargo build --release --manifest-path executor/Cargo.toml` or set "
              "CODECALC_EXEC_BIN before this module is imported)")
        return

    ceiling_bytes = 240 * 1024
    cases = (
        ("200 KiB (under the ceiling)", 200 * 1024, False),
        ("983,040 bytes (the exact live-incident shape)", 983_040, True),
    )
    for label, byte_count, expect_truncated in cases:
        code = f"import sys\nsys.stdout.write('A' * {byte_count})\n"
        spec = providers.ComputationSpec(
            language="python3", code=code, timeout=30, max_output_kb=240,
        )
        before = _codecalc_exec_pids()
        result, timed_out = _run_stream_with_watchdog(
            executor.execute_stream(spec), timeout=45,
        )
        check(f"rust: streaming {label} completes inside the watchdog "
              f"instead of hanging on the result pipe", not timed_out)
        if timed_out:
            # The rest of these assertions all read `result`, which is None
            # on a timeout — reporting them as failures too would bury the
            # one that actually explains what went wrong.
            continue
        assert result is not None
        check(f"rust: streaming {label} succeeds", result.get("ok") is True)
        stdout_len = len(result.get("stdout") or "")
        # `+ 64` slop for a truncation marker appended past the raw byte cap —
        # the same allowance `test_max_output_kb_cannot_push_a_result_past_its_advertised_cap`
        # uses for the identical reason.
        check(f"rust: streaming {label} stdout stays within the 240 KiB ceiling "
              f"({stdout_len} B)", stdout_len <= ceiling_bytes + 64)
        check(f"rust: streaming {label} output_truncated is {expect_truncated}",
              bool(result.get("output_truncated")) == expect_truncated)
        after = _codecalc_exec_pids()
        if before is not None and after is not None:
            check(f"rust: streaming {label} leaves no codecalc-exec process behind "
                  f"(new pids: {sorted(after - before)})",
                  after - before == set())


def test_execute_code_stream_kills_the_process_on_caller_cancellation() -> None:
    """Cancelling the CALLER's own task mid-stream — an MCP client cancelling
    `execute_code_stream`, the realistic trigger, not a raised exception —
    used to skip the kill/cancel cleanup in `execute_stream` entirely.
    `asyncio.CancelledError` is a `BaseException` (since Python 3.8), so the
    `except Exception` block that cleanup used to live in never saw it; only
    `finally` ran, which deleted the workdir with nothing having killed the
    still-running codecalc-exec and nothing having cancelled the drain task
    either. That cleanup now lives in `finally` itself, guarded and placed
    BEFORE `_rmtree_checked`, so it runs on this path too.
    """
    if executor._rust is None:
        print("SKIP test_execute_code_stream_kills_the_process_on_caller_cancellation "
              "(no codecalc-exec binary resolved; build executor/ with "
              "`cargo build --release --manifest-path executor/Cargo.toml` or set "
              "CODECALC_EXEC_BIN before this module is imported)")
        return

    async def scenario() -> tuple[bool, set[int] | None]:
        spec = providers.ComputationSpec(
            language="python3", code="import time\ntime.sleep(10)\n", timeout=30,
        )
        before = _codecalc_exec_pids()
        task = asyncio.create_task(executor.execute_stream(spec))
        await asyncio.sleep(1)  # let codecalc-exec actually spawn and start sleeping
        task.cancel()
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        # Polled, not a single snapshot: the kill is sent synchronously inside
        # `finally`, but the kernel actually finishing the process is not.
        # ~3s total, matching the live repro this regression test is against
        # (codecalc-exec was still observed alive 2.5s after cancellation on
        # the pre-fix code).
        survived: set[int] | None = None
        for _ in range(30):
            pids = _codecalc_exec_pids()
            if before is not None and pids is not None:
                survived = pids - before
                if not survived:
                    break
            await asyncio.sleep(0.1)
        return cancelled, survived

    cancelled, survived = asyncio.run(scenario())
    check("rust: cancelling execute_code_stream mid-run raises CancelledError "
          "back to the caller, not a dict result", cancelled)
    if survived is not None:
        check(f"rust: cancelling execute_code_stream mid-run leaves no "
              f"codecalc-exec process behind (still running: {sorted(survived)})",
              survived == set())


def test_a_cancelled_stream_ends_what_the_program_started() -> None:
    """The program's own children end with it, however the caller cancels: by
    the task, or by an anyio scope, which ends every further await at once."""
    if executor._rust is None or os.name == "nt":
        print("SKIP a cancelled stream ends the program's children "
              "(no codecalc-exec binary, or Windows, where a job object does it)")
        return
    import anyio

    code = ("import pathlib, subprocess, time\n"
            "child = subprocess.Popen(['sleep', '60'])\n"
            "pathlib.Path('new').write_text(str(child.pid))\n"
            "pathlib.Path('new').rename('pid')\ntime.sleep(60)\n")

    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        if not Path("/proc/self/stat").exists():
            return True  # macOS
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False  # gone since the question above

    waited: list[bool] = []

    async def scenario(folder: str, by_scope: bool) -> bool:
        spec = providers.ComputationSpec("python3", code, timeout=90, workdir=folder)
        ready = Path(folder, "pid")

        async def started() -> None:
            for _ in range(100):
                if ready.exists():
                    return
                await asyncio.sleep(0.1)

        # Whether the executor was gone when the stream ended, which is when the
        # folder it works in is removed.
        gone: list[bool] = []
        started_procs = []
        real = asyncio.create_subprocess_exec

        async def spawn(*args, **kwargs):
            proc = await real(*args, **kwargs)
            started_procs.append(proc)
            return proc

        async def stream() -> None:
            try:
                await executor.execute_stream(spec)
            finally:
                gone.append(started_procs[0].returncode is not None)

        asyncio.create_subprocess_exec = spawn
        try:
            if by_scope:
                async with anyio.create_task_group() as group:
                    group.start_soon(stream)
                    await started()
                    group.cancel_scope.cancel()
            else:
                task = asyncio.create_task(stream())
                await started()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        finally:
            asyncio.create_subprocess_exec = real
        waited.append(gone == [True])
        pid = int(ready.read_text())
        for _ in range(30):
            if not _alive(pid):
                return True
            await asyncio.sleep(0.1)
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        return False

    for by_scope in (False, True):
        with tempfile.TemporaryDirectory(prefix="codecalc-cancel-") as folder:
            ended = asyncio.run(scenario(folder, by_scope))
        check("rust: a stream cancelled by " + ("an anyio scope" if by_scope else "its task")
              + " ends what the program started", ended)
        check("... and waits for the executor to end", waited.pop())


def test_a_cancelled_stream_reads_the_executor_to_its_end() -> None:
    """A cancel can come while the executor hands over a large result. What is
    left of it is read, or the wait for the ended executor lasts its full time."""
    if os.name == "nt":
        print("SKIP a cancel during a large result: the stand-in executor is a script")
        return
    import anyio

    async def scenario(folder: str, by_scope: bool) -> float:
        spec = providers.ComputationSpec("python3", "", workdir=folder)

        async def started() -> None:
            for _ in range(100):
                if Path(folder, "writing").exists():
                    return
                await asyncio.sleep(0.1)

        if by_scope:
            async with anyio.create_task_group() as group:
                group.start_soon(executor.execute_stream, spec)
                await started()
                since = time.monotonic()
                group.cancel_scope.cancel()
        else:
            task = asyncio.create_task(executor.execute_stream(spec))
            await started()
            since = time.monotonic()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return time.monotonic() - since

    real = executor._rust
    for by_scope in (False, True):
        with tempfile.TemporaryDirectory(prefix="codecalc-cancel-") as folder:
            # On SIGTERM it still writes 1 MB, more than the pipe and asyncio hold.
            script = Path(folder, "executor")
            script.write_text(
                f"#!{sys.executable}\n"
                "import os, pathlib, signal, sys, time\n"
                "def end(*_):\n"
                "    sys.stdout.write('x' * 1_000_000)\n"
                "    sys.stdout.flush()\n"
                "    os._exit(0)\n"
                "signal.signal(signal.SIGTERM, end)\n"
                f"pathlib.Path({folder!r}, 'writing').touch()\n"
                "time.sleep(60)\n", encoding="utf-8")
            script.chmod(0o700)
            executor._rust = str(script)
            try:
                took = asyncio.run(scenario(folder, by_scope))
            finally:
                executor._rust = real
        check("a stream cancelled by " + ("an anyio scope" if by_scope else "its task")
              + f" during a large result does not wait out its deadline ({took:.1f}s)", took < 2.5)


def test_session_service_reads_bounded_files_and_runs_workspace_entries() -> None:
    service_type = getattr(execution_service, "SessionService", None)
    check("session service supports workspace reads and runs", service_type is not None)
    if service_type is None:
        return

    # Extension->language inference is pure registry logic and needs no
    # execution, so the `.sh`->bash coverage this test exists for is asserted
    # directly against the same reversed-EXTENSIONS map run_file() uses. This
    # keeps that coverage on EVERY matrix OS, where actually RUNNING a `.sh`
    # entry would fail: on the Windows git-bash fallback a `bash <path>` run
    # dies (MSYS eats the `\` separators, exit 127 — see registry.py's
    # POSIX_ARGV_LANGUAGES note), so the RUN itself is exercised below with a
    # portable python3 entry instead, which runs identically on ubuntu, macos
    # and windows. The two together preserve the original substance —
    # extension->language inference AND a workspace entry that actually runs.
    by_extension = {value: key for key, value in registry.EXTENSIONS.items()}

    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-session-read-run-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            service = service_type()
            started = service.start("python3")
            session_id = started["session_id"]
            service.write_file(session_id, "message.txt", "abcdef")
            service.write_file(session_id, "main.py", 'print("workspace-run")')
            read = service.read_file(session_id, "message.txt", max_bytes=3)
            run = service.run_file(session_id, "main.py", timeout=10)
            stopped = service.stop(session_id)
        finally:
            sessions.SESSION_ROOT = old_root

    check("a `.sh` entry infers the bash language (pure registry inference, "
          "no execution — the coverage a bash RUN cannot carry on Windows)",
          by_extension.get("sh") == "bash")
    check("session service returns a protocol-neutral bounded read", read == {
        "ok": True,
        "path": "message.txt",
        "size": 6,
        "content": "abc",
        "content_bytes": b"abcdef",
        "mime_type": "application/octet-stream",
        "is_image": False,
        "truncated": True,
        "resource": f"codecalc://session/{session_id}/files/message.txt",
    })
    # Newline-normalized: the executor returns the program's raw stdout
    # unchanged (it decodes bytes, it does not translate line endings), so
    # python3's print() lands "workspace-run\r\n" on Windows and
    # "workspace-run\n" on POSIX. The invariant under test is "the entry ran
    # and produced its line", not the platform's newline convention.
    check("session service infers and runs a workspace entry",
          run["ok"] is True and run["stdout"].replace("\r\n", "\n") == "workspace-run\n")
    check("workspace run reports its canonical entry and inferred language",
          run["entry_file"] == "main.py" and run["language"] == "python3")
    check("read/run test cleans up its workspace", stopped["deleted"] is True)


def test_session_file_pagination_is_shared_and_cursor_based() -> None:
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-session-pages-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            service = execution_service.SessionService()
            session_id = service.start("bash")["session_id"]
            for name in ("a.txt", "b.txt", "c.txt"):
                service.write_file(session_id, name, name)
            first = service.list_files(session_id, page_size=2)
            second = service.list_files(
                session_id, page_size=2, cursor=first["next_cursor"]
            )
            service.stop(session_id)
        finally:
            sessions.SESSION_ROOT = old_root

    check("first file page is bounded and publishes a cursor",
          [item["path"] for item in first["files"]] == ["a.txt", "b.txt"]
          and first["next_cursor"] == "2")
    check("next file page resumes without overlap",
          [item["path"] for item in second["files"]] == ["c.txt"]
          and second["next_cursor"] is None)


def test_mcp_session_adapters_delegate_to_the_shared_service() -> None:
    calls: list[tuple] = []

    class RecordingSessionService:
        def start(self, language: str = "python3") -> dict:
            calls.append(("start", language))
            return {"operation": "start"}

        def stop(self, session_id: str, *, keep_snapshots: bool = False) -> dict:
            calls.append(("stop", session_id, keep_snapshots))
            return {"operation": "stop"}

        def list_sessions(self) -> dict:
            calls.append(("list",))
            return {"operation": "list"}

        def list_files(self, session_id: str, path: str = "", *,
                       page_size: int | None = None,
                       cursor: str | None = None) -> dict:
            calls.append(("files", session_id, path, page_size, cursor))
            return {"operation": "files"}

        def write_file(self, session_id: str, path: str, content: str) -> dict:
            calls.append(("write", session_id, path, content))
            return {"operation": "write"}

        def artifacts(self, session_id: str) -> dict:
            calls.append(("artifacts", session_id))
            return {"operation": "artifacts"}

        def read_file(self, session_id: str, path: str,
                      max_bytes: int = 65536, *, as_image: bool = False) -> dict:
            calls.append(("read", session_id, path, max_bytes, as_image))
            return {
                "operation": "read",
                "ok": True,
                "path": path,
                "size": 3,
                "content": "abc",
                "content_bytes": b"abc",
                "mime_type": "application/octet-stream",
                "is_image": False,
                "truncated": False,
                "resource": f"codecalc://session/{session_id}/files/{path}",
            }

        def run_file(self, session_id: str, entry_file: str,
                     language: str | None = None, stdin: str = "",
                     timeout: int = 30,
                     dependencies: list[str] | None = None,
                     allow_implicit_dependencies: bool = False) -> dict:
            calls.append(("run", session_id, entry_file, language, stdin, timeout,
                          dependencies, allow_implicit_dependencies))
            return {"operation": "run"}

        def snapshot(self, session_id: str, action: str, *,
                    snapshot_id: str | None = None, label: str | None = None,
                    replace: bool = False) -> dict:
            calls.append(("snapshot", session_id, action, snapshot_id, label, replace))
            return {"operation": "snapshot"}

    old_service = getattr(server, "_session_service", None)
    check("MCP server owns a shared session service", old_service is not None)
    if old_service is None:
        return
    server._session_service = RecordingSessionService()
    try:
        results = [
            server.session_start("bash"),
            server.session_stop("sid"),
            server.session_list(),
            server.session_files("sid", "data", 10, "20"),
            server.session_write_file("sid", "data/x", "value"),
            server.session_artifacts("sid"),
            server.session_read_file("sid", "data/x", 7),
            server.session_file_resource("sid", "data/x"),
            server.session_run("sid", "main.py", "python3", "input", 9),
            server.session_snapshot("sid", "save", "snap1", "my label", True),
        ]
    finally:
        server._session_service = old_service

    check("MCP session adapters preserve service results",
          [result if isinstance(result, str) else result["operation"]
           for result in results]
          == ["start", "stop", "list", "files", "write", "artifacts",
              "read", "abc", "run", "snapshot"])
    check("MCP session adapters preserve canonical arguments", calls == [
        ("start", "bash"),
        ("stop", "sid", False),
        ("list",),
        ("files", "sid", "data", 10, "20"),
        ("write", "sid", "data/x", "value"),
        ("artifacts", "sid"),
        ("read", "sid", "data/x", 7, False),
        ("read", "sid", "data/x", 4 * 1024 * 1024, False),
        ("run", "sid", "main.py", "python3", "input", 9, None, False),
        ("snapshot", "sid", "save", "snap1", "my label", True),
    ])


def test_mcp_read_adapter_alone_converts_neutral_bytes_to_image_content() -> None:
    class ImageSessionService:
        def read_file(self, session_id: str, path: str,
                      max_bytes: int = 65536, *, as_image: bool = False) -> dict:
            del session_id, max_bytes, as_image
            return {
                "ok": True,
                "path": path,
                "size": 4,
                "content": "",
                "content_bytes": b"\x89PNG",
                "mime_type": "image/png",
                "is_image": True,
                "truncated": False,
                "resource": f"codecalc://session/sid/files/{path}",
            }

    old_service = server._session_service
    server._session_service = ImageSessionService()
    try:
        result = server.session_read_file("sid", "plot.png")
    finally:
        server._session_service = old_service

    check("image conversion remains an MCP adapter concern",
          isinstance(result, ImageContent))
    check("image adapter preserves bytes and MIME type",
          result.data == base64.b64encode(b"\x89PNG").decode("ascii")
          and result.mime_type == "image/png")


def test_mcp_execute_adapter_routes_session_execution_through_the_service() -> None:
    calls: list[tuple] = []

    class RecordingSessionService:
        def execute(self, session_id: str, spec: providers.ComputationSpec) -> dict:
            calls.append((session_id, spec))
            return contract.stamp({
                "ok": True,
                "verdict": "OK",
                "stdout": "session service\n",
                "stderr": "",
                "exit_code": 0,
            })

    old_service = server._session_service
    server._session_service = RecordingSessionService()
    try:
        result = server.execute_code(
            "python3",
            'print("session service")',
            stdin="input",
            timeout=200,
            session_id="sid",
            max_memory_mb=32,
            max_output_kb=4,
            max_cpu=2,
            no_net=True,
        )
    finally:
        server._session_service = old_service

    check("session execution adapter returns the shared service result",
          result.get("stdout") == "session service\n")
    check("session execution receipt identifies the selected provider",
          result.get("provider", {}).get("provider_id") == "local")
    check("session execution adapter delegates to the shared service", bool(calls))
    if not calls:
        return
    session_id, spec = calls[0]
    check("session execution adapter preserves the session handle",
          session_id == "sid")
    check("session execution adapter compiles a canonical bounded spec",
          spec == providers.ComputationSpec(
              language="python3",
              code='print("session service")',
              stdin="input",
              timeout=120,
              max_memory_mb=32,
              max_output_kb=4,
              max_cpu=2,
              no_net=True,
          ))


def test_mcp_session_execution_rejects_a_nonlocal_provider() -> None:
    calls: list[tuple] = []

    class RecordingSessionService:
        def execute(self, session_id: str, spec: providers.ComputationSpec) -> dict:
            calls.append((session_id, spec))
            return {"ok": True}

    registry = providers.ProviderRegistry(default_provider_id="local")
    registry.register(providers.LocalExecutionProvider())
    registry.register(providers.PistonExecutionProvider(
        base_url="http://piston.test", transport=lambda *_args: {}
    ))
    old_execution = server._execution_service
    old_session = server._session_service
    server._execution_service = execution_service.ExecutionService(registry)
    server._session_service = RecordingSessionService()
    try:
        result = server.execute_code(
            "python3", "pass", session_id="sid", provider="piston"
        )
    finally:
        server._execution_service = old_execution
        server._session_service = old_session

    check("nonlocal session selection is rejected explicitly",
          result["ok"] is False
          and result["provider_error"] == "unsupported_capability"
          and result["capability"] == "sessions")
    check("nonlocal session selection never executes locally", calls == [])


def test_mcp_stream_adapter_compiles_spec_and_delegates_progress() -> None:
    calls: list[tuple] = []

    class RecordingExecutionService:
        async def execute_stream(self, spec: providers.ComputationSpec, *,
                                 provider_id=None, dependencies=None,
                                 allow_implicit_dependencies: bool = False,
                                 on_progress=None) -> dict:
            del allow_implicit_dependencies
            calls.append((spec, provider_id))
            if on_progress is not None:
                await on_progress(3, "three")
            return {"ok": True, "streamed": True}

    class RecordingContext:
        async def report_progress(self, *, progress: float, total, message: str) -> None:
            calls.append((progress, total, message))

    old_service = server._execution_service
    server._execution_service = RecordingExecutionService()
    try:
        result = asyncio.run(server.execute_code_stream(
            "python3", "print(1)", stdin="in", timeout=999,
            max_memory_mb=32, max_output_kb=4, max_cpu=2, no_net=True,
            provider="local", ctx=RecordingContext(),
        ))
    finally:
        server._execution_service = old_service

    check("stream adapter returns service result", result["streamed"] is True)
    check("stream adapter compiles a bounded canonical spec", calls[0] == (
        providers.ComputationSpec(
            language="python3", code="print(1)", stdin="in", timeout=300,
            max_memory_mb=32, max_output_kb=4, max_cpu=2, no_net=True,
        ),
        "local",
    ))
    check("stream adapter translates progress only at MCP boundary",
          calls[1] == (3.0, None, "three"))


def test_main_runs_the_same_server_over_explicit_streamable_http() -> None:
    calls: list[dict] = []

    class RecordingMCPServer:
        def run(self, **kwargs) -> None:
            calls.append(kwargs)

    old_mcp = server.mcp
    old_argv = sys.argv
    server.mcp = RecordingMCPServer()
    sys.argv = ["codecalc", "serve-http", "--host", "127.0.0.2", "--port", "8123"]
    try:
        server.main()
    finally:
        sys.argv = old_argv
        server.mcp = old_mcp

    check("HTTP uses the same registered MCP server object",
          calls == [{
              "transport": "streamable-http",
              "host": "127.0.0.2",
              "port": 8123,
              "json_response": True,
              "stateless_http": True,
              # GH #211: built from the SAME host this process just
              # validated as loopback-safe, not left to the SDK's own
              # auto-default — which only recognises the three literal
              # strings "127.0.0.1"/"localhost"/"::1" and would have left
              # DNS-rebinding protection OFF entirely for "127.0.0.2".
              "transport_security": TransportSecuritySettings(
                  enable_dns_rebinding_protection=True,
                  allowed_hosts=["127.0.0.2:*"],
                  allowed_origins=["http://127.0.0.2:*"],
              ),
          }])


def test_serve_http_refuses_a_non_loopback_bind_without_a_token() -> None:
    """Residual: fail CLOSED. serve-http on a non-loopback host with no
    CODECALC_HTTP_TOKEN would expose 53 unauthenticated code-execution tools to
    whatever network the interface reaches. Refusing to start is the only
    answer that cannot be misconfigured into an open server."""
    calls: list[dict] = []

    class RecordingMCPServer:
        def run(self, **kwargs) -> None:
            calls.append(kwargs)

    old_mcp, old_argv = server.mcp, sys.argv
    old_token = os.environ.pop(server.HTTP_TOKEN_ENV, None)
    server.mcp = RecordingMCPServer()
    sys.argv = ["codecalc", "serve-http", "--host", "0.0.0.0", "--port", "8123"]  # noqa: S104 -- the refused bind IS the subject
    try:
        raised = None
        try:
            server.main()
        except SystemExit as exc:
            raised = exc.code
    finally:
        sys.argv = old_argv
        server.mcp = old_mcp
        if old_token is not None:
            os.environ[server.HTTP_TOKEN_ENV] = old_token
    check("non-loopback bind without a token refuses to start",
          raised not in (None, 0))
    check("the refused server never ran", calls == [])


def test_serve_http_allows_non_loopback_with_a_token_and_loopback_range_without() -> None:
    calls: list[dict] = []

    class RecordingMCPServer:
        def run(self, **kwargs) -> None:
            calls.append(kwargs)

    old_mcp, old_argv = server.mcp, sys.argv
    server.mcp = RecordingMCPServer()
    try:
        os.environ[server.HTTP_TOKEN_ENV] = "test-token-value"
        sys.argv = ["codecalc", "serve-http", "--host", "0.0.0.0", "--port", "8123"]  # noqa: S104 -- the refused bind IS the subject
        server.main()
        check("non-loopback bind with a token starts", len(calls) == 1)
    finally:
        sys.argv = old_argv
        server.mcp = old_mcp
        os.environ.pop(server.HTTP_TOKEN_ENV, None)
    # 127.0.0.2 is loopback (the whole 127/8 block is), so the earlier test in
    # this file must keep passing without a token — a string comparison against
    # "127.0.0.1" would have broken it. This is asserted there, not here.


def test_http_auth_verifier_accepts_only_the_exact_token() -> None:
    """The static verifier is OUR code (the SDK's bearer middleware is not):
    wrong token -> None, right token -> an AccessToken carrying the scope."""
    os.environ[server.HTTP_TOKEN_ENV] = "sekrit"
    try:
        wired = server._http_auth()
        check("auth wiring present when the token is set",
              set(wired) == {"token_verifier", "auth"})
        verifier = wired["token_verifier"]
        good = asyncio.run(verifier.verify_token("sekrit"))
        bad = asyncio.run(verifier.verify_token("not-it"))
        prefix = asyncio.run(verifier.verify_token("sekrit "))
        check("the exact token verifies", good is not None and "codecalc" in good.scopes)
        check("a wrong token is rejected", bad is None)
        check("a near-miss token is rejected", prefix is None)
    finally:
        os.environ.pop(server.HTTP_TOKEN_ENV, None)
    check("no token means no auth wiring", server._http_auth() == {})


def test_http_auth_is_wired_into_the_server_at_import_when_the_token_is_set() -> None:
    """The verifier only protects anything if the CONSTRUCTED server carries
    it. A subprocess import with the env set is the only honest probe: this
    process's `server.mcp` was already built without one."""
    proc = subprocess.run(
        [sys.executable, "-c",
         ("import codecalc.server as s, sys; "
          "sys.exit(0 if s.mcp._token_verifier is not None else 3)")],
        env={**os.environ, server.HTTP_TOKEN_ENV: "probe-token"},
        capture_output=True, timeout=120,
    )
    check("a token in the environment wires the verifier into the server",
          proc.returncode == 0)


# ── run_submit / run_inspect / run_cancel ───────────────────────────────────

class _FakeRunProvider(providers.LocalExecutionProvider):
    """A provider that finishes fast and deterministically, so run_submit/
    run_inspect tests do not depend on the real sandbox or on timing."""

    provider_id = "fake-run"

    def describe(self) -> dict:
        result = super().describe()
        result["provider_id"] = self.provider_id
        return result

    def execute(self, spec: providers.ComputationSpec) -> dict:
        return contract.stamp({
            "ok": True, "verdict": "OK", "stdout": spec.code,
            "stderr": "", "exit_code": 0, "unenforced": [],
        })


class _FakeCancellableProvider(_FakeRunProvider):
    """Like _FakeRunProvider, but blocks until cancelled and DOES advertise
    `cancel`/`cleanup` — the branch a provider like RemoteStrictExecution-
    Provider takes, as opposed to the built-in `local` provider."""

    provider_id = "fake-cancellable"

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.cancelled: list[str] = []

    def describe(self) -> dict:
        result = super().describe()
        result["capabilities"]["cancel"] = True
        result["capabilities"]["cleanup"] = True
        return result

    def execute(self, spec: providers.ComputationSpec) -> dict:
        self.entered.set()
        self.release.wait(5)
        return contract.stamp({
            "ok": True, "verdict": "OK", "stdout": spec.code,
            "stderr": "", "exit_code": 0, "unenforced": [],
        })

    def cancel(self, run_id: str) -> None:
        self.cancelled.append(run_id)
        self.release.set()

    def cleanup(self, run_id: str) -> None:
        pass


def _run_registry(*provs) -> providers.ProviderRegistry:
    registry = providers.ProviderRegistry(default_provider_id=provs[0].provider_id)
    for p in provs:
        registry.register(p)
    return registry


def test_run_submit_returns_a_run_id_immediately_and_run_inspect_polls_to_terminal() -> None:
    registry = _run_registry(_FakeRunProvider())
    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
        try:
            submitted = server.run_submit("python3", "collected-output")
            check("run_submit succeeds and returns a run_id",
                  submitted.get("ok") is True and bool(submitted.get("run_id")))
            check("run_submit reports the selected provider and a running state",
                  submitted.get("provider_id") == "fake-run" and submitted.get("state") == "running")
            run_id = submitted.get("run_id", "")

            terminal = None
            for _ in range(100):
                inspected = server.run_inspect(run_id)
                if inspected.get("state") in {"finished", "cleaned"}:
                    terminal = inspected
                    break
                time.sleep(0.02)
            check("run_inspect eventually reaches a terminal state", terminal is not None)
            if terminal is not None:
                check("a terminal run_inspect carries the execute_code result shape",
                      terminal.get("stdout") == "collected-output"
                      and terminal.get("verdict") == "OK"
                      and terminal.get("ok") is True)
                check("a terminal run_inspect still carries its own run_id",
                      terminal.get("run_id") == run_id)
                again = server.run_inspect(run_id)
                check("a finished run stays inspectable on a second read (retention)",
                      again.get("stdout") == "collected-output")
        finally:
            server._run_supervisor = old


def test_run_inspect_reports_a_validation_error_for_an_unknown_run_id() -> None:
    registry = _run_registry(_FakeRunProvider())
    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-unknown-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
        try:
            result = server.run_inspect("does-not-exist")
            check("unknown run_id is a validation error, not a crash",
                  result.get("ok") is False and result.get("code") == "validation")
            check("unknown run_id names the provider_error",
                  result.get("provider_error") == "unknown_run")
        finally:
            server._run_supervisor = old


def test_run_cancel_is_idempotent_on_an_already_terminal_run() -> None:
    registry = _run_registry(_FakeRunProvider())
    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-cancel-terminal-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
        try:
            submitted = server.run_submit("python3", "x")
            run_id = submitted["run_id"]
            for _ in range(100):
                if server.run_inspect(run_id).get("state") == "finished":
                    break
                time.sleep(0.02)
            result = server.run_cancel(run_id)
            check("cancelling an already-finished run is a no-op, not an error",
                  result.get("ok") is True and result.get("cancelled") is False)
        finally:
            server._run_supervisor = old


class _FakeUncancellableRunningProvider(_FakeRunProvider):
    """Like _FakeRunProvider, but blocks until released — so a cancel races a
    REAL running state, not a terminal one — while still not advertising
    `cancel` (LocalExecutionProvider's own shape)."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def execute(self, spec: providers.ComputationSpec) -> dict:
        self.entered.set()
        self.release.wait(5)
        return super().execute(spec)


def test_run_cancel_honestly_reports_a_provider_that_cannot_cancel() -> None:
    """The built-in `local` provider (LocalExecutionProvider) does not
    advertise `cancel` and its cancel() raises UnsupportedCapability. This
    must not escape run_cancel as an unhandled exception, and must not be
    reported as a fake success either — see run_cancel's own docstring."""
    provider = _FakeUncancellableRunningProvider()
    registry = _run_registry(provider)
    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-uncancellable-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
        try:
            submitted = server.run_submit("python3", "x", timeout=5)
            run_id = submitted["run_id"]
            provider.entered.wait(2)
            result = server.run_cancel(run_id)
            provider.release.set()
            check("cancelling an uncancellable provider is a validation error, not a crash",
                  result.get("ok") is False and result.get("code") == "validation")
            check("the error names the provider that could not cancel",
                  result.get("requested_provider") == provider.provider_id)
        finally:
            server._run_supervisor = old


def test_run_cancel_reaches_a_provider_that_supports_it() -> None:
    provider = _FakeCancellableProvider()
    registry = _run_registry(provider)
    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-cancellable-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
        try:
            submitted = server.run_submit("python3", "x", timeout=5)
            run_id = submitted["run_id"]
            provider.entered.wait(2)
            result = server.run_cancel(run_id)
            check("a provider that supports cancel reports cancelled=True",
                  result.get("ok") is True and result.get("cancelled") is True)
            check("the cancel reaches the owning provider",
                  provider.cancelled == [run_id])
        finally:
            server._run_supervisor = old


def test_run_tools_return_an_internal_error_when_no_supervisor_is_wired() -> None:
    old = server._run_supervisor
    server._run_supervisor = None
    try:
        submitted = server.run_submit("python3", "x")
        inspected = server.run_inspect("whatever")
        cancelled = server.run_cancel("whatever")
    finally:
        server._run_supervisor = old
    check("run_submit fails cleanly with no supervisor wired",
          submitted.get("ok") is False and submitted.get("code") == "internal")
    check("run_inspect fails cleanly with no supervisor wired",
          inspected.get("ok") is False and inspected.get("code") == "internal")
    check("run_cancel fails cleanly with no supervisor wired",
          cancelled.get("ok") is False and cancelled.get("code") == "internal")


def _real_local_registry() -> providers.ProviderRegistry:
    registry = providers.ProviderRegistry(default_provider_id="local")
    registry.register(providers.LocalExecutionProvider())
    return registry


def test_run_cancel_on_the_real_local_provider_does_not_strand_the_result() -> None:
    """fix round, review Critical #1 — the reviewer's own repro,
    against the ACTUAL LocalExecutionProvider (not a stand-in): submit ->
    run_cancel (gets the honest unsupported error) -> the run completes on
    its own -> run_inspect must reach a terminal state and return the FULL
    result, not poll "cancelling" forever. Reviewer's own observation was
    10 polls over 5s all reporting state=cancelling while
    _run_supervisor.wait() returned the finished result immediately —
    this exercises the same sequence end to end through the MCP tools."""
    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-real-local-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(
            _real_local_registry(), state_dir=Path(root)
        )
        try:
            submitted = server.run_submit("python3", "print('still here')", timeout=10)
            check("submission on the real local provider succeeds",
                  submitted.get("ok") is True)
            run_id = submitted.get("run_id", "")

            cancelled = server.run_cancel(run_id)
            check("run_cancel on the real local provider reports the honest "
                  "unsupported error",
                  cancelled.get("ok") is False
                  and cancelled.get("code") == "validation"
                  and cancelled.get("provider_error") == "unsupported_capability")

            terminal = None
            for _ in range(200):
                inspected = server.run_inspect(run_id)
                if inspected.get("state") in {"finished", "cleaned"}:
                    terminal = inspected
                    break
                time.sleep(0.02)
            check("run_inspect reaches a terminal state after a failed cancel "
                  "(not stranded at 'cancelling' forever)", terminal is not None)
            if terminal is not None:
                check("the terminal result is the run's real output, not stranded",
                      terminal.get("stdout", "").strip() == "still here"
                      and terminal.get("ok") is True)
        finally:
            server._run_supervisor = old


def test_run_inspect_terminal_result_has_the_same_keys_as_execute_code() -> None:
    """fix round, review Important #2: run_submit bypasses
    ExecutionService.execute() — the only OTHER place the `provider`
    receipt was attached — so a terminal run_inspect result was missing it
    entirely. This is the gate that keeps the two surfaces from drifting
    apart again: same provider (the real local one, so both sides go
    through the identical executor.execute() call), same code, key sets
    compared modulo the documented run_* allowlist."""
    exec_result = server.execute_code("python3", "print('parity')")

    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-parity-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(
            _real_local_registry(), state_dir=Path(root)
        )
        try:
            submitted = server.run_submit("python3", "print('parity')")
            run_id = submitted.get("run_id", "")
            terminal = None
            for _ in range(200):
                inspected = server.run_inspect(run_id)
                if inspected.get("state") in {"finished", "cleaned"}:
                    terminal = inspected
                    break
                time.sleep(0.02)
            check("run_inspect reaches a terminal state for the parity check",
                  terminal is not None)
            if terminal is None:
                return
            missing = set(exec_result) - set(terminal)
            extra = set(terminal) - set(exec_result) - server._RUN_EXTRA_KEYS
            check("run_inspect terminal result carries every execute_code key",
                  not missing)
            check("run_inspect's only extra keys are the documented run_* allowlist",
                  not extra)
            check("run_inspect terminal result carries the provider receipt",
                  isinstance(terminal.get("provider"), dict)
                  and terminal["provider"].get("provider_id") == "local"
                  and "limits" in terminal["provider"])
        finally:
            server._run_supervisor = old


def test_max_output_kb_cannot_push_a_result_past_its_advertised_cap() -> None:
    """A caller-supplied `max_output_kb` used to reach the executor
    unclamped: nothing in executor.py or providers.py bounds this parameter
    on its own, so raising it silently pushed execute_code's real output
    past the `anthropic/maxResultSizeChars` it advertises in `_meta`
    (499_520 = 2 * 240 KiB + 8_000) — disclosed as a caveat in the
    docstring instead of enforced. `server._MAX_OUTPUT_KB_CEILING` (240 KiB
    combined, the largest ceiling that keeps the hint under Claude Code's
    documented 500,000-char maximum) now clamps it at the MCP boundary on
    every tool that accepts it, including run_submit (whose value is what a
    terminal run_inspect eventually reports, and run_inspect now carries the
    same `_meta` execute_code does)."""
    huge_kb = 10_000  # far past the 240 KiB ceiling the advertised hint assumes
    big_output_code = "print('x' * (2 * 1024 * 1024))"  # 2 MiB, well over any cap here

    ceiling_bytes = server._MAX_OUTPUT_KB_CEILING * 1024

    exec_result = server.execute_code("python3", big_output_code, provider="local",
                                      max_output_kb=huge_kb)
    check(f"execute_code's real stdout ({len(exec_result.get('stdout', ''))} B) stays "
          f"within the ceiling despite a huge max_output_kb",
          len(exec_result.get("stdout", "")) <= ceiling_bytes + 64)
    check(f"execute_code's receipt reports the CLAMPED value "
          f"({exec_result['provider']['limits']['requested'].get('max_output_kb')}), "
          f"not the caller's raw one ({huge_kb})",
          exec_result["provider"]["limits"]["requested"]["max_output_kb"]
          == server._MAX_OUTPUT_KB_CEILING)

    stream_result = asyncio.run(server.execute_code_stream(
        "python3", big_output_code, max_output_kb=huge_kb))
    check(f"execute_code_stream applies the same clamp "
          f"({len(stream_result.get('stdout', ''))} B)",
          len(stream_result.get("stdout", "")) <= ceiling_bytes + 64)

    old = server._run_supervisor
    with run_state_dir("codecalc-run-output-cap-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(
            _real_local_registry(), state_dir=Path(root)
        )
        try:
            submitted = server.run_submit("python3", big_output_code, max_output_kb=huge_kb)
            run_id = submitted.get("run_id", "")
            terminal = None
            for _ in range(200):
                inspected = server.run_inspect(run_id)
                if inspected.get("state") in {"finished", "cleaned"}:
                    terminal = inspected
                    break
                time.sleep(0.02)
            check("run_inspect reaches a terminal state", terminal is not None)
            if terminal is not None:
                check(f"run_inspect's real stdout ({len(terminal.get('stdout', ''))} B) "
                      f"also stays within the ceiling",
                      len(terminal.get("stdout", "")) <= ceiling_bytes + 64)
        finally:
            server._run_supervisor = old

    check("lowering max_output_kb below the ceiling is still honoured exactly",
          server.execute_code("python3", "print('x'*100)", provider="local",
                              max_output_kb=1)["provider"]["limits"]["requested"]
          ["max_output_kb"] == 1)


def test_first_terminal_run_inspect_reports_cleaned_state_accurately() -> None:
    """F9 (cross-vendor): run_inspect captured `status` BEFORE calling cleanup()
    and returned that, so the FIRST terminal read reported cleaned=false and the
    NEXT reported cleaned=true — a spurious state change for a caller polling to
    completion. Refreshing status AFTER cleanup makes the first read accurate."""
    registry = _run_registry(_FakeRunProvider())
    old = server._run_supervisor
    with run_state_dir("codecalc-run-f9-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(registry, state_dir=Path(root))
        try:
            submitted = server.run_submit("python3", "x")
            run_id = submitted["run_id"]
            first_terminal = None
            for _ in range(200):
                inspected = server.run_inspect(run_id)
                if inspected.get("state") in {"finished", "cleaned", "recovered"}:
                    first_terminal = inspected
                    break
                time.sleep(0.02)
            check("run_inspect reaches a terminal state", first_terminal is not None)
            if first_terminal is not None:
                check("the FIRST terminal read already reports cleaned=True "
                      "(no stale pre-cleanup state)",
                      first_terminal.get("cleaned") is True,
                      )
                check("...and its state reflects the completed cleanup",
                      first_terminal.get("state") == "cleaned")
                nxt = server.run_inspect(run_id)
                check("a second terminal read agrees with the first (no state flip)",
                      nxt.get("cleaned") == first_terminal.get("cleaned")
                      and nxt.get("state") == first_terminal.get("state"))
        finally:
            server._run_supervisor = old


def test_run_submit_admission_cap_returns_resource_exhausted() -> None:
    """fix round, review Important #3a: run_submit must refuse past
    CODECALC_MAX_ACTIVE_RUNS with a stable, tested error rather than
    growing the run table without bound."""
    provider = _FakeUncancellableRunningProvider()
    registry = _run_registry(provider)
    old = server._run_supervisor
    with run_state_dir("codecalc-run-tools-cap-") as root:
        server._run_supervisor = run_supervisor.RunSupervisor(
            registry, state_dir=Path(root), max_active_runs=1,
        )
        try:
            first = server.run_submit("python3", "x", timeout=5)
            check("the first submission, under the cap, succeeds",
                  first.get("ok") is True)
            provider.entered.wait(2)

            second = server.run_submit("python3", "y", timeout=5)
            check("a submission past the cap is a resource_exhausted error",
                  second.get("ok") is False
                  and second.get("code") == "resource_exhausted")
            check("the error reports the active count and the configured limit",
                  second.get("active_runs") == 1 and second.get("limit") == 1)

            provider.release.set()
            freed = None
            for _ in range(200):
                if server.run_inspect(first["run_id"]).get("state") in {"finished", "cleaned"}:
                    freed = True
                    break
                time.sleep(0.02)
            check("the first run reaches terminal so capacity frees up",
                  freed is True)

            third = server.run_submit("python3", "z", timeout=5)
            check("a submission after capacity frees up succeeds",
                  third.get("ok") is True)
        finally:
            server._run_supervisor = old


# ── session output spills to a workspace artifact ──────────────────────────

def _spill_read(session_id: str, spill_uri: str) -> bytes:
    rel = spill_uri.split("/files/", 1)[1]
    data, _mime = sessions.resource_read(session_id, rel)
    return data


def test_session_output_spills_past_the_default_cap_instead_of_dropping_it() -> None:
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-spill-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = sessions.start("bash")["session_id"]
            # 100000 bytes of 'A', produced by a portable `python3` program.
            # This runs identically on every fallback OS: Windows git-bash
            # cannot produce a binary stream through `head -c /dev/zero | tr`
            # (it emits nothing), so the old bash producer spilled on
            # Linux/macOS but not on the Windows CI runner.
            code = 'import sys; sys.stdout.write("A" * 100000)'
            result = sessions.execute(session_id, code, language="python3")
            full = b"A" * 100_000

            check("oversized session output is reported truncated",
                  result.get("output_truncated") is True)
            marker = "\n…[truncated]"
            check("the inline stdout stays at the default cap plus the truncation marker",
                  len(result["stdout"]) == executor.MAX_OUTPUT_BYTES + len(marker))
            check("the inline stdout is a real PREFIX of the full output",
                  full.decode().startswith(result["stdout"][:-len(marker)]))
            spill_uri = result.get("stdout_spill")
            check("a spill resource URI is returned",
                  isinstance(spill_uri, str)
                  and spill_uri.startswith(f"codecalc://session/{session_id}/files/"))
            data = _spill_read(session_id, spill_uri) if spill_uri else None
            check("the spill file is byte-identical to the FULL output", data == full)

            below = sessions.execute(
                session_id, 'print("below-threshold")', language="python3")
            check("output at/under the cap is never spilled",
                  below.get("output_truncated") is False and "stdout_spill" not in below)

            explicit = sessions.execute(session_id, code, language="python3", max_output_kb=1)
            # <= 1024 + a short truncation-marker allowance — the exact
            # marker text is a per-backend detail (executor.py appends
            # "…[truncated]"; the Rust binary appends "...[truncated]", two
            # bytes longer) and is not what this assertion is about.
            check("an EXPLICIT max_output_kb caps output literally, with no spill",
                  "stdout_spill" not in explicit
                  and len(explicit["stdout"]) <= 1024 + 20)
        finally:
            sessions.SESSION_ROOT = old_root


def test_session_output_spill_is_faithful_to_the_pipelines_str_representation() -> None:
    """NOT "binary-safe" (fix round, review Important #4):
    codecalc's WHOLE pipeline already decodes stdout/stderr with
    errors="replace" before spill_if_truncated's code ever sees a `str` —
    both backends do this (executor.py's `_capped_streams`, the Rust binary's own
    JSON encoding), for every result, spill or not. So genuinely invalid
    UTF-8 is already lossy SYSTEM-WIDE, upstream of this feature entirely,
    and claiming the spill itself is "binary-safe" overstates what it can
    promise. What IS true, and asserted here explicitly in both directions:

      - a NUL byte (U+0000) IS valid UTF-8, so it round-trips byte-identical
        (this was the ONLY case the old, misleadingly-named version of this
        test checked — passing it proved NUL-safety, not binary safety);
      - a genuinely invalid byte (a lone 0xFF, not valid UTF-8 on its own)
        is NOT preserved — it comes back as U+FFFD, the same replacement
        character every other codecalc result already shows for it, not
        the original byte. Checked for loosely (replacement present,
        original byte absent) rather than an exact byte-for-byte match,
        because the exact BYTE COUNT `errors="replace"` produces for one
        invalid input byte is a decoder implementation detail that has
        already been seen to differ between the Rust and Python backends
        for TRUNCATION MARKER text in this same file — asserting an exact
        sequence here would pin that same kind of backend detail rather
        than the actual claim under test.
    """
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-spill-fidelity-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = sessions.start("bash")["session_id"]

            nul_code = (
                "import sys; "
                'sys.stdout.buffer.write(b"B" * 70000 + b"\\x00" + b"C" * 10)'
            )
            nul_result = sessions.execute(session_id, nul_code, language="python3")
            nul_spill = nul_result.get("stdout_spill")
            check("a NUL byte still triggers a spill", isinstance(nul_spill, str))
            if nul_spill:
                data = _spill_read(session_id, nul_spill)
                expected = b"B" * 70_000 + b"\x00" + b"C" * 10
                check("a NUL byte (valid UTF-8) round-trips byte-identical",
                      data == expected)

            invalid_code = (
                "import sys; "
                'sys.stdout.buffer.write(b"B" * 70000 + b"\\xff" + b"C" * 10)'
            )
            invalid_result = sessions.execute(session_id, invalid_code, language="python3")
            invalid_spill = invalid_result.get("stdout_spill")
            check("invalid UTF-8 still triggers a spill (the stream is still oversized)",
                  isinstance(invalid_spill, str))
            if invalid_spill:
                data = _spill_read(session_id, invalid_spill)
                check("invalid UTF-8 is replaced with U+FFFD in the spill, matching "
                      "the pipeline's own str representation",
                      "�".encode() in data)
                check("the original 0xFF byte is genuinely gone — lossy upstream "
                      "of the spill, not something this feature can recover",
                      b"\xff" not in data)
                check("the surrounding bytes on both sides are otherwise intact",
                      data.startswith(b"B" * 70_000) and data.endswith(b"C" * 10))
        finally:
            sessions.SESSION_ROOT = old_root


def test_session_run_also_spills_oversized_output() -> None:
    """execution_service.SessionService.run_file() (the session_run MCP tool)
    calls executor.execute() directly rather than through sessions.execute(),
    so it needs its own wiring — this is that wiring's test."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-spill-run-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            service = execution_service.SessionService()
            session_id = service.start("bash")["session_id"]
            service.write_file(
                session_id, "main.py",
                'import sys; sys.stdout.write("A" * 100000)',
            )
            result = service.run_file(session_id, "main.py", timeout=10)
            spill_uri = result.get("stdout_spill")
            check("session_run spills oversized output the same way execute_code does",
                  result.get("output_truncated") is True and isinstance(spill_uri, str))
            # `.get()` above rather than a bare `result["stdout_spill"]`: a
            # missing spill is a clean assertion FAIL, never a KeyError that
            # crashes the rest of this script-style suite.
            data = _spill_read(session_id, spill_uri) if isinstance(spill_uri, str) else None
            check("session_run's spill is byte-identical to the full output",
                  data == b"A" * 100_000)
        finally:
            sessions.SESSION_ROOT = old_root


def test_a_spill_the_server_writes_is_always_readable_back() -> None:
    """The capture cap and the resource READ cap have to agree, or the
    feature writes files nobody can fetch.

    Measured before the fix: the capture ceiling is SPILL_CAPTURE_KB (4 MiB)
    of RAW stream bytes, but what gets WRITTEN is the errors="replace"
    RE-ENCODING of an already-decoded str, where one invalid input byte
    becomes a 3-byte U+FFFD. 1.5 MB of 0xFF therefore captured fine and
    spilled 4.5 MB — past `resource_read`'s 4 MiB cap, which refuses
    outright (returns None, not a short read). The spill existed, the
    result advertised its URI, and every fetch of it failed. This asserts
    the invariant directly rather than the arithmetic: whatever the server
    writes, the resource route hands back in full.
    """
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-spill-readback-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = sessions.start("bash")["session_id"]
            # Enough 0xFF (valid bytes, invalid UTF-8 everywhere) that the
            # errors="replace" RE-ENCODING — 3 bytes per U+FFFD — overflows the
            # resource read cap and forces the write-side trim this test is
            # about. The count is COMPUTED from the constant, not hardcoded:
            # half a cap of raw 0xFF re-encodes to 1.5x the cap, comfortably
            # over. Produced by a portable `python3` program so the overflow
            # is reproduced on every fallback OS including Windows (the bash
            # `head -c /dev/zero | tr` form emits nothing under git-bash, which
            # is why this probe used to be dead on the Windows CI runner).
            n_bytes = sessions.RESOURCE_MAX_BYTES // 2
            code = f'import sys; sys.stdout.buffer.write(b"\\xff" * {n_bytes})'
            result = sessions.execute(session_id, code, language="python3")
            spill_uri = result.get("stdout_spill")
            check("U+FFFD-expanding output still spills", isinstance(spill_uri, str))
            if not isinstance(spill_uri, str):
                return
            rel = spill_uri.split("/files/", 1)[1]
            on_disk = (sessions._session_dir(session_id) / rel).stat().st_size
            check(f"the spill written ({on_disk} B) is never larger than the "
                  f"resource read cap ({sessions.RESOURCE_MAX_BYTES} B)",
                  on_disk <= sessions.RESOURCE_MAX_BYTES)
            fetched = sessions.resource_read(session_id, rel)
            check("the spill resource can actually be read back", fetched is not None)
            if fetched is not None:
                check("and comes back whole, not silently short",
                      len(fetched[0]) == on_disk)
            check("a spill trimmed to the read cap says so rather than reading complete",
                  result.get("stdout_spill_capped") is True)

            # And the ordinary case is untouched: an under-cap spill is not
            # marked capped, or the flag above would mean nothing.
            small = sessions.execute(
                session_id, 'import sys; sys.stdout.write("A" * 100000)',
                language="python3")
            check("a spill that fits is not flagged as capped",
                  "stdout_spill_capped" not in small)
        finally:
            sessions.SESSION_ROOT = old_root


def test_spill_files_are_retained_up_to_a_bounded_count() -> None:
    old_root = sessions.SESSION_ROOT
    old_retention = sessions._SPILL_RETENTION
    sessions._SPILL_RETENTION = 3
    with tempfile.TemporaryDirectory(prefix="codecalc-spill-retention-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = sessions.start("bash")["session_id"]
            # Portable python3 producer (see the spill tests above): a bash
            # `head -c /dev/zero | tr` pipeline produces no spill under Windows
            # git-bash, which would leave `spill_dir` empty and satisfy
            # "<= retention" vacuously without ever exercising the prune.
            code = 'import sys; sys.stdout.write("A" * 100000)'
            for _ in range(6):
                sessions.execute(session_id, code, language="python3")
            spill_dir = sessions._session_dir(session_id) / sessions._SPILL_DIRNAME
            remaining = list(spill_dir.glob("*.bin"))
            check("spill retention prunes to the bounded count",
                  len(remaining) <= sessions._SPILL_RETENTION)
        finally:
            sessions.SESSION_ROOT = old_root
            sessions._SPILL_RETENTION = old_retention


def test_session_artifacts_excludes_the_spill_directory() -> None:
    """A run whose output spills wrote its own `.codecalc-spill/*.bin` file
    into the workspace — before the fix, `_artifact_entries` did not exclude
    it, so it showed up as a brand-new "artifact" in `artifacts_created`
    (always degraded to a ResourceLink, since a spill can be arbitrarily
    large), duplicating what `stdout_spill` already reports. The spill stays
    fetchable through `session_read_file`/`resource_read` either way — only
    the artifact LISTING/classification is what must not double-count it."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-spill-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = sessions.start("bash")["session_id"]
            code = 'import sys; sys.stdout.write("A" * 100000)'
            result = sessions.execute(session_id, code, language="python3")
            spill_uri = result.get("stdout_spill")
            created = result.get("artifacts_created") or []
            listed = {e["path"] for e in sessions.artifacts(session_id)["artifacts"]}
            fetched = (
                sessions.resource_read(session_id, spill_uri.split("/files/", 1)[1])
                if isinstance(spill_uri, str) else None
            )
        finally:
            sessions.SESSION_ROOT = old_root

    check("the run actually spilled", isinstance(spill_uri, str))
    check("stdout_spill still points at a real, readable file",
          fetched is not None)
    check("artifacts_created does not name anything under .codecalc-spill/",
          not any(a["path"].startswith(sessions._SPILL_DIRNAME + "/") for a in created))
    check("session_artifacts does not list anything under .codecalc-spill/ either",
          not any(p.startswith(sessions._SPILL_DIRNAME + "/") for p in listed))


# ── session_run / execute_code(session_id=...) inline artifacts ───────────

def test_session_run_inlines_oversized_artifact_as_a_link_not_an_image() -> None:
    """An artifact past session_run's inline-image ceiling (1 MiB raw) comes
    back as a ResourceLink — size and mime still reported, but no bytes
    attached — rather than an ImageContent block or silent omission."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-link-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = server.session_start("python3")["session_id"]
            sessions.write_file(
                session_id, "big.py",
                "with open('big.png', 'wb') as f:\n"
                "    f.write(b'\\x89PNG\\r\\n\\x1a\\n' + b'0' * (2 * 1024 * 1024))\n",
            )
            result = server.session_run(session_id, "big.py")
            check("an oversize artifact still returns the list-with-blocks shape",
                  isinstance(result, list))
            blocks = result if isinstance(result, list) else []
            check("no ImageContent for a 2 MiB PNG",
                  not any(isinstance(b, ImageContent) for b in blocks))
            links = [b for b in blocks if isinstance(b, ResourceLink)]
            check("a ResourceLink stands in, with the real size",
                  len(links) == 1 and links[0].size == 2 * 1024 * 1024 + 8)
        finally:
            server.session_stop(session_id)
            sessions.SESSION_ROOT = old_root


def test_session_run_charges_the_inline_budget_in_encoded_wire_bytes() -> None:
    """`ImageContent` carries base64 on the wire — ~4/3 an image's raw size —
    so the 4 MiB inline budget must be charged (and checked, before a file is
    even read) against the ENCODED size, not the raw one. Four PNG files at
    exactly the 1 MiB per-image raw ceiling sum to exactly 4 MiB raw (at the
    budget) but ~5.33 MiB once base64-encoded: with a raw-bytes budget all
    four would have inlined, actually attaching ~5.33 MiB against a 4 MiB
    promise; with the encoded-bytes budget only the first two fit, and the
    rest degrade to ResourceLinks."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-wire-budget-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = server.session_start("python3")["session_id"]
            header = repr(b"\x89PNG\r\n\x1a\n")
            raw_size = 1024 * 1024  # exactly _MAX_INLINE_IMAGE_BYTES
            filler = raw_size - len(b"\x89PNG\r\n\x1a\n")
            code = "\n".join(
                f"open('img{i}.png', 'wb').write({header} + b'0' * {filler})"
                for i in range(4)
            ) + "\n"
            check("four 1 MiB images sum to exactly the 4 MiB reply budget, in raw bytes",
                  4 * raw_size == 4 * 1024 * 1024)
            sessions.write_file(session_id, "make_images.py", code)
            result = server.session_run(session_id, "make_images.py")
            check("four artifacts still return the list-with-blocks shape",
                  isinstance(result, list))
            blocks = result if isinstance(result, list) else []
            images = [b for b in blocks if isinstance(b, ImageContent)]
            links = [b for b in blocks if isinstance(b, ResourceLink)]
            check("not all four fit once charged in encoded bytes",
                  len(images) < 4 and len(links) >= 1)
            check("the last artifact created (img3.png, also last alphabetically) degrades to a link",
                  bool(links) and links[-1].name == "img3.png")
            encoded_total = sum(len(img.data) for img in images)
            check("the inlined images' ACTUAL wire bytes never exceed the 4 MiB budget",
                  encoded_total <= 4 * 1024 * 1024)
        finally:
            server.session_stop(session_id)
            sessions.SESSION_ROOT = old_root


def test_session_run_inlines_a_small_csv_as_an_embedded_resource() -> None:
    """A text artifact under the 64 KiB text cap comes back as an
    EmbeddedResource carrying the actual text, not a link."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-csv-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = server.session_start("python3")["session_id"]
            sessions.write_file(
                session_id, "csv.py",
                "open('out.csv', 'w', newline='').write('a,b\\n1,2\\n')\n",
            )
            result = server.session_run(session_id, "csv.py")
            check("a small CSV returns the list-with-blocks shape", isinstance(result, list))
            embeds = [b for b in result if isinstance(b, EmbeddedResource)] if isinstance(result, list) else []
            check("exactly one EmbeddedResource for the CSV", len(embeds) == 1)
            check("its text is the file's actual content",
                  bool(embeds) and embeds[0].resource.text == "a,b\n1,2\n")
            check("its mime is text/csv",
                  bool(embeds) and embeds[0].resource.mime_type == "text/csv")
        finally:
            server.session_stop(session_id)
            sessions.SESSION_ROOT = old_root


def test_session_run_caps_inline_blocks_at_eight_and_flags_truncation() -> None:
    """Nine new artifacts in one run: the 9th gets no content block, but all
    nine still appear in `artifacts_created`, and `truncated_inline` is set."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-cap-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = server.session_start("python3")["session_id"]
            code = "\n".join(f"open('f{i}.txt', 'w').write('x')" for i in range(9)) + "\n"
            sessions.write_file(session_id, "nine.py", code)
            result = server.session_run(session_id, "nine.py")
            check("nine artifacts still return the list shape", isinstance(result, list))
            check("exactly 8 artifact blocks plus the text block",
                  isinstance(result, list) and len(result) == 9)
            data = json.loads(result[0].text) if isinstance(result, list) and result else {}
            check("truncated_inline is set", data.get("truncated_inline") is True)
            check("all nine still named in artifacts_created",
                  len(data.get("artifacts_created", [])) == 9)
        finally:
            server.session_stop(session_id)
            sessions.SESSION_ROOT = old_root


def test_execute_code_compact_mode_keeps_artifacts_created() -> None:
    """execute_code(session_id=..., compact=True) still discloses new files —
    dropping it in the mode built to save tokens would be #117 again, wearing
    a different field. Unlike session_run, execute_code never builds content
    blocks, so the result stays a plain dict either way."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-compact-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = server.session_start("python3")["session_id"]
            result = server.execute_code(
                "python3", "open('a.txt', 'w').write('hi')",
                session_id=session_id, compact=True,
            )
            check("a compact result is still a plain dict", isinstance(result, dict))
            created = result.get("artifacts_created") or []
            check("compact mode keeps artifacts_created",
                  any(a.get("path") == "a.txt" for a in created))
        finally:
            server.session_stop(session_id)
            sessions.SESSION_ROOT = old_root


def test_session_run_stamps_the_wrapped_json_block_even_though_coded_cannot_see_it() -> None:
    """`_coded` (server.py's tool-registration wrapper) stamps a DICT result;
    session_run's inline-artifact reply is a LIST, so the stamp has to happen
    inside the tool before wrapping. Checked both directions: a successful
    run (contract_version) and a run that fails AFTER writing a file
    (contract_version again, plus `errors.ensure_code` actually ran), so the
    manually-stamped path is exercised for both, not just the untouched
    plain-dict path a refusal or a no-artifact run still takes.

    The failure is a plain `sys.exit(1)` — an ordinary program failure with a
    real `verdict`/`exit_code` and no `error` of its own. `errors.ensure_code`
    deliberately leaves that uncoded (see its own docstring): `code` marks a
    failed REQUEST, not a failed PROGRAM, and a `sys.exit(1)` is the program
    behaving exactly as written. That the manual call ran is what `ok`/
    `verdict` being present without a fabricated `code`/`code_inferred`
    PROVES — before that fix, this exact call site was reachable evidence of
    the bug: `ensure_code` filled every codeless failure with `internal`
    regardless of whether it reached a runtime at all."""
    old_root = sessions.SESSION_ROOT
    with tempfile.TemporaryDirectory(prefix="codecalc-artifact-stamp-") as root:
        sessions.SESSION_ROOT = Path(root)
        try:
            session_id = server.session_start("python3")["session_id"]
            sessions.write_file(session_id, "ok.py", "open('x.txt', 'w').write('x')\n")
            ok_result = server.session_run(session_id, "ok.py")
            check("a successful artifact-bearing run returns the list shape",
                  isinstance(ok_result, list))
            ok_data = json.loads(ok_result[0].text) if isinstance(ok_result, list) and ok_result else {}
            check("its JSON text block carries contract_version",
                  ok_data.get("contract_version") == contract.CONTRACT_VERSION)

            sessions.write_file(
                session_id, "fail.py",
                "open('y.txt', 'w').write('y')\nimport sys; sys.exit(1)\n",
            )
            fail_result = server.session_run(session_id, "fail.py")
            check("a FAILING artifact-bearing run also returns the list shape",
                  isinstance(fail_result, list))
            fail_data = (json.loads(fail_result[0].text)
                        if isinstance(fail_result, list) and fail_result else {})
            check("its JSON text block still carries contract_version",
                  fail_data.get("contract_version") == contract.CONTRACT_VERSION)
            check(f"ok is false, verdict names the ordinary failure "
                  f"-> ok={fail_data.get('ok')} verdict={fail_data.get('verdict')!r}",
                  fail_data.get("ok") is False and fail_data.get("verdict") == "RTE")
            check("...and NO fabricated code — a real verdict with no `error` "
                  f"is a failed PROGRAM, not a failed REQUEST "
                  f"-> code={fail_data.get('code')!r} code_inferred={fail_data.get('code_inferred')!r}",
                  "code" not in fail_data and "code_inferred" not in fail_data)
        finally:
            server.session_stop(session_id)
            sessions.SESSION_ROOT = old_root


if __name__ == "__main__":
    test_service_routes_a_canonical_spec_and_records_provider_identity()
    test_service_rejects_an_unknown_provider_without_falling_back()
    test_mcp_adapter_accepts_explicit_local_provider_selection()
    test_compact_results_keep_provider_identity()
    test_mcp_adapter_publishes_provider_descriptors()
    test_service_applies_policy_routing_when_selection_is_not_explicit()
    test_service_verifies_one_workload_independently_across_two_providers()
    test_service_routes_streaming_through_the_selected_provider()
    test_service_rejects_unsupported_streaming_without_fallback()
    test_service_normalizes_unsupported_synchronous_capabilities()
    test_service_receipt_reports_requested_and_provider_enforced_limits()
    test_managed_execution_preserves_a_good_result_when_cleanup_fails()
    test_receipt_names_the_request_and_the_source_by_content()
    test_receipt_is_stable_for_identical_inputs_and_moves_for_different_ones()
    test_receipt_records_the_determinism_inputs_it_can_observe()
    test_receipt_determinism_does_not_claim_a_remote_environment()
    test_receipt_carries_no_secret_and_no_machine_specific_path()
    test_every_receipt_bearing_path_carries_the_same_receipt()
    test_receipt_distinguishes_two_sessions_running_the_same_spec()
    test_compact_mode_keeps_the_actionable_half_of_the_receipt()
    test_session_service_owns_protocol_neutral_lifecycle_and_artifacts()
    test_artifact_filter_excludes_only_the_runner_scratch_subdirectory()
    test_a_real_compiled_run_on_the_rust_backend_reports_only_user_artifacts()
    test_execute_code_stream_drains_output_larger_than_the_pipe_buffer()
    test_execute_code_stream_kills_the_process_on_caller_cancellation()
    test_a_cancelled_stream_ends_what_the_program_started()
    test_a_cancelled_stream_reads_the_executor_to_its_end()
    test_session_service_reads_bounded_files_and_runs_workspace_entries()
    test_session_file_pagination_is_shared_and_cursor_based()
    test_mcp_session_adapters_delegate_to_the_shared_service()
    test_mcp_read_adapter_alone_converts_neutral_bytes_to_image_content()
    test_mcp_execute_adapter_routes_session_execution_through_the_service()
    test_mcp_session_execution_rejects_a_nonlocal_provider()
    test_mcp_stream_adapter_compiles_spec_and_delegates_progress()
    test_main_runs_the_same_server_over_explicit_streamable_http()
    test_serve_http_refuses_a_non_loopback_bind_without_a_token()
    test_serve_http_allows_non_loopback_with_a_token_and_loopback_range_without()
    test_http_auth_verifier_accepts_only_the_exact_token()
    test_http_auth_is_wired_into_the_server_at_import_when_the_token_is_set()
    test_run_submit_returns_a_run_id_immediately_and_run_inspect_polls_to_terminal()
    test_run_inspect_reports_a_validation_error_for_an_unknown_run_id()
    test_run_cancel_is_idempotent_on_an_already_terminal_run()
    test_run_cancel_honestly_reports_a_provider_that_cannot_cancel()
    test_run_cancel_reaches_a_provider_that_supports_it()
    test_run_tools_return_an_internal_error_when_no_supervisor_is_wired()
    test_run_cancel_on_the_real_local_provider_does_not_strand_the_result()
    test_run_inspect_terminal_result_has_the_same_keys_as_execute_code()
    test_max_output_kb_cannot_push_a_result_past_its_advertised_cap()
    test_first_terminal_run_inspect_reports_cleaned_state_accurately()
    test_run_submit_admission_cap_returns_resource_exhausted()
    test_session_output_spills_past_the_default_cap_instead_of_dropping_it()
    test_session_output_spill_is_faithful_to_the_pipelines_str_representation()
    test_session_run_also_spills_oversized_output()
    test_a_spill_the_server_writes_is_always_readable_back()
    test_spill_files_are_retained_up_to_a_bounded_count()
    test_session_artifacts_excludes_the_spill_directory()
    test_session_run_inlines_oversized_artifact_as_a_link_not_an_image()
    test_session_run_charges_the_inline_budget_in_encoded_wire_bytes()
    test_session_run_inlines_a_small_csv_as_an_embedded_resource()
    test_session_run_caps_inline_blocks_at_eight_and_flags_truncation()
    test_execute_code_compact_mode_keeps_artifacts_created()
    test_session_run_stamps_the_wrapped_json_block_even_though_coded_cannot_see_it()
    sys.exit(1 if FAILS else 0)
