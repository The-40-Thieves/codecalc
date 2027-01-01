"""Versioned execution-provider boundary.

Providers receive a protocol-neutral :class:`ComputationSpec` and return the
existing execution result contract unchanged.  The interface is intentionally
capability-based: a provider must advertise optional operations, and calling
one it does not implement fails explicitly.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from . import __version__, capabilities, contract, errors, executor, spec_identity
from .provider_adapters.piston import PistonHTTPTransport
from .strict_runtime import ENFORCEMENT_CONTROLS, ISOLATION_PROFILE

PROVIDER_INTERFACE_VERSION = "1.0.0"
DEFAULT_PROVIDER_ENV = "CODECALC_EXECUTION_PROVIDER"
PISTON_URL_ENV = "CODECALC_PISTON_URL"
PISTON_AUTHORIZATION_ENV = "CODECALC_PISTON_AUTHORIZATION"
STRICT_URL_ENV = "CODECALC_STRICT_URL"
STRICT_AUTHORIZATION_ENV = "CODECALC_STRICT_AUTHORIZATION"
ProviderTransport = Callable[[str, str, dict[str, str], dict | None, int], object]
#: Re-exported beside the dataclass it versions, the same way
#: STRICT_ISOLATION_PROFILE is: callers already import `providers`.
COMPUTATION_SPEC_VERSION = spec_identity.COMPUTATION_SPEC_VERSION
STRICT_ISOLATION_PROFILE = ISOLATION_PROFILE
STRICT_CONTROLS = ENFORCEMENT_CONTROLS


def _redact_secrets(value: object, secrets: tuple[str, ...]) -> object:
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, list):
        return [_redact_secrets(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _redact_secrets(item, secrets) for key, item in value.items()}
    return value


@dataclass(frozen=True, slots=True)
class ComputationSpec:
    """Canonical execution request shared by transports and providers.

    Its IDENTITY lives in `codecalc/spec_identity.py`: `canonical_bytes()` gives
    a deterministic encoding and `spec_hash()` the sha256 over it, so a cache, a
    receipt or a provenance record can name a request instead of carrying it.

    NOTE FOR ANYONE ADDING A FIELD. Canonicalization emits every field, so a new
    one changes every spec hash — that is a MINOR bump of
    `COMPUTATION_SPEC_VERSION` and the golden vectors in
    `docs/contract/computation-spec-v1.vectors.json` must be recomputed by hand.
    Adding a credential-bearing field is refused outright unless it is declared
    in `HASH_BY_NAME_FIELDS`; see spec_identity's SECRETS section.
    """

    language: str
    code: str
    stdin: str = ""
    timeout: int = 10
    workdir: str | None = None
    max_memory_mb: int = 0
    max_output_kb: int = 0
    max_cpu: int = 0
    no_net: bool = False

    #: Fields whose VALUES must not enter the canonical bytes; only their key
    #: names do. Empty because no field of this spec carries a credential —
    #: `spec_identity.SECRET_BEARING_FIELD_NAMES` keeps it that way by refusing
    #: to hash one that appears without being declared here.
    #:
    #: Deliberately UNANNOTATED: an annotation would make it a tenth dataclass
    #: field, which would put the policy itself into the hashed content.
    HASH_BY_NAME_FIELDS = ()

    def canonical_bytes(self) -> bytes:
        """The deterministic encoding this request hashes to."""
        return spec_identity.canonical_bytes(self)

    def spec_hash(self) -> str:
        """`sha256:<hex>` over `canonical_bytes()`."""
        return spec_identity.spec_hash(self)


#: One line per published field. Kept next to the dataclass, and NOT optional:
#: `spec_identity.build_spec_schema` refuses to generate a document with an
#: undocumented field, so a field added without a description is a failing gate
#: rather than a published schema with a blank in it.
COMPUTATION_SPEC_FIELD_DOCS = {
    "language": (
        "Runtime key from codecalc's language registry, e.g. 'python3'. "
        "Identity is over the request AS SPELLED, not the normalized runtime: "
        "operationally-equivalent aliases ('python', 'py', 'python3' all run as "
        "python3) are DIFFERENT requests and get different spec_hashes. This "
        "names the request as given; it does not claim two spellings are the "
        "same computation."
    ),
    "code": "The program source to execute, verbatim.",
    "stdin": "Text written to the process's standard input. '' means none.",
    "timeout": "Wall-clock ceiling in seconds for the whole request.",
    "workdir": (
        "Working directory for the run, or null to let the provider choose an "
        "ephemeral one. null and '' are different requests."
    ),
    "max_memory_mb": "Address-space ceiling in MiB; 0 means the provider default.",
    "max_output_kb": (
        "Combined stdout+stderr ceiling in KiB. 0 is NOT uncapped: it selects "
        "the backend default of 64 KiB (both the native and fallback executors "
        "apply it), and output past that is truncated. Pass an explicit value "
        "to raise or lower the cap."
    ),
    "max_cpu": "CPU-time ceiling in seconds; 0 means the provider default.",
    "no_net": (
        "Request network isolation. Providers that cannot enforce it disclose so "
        "in the result's `unenforced` list rather than failing quietly."
    ),
}


def build_spec_schema(dialect: str | None = None,
                      schema_id: str | None = None) -> dict:
    """The published JSON Schema for a canonical ComputationSpec document."""
    return spec_identity.build_spec_schema(
        ComputationSpec,
        field_docs=COMPUTATION_SPEC_FIELD_DOCS,
        dialect=dialect,
        schema_id=schema_id,
    )


#: Semver of the execution receipt. Separate from CONTRACT_VERSION
#: and from COMPUTATION_SPEC_VERSION: those version what a result LOOKS like and
#: what a request IS. This versions the provenance block attached to a result, so
#: a reader can tell "this receipt predates source hashes" from "this run had no
#: source", which are not the same fact.
#:
#: MAJOR removes or retypes a key · MINOR adds one · PATCH changes descriptions.
#:
#: 1.1.0 (cross-vendor fix wave, F6): added `session_id`. It is the run's
#: session (from `execute_session`) or null for a session-less run. Adding a key
#: is MINOR.
#:
#: 1.2.0: added `capabilities` — the capability broker's four sets
#: (requested / approved / provider_supported / effective, plus denied and the
#: policy that produced them). Present whenever a decision is threaded through
#: `attach_receipt` (every ExecutionService path), absent for an un-brokered
#: background run. Adding a key is MINOR.
RECEIPT_VERSION = "1.2.0"

#: The determinism inputs the receipt has a slot for. Every one of them appears
#: EITHER with a value OR in `unrecorded` — never as a bare null, because a null
#: with no explanation reads identically to "the value was empty" and to "this
#: key was never populated", and those are different facts about a run.
DETERMINISM_INPUTS = ("locale.LANG", "locale.LC_ALL", "timezone", "seed")

#: The provider whose executions run through codecalc's OWN sandbox, and are
#: therefore the only ones whose environment codecalc can honestly describe.
#: `execute_session` already keys on this same identifier.
_SANDBOXED_PROVIDER_ID = "local"


def _determinism_value(receipt: dict, dotted: str) -> object:
    node: object = receipt
    for part in dotted.split("."):
        node = node[part]  # type: ignore[index]
    return node


def _determinism_receipt(provider_id: str) -> dict:
    """Locale, timezone and seed — as the run will actually see them.

    DERIVED, NOT TRANSCRIBED. `executor._env()` is the single function that
    builds the child's environment from the allowlist, and both the sandbox and
    the session worker call it. Reading the answer back out of it means this
    block cannot drift from what is really forwarded: add TZ to the allowlist and
    `timezone` starts being populated here with no edit, which is the whole
    point of not copying the list.

    THREE THINGS ARE HONEST HERE RATHER THAN CONVENIENT:

      * `TZ` is NOT in the env allowlist today, so the child inherits the host's
        system zone and codecalc cannot name it. Reported as unrecorded rather
        than guessed from the server's own `time.tzname`, which would describe
        the wrong process.
      * codecalc has NO seed concept — no tool accepts one and no runtime is
        seeded — so `seed` is null on every run, and says why.
      * A provider other than `local` runs somewhere codecalc does not control.
        Reporting this server's locale for a run that happened on someone else's
        host would be a confident lie, so nothing is reported at all.
    """
    if provider_id == _SANDBOXED_PROVIDER_ID:
        forwarded = executor._env()
        receipt = {
            "source": "env_allowlist",
            "locale": {"LANG": forwarded.get("LANG"),
                       "LC_ALL": forwarded.get("LC_ALL")},
            "timezone": forwarded.get("TZ"),
            "seed": None,
        }
    else:
        receipt = {
            "source": "provider_owned",
            "locale": {"LANG": None, "LC_ALL": None},
            "timezone": None,
            "seed": None,
        }
    receipt["unrecorded"] = sorted(
        name for name in DETERMINISM_INPUTS
        if _determinism_value(receipt, name) is None
    )
    return receipt


def _limit_receipt(spec: ComputationSpec, result: dict) -> dict:
    disclosures = [str(item) for item in result.get("unenforced") or []]
    disclosure_text = "\n".join(disclosures).lower()
    requested_controls = (
        ("timeout", spec.timeout > 0, ("timeout",)),
        ("max_memory_mb", spec.max_memory_mb > 0, ("memory",)),
        ("max_output_kb", spec.max_output_kb > 0, ("output",)),
        ("max_cpu", spec.max_cpu > 0, ("cpu",)),
        ("no_net", spec.no_net, ("no_net", "network")),
    )
    reported_enforced = [
        name
        for name, requested, markers in requested_controls
        if requested and not any(marker in disclosure_text for marker in markers)
    ]
    return {
        "requested": {
            "timeout_seconds": spec.timeout,
            "max_memory_mb": spec.max_memory_mb,
            "max_output_kb": spec.max_output_kb,
            "max_cpu_seconds": spec.max_cpu,
            "no_net": spec.no_net,
        },
        "provider_reported_enforced": reported_enforced,
        "unenforced": disclosures,
    }


def _execution_receipt(spec: ComputationSpec, descriptor: dict,
                       result: dict, session_id: str | None = None,
                       capability_decision: object | None = None) -> dict:
    """Provider identity, content hashes, determinism inputs, limits.

    attached provider identity and the limits receipt. Those answer
    "who ran it" and "what did you ask for"; they do not answer the question
    someone re-reading a result a week later actually has, which is WHICH
    request this was. `spec_hash` answers it by content, `source_sha256` names
    the program independently of the limits wrapped around it, and
    `spec_schema_version` records the canonical form both were taken under —
    without it a stored hash is a number whose meaning has an expiry date
    nobody wrote down.

    `session_id` (F6, cross-vendor) closes a gap the content hashes alone left
    open: `execute_code(session_id=...)` builds the SAME ComputationSpec
    whatever the session, and interpreter STATE lives in the session, not the
    spec — so `print(x)` with x=1 in one session and x=2 in another produced
    different output under an identical spec_hash/source_sha256. Recording the
    session id means two such runs no longer share a byte-identical receipt.
    It is null for a session-less run (which ran in no session — an honest,
    meaningful null, not a missing value). WORKSPACE STATE ITSELF IS NOT
    HASHED: the receipt names WHICH session, not the exact bytes of its
    workspace or interpreter heap, so two runs in the SAME session with
    different in-memory state still share a receipt. Session-state hashing was
    out of scope for this fix; the session id is the identity recorded.

    NOTHING MACHINE-SPECIFIC GOES IN. `workdir` may be an absolute path on the
    operator's disk; it reaches the receipt only through `spec_hash`, never as
    text. The determinism block reads exactly three names out of the forwarded
    environment rather than copying it, so PATH and HOME cannot ride along. A
    session id is a codecalc-minted uuid, not a host path, so it is safe here.
    """
    receipt = {
        "receipt_version": RECEIPT_VERSION,
        "interface_version": descriptor["interface_version"],
        "provider_id": descriptor["provider_id"],
        "provider_version": descriptor["provider_version"],
        "host_class": descriptor["host_class"],
        "session_id": session_id,
        "spec_schema_version": spec_identity.COMPUTATION_SPEC_VERSION,
        "spec_hash": spec_identity.spec_hash(spec),
        "source_sha256": spec_identity.text_hash(spec.code),
        "determinism": _determinism_receipt(descriptor["provider_id"]),
        "limits": _limit_receipt(spec, result),
    }
    # the capability broker's four sets. Attached only when a decision
    # was threaded through (every ExecutionService path); an un-brokered
    # background run omits it rather than claiming a brokering that did not
    # happen. `to_receipt()` is duck-typed to avoid importing capabilities here.
    if capability_decision is not None:
        receipt["capabilities"] = capability_decision.to_receipt()
    return receipt


def attach_receipt(spec: ComputationSpec, provider: ExecutionProvider,
                   result: dict, *, session_id: str | None = None,
                   capability_decision: object | None = None) -> dict:
    """Add the FULL execution receipt (identity, content hashes, determinism
    inputs, limits enforcement) every full execution result
    carries, mutating and returning `result`.

    Moved here from execution_service.py (originally private to
    `ExecutionService.execute()`/`execute_session()`/`execute_stream()`) so
    RunSupervisor's own background-run collection (`_collect()`, a
    fix-round review) can produce the identical shape `execute_code` does
    instead of a caller being able to tell "ran through ExecutionService"
    from "ran through run_submit" by whether `provider` is present, or by
    which RECEIPT FIELDS it carries. `providers.py` is the one module both
    `execution_service.py` and `run_supervisor.py` already import, which is
    what makes this the shared home without a circular import — and it
    already imports `spec_identity` for `ComputationSpec`'s own identity
    methods, so this needed no new dependency to relocate here.

    `session_id` (F6) is forwarded to the receipt so a session run names the
    session it happened in. Keyword-only and defaulting to None, so every
    session-less caller (execute/execute_stream, run_supervisor) is unchanged.
    """
    # A denial that nothing enforced is said in the result itself, for every
    # provider, before the receipt copies `unenforced`. Also for a run that broke
    # off and has no verdict: its program may have started.
    if capabilities.network_left_open(capability_decision):
        capabilities.disclose_open_network(result)
    result["provider"] = _execution_receipt(spec, provider.describe(), result,
                                             session_id=session_id,
                                             capability_decision=capability_decision)
    return result


def raised_result(exc: Exception, provider_id: str, capability_decision: object | None,
                  *, what: str = "run", **fields) -> dict:
    """The coded failure of a run whose provider raised.

    `provider_error` carries the exception's own stable `code` where it has one
    (UnsupportedCapability, ProviderOperationFailure) and its type name otherwise.
    Its program may have run, so this too says that the network was open.
    """
    result = errors.error_result(
        errors.INTERNAL, f"{what} failed: {exc}",
        provider_error=getattr(exc, "code", None) or type(exc).__name__,
        requested_provider=provider_id, **fields)
    if capabilities.network_left_open(capability_decision):
        capabilities.disclose_open_network(result)
    return contract.stamp(result)


class UnsupportedCapability(RuntimeError):
    """A provider was asked to perform an operation it did not advertise."""

    code = "unsupported_capability"

    def __init__(self, provider_id: str, capability: str) -> None:
        self.provider_id = provider_id
        self.capability = capability
        super().__init__(
            f"provider {provider_id!r} does not support capability {capability!r}"
        )


class UnknownProvider(LookupError):
    """Selection named a provider that is not registered."""

    code = "unknown_provider"

    def __init__(self, provider_id: str, available: tuple[str, ...]) -> None:
        self.provider_id = provider_id
        self.available = available
        choices = ", ".join(available) or "none"
        super().__init__(
            f"unknown execution provider {provider_id!r}; available: {choices}"
        )


class ProviderInterfaceMismatch(ValueError):
    """A provider implements an incompatible major interface version."""

    code = "provider_interface_mismatch"

    def __init__(self, provider_id: str, offered: str, required: str) -> None:
        self.provider_id = provider_id
        self.offered = offered
        self.required = required
        super().__init__(
            f"provider {provider_id!r} implements interface {offered!r}; "
            f"CodeCalc requires a compatible {required!r} interface"
        )


class ProviderOperationFailure(RuntimeError):
    """A provider lifecycle operation failed after secrets were removed."""

    def __init__(self, provider_id: str, operation: str, *,
                 unreachable: bool = False, no_reply: bool = False,
                 no_such_run: bool = False, reason: str | None = None) -> None:
        self.provider_id = provider_id
        self.operation = operation
        #: The provider cannot be asked at all (no connection, no credential),
        #: so its other runs would fail the same way.
        self.unreachable = unreachable
        #: This request got no reply. That may be this run only.
        self.no_reply = no_reply
        #: Why, in fixed words that are safe to print; None if not known.
        self.reason = reason
        #: The service answered that it has no such run. While the run's owner
        #: lives that can mean "not yet"; only recovery may take it as "gone".
        self.no_such_run = no_such_run
        self.code = f"provider_{operation}_failed"
        super().__init__(f"provider {provider_id!r} {operation} failed"
                         + (f": {reason}" if reason else ""))


@runtime_checkable
class ExecutionProvider(Protocol):
    """The provider surface implemented independently of MCP or HTTP."""

    provider_id: str

    def describe(self) -> dict:
        pass

    def health(self) -> dict:
        pass

    def list_runtimes(self) -> list[dict]:
        pass

    def execute(self, spec: ComputationSpec) -> dict:
        pass

    def execute_managed(self, run_id: str, spec: ComputationSpec) -> dict:
        pass

    async def execute_stream(self, spec: ComputationSpec,
                             on_progress=None) -> dict:
        pass

    def inspect(self, run_id: str) -> dict:
        pass

    def stream(self, run_id: str) -> object:
        pass

    def cancel(self, run_id: str) -> None:
        pass

    def cleanup(self, run_id: str) -> None:
        pass

    def collect_artifacts(self, run_id: str) -> list[dict]:
        pass

    def list_files(self, run_id: str) -> list[dict]:
        pass

    def create_session(self, language: str) -> dict:
        pass


@runtime_checkable
class ProviderSelectionPolicy(Protocol):
    """Choose a provider from a canonical request and current descriptors."""

    def select_provider(self, spec: ComputationSpec,
                        descriptors: list[dict]) -> str | None:
        pass


class ProviderRegistry:
    """Provider discovery and deterministic explicit/default selection."""

    def __init__(self, *, default_provider_id: str,
                 policy: ProviderSelectionPolicy | None = None) -> None:
        self.default_provider_id = default_provider_id
        self.policy = policy
        self._providers: dict[str, ExecutionProvider] = {}

    def register(self, provider: ExecutionProvider) -> None:
        if provider.provider_id in self._providers:
            raise ValueError(f"provider {provider.provider_id!r} is already registered")
        offered = str(provider.describe().get("interface_version", ""))
        offered_major = offered.split(".", 1)[0]
        required_major = PROVIDER_INTERFACE_VERSION.split(".", 1)[0]
        if not offered_major.isdigit() or offered_major != required_major:
            raise ProviderInterfaceMismatch(
                provider.provider_id, offered, PROVIDER_INTERFACE_VERSION
            )
        self._providers[provider.provider_id] = provider

    def select(self, provider_id: str | None = None, *,
               spec: ComputationSpec | None = None) -> ExecutionProvider:
        selected = provider_id
        if selected is None and self.policy is not None and spec is not None:
            selected = self.policy.select_provider(spec, self.descriptors())
        selected = selected or self.default_provider_id
        try:
            return self._providers[selected]
        except KeyError:
            raise UnknownProvider(selected, tuple(sorted(self._providers))) from None

    def descriptors(self) -> list[dict]:
        return [self._providers[key].describe() for key in sorted(self._providers)]


@dataclass(frozen=True, slots=True)
class ProviderDescriptor:
    """JSON-serializable provider identity and capability declaration."""

    interface_version: str
    provider_id: str
    provider_version: str
    host_class: str
    strict: bool
    capabilities: dict[str, bool]

    def to_dict(self) -> dict:
        return asdict(self)


class LocalExecutionProvider:
    """Adapter for CodeCalc's existing native-or-fallback local executor."""

    #: Written into a run's record, so that only the same kind of provider
    #: recovers it: two kinds can answer to one id.
    provider_kind = "local"
    provider_id = "local"

    def describe(self) -> dict:
        return ProviderDescriptor(
            interface_version=PROVIDER_INTERFACE_VERSION,
            provider_id=self.provider_id,
            provider_version=__version__,
            host_class="local",
            strict=False,
            capabilities={
                "execute": True,
                "managed_runs": False,
                "inspect": False,
                "stream": True,
                "cancel": False,
                "cleanup": False,
                "files": False,
                "artifacts": False,
                "sessions": False,
                "health": True,
                "runtime_discovery": True,
                "workdir": True,
                # `backend() == "rust"` alone used to be the whole answer, and
                # it over-claimed: it is True for ANY rust-backend host,
                # including macOS (no_net there is only the best-effort DYLD
                # symbol shim) and a Linux kernel without seccomp (same shim
                # fallback) — and the capability broker's `strict` policy
                # trusts THIS flag to decide whether a denial of `network` is
                # enforceable (codecalc/capabilities.py). A provider that
                # cannot actually enforce it but claims it can turned strict's
                # "refuse rather than run unenforced" contract into an
                # approval, on exactly the hosts where enforcement is
                # weakest. `no_net_kernel_enforcement_available()` asks the
                # binary itself (Linux seccomp only; false on macOS/Windows),
                # so this now reflects what will ACTUALLY be enforced
                # in-kernel here, not merely that a native binary is present.
                "network_control": (executor.backend() == "rust"
                                    and executor.no_net_kernel_enforcement_available()),
            },
        ).to_dict()

    def health(self) -> dict:
        return {
            "provider_id": self.provider_id,
            "provider_version": __version__,
            "ready": True,
            "backend": executor.backend(),
        }

    def list_runtimes(self) -> list[dict]:
        return executor.catalog()

    def execute(self, spec: ComputationSpec) -> dict:
        return executor.execute(
            spec.language,
            spec.code,
            stdin=spec.stdin,
            timeout=spec.timeout,
            workdir=spec.workdir,
            max_memory_mb=spec.max_memory_mb,
            max_output_kb=spec.max_output_kb,
            max_cpu=spec.max_cpu,
            no_net=spec.no_net,
        )

    def execute_managed(self, run_id: str, spec: ComputationSpec) -> dict:
        del run_id, spec
        raise UnsupportedCapability(self.provider_id, "managed_runs")

    async def execute_stream(self, spec: ComputationSpec,
                             on_progress=None) -> dict:
        return await executor.execute_stream(spec, on_progress=on_progress)

    def cancel(self, run_id: str) -> None:
        del run_id
        raise UnsupportedCapability(self.provider_id, "cancel")

    def inspect(self, run_id: str) -> dict:
        del run_id
        raise UnsupportedCapability(self.provider_id, "inspect")

    def stream(self, run_id: str) -> object:
        del run_id
        raise UnsupportedCapability(self.provider_id, "stream")

    def cleanup(self, run_id: str) -> None:
        del run_id
        raise UnsupportedCapability(self.provider_id, "cleanup")

    def collect_artifacts(self, run_id: str) -> list[dict]:
        del run_id
        raise UnsupportedCapability(self.provider_id, "artifacts")

    def list_files(self, run_id: str) -> list[dict]:
        del run_id
        raise UnsupportedCapability(self.provider_id, "files")

    def create_session(self, language: str) -> dict:
        del language
        raise UnsupportedCapability(self.provider_id, "sessions")


class PistonExecutionProvider:
    """Adapter for a self-hosted Piston v2 HTTP API."""

    provider_kind = "piston"
    provider_id = "piston"

    def __init__(self, *, base_url: str, transport: ProviderTransport | None = None,
                 authorization: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._transport = transport or PistonHTTPTransport(self.base_url)
        self._headers = ({"Authorization": authorization} if authorization else {})
        raw_credential = authorization.split(maxsplit=1)[-1] if authorization else ""
        self._secrets = tuple(sorted(
            {item for item in (authorization, raw_credential) if item},
            key=len,
            reverse=True,
        ))

    def describe(self) -> dict:
        return ProviderDescriptor(
            interface_version=PROVIDER_INTERFACE_VERSION,
            provider_id=self.provider_id,
            provider_version="api-v2",
            host_class="remote",
            strict=False,
            capabilities={
                "execute": True,
                "inspect": False,
                "stream": False,
                "cancel": False,
                "cleanup": False,
                "files": False,
                "artifacts": False,
                "sessions": False,
                "health": True,
                "runtime_discovery": True,
                "workdir": False,
                "network_control": False,
            },
        ).to_dict()

    def health(self) -> dict:
        health = {
            "provider_id": self.provider_id,
            "provider_version": "api-v2",
            "ready": True,
        }
        try:
            self.list_runtimes()
        except Exception as exc:
            health["ready"] = False
            health["error"] = str(exc)
        return _redact_secrets(health, self._secrets)

    def list_runtimes(self) -> list[dict]:
        result = self._transport(
            "GET", "/api/v2/runtimes", dict(self._headers), None, 10
        )
        return list(result) if isinstance(result, list) else []

    def execute(self, spec: ComputationSpec) -> dict:
        if spec.no_net:
            raise UnsupportedCapability(self.provider_id, "network_control")
        if spec.workdir is not None:
            raise UnsupportedCapability(self.provider_id, "workdir")
        timeout_ms = spec.timeout * 1000
        payload = {
            "language": spec.language,
            "version": "*",
            "files": [{"content": spec.code}],
            "stdin": spec.stdin,
            "compile_timeout": timeout_ms,
            "run_timeout": timeout_ms,
            "compile_cpu_time": spec.max_cpu * 1000,
            "run_cpu_time": spec.max_cpu * 1000,
        }
        if spec.max_memory_mb > 0:
            memory_limit = spec.max_memory_mb * 1024 * 1024
            payload["compile_memory_limit"] = memory_limit
            payload["run_memory_limit"] = memory_limit
        try:
            response = self._transport(
                "POST", "/api/v2/execute", dict(self._headers), payload,
                spec.timeout + 5,
            )
        except Exception as exc:
            failure = errors.error_result(
                errors.INTERNAL,
                f"Piston transport failed: {exc}",
                provider_error="provider_transport_failure",
            )
            return contract.stamp(_redact_secrets(failure, self._secrets))
        data = response if isinstance(response, dict) else {}
        compile_stage = (data.get("compile")
                         if isinstance(data.get("compile"), dict) else {})
        run_stage = data.get("run") if isinstance(data.get("run"), dict) else {}
        phase = "run" if run_stage else "compile"
        stage = run_stage or compile_stage
        stdout = str(stage.get("stdout") or "")
        stderr = str(stage.get("stderr") or "")
        stdout_bytes = len(stdout.encode())
        stderr_bytes = len(stderr.encode())
        unenforced: list[str] = []
        # #333 (F-review on THE-1088): this used to gate the whole cap on
        # `spec.max_output_kb > 0`, so a caller who left it at its documented
        # default (0) got Piston's response back UNCAPPED — a 1,000,000-byte
        # stderr came back whole, in both the full envelope and (worse) a
        # compact result, whose entire reason for existing is bounded size.
        # `executor.MAX_OUTPUT_BYTES` (64 KiB) is the SAME default the native
        # and fallback executors already apply when `max_output_kb` is 0 —
        # `COMPUTATION_SPEC_FIELD_DOCS["max_output_kb"]` above documents it
        # as a backend default, not an opt-in — so this now always caps,
        # using the caller's explicit value when given and that default
        # otherwise, which is what makes all three providers agree.
        output_cap = (spec.max_output_kb * 1024 if spec.max_output_kb > 0
                     else executor.MAX_OUTPUT_BYTES)
        # One combined budget, split fairly, exactly as the local executors
        # apply it (executor.split_output_budget). Piston's stdout-first cap
        # left stderr with whatever stdout did not use, and no marker.
        kept_stdout, kept_stderr, client_output_overflow = executor.split_output_budget(
            output_cap, stdout.encode(), stderr.encode())
        stdout = kept_stdout.decode(errors="replace")
        stderr = kept_stderr.decode(errors="replace")
        unenforced.append("max_output_kb_enforced_after_provider_response")
        exit_code = stage.get("code")
        compile_ms = int(compile_stage.get("wall_time") or 0)
        run_ms = int(run_stage.get("wall_time") or 0)
        duration_ms = run_ms if run_stage else compile_ms
        cpu_ms = int(stage.get("cpu_time") or 0)
        memory_bytes = stage.get("memory")
        peak_memory_kb = (int(memory_bytes) // 1024
                          if isinstance(memory_bytes, int) else None)
        status = stage.get("status")
        # #353: Piston takes one timeout per phase, so compile + run can total
        # twice the caller's budget, and it cannot share one deadline across
        # them. The total is checked here, after the response: past the budget
        # it is a TLE, and the output Piston already returned is kept as is.
        budget_ms = spec.timeout * 1000
        if compile_stage:
            unenforced.append("timeout_enforced_after_provider_response")
        timed_out = status == "TO" or compile_ms + run_ms > budget_ms
        output_truncated = status in {"OL", "EL"} or client_output_overflow
        if timed_out:
            verdict = "TLE"
        elif output_truncated:
            verdict = "OLE"
        else:
            verdict = "OK" if exit_code == 0 else "RTE"
        ok = verdict == "OK"
        result = {
            "ok": ok,
            "language": spec.language,
            "phase": phase,
            "backend": "python",
            "platform": "remote",
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "verdict": verdict,
            "output_truncated": output_truncated,
            "output_error": None,
            "duration_ms": duration_ms,
            "compile_ms": compile_ms,
            "total_ms": compile_ms + run_ms,
            "cpu_ms": cpu_ms,
            "peak_memory_kb": peak_memory_kb,
            "unenforced": unenforced,
            "workdir": "piston:ephemeral",
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
        }
        return contract.stamp(_redact_secrets(result, self._secrets))

    def execute_managed(self, run_id: str, spec: ComputationSpec) -> dict:
        del run_id, spec
        raise UnsupportedCapability(self.provider_id, "managed_runs")

    async def execute_stream(self, spec: ComputationSpec,
                             on_progress=None) -> dict:
        del spec, on_progress
        raise UnsupportedCapability(self.provider_id, "stream")

    def cancel(self, run_id: str) -> None:
        del run_id
        raise UnsupportedCapability(self.provider_id, "cancel")

    def inspect(self, run_id: str) -> dict:
        del run_id
        raise UnsupportedCapability(self.provider_id, "inspect")

    def stream(self, run_id: str) -> object:
        del run_id
        raise UnsupportedCapability(self.provider_id, "stream")

    def cleanup(self, run_id: str) -> None:
        del run_id
        raise UnsupportedCapability(self.provider_id, "cleanup")

    def collect_artifacts(self, run_id: str) -> list[dict]:
        del run_id
        raise UnsupportedCapability(self.provider_id, "artifacts")

    def list_files(self, run_id: str) -> list[dict]:
        del run_id
        raise UnsupportedCapability(self.provider_id, "files")

    def create_session(self, language: str) -> dict:
        del language
        raise UnsupportedCapability(self.provider_id, "sessions")


def strict_host_platform() -> str:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt":
        return "windows"
    return "unsupported"


class NativeStrictExecutionProvider(LocalExecutionProvider):
    """Host strict provider that refuses work until its backend is verified."""

    provider_kind = "native-strict"

    def __init__(self, platform_name: str) -> None:
        self.platform_name = platform_name
        self.provider_id = f"{platform_name}-strict"

    def describe(self) -> dict:
        return ProviderDescriptor(
            interface_version=PROVIDER_INTERFACE_VERSION,
            provider_id=self.provider_id,
            provider_version=__version__,
            host_class=self.platform_name,
            strict=True,
            capabilities={
                "execute": True,
                "managed_runs": False,
                "inspect": False,
                "stream": False,
                "cancel": False,
                "cleanup": False,
                "files": False,
                "artifacts": False,
                "sessions": False,
                "health": True,
                "runtime_discovery": True,
                "workdir": True,
                "network_control": True,
            },
        ).to_dict()

    def health(self) -> dict:
        technology = {
            "linux": "cgroup-v2+namespaces+seccomp+landlock",
            "windows": "appcontainer+job-object",
            "macos": "virtualization-framework",
        }.get(self.platform_name, "unsupported")
        return {
            "provider_id": self.provider_id,
            "provider_version": __version__,
            "ready": False,
            "strict": True,
            "technology": technology,
            "error": "strict backend prerequisites have not been verified",
        }

    def execute(self, spec: ComputationSpec) -> dict:
        del spec
        return contract.stamp(errors.error_result(
            errors.INTERNAL,
            f"{self.provider_id} is unavailable: strict backend prerequisites "
            "have not been verified; refusing to run the payload",
            provider_error="strict_provider_unavailable",
            requested_provider=self.provider_id,
        ))

    def execute_managed(self, run_id: str, spec: ComputationSpec) -> dict:
        del run_id
        return self.execute(spec)


#: What a strict service may take for one request: each Docker call it makes has
#: 10 s, and a cancel makes up to six, a cleanup up to three. The margin lets its
#: own answer about a slow Docker arrive.
_CANCEL_TIMEOUT_S = 70
_CLEANUP_TIMEOUT_S = 40
#: The health check makes two Docker calls.
_HEALTH_TIMEOUT_S = 25

#: What a run may take there beyond its own timeout: 10 s to read the request, 10
#: to look at Docker, 5 for the container to start and end, 30 to remove it, and
#: 10 to spare. A run over the service's limit is refused at once: no queue.
_EXECUTE_OVERHEAD_S = 65
#: The same for whoever waits for `execute_managed`, which checks the service's
#: health and may have to connect before that.
MANAGED_RUN_OVERHEAD_S = 120

#: The strict service names the `reason` of a 503 in this header too.
REASON_HEADER = "X-Codecalc-Reason"

#: How much of a refusal's body is read; the service's own are far shorter.
_MAX_REFUSAL_BYTES = 64 * 1024


def _no_connection(failure: Exception) -> bool:
    """Whether the request never reached a service. urllib wraps only what goes
    wrong up to sending it in a URLError; an HTTPError is an answer."""
    return isinstance(failure, URLError) and not isinstance(failure, HTTPError)


def _no_reply(failure: Exception) -> bool:
    """Whether the request was sent, but the service itself did not answer it:
    too slow, cut off, or a gateway answered in its place."""
    if isinstance(failure, HTTPError):
        return failure.code in (502, 503, 504)
    return isinstance(failure, OSError) and not _no_connection(failure)


def _says_no_such_run(failure: Exception) -> bool:
    """Whether the strict service answered that it has no such run. The status
    alone will not do: a wrong base URL answers 404 too."""
    if not isinstance(failure, HTTPError) or failure.code != 404:
        return False
    try:
        with failure:
            body = failure.read(_MAX_REFUSAL_BYTES)
        return json.loads(body).get("reason") == "no_such_run"
    except Exception:  # cut off, not JSON, nested too deeply: it does not say so
        return False


def _says_no_docker(failure: Exception) -> bool:
    """Whether a 503 is the strict service's own, about Docker. By a header: a
    gateway answers 503 too, and may take any time to send the body."""
    return (isinstance(failure, HTTPError) and failure.code == 503
            and failure.headers is not None
            and failure.headers.get(REASON_HEADER) == "docker_unavailable")


class RemoteStrictExecutionProvider:
    """Authenticated client for the Linux strict execution service.

    `service_identity` tells services apart in run records. It is an unsalted
    SHA-256 of the scheme, host and port, and of the path if the URL has one
    beyond "/". Whoever reads a record can test guesses against it, so a secret
    does not belong in the path: it goes in Authorization, which is no part of it.
    """

    provider_kind = "remote-strict"

    def __init__(self, *, client_platform: str, base_url: str,
                 authorization: str | None = None,
                 transport: ProviderTransport | None = None) -> None:
        self.client_platform = client_platform
        self.provider_id = f"{client_platform}-strict"
        self.base_url = base_url.rstrip("/")
        parsed = urlsplit(self.base_url)
        loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("remote strict provider credentials belong in Authorization")
        # Every request path is added at the end of this address.
        if "?" in self.base_url or "#" in self.base_url:
            raise ValueError("remote strict provider URL cannot have a query or a fragment")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError("remote strict provider requires HTTPS (HTTP is loopback-only)")
        host = parsed.netloc.lower().removesuffix(
            ":443" if parsed.scheme == "https" else ":80")
        #: Which service this is, for run records (see the class docstring).
        self.service_identity = hashlib.sha256(
            f"{parsed.scheme}://{host}{parsed.path}".encode()).hexdigest()
        self._transport = transport or PistonHTTPTransport(self.base_url)
        self._headers = ({"Authorization": authorization} if authorization else {})
        self._authenticated = bool(authorization)
        raw_credential = authorization.split(maxsplit=1)[-1] if authorization else ""
        self._secrets = tuple(sorted(
            {item for item in (authorization, raw_credential) if item},
            key=len, reverse=True,
        ))

    def describe(self) -> dict:
        return ProviderDescriptor(
            interface_version=PROVIDER_INTERFACE_VERSION,
            provider_id=self.provider_id,
            provider_version=__version__,
            host_class=self.client_platform,
            strict=True,
            capabilities={
                "execute": True,
                "managed_runs": True,
                "inspect": True,
                "stream": False,
                "cancel": True,
                "cleanup": True,
                "files": False,
                "artifacts": False,
                "sessions": False,
                "health": True,
                "runtime_discovery": True,
                "workdir": False,
                "network_control": True,
            },
        ).to_dict()

    def _failure(self, message: str, provider_error: str) -> dict:
        result = contract.stamp(errors.error_result(
            errors.INTERNAL,
            message,
            provider_error=provider_error,
            requested_provider=self.provider_id,
        ))
        return _redact_secrets(result, self._secrets)

    def _verified_health(self) -> tuple[dict | None, dict | None]:
        if not self._authenticated:
            return None, self._failure(
                "strict provider authentication is required",
                "strict_authentication_required",
            )
        try:
            response = self._transport(
                "GET", "/v1/health", dict(self._headers), None, 10
            )
        except Exception as exc:
            return None, self._failure(
                f"strict provider health check failed: {exc}",
                "strict_provider_unavailable",
            )
        health = response if isinstance(response, dict) else {}
        offered = str(health.get("interface_version", ""))
        compatible = offered.split(".", 1)[0] == PROVIDER_INTERFACE_VERSION.split(".", 1)[0]
        enforcement = health.get("enforcement")
        missing = [
            name for name in STRICT_CONTROLS
            if not isinstance(enforcement, dict) or enforcement.get(name) is not True
        ]
        if (health.get("provider_id") != "linux-strict"
                or health.get("isolation_profile") != STRICT_ISOLATION_PROFILE
                or health.get("ready") is not True or health.get("strict") is not True
                or not compatible or missing):
            detail = ", ".join(missing) if missing else "readiness or interface"
            return None, self._failure(
                f"strict provider attestation failed: {detail}",
                "strict_attestation_failed",
            )
        return health, None

    def health(self) -> dict:
        health, failure = self._verified_health()
        if failure is not None:
            return {
                "provider_id": self.provider_id,
                "provider_version": __version__,
                "ready": False,
                "strict": True,
                "technology": "remote-linux-strict",
                "error": failure["error"],
            }
        return {
            "provider_id": self.provider_id,
            "provider_version": __version__,
            "ready": True,
            "strict": True,
            "technology": "remote-linux-strict",
            "remote_provider_id": health["provider_id"],
            "isolation_profile": STRICT_ISOLATION_PROFILE,
            "enforcement": dict(health["enforcement"]),
        }

    def list_runtimes(self) -> list[dict]:
        _health, failure = self._verified_health()
        if failure is not None:
            return []
        response = self._transport(
            "GET", "/v1/runtimes", dict(self._headers), None, 10
        )
        return list(response) if isinstance(response, list) else []

    def execute(self, spec: ComputationSpec) -> dict:
        return self.execute_managed(uuid.uuid4().hex, spec)

    def execute_managed(self, run_id: str, spec: ComputationSpec) -> dict:
        if spec.workdir is not None:
            raise UnsupportedCapability(self.provider_id, "workdir")
        health, failure = self._verified_health()
        if failure is not None:
            return failure
        payload = asdict(spec)
        payload["run_id"] = run_id
        try:
            response = self._transport(
                "POST", f"/v1/runs/{run_id}/execute", dict(self._headers),
                payload, spec.timeout + _EXECUTE_OVERHEAD_S,
            )
        except Exception as exc:
            return self._failure(
                f"strict provider execution failed: {exc}",
                "provider_transport_failure",
            )
        result = dict(response) if isinstance(response, dict) else {}
        enforcement = result.pop("enforcement", None)
        missing = [
            name for name in STRICT_CONTROLS
            if not isinstance(enforcement, dict) or enforcement.get(name) is not True
        ]
        if missing:
            return self._failure(
                f"strict execution receipt omitted controls: {', '.join(missing)}",
                "strict_attestation_failed",
            )
        result["strict_receipt"] = {
            "verified": True,
            "remote_provider_id": health["provider_id"],
            "isolation_profile": STRICT_ISOLATION_PROFILE,
            "controls": list(STRICT_CONTROLS),
        }
        return contract.stamp(_redact_secrets(result, self._secrets))

    async def execute_stream(self, spec: ComputationSpec, on_progress=None) -> dict:
        del spec, on_progress
        raise UnsupportedCapability(self.provider_id, "stream")

    def inspect(self, run_id: str) -> dict:
        if not self._authenticated:
            raise ProviderOperationFailure(self.provider_id, "inspect")
        response = self._transport(
            "GET", f"/v1/runs/{run_id}", dict(self._headers), None, 10
        )
        result = dict(response) if isinstance(response, dict) else {}
        return _redact_secrets(result, self._secrets)

    def stream(self, run_id: str) -> object:
        del run_id
        raise UnsupportedCapability(self.provider_id, "stream")

    def _lifecycle(self, operation: str, method: str, path: str,
                   payload: dict | None, timeout: int) -> None:
        if not self._authenticated:
            raise ProviderOperationFailure(
                self.provider_id, operation, unreachable=True,
                reason=f"no credential is configured ({STRICT_AUTHORIZATION_ENV})")
        try:
            self._transport(method, path, dict(self._headers), payload, timeout)
        except Exception as exc:
            no_connection, no_docker = _no_connection(exc), _says_no_docker(exc)
            no_reply = _no_reply(exc) and not no_docker
            no_such_run = _says_no_such_run(exc)
            if isinstance(exc, HTTPError):
                exc.close()  # the connection too, whatever is left of the body
            raise ProviderOperationFailure(
                self.provider_id, operation, unreachable=no_connection,
                no_reply=no_reply, no_such_run=no_such_run,
                reason=("the service cannot be reached" if no_connection
                        else "the service did not answer" if no_reply
                        else "the service answered that it could not use Docker" if no_docker
                        else None),
            ) from None

    def check_answers(self) -> None:
        """Raise ProviderOperationFailure if the service gives no answer at all.
        Any answer will do, also one that says it is not ready."""
        try:
            self._lifecycle("health", "GET", "/v1/health", None, _HEALTH_TIMEOUT_S)
        except ProviderOperationFailure as exc:
            if exc.unreachable or exc.no_reply:
                exc.unreachable = True
                raise

    def cancel(self, run_id: str) -> None:
        self._lifecycle("cancel", "POST", f"/v1/runs/{run_id}/cancel", {},
                        _CANCEL_TIMEOUT_S)

    def cleanup(self, run_id: str) -> None:
        self._lifecycle("cleanup", "DELETE", f"/v1/runs/{run_id}", None,
                        _CLEANUP_TIMEOUT_S)

    def collect_artifacts(self, run_id: str) -> list[dict]:
        del run_id
        raise UnsupportedCapability(self.provider_id, "artifacts")

    def list_files(self, run_id: str) -> list[dict]:
        del run_id
        raise UnsupportedCapability(self.provider_id, "files")

    def create_session(self, language: str) -> dict:
        del language
        raise UnsupportedCapability(self.provider_id, "sessions")


def configured_registry(
    environment: Mapping[str, str] | None = None,
    *,
    strict_transport: ProviderTransport | None = None,
) -> ProviderRegistry:
    """Build the provider registry from process configuration."""
    env = os.environ if environment is None else environment
    registry = ProviderRegistry(
        default_provider_id=env.get(DEFAULT_PROVIDER_ENV, "local")
    )
    registry.register(LocalExecutionProvider())
    platform_name = strict_host_platform()
    strict_url = env.get(STRICT_URL_ENV, "").strip()
    if platform_name != "unsupported" and strict_url:
        registry.register(RemoteStrictExecutionProvider(
            client_platform=platform_name,
            base_url=strict_url,
            authorization=env.get(STRICT_AUTHORIZATION_ENV) or None,
            transport=strict_transport,
        ))
    elif platform_name != "unsupported":
        registry.register(NativeStrictExecutionProvider(platform_name))
    piston_url = env.get(PISTON_URL_ENV, "").strip()
    if piston_url:
        registry.register(PistonExecutionProvider(
            base_url=piston_url,
            authorization=env.get(PISTON_AUTHORIZATION_ENV) or None,
        ))
    return registry
