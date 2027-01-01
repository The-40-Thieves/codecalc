"""Protocol-neutral execution application service."""

from __future__ import annotations

import dataclasses
import tempfile

from . import (
    audit as audit_module,
)
from . import (
    capabilities,
    contract,
    errors,
    executor,
    providers,
    registry,
    sessions,
)
from . import (
    dependencies as dependencies_module,
)
from .providers import (
    ComputationSpec,
    ProviderOperationFailure,
    ProviderRegistry,
    UnknownProvider,
    UnsupportedCapability,
    attach_receipt,
    raised_result,
)
from .run_supervisor import RunStateUnavailable, RunSupervisor

#: Re-exported beside the module that now builds the receipt (moved to
#: providers.py in the fix-round merge — see attach_receipt), the
#: same way providers.py itself re-exports COMPUTATION_SPEC_VERSION from
#: spec_identity: callers already import `execution_service`, and this
#: keeps `execution_service.RECEIPT_VERSION` a stable name across the move.
RECEIPT_VERSION = providers.RECEIPT_VERSION


#: What a managed run may take in all: 900 s is a tool call's limit by default,
#: less 40 for the clean-up afterwards and 20 to spare.
_MANAGED_CALL_S = 840


def _queue_timeout(run_limit: int) -> int:
    """How long a run may wait for a free worker of the supervisor. Its own
    time, `run_limit`, counts from when it has one. No tool asks for so much
    that nothing would be left; a caller of the library gets 10 s then."""
    return max(10, _MANAGED_CALL_S - run_limit)


def resolve_and_audit_dependencies(
    audit: audit_module.AuditLog,
    language: str,
    code: str,
    dependencies: list[str] | None,
    *,
    allow_implicit_dependencies: bool = False,
    session_id: str | None = None,
) -> dependencies_module.Resolution:
    """Resolve run dependencies and audit implicit PEP 723 decisions."""
    res = dependencies_module.resolve(
        language,
        code,
        dependencies,
        allow_implicit_dependencies=allow_implicit_dependencies,
    )
    if res.error is not None:
        if res.implicit:
            audit.emit(
                audit_module.DEPENDENCY_INSTALL_IMPLICIT,
                session_id=session_id,
                decision="refused",
                language=language,
                dependency_count=res.error.get("implicit_dependency_count", 0),
            )
        return res
    if res.specs and res.implicit:
        audit.emit(
            audit_module.DEPENDENCY_INSTALL_IMPLICIT,
            session_id=session_id,
            decision="allowed",
            language=language,
            dependency_count=len(res.specs),
        )
    return res


def attach_dependency_metadata(
    result: dict,
    dep_entries: list[dict] | None,
    dep_specs: list[str],
    *,
    dep_implicit: bool,
) -> dict:
    """Attach resolved dependency entries and implicit-install warnings."""
    if dep_entries is not None:
        result["dependencies"] = dep_entries
        if dep_implicit:
            warnings = list(result.get("warnings") or [])
            warnings.append(dependencies_module.implicit_install_warning(dep_specs))
            result["warnings"] = warnings
    return result


def broker_run(spec: ComputationSpec, provider, *,
               policy: capabilities.CapabilityPolicy | None,
               audit: audit_module.AuditLog, session_id: str | None = None,
               installs: bool = False):
    """Decide, audit, and enforce capabilities for ONE run.

    Shared by `ExecutionService` (the sync execute/stream/session paths) and by
    `server.run_submit` (the background path), so a policy the sync path enforces
    cannot be bypassed by submitting the same job to the background — the CRITICAL
    fix-round bug. Returns `(run_spec, decision, rejection_or_None)`:

    - `run_spec` is the possibly-narrowed spec to actually run (a denied network
      forces `no_net` only where the provider can enforce it — see
      `capabilities.enforced_spec`); `spec` (the request as written) still names
      the receipt.
    - `decision` is threaded onto the receipt so every path surfaces the four
      capability sets identically.
    - `rejection` is a stamped `PERMISSION_DENIED` result when the broker refuses
      (escalation, or a denial that this provider cannot enforce, where the
      policy is strict or a local run could be blocked); the caller returns it
      WITHOUT starting any work. For a run with dependencies to install
      (`installs`) the second one is answered with the refusal of the install,
      the same on every host.

    When no policy is active the decision is the passthrough disclosure
    (approved == requested, `brokered: false`) and the spec is unchanged.
    """
    # Asked only where it matters: the answer can take a run of the executor.
    host_can_block = (capabilities.network_withheld(policy)
                      and executor.network_can_be_blocked())
    decision = capabilities.decide(spec, provider.describe(), policy,
                                   host_can_block=host_can_block)
    if decision.rejected:
        refusal = (dependencies_module.refusal_result(spec.no_net, policy)
                   if installs and decision.provider_error == capabilities.CAPABILITY_UNENFORCEABLE
                   else None)
        audit.emit(
            audit_module.CAPABILITY_REJECTED,
            session_id=session_id,
            decision="rejected",
            # What the caller is told, so that the log and the answer agree.
            reason=refusal["error"] if refusal else decision.reason,
            provider_id=provider.provider_id,
            provider_error=refusal["provider_error"] if refusal else decision.provider_error,
            requested=sorted(decision.requested),
            policy=decision.policy_source or None,
        )
        if refusal:
            return spec, decision, contract.stamp(refusal)
        rejection = contract.stamp(capabilities.rejection_result(
            decision, provider_id=provider.provider_id))
        return spec, decision, rejection
    # Every tool that takes a program or its stdin from a caller comes through
    # here, and the receipt hashes both as UTF-8, so this cannot wait for the run.
    refused = executor.refuse_unencodable(spec.code, spec.stdin)
    if refused is not None:
        return spec, decision, contract.stamp(refused)
    if decision.brokered:
        audit.emit(
            audit_module.CAPABILITY_DENIED if decision.denied
            else audit_module.CAPABILITY_APPROVED,
            session_id=session_id,
            decision="denied" if decision.denied else "approved",
            provider_id=provider.provider_id,
            requested=sorted(decision.requested),
            approved=sorted(decision.approved),
            denied=sorted(decision.denied),
            policy=decision.policy_source or None,
        )
    return capabilities.enforced_spec(spec, decision), decision, None


class ExecutionService:
    """Select an execution provider and preserve CodeCalc's result contract."""

    _VERIFICATION_FIELDS = ("ok", "verdict", "stdout", "stderr", "exit_code")

    def __init__(self, registry: ProviderRegistry,
                 *, supervisor: RunSupervisor | None = None,
                 audit: audit_module.AuditLog | None = None,
                 policy: capabilities.CapabilityPolicy | None = None,
                 policy_from_env: bool = True) -> None:
        self.registry = registry
        self.supervisor = supervisor
        # An explicit AuditLog wins; otherwise a no-op sink, so brokering never
        # depends on a configured audit (server.py passes the real one).
        self.audit = audit if audit is not None else audit_module.AuditLog(None)
        # capability policy. An explicit `policy` pins it (tests); else
        # it is read from CODECALC_CAPABILITY_POLICY per call unless
        # `policy_from_env=False` forces brokering fully off. Read per call, not
        # cached, so an operator's change takes effect without a restart — same
        # reasoning as packages._allowlist().
        self._explicit_policy = policy
        self._policy_from_env = policy_from_env

    def _policy(self) -> capabilities.CapabilityPolicy | None:
        if self._explicit_policy is not None:
            return self._explicit_policy
        if not self._policy_from_env:
            return None
        return capabilities.policy_from_env()

    def _broker(self, spec: ComputationSpec, provider, *,
                session_id: str | None = None, installs: bool = False):
        """Broker `spec` against the active policy. Thin wrapper over the shared
        `broker_run` so the sync service and the background `run_submit` path
        enforce identically (fix round: run_submit used to bypass this)."""
        return broker_run(spec, provider, policy=self._policy(),
                          audit=self.audit, session_id=session_id, installs=installs)

    def execute(self, spec: ComputationSpec, *, provider_id: str | None = None,
               dependencies: list[str] | None = None,
               allow_implicit_dependencies: bool = False) -> dict:
        try:
            provider = self.registry.select(provider_id, spec=spec)
        except UnknownProvider as exc:
            return contract.stamp(errors.error_result(
                errors.VALIDATION,
                str(exc),
                provider_error=exc.code,
                requested_provider=exc.provider_id,
                available_providers=list(exc.available),
            ))

        # Parse/merge a PEP 723 block (python3) with the explicit
        # `dependencies` argument BEFORE brokering — a malformed or unopted
        # implicit block is refused regardless of capability policy.
        dep_specs, dep_parse_error, dep_implicit = resolve_and_audit_dependencies(
            self.audit, spec.language, spec.code, dependencies,
            allow_implicit_dependencies=allow_implicit_dependencies,
        )
        if dep_parse_error is not None:
            return contract.stamp(dep_parse_error)

        # broker capabilities BEFORE any side effect. `run_spec` is the
        # possibly-narrowed spec that actually runs (network denied -> no_net
        # where the provider can enforce it; left as-asked and disclosed
        # as effective where it cannot); `spec` (the request as written) still
        # names the receipt, so `spec_hash`
        # and `limits.requested` describe what was asked, and the `capabilities`
        # block describes what was approved and enforced.
        run_spec, decision, rejection = self._broker(spec, provider, installs=bool(dep_specs))
        if rejection is not None:
            return rejection

        dep_entries = None
        dep_workdir: str | None = None
        dep_workdir_identity = None
        if dep_specs:
            # Dependencies install through packages.py's own confined path,
            # which only this provider uses — see the module's docstring for
            # why other providers (Piston, a remote strict backend) are not
            # wired to it rather than guessed at.
            if provider.provider_id != "local":
                return contract.stamp(errors.error_result(
                    errors.VALIDATION,
                    f"provider {provider.provider_id!r} does not support "
                    "per-run dependencies",
                    provider_error="unsupported_capability",
                    requested_provider=provider.provider_id,
                    capability="dependencies",
                ))
            # THE SECURITY PROPERTY: never fetch when the run has no network —
            # checked against the run AS ASKED (spec.no_net), not run_spec,
            # which the broker may have already narrowed for the SANDBOXED
            # step; that narrowing is irrelevant here because the install
            # never enters the sandbox at all. See dependencies.network_refused.
            policy = self._policy()
            if dependencies_module.network_refused(no_net=spec.no_net, policy=policy):
                return contract.stamp(dependencies_module.refusal_result(spec.no_net, policy))
            # Sessionless: the Rust executor normally owns and deletes its own
            # temp workdir. With dependencies to install first, THIS layer
            # pre-creates the workdir, installs into it, and passes it as
            # `--workdir` — which the executor then treats as caller-supplied
            # and never deletes (see executor.py's `_rmtree_checked` docstring)
            # — so cleanup below is this service's own responsibility.
            dep_workdir = tempfile.mkdtemp(prefix="codecalc-deps-")
            dep_workdir_identity = executor._dir_identity(dep_workdir)
            dep_entries, failure = dependencies_module.install_dependencies(
                spec.language, dep_specs, session_id=None,
                workdir=dep_workdir, audit=self.audit)
            if failure is not None:
                # Never reached the executor — no receipt, same as every other
                # pre-execution refusal above (broker rejection, unsupported
                # capability): a receipt claims "this ran", which this did not.
                executor._rmtree_checked(dep_workdir, dep_workdir_identity)
                result = attach_dependency_metadata(
                    dict(failure), dep_entries, dep_specs, dep_implicit=dep_implicit)
                return contract.stamp(result)
            run_spec = dataclasses.replace(run_spec, workdir=dep_workdir)

        try:
            try:
                if provider.describe()["capabilities"].get("managed_runs"):
                    if self.supervisor is None:
                        return contract.stamp(errors.error_result(
                            errors.INTERNAL,
                            "managed execution provider requires a run supervisor",
                            provider_error="run_supervisor_unavailable",
                            requested_provider=provider.provider_id,
                        ))
                    handle = self.supervisor.start(run_spec, provider_id=provider.provider_id,
                                                   capability_decision=decision,
                                                   receipt_spec=spec)
                    cleanup_failure = None
                    limit = run_spec.timeout + providers.MANAGED_RUN_OVERHEAD_S
                    try:
                        result = dict(self.supervisor.wait(
                            handle.run_id, timeout=limit,
                            queue_timeout=_queue_timeout(limit),
                        ))
                    finally:
                        try:
                            self.supervisor.cleanup(handle.run_id)
                            self.audit.emit(
                                audit_module.CLEANUP, run_id=handle.run_id,
                                decision="cleaned", provider_id=provider.provider_id)
                        except ProviderOperationFailure as exc:
                            cleanup_failure = exc
                            self.audit.emit(
                                audit_module.CLEANUP, run_id=handle.run_id,
                                decision="cleanup_failed", reason=str(exc),
                                provider_id=provider.provider_id)
                    if cleanup_failure is not None:
                        # F3 (cross-vendor): cleanup is best-effort and must NOT
                        # discard the collected result. Replacing a good result
                        # (stdout/verdict/receipt) with an internal error over a
                        # provider-side resource-release problem loses exactly what
                        # the caller asked for. Mirror run_inspect (server.py): keep
                        # the result and append `cleanup_error`.
                        result["cleanup_error"] = str(cleanup_failure)
                    else:
                        # One the strict service reported is settled now.
                        result.pop("cleanup_error", None)
                else:
                    result = dict(capabilities.run_decided(decision, provider.execute, run_spec))
            except UnsupportedCapability as exc:
                return contract.stamp(errors.error_result(
                    errors.VALIDATION,
                    str(exc),
                    provider_error=exc.code,
                    requested_provider=exc.provider_id,
                    capability=exc.capability,
                ))
            except RunStateUnavailable as exc:
                return contract.stamp(exc.as_result())
            except Exception as exc:
                # Without an open network to report it goes on to the caller.
                if not capabilities.network_left_open(decision):
                    raise
                return raised_result(exc, provider.provider_id, decision)
        finally:
            if dep_workdir is not None:
                executor._rmtree_checked(dep_workdir, dep_workdir_identity)
        attach_dependency_metadata(
            result, dep_entries, dep_specs, dep_implicit=dep_implicit)
        return contract.stamp(attach_receipt(spec, provider, result,
                                             capability_decision=decision))

    def execute_session(self, session_service: SessionService, session_id: str,
                        spec: ComputationSpec, *,
                        provider_id: str | None = None,
                        dependencies: list[str] | None = None,
                        allow_implicit_dependencies: bool = False) -> dict:
        """Execute a CodeCalc workspace session without changing providers."""
        # Any call is activity, also one that is refused before the worker sees it.
        sessions._reap_then_note(session_id)
        try:
            provider = self.registry.select(provider_id, spec=spec)
        except UnknownProvider as exc:
            return contract.stamp(errors.error_result(
                errors.VALIDATION,
                str(exc),
                provider_error=exc.code,
                requested_provider=exc.provider_id,
                available_providers=list(exc.available),
            ))
        if provider.provider_id != "local":
            exc = UnsupportedCapability(provider.provider_id, "sessions")
            return contract.stamp(errors.error_result(
                errors.VALIDATION,
                str(exc),
                provider_error=exc.code,
                requested_provider=exc.provider_id,
                capability=exc.capability,
            ))
        # Same parse/merge as the sessionless path, before brokering.
        dep_specs, dep_parse_error, dep_implicit = resolve_and_audit_dependencies(
            self.audit, spec.language, spec.code, dependencies,
            allow_implicit_dependencies=allow_implicit_dependencies,
            session_id=session_id,
        )
        if dep_parse_error is not None:
            return contract.stamp(dep_parse_error)
        # broker before the worker runs; a denied network forces no_net
        # on the spec. A fresh process in the workspace runs with it; a session
        # with a worker answers that it cannot, see `sessions.execute`.
        run_spec, decision, rejection = self._broker(spec, provider,
                                                     session_id=session_id,
                                                     installs=bool(dep_specs))
        if rejection is not None:
            return rejection
        dep_entries = None
        if dep_specs:
            policy = self._policy()
            if dependencies_module.network_refused(no_net=spec.no_net, policy=policy):
                return contract.stamp(dependencies_module.refusal_result(spec.no_net, policy))
            # A session's workspace is already the run's workdir — install
            # into it directly, the same target the worker/workspace process
            # already imports from (packages.install's session_id branch).
            dep_entries, failure = dependencies_module.install_dependencies(
                spec.language, dep_specs, session_id=session_id,
                workdir=None, audit=self.audit)
            if failure is not None:
                # Never reached the worker/workspace — no receipt, same
                # reasoning as the sessionless path above.
                result = attach_dependency_metadata(
                    dict(failure), dep_entries, dep_specs, dep_implicit=dep_implicit)
                return contract.stamp(result)
        result = dict(capabilities.run_decided(
            decision, session_service.execute, session_id, run_spec))
        if result.get("provider_error") == capabilities.CAPABILITY_UNENFORCEABLE:
            # A receipt says that something ran, and the worker was not asked to.
            # The worker saw the narrowed spec; the request is the one before that.
            result["requested_capabilities"] = sorted(decision.requested)
            self.audit.emit(
                audit_module.CAPABILITY_REJECTED, session_id=session_id, decision="rejected",
                reason=result["error"], provider_id=provider.provider_id,
                provider_error=result["provider_error"],
                requested=result["requested_capabilities"])
            return contract.stamp(result)
        attach_dependency_metadata(
            result, dep_entries, dep_specs, dep_implicit=dep_implicit)
        # F6 (cross-vendor): name the session in the receipt. The spec is
        # identical across sessions, so without this two sessions running the
        # same code produced byte-identical receipts despite different state.
        return contract.stamp(attach_receipt(spec, provider, result,
                                             session_id=session_id,
                                             capability_decision=decision))

    async def execute_stream(self, spec: ComputationSpec, *, provider_id: str | None = None,
                             dependencies: list[str] | None = None,
                             allow_implicit_dependencies: bool = False,
                             on_progress=None) -> dict:
        """Stream through the selected provider using protocol-neutral progress.

        `dependencies` mirrors `execute()`'s sessionless path exactly: parsed/
        merged with a PEP 723 block (python3) before brokering, refused under
        `no_net`/a deny-network or strict policy, installed into a per-run
        workdir BEFORE the provider is ever asked to stream. A refusal or
        install failure is returned directly, with `on_progress` never called
        — the tool's single reply is the stream's first and only event.
        """
        try:
            provider = self.registry.select(provider_id, spec=spec)
        except UnknownProvider as exc:
            return contract.stamp(errors.error_result(
                errors.VALIDATION,
                str(exc),
                provider_error=exc.code,
                requested_provider=exc.provider_id,
                available_providers=list(exc.available),
            ))

        # Same parse/merge as execute()'s sessionless path, before brokering.
        dep_specs, dep_parse_error, dep_implicit = resolve_and_audit_dependencies(
            self.audit, spec.language, spec.code, dependencies,
            allow_implicit_dependencies=allow_implicit_dependencies,
        )
        if dep_parse_error is not None:
            return contract.stamp(dep_parse_error)

        run_spec, decision, rejection = self._broker(spec, provider, installs=bool(dep_specs))
        if rejection is not None:
            return rejection

        dep_entries = None
        dep_workdir: str | None = None
        dep_workdir_identity = None
        if dep_specs:
            if provider.provider_id != "local":
                return contract.stamp(errors.error_result(
                    errors.VALIDATION,
                    f"provider {provider.provider_id!r} does not support "
                    "per-run dependencies",
                    provider_error="unsupported_capability",
                    requested_provider=provider.provider_id,
                    capability="dependencies",
                ))
            policy = self._policy()
            if dependencies_module.network_refused(no_net=spec.no_net, policy=policy):
                return contract.stamp(dependencies_module.refusal_result(spec.no_net, policy))
            dep_workdir = tempfile.mkdtemp(prefix="codecalc-deps-")
            dep_workdir_identity = executor._dir_identity(dep_workdir)
            dep_entries, failure = dependencies_module.install_dependencies(
                spec.language, dep_specs, session_id=None,
                workdir=dep_workdir, audit=self.audit)
            if failure is not None:
                executor._rmtree_checked(dep_workdir, dep_workdir_identity)
                result = attach_dependency_metadata(
                    dict(failure), dep_entries, dep_specs, dep_implicit=dep_implicit)
                return contract.stamp(result)
            run_spec = dataclasses.replace(run_spec, workdir=dep_workdir)

        try:
            try:
                with capabilities.decided(decision):
                    result = dict(await provider.execute_stream(run_spec, on_progress=on_progress))
            except UnsupportedCapability as exc:
                return contract.stamp(errors.error_result(
                    errors.VALIDATION,
                    str(exc),
                    provider_error=exc.code,
                    requested_provider=exc.provider_id,
                    capability=exc.capability,
                ))
            except Exception as exc:
                if not capabilities.network_left_open(decision):
                    raise
                return raised_result(exc, provider.provider_id, decision, what="stream")
        finally:
            if dep_workdir is not None:
                executor._rmtree_checked(dep_workdir, dep_workdir_identity)
        attach_dependency_metadata(
            result, dep_entries, dep_specs, dep_implicit=dep_implicit)
        return contract.stamp(attach_receipt(spec, provider, result,
                                             capability_decision=decision))

    def verify_across_providers(self, spec: ComputationSpec,
                                first_provider_id: str,
                                second_provider_id: str) -> dict:
        """Execute one canonical request twice and compare semantic outputs."""
        results = [
            self.execute(spec, provider_id=first_provider_id),
            self.execute(spec, provider_id=second_provider_id),
        ]
        comparison = {
            field: results[0].get(field) == results[1].get(field)
            for field in self._VERIFICATION_FIELDS
        }
        agreement = all(comparison.values())
        return contract.stamp({
            "ok": agreement and all(result.get("ok") is True for result in results),
            "agreement": agreement,
            "comparison": comparison,
            "results": results,
        })


class SessionService:
    """Protocol-neutral session lifecycle, workspace, and artifact service."""

    def __init__(self, *, audit: audit_module.AuditLog | None = None) -> None:
        # Same default-to-no-op shape as `ExecutionService.__init__`: an
        # explicit `audit` wins (server.py passes the real one so
        # `session_run`'s dependency installs are audited exactly like
        # `execute_code`'s); a no-op sink otherwise, so every OTHER method on
        # this class — none of which needed an audit log before — stays
        # unaffected by callers that construct `SessionService()` bare (tests
        # included).
        self.audit = audit if audit is not None else audit_module.AuditLog(None)

    def start(self, language: str = "python3") -> dict:
        return sessions.start(language)

    def execute(self, session_id: str, spec: ComputationSpec) -> dict:
        return sessions.execute(
            session_id,
            spec.code,
            language=spec.language,
            stdin=spec.stdin,
            timeout=spec.timeout,
            max_memory_mb=spec.max_memory_mb,
            max_output_kb=spec.max_output_kb,
            max_cpu=spec.max_cpu,
            no_net=spec.no_net,
        )

    def stop(self, session_id: str, *, keep_snapshots: bool = False) -> dict:
        return sessions.stop(session_id, keep_snapshots=keep_snapshots)

    def list_sessions(self) -> dict:
        return sessions.list_sessions()

    #: `action` values `session_snapshot` accepts, in the order server.py's
    #: docstring lists them. Named here, not just in the docstring, so
    #: `snapshot`'s own "unknown action" refusal can quote the exact set
    #: rather than a hand-typed copy of it that could drift.
    SNAPSHOT_ACTIONS = ("save", "restore", "list", "delete")

    def snapshot(self, session_id: str, action: str, *,
                snapshot_id: str | None = None, label: str | None = None,
                replace: bool = False) -> dict:
        """Dispatch `session_snapshot`'s four actions to `sessions.py`.

        A thin dispatcher, not a fifth session-lifecycle mechanism of its
        own: each action is one existing `sessions.snapshot_*` function, and
        this only validates the ONE thing none of them can — that
        `snapshot_id` was actually supplied for the two actions that need
        one — before handing off. `sessions.py` still validates the id's
        SHAPE itself (`_SNAPSHOT_ID_RE`), because a malformed id reaching it
        directly (a future caller of `sessions.snapshot_restore` that is not
        this method) must be refused there too, not only here.
        """
        if action == "save":
            return sessions.snapshot_save(session_id, label=label)
        if action == "restore":
            if not snapshot_id:
                return errors.error_result(
                    errors.VALIDATION, "snapshot_id is required for action='restore'")
            return sessions.snapshot_restore(session_id, snapshot_id, replace=replace)
        if action == "list":
            return sessions.snapshot_list(session_id)
        if action == "delete":
            if not snapshot_id:
                return errors.error_result(
                    errors.VALIDATION, "snapshot_id is required for action='delete'")
            return sessions.snapshot_delete(session_id, snapshot_id)
        return errors.error_result(
            errors.VALIDATION,
            f"unknown action {action!r}; expected one of {self.SNAPSHOT_ACTIONS}")

    def list_files(self, session_id: str, path: str = "", *,
                   page_size: int | None = None,
                   cursor: str | None = None) -> dict:
        result = sessions.list_files(session_id, path)
        if not result.get("ok") or page_size is None:
            return result
        if page_size < 1:
            return {"ok": False, "error": "page_size must be positive"}
        try:
            offset = int(cursor or "0")
        except ValueError:
            return {"ok": False, "error": "invalid cursor"}
        if offset < 0:
            return {"ok": False, "error": "invalid cursor"}
        page_size = min(page_size, 1000)
        files = result["files"]
        end = min(len(files), offset + page_size)
        result["files"] = files[offset:end]
        result["next_cursor"] = str(end) if end < len(files) else None
        return result

    def write_file(self, session_id: str, path: str, content: str) -> dict:
        return sessions.write_file(session_id, path, content)

    def delete_file(self, session_id: str, path: str) -> dict:
        return sessions.delete_file(session_id, path)

    def artifacts(self, session_id: str) -> dict:
        return sessions.artifacts(session_id)

    def read_file(self, session_id: str, path: str, max_bytes: int = 65536,
                  *, as_image: bool = False) -> dict:
        """Read a workspace file without exposing MCP content types."""
        if max_bytes < 0:
            return {"ok": False, "error": "max_bytes must be non-negative"}
        try:
            workdir = sessions._session_dir(session_id)
            if not workdir.is_dir():
                return {"ok": False, "error": f"unknown session '{session_id}'"}
            sessions._jail(workdir, path)
            resource = sessions.resource_read(session_id, path)
        except ValueError as exc:
            # #212: `_session_dir`/`_jail` (inside resource_read) REFUSE a
            # malformed session id or an out-of-workspace path by raising —
            # this tool-facing method returns the result contract like every
            # other branch here, never an exception.
            return sessions._guard_error(exc)
        if resource is None:
            return {"ok": False, "error": f"no such file or file too large: {path}"}
        data, mime_type = resource
        is_image = mime_type.startswith("image/")
        return {
            "ok": True,
            "path": path,
            "size": len(data),
            "content": data[:max_bytes].decode(errors="replace"),
            "content_bytes": data,
            "mime_type": mime_type if is_image else "application/octet-stream",
            "is_image": is_image or as_image,
            "truncated": len(data) > max_bytes,
            "resource": f"codecalc://session/{session_id}/files/{path}",
        }

    def run_file(self, session_id: str, entry_file: str,
                 language: str | None = None, stdin: str = "",
                 timeout: int = 30,
                 dependencies: list[str] | None = None,
                 allow_implicit_dependencies: bool = False) -> dict:
        """Run a workspace entry file as a fresh process in its session."""
        try:
            workdir = sessions._session_dir(session_id)
            if not workdir.is_dir():
                return {"ok": False, "error": f"unknown session '{session_id}'"}
            # ONE walk of `workdir` feeds quota_precheck's own two checks —
            # see `_workspace_scan`'s docstring. This is deliberately NOT
            # also shared with the `before` snapshot further down: a
            # dependency install can run between this point and that one
            # (see its own comment), so the two are not the same instant and
            # must not share one walk's result.
            #
            # refused before the entry file even runs. `entry_file`
            # is about to run as a fresh process that can write anything into
            # the workspace, same as sessions.execute()'s workspace branch —
            # see `quota_precheck`'s docstring for why re-measuring here
            # (rather than a sticky flag) is what makes "refused until freed"
            # self-healing.
            scan_pre_install = sessions._workspace_scan(workdir)
            quota_refusal = sessions.quota_precheck(session_id, scan=scan_pre_install)
            if quota_refusal is not None:
                return quota_refusal
            sessions._jail(workdir, entry_file)
            resource = sessions.resource_read(session_id, entry_file)
        except ValueError as exc:
            return sessions._guard_error(exc)  # #212, see read_file's comment above
        if resource is None:
            return {"ok": False, "error": f"no such file or file too large: {entry_file}"}
        data, _mime_type = resource
        source = data.decode(errors="replace")
        if language is None:
            extension = entry_file.rsplit(".", 1)[-1] if "." in entry_file else ""
            by_extension = {value: key for key, value in registry.EXTENSIONS.items()}
            language = by_extension.get(extension, "python3")
        # Parse/merge before running. session_run has no per-call
        # `no_net` of its own (`executor.execute` applies it where the policy
        # withholds the network), so the refusal check is
        # policy-only: `no_net=False` unconditionally, `network_refused` still
        # catches a deny-network/strict CODECALC_CAPABILITY_POLICY.
        dep_specs, dep_parse_error, dep_implicit = resolve_and_audit_dependencies(
            self.audit, language, source, dependencies,
            allow_implicit_dependencies=allow_implicit_dependencies,
            session_id=session_id,
        )
        if dep_parse_error is not None:
            return dep_parse_error
        dep_entries = None
        if dep_specs:
            policy = capabilities.policy_from_env()
            if dependencies_module.network_refused(no_net=False, policy=policy):
                refused = dependencies_module.refusal_result(False, policy)
                self.audit.emit(
                    audit_module.CAPABILITY_REJECTED, session_id=session_id, decision="rejected",
                    reason=refused["error"], provider_error=refused["provider_error"],
                    requested=refused["requested_capabilities"], policy=policy.source or None)
                return refused
            dep_entries, failure = dependencies_module.install_dependencies(
                language, dep_specs, session_id=session_id, workdir=None,
                audit=self.audit)
            if failure is not None:
                return attach_dependency_metadata(
                    dict(failure), dep_entries, dep_specs, dep_implicit=dep_implicit)
        # Taken AFTER any dependency install, immediately before the entry
        # file runs — deliberately NOT at its original position (right after
        # quota_precheck, before resource_read/dependency resolution). A
        # dependency install into this session's own workspace (uv's
        # --target dir, npm's node_modules, both managers' .cache/ trees) IS
        # a filesystem write to `workdir`, and `_classify_new_artifacts`
        # reports anything ABSENT from `before` as something the run
        # "created or modified" — so a snapshot taken before the install
        # would misreport uv/npm's own byproducts as artifacts THE PROGRAM
        # produced. Snapshotting here instead treats the just-installed tree
        # as part of the baseline, so only what the entry file itself
        # writes below is ever reported — see tests/test_dependencies.py's
        # "artifact-snapshot ordering" section, which asserts this directly
        # (an installed file does NOT appear in `artifacts_created`; a file
        # the entry file itself writes does). `quota_postcheck` below still
        # gets the same guarantee sessions.execute() promises: "before the
        # entry file runs" — the entry file has not run yet at this point
        # either way.
        #
        # `dep_specs` EMPTY (no dependencies asked for — the common call) is
        # the one case where nothing wrote to `workdir` between
        # `scan_pre_install` above and here: that scan's `entries` is
        # therefore still exactly what a fresh walk would find, so it is
        # reused instead of re-globbing a directory that provably has not
        # changed. `dep_specs` non-empty always retakes the walk (`entries`
        # left `None`, `_artifact_snapshot`'s own default), because THAT
        # case is exactly the one the paragraph above exists for.
        before = sessions._artifact_snapshot(
            workdir, entries=None if dep_specs else scan_pre_install[0])
        # captured at the larger spill ceiling and re-truncated to
        # the executor's own default cap, same as sessions.execute()'s
        # workspace branch — session_run has no caller-facing max_output_kb
        # of its own to honour instead (see sessions.SPILL_CAPTURE_KB).
        result = executor.execute(
            language,
            source,
            stdin=stdin,
            timeout=timeout,
            workdir=str(workdir),
            max_output_kb=sessions.SPILL_CAPTURE_KB,
        )
        result = sessions.spill_if_truncated(session_id, result, 0)
        result["entry_file"] = entry_file
        result["language"] = language
        attach_dependency_metadata(
            result, dep_entries, dep_specs, dep_implicit=dep_implicit)
        # point 4: the entry file just ran arbitrary code with the
        # workspace as its cwd — measure what it left behind and disclose an
        # over-quota session rather than let it grow silently forever. ONE
        # fresh post-run scan feeds quota_postcheck's size/classify/count
        # checks — see `_workspace_scan`'s docstring.
        return sessions.quota_postcheck(
            session_id, result, d=workdir, before=before,
            scan=sessions._workspace_scan(workdir))
