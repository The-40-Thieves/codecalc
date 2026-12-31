# CodeCalc execution-provider interface

Current interface version: `1.0.0`

This is the protocol-neutral boundary between CodeCalc and an execution
backend. MCP, HTTP, CLI, and library adapters compile their inputs into a
`ComputationSpec`; providers return CodeCalc's existing execution-result
contract. Transport types do not cross this boundary.

This document is the *interface* a provider implements. For provisioning and
running a strict backend in production — the Linux gVisor+Docker host,
Windows AppContainer hardening, and configuring a macOS/Windows client of the
remote service — see the operator runbook at
[`docs/deployment/README.md`](../deployment/README.md).

## Request

`ComputationSpec` contains the language, source, stdin, timeout, optional
working directory, memory/output/CPU ceilings, and network policy. New request
fields must have defaults so an older provider can reject an unsupported
capability explicitly rather than misinterpreting a request.

## Provider descriptor

Every provider publishes a JSON-serializable descriptor containing:

- `interface_version`: version of this interface
- `provider_id`: stable selection key
- `provider_version`: provider implementation version
- `host_class`: local, region, or other placement class
- `strict`: whether the provider claims a security boundary for hostile code
- `capabilities`: boolean support declarations

Version 1 defines capability keys for `execute`, `managed_runs`, `inspect`, `stream`, `cancel`,
`cleanup`, `files`, `artifacts`, `sessions`, `health`, `runtime_discovery`, and
`workdir`, and `network_control`. Callers must not infer support from provider
identity.

`managed_runs=true` means the provider receives CodeCalc's run ID before the
payload starts, so later inspection, cancellation, and cleanup target the same
owned workload rather than an unrelated provider-generated ID.

## Required operations

All providers implement `describe()`, `health()`, `list_runtimes()`,
`execute(spec)`, and async `execute_stream(spec, on_progress=...)`. Health reports an explicit readiness boolean and runtime
discovery returns JSON-serializable entries. Optional operations remain present
on the interface so their failure is uniform: `inspect`, `stream`, `cancel`,
`cleanup`, `collect_artifacts`, `list_files`, and `create_session`. Calling one
that the descriptor marks false raises `UnsupportedCapability` with the stable
provider error code `unsupported_capability`; CodeCalc must never silently
route that operation to a weaker provider. A provider advertising `stream=true`
executes the canonical spec and may invoke the protocol-neutral progress
callback; transport objects such as MCP contexts never cross this boundary.

Provider selection is explicit or uses the configured default. An unknown
explicit ID returns a validation result carrying `provider_error` set to
`unknown_provider`; it never falls back.

## The execution receipt

Every successful execution result carries a `provider` object — the execution
receipt — versioned by its own `receipt_version` (currently **1.2.0**) so a
reader can tell "this receipt predates source hashes" from "this run had no
source", which are not the same fact. MAJOR removes or retypes a key, MINOR adds
one, PATCH changes descriptions only.

| Key | What it says |
|---|---|
| `receipt_version` | Semver of this block. |
| `provider_id`, `provider_version`, `interface_version`, `host_class` | Who ran it. |
| `spec_hash` | `sha256:<hex>` naming the request by content — see [the request contract](README.md#the-request-half-a-canonical-spec-and-its-content-hash). |
| `spec_schema_version` | The canonical form `spec_hash` was taken under. Without it a stored hash is a number whose meaning has an undocumented expiry. |
| `source_sha256` | `sha256:<hex>` over the source that was executed, independent of the limits wrapped around it. |
| `determinism` | `locale` (`LANG`/`LC_ALL`), `timezone`, `seed`, and an `unrecorded` list. |
| `limits` | The requested-versus-enforced receipt, below. |
| `capabilities` | The capability broker's decision (added in `receipt_version` **1.2.0**), below. Present on every brokered result — the synchronous `execute_code`/stream/session paths AND background `run_submit` runs (their `run_inspect` terminal receipt carries the identical block). |

## The capability broker (`capabilities`)

The `capabilities` block records what the capability broker decided for a run.
Its one load-bearing invariant is that **approved never exceeds requested**:
policy may narrow the capabilities a job asked for, never add to them.

| Field | What it says |
|---|---|
| `requested` | Capabilities the job asked for, read from the request as written. `network` is requested when `no_net` is false (its default). |
| `approved` | The policy-approved subset — always ⊆ `requested`. |
| `provider_supported` | Capabilities the selected provider can enforce a decision about (`network` when the descriptor's `network_control` is true). |
| `effective` | The capabilities actually in force: every approved one, plus any the policy withholds that nothing here can block, also when the run set `no_net` itself. The result's `unenforced` says so too. |
| `denied` | `requested − approved`. |
| `brokered` | `false` when no policy was active (pure disclosure, run unchanged); `true` when a policy decided. |
| `policy` | The `CODECALC_CAPABILITY_POLICY` directive string that produced the decision, or null when brokering was off. |

Brokering runs on the same footing for a synchronous `execute_code` and a
background `run_submit`: `run_submit` decides and enforces before the run starts,
so a policy cannot be bypassed by moving a job to the background — an escalation
or a denial that has to be refused is rejected before any background work, and an
enforced run's `run_inspect` receipt carries the same `capabilities` block.

Brokering is **off by default**. `CODECALC_CAPABILITY_POLICY` unset (or empty)
runs exactly as before — the block still reports the four sets with
`approved == requested` and `brokered: false`, but nothing is denied and nothing
is rejected. When the variable is set, comma-separated directives configure it:

- `deny-network` — flip the default to network-denied. The broker treats a
  capability as enforceable when the provider's descriptor says it supports
  control over that capability (`network_control`, `true` for the native
  executor backend only when the Rust binary is in use AND this host can
  enforce `no_net` in the kernel — Linux, with the real no_net seccomp-bpf
  program actually installable, verified at startup by forking a disposable
  child that attempts the install and reports whether the kernel accepted
  it (`executor/src/platform/unix.rs`'s `seccomp::installable`), not merely
  that `PR_GET_SECCOMP` says seccomp is configured — a kernel with
  `CONFIG_SECCOMP_FILTER=n`, or an inherited policy denying
  `PR_SET_NO_NEW_PRIVS`, would pass the weaker check while the real install
  still fails. It is `false` on the same Rust binary when only the
  best-effort, bypassable LD_PRELOAD/dyld symbol shim would hold: macOS, or
  a Linux kernel without an installable seccomp filter; the shim cannot
  itself enforce a denial, only apply it on a best-effort basis, and
  `network_control` no longer claims otherwise). Where
  the provider reports support, the job runs with `no_net` forced on. Where it
  does not, the host decides. If a local run on it can be blocked, the job is
  **rejected**, also when it asked for `no_net` itself: this is a provider such as
  Piston, and the worker of a stateful `python3` or `node` session (a run without
  a session, or `session_run`, starts a process of its own). If nothing on the
  host can block it (Windows, macOS, no native executor, a native executor
  without kernel enforcement), the job runs as asked, `network` stays in
  `effective`, and `unenforced` has a `no_net` entry, also when the provider raised
  and the result is a failure. `session_start` says in `unenforced` when code for
  the session's worker will be refused.
  Every tool that starts programs follows this, not only the ones that return a
  receipt: `codecalc/tool_policy.py` classifies each tool, and one that is not
  classified cannot be registered. Declared dependencies, `install_package`,
  `runtimes_status` and `update_runtimes` need the network for their own work
  and are refused, also with `allow-network` beside it.
- `allow-network` — explicitly grant network. Honoured only for a job that
  requested network; granting network to a job that asked for none is an
  escalation the broker **rejects**.
- `strict` — refuse what codecalc itself would fetch, as `deny-network` does,
  also where the network is not denied to runs. By itself it denies nothing to a
  run: the code still reaches the network. Beside `deny-network` it rejects a run
  on a host that cannot block the network.

Any other directive is an error, and the server does not start with one.

codecalc takes a provider's `network_control: true` on trust, also under `strict`;
the operator who installs a provider vouches for it. `serve-strict` does not read
the policy, because its containers always start without a network.

A rejection is a stable coded failure: taxonomy code `permission_denied` with a
`provider_error` of `capability_not_requested` (escalation) or
`capability_unenforceable` (this provider, session worker or host cannot enforce
the denial), refused before any
side effect. Broker decisions and other security-relevant side effects (a denied
capability, a refused install, a cleanup) are appended to an audit stream at
`~/.codecalc/audit/audit.log` (relocate with `CODECALC_AUDIT_LOG`, disable by
setting it empty); each event carries a source-safe timestamp, the run/session
id, the decision and its reason, and never the executed source or a credential.

The limits receipt records the canonical requested values, the controls the
provider reports as enforced, and the exact `unenforced` disclosures returned
with the result. “Provider reported” is deliberate: CodeCalc preserves the
backend's enforcement claim; it does not independently attest to a remote host's
configuration.

**`determinism` reports what it observed and names what it did not.** Every input
appears either with a value or in `unrecorded` — never as a bare `null`, because
an unexplained null reads identically to "the value was empty" and to "this key
was never populated". Three facts are stated rather than smoothed over:

* `TZ` is **not** in the executor's environment allowlist, so the child inherits
  the host's system zone and CodeCalc cannot name it. `timezone` is unrecorded
  rather than guessed from the server's own zone, which describes a different
  process. Add `TZ` to the allowlist and this populates itself — the block is
  read back out of `executor._env()`, not transcribed from it.
* CodeCalc has **no seed concept**: no tool accepts one and no runtime is seeded.
  `seed` is `null` on every run and says why.
* Only the `local` provider runs through CodeCalc's own sandbox. For any other,
  `source` is `provider_owned` and nothing is reported, because this server's
  locale is not the locale of a run that happened on someone else's host.

**The receipt is portable JSON.** No secret and no machine-specific absolute path
reaches it: `workdir` enters only through `spec_hash`, never as text, and the
determinism block reads exactly three names out of the forwarded environment
rather than copying it, so `PATH` and `HOME` cannot ride along.

Compact results retain the actionable half — `receipt_version`, `provider_id`,
`spec_hash` and the whole `limits` object — and name the descriptive keys they
dropped in `receipt_detail`. Copying the receipt wholesale grew a compact result
by 69%, which defeats the mode it rides in; the split follows the same rule
already applied to `unenforced`.

Cross-provider verification executes the same immutable `ComputationSpec`
independently through two explicitly selected providers. It compares semantic
result fields (`ok`, verdict, stdout, stderr, and exit code), excludes timing and
resource telemetry from agreement, and retains both provider receipts.

## Included providers

`local` wraps the existing Rust executor or Python fallback. It remains the
default and requires no configuration. It advertises streaming: the native
executor reports partial stdout through the progress callback, while the
Python fallback completes synchronously and returns `streamed=false` with an
explicit note rather than pretending it emitted progress.

`piston` targets the open-source Piston v2 HTTP API. It is registered only when
`CODECALC_PISTON_URL` contains an absolute HTTP(S) base URL; CodeCalc has no
default public endpoint. `CODECALC_PISTON_AUTHORIZATION`, when set, is copied
only to that provider's `Authorization` header. Both the complete header value
and its credential portion are redacted from normalized results.

Piston's synchronous `/api/v2/execute` surface supports execution and resource
limits but not run inspection, streaming, cancellation, sessions, artifact
retrieval, or caller-selected working directories. Those capabilities are
advertised false and fail with `UnsupportedCapability`. Network isolation is a
Piston server setting rather than a per-request control, so `no_net=True` also
fails explicitly instead of assuming the remote deployment's configuration.
Piston's output ceiling is likewise server-wide rather than request-scoped;
CodeCalc applies a requested `max_output_kb` to the returned buffers, classifies
overflow as `OLE`, and records
`max_output_kb_enforced_after_provider_response` in `unenforced` so this
post-response protection is never presented as remote resource enforcement.

Piston's `timeout` is also applied per phase, so compile plus run can total
twice the caller's budget. CodeCalc checks that total after the response: when
`compile.wall_time + run.wall_time` exceeds `timeout * 1000`, the result is
`TLE` in phase `run` with `timed_out: true`, keeping the output Piston returned.
For a compiled language the adapter also records
`timeout_enforced_after_provider_response` in `unenforced` (contract `1.19.0`),
so the after-the-fact check is not presented as a remote deadline.
Piston health converts connection/JSON failures into `ready: false`; execution
converts them into a rejected result with
`provider_error="provider_transport_failure"`. Both paths redact configured
authorization material before returning data to an adapter.

The Piston adapter reports `backend="python"` in the version-1 result envelope
because that closed field identifies CodeCalc's adapter implementation. The
independent provider receipt identifies `provider_id="piston"`; adding Piston
to the closed backend enum would break strict version-1 schema validators.

`<host>-strict` is always discoverable for the current client OS. Without
`CODECALC_STRICT_URL` it is an unavailable, fail-closed descriptor: selecting
it returns `strict_provider_unavailable` and executes nothing. With an explicit
URL it becomes an authenticated adapter to CodeCalc's Linux strict execution
service. `CODECALC_STRICT_AUTHORIZATION` is sent only in the Authorization
header and is redacted from errors and metadata.

Before sending source, the adapter requires `/v1/health` to report a compatible
provider interface, `ready=true`, `strict=true`, `isolation_profile=gvisor-v1`,
and all of `application_kernel`, `cgroup_v2`, `namespaces`, `seccomp`,
`read_only_rootfs`, `non_root`, `capabilities_dropped`, `filesystem`, `network`,
`descendants`, and `resource_limits` as enforced. Missing controls produce
`strict_attestation_failed`; the execution endpoint is never called. Each
successful execution must repeat those controls in its receipt. Managed run
IDs are used in execute, inspect, cancel, and cleanup paths.

Cancelling a run the service has no container for answers `404` with
`reason: "no_such_run"`, and the service then refuses to execute that run. While
codecalc is still sending the run, the answer can mean that it has not arrived
yet, so `run_cancel` reports a failed cancel. Only recovery, whose run lost its
codecalc, takes it as finished and goes on to clean up. A container that has
already stopped is cancelled with `200`. So is one that was created and not
started, which is removed, unless a request for that run is in progress: that is
a `409`. Any other refusal is a `409` too, proves nothing about the run, and is
tried again later. Deleting a run answers `409` when its container could not be
removed, when Docker did not answer in time, or when a request for that run is in
progress and has no container.

After `no_such_run`, a cancel that removed an unstarted container, or a
successful `DELETE`, an execute for that run id answers `409` with
`reason: "run_ended"` and runs nothing. This holds for 15 minutes and for the
latest 4096 such ids; past the count the oldest is forgotten first. The ids are
kept in memory. A restart of the service forgets them, and also closes the
connections that a late request could come in on. A request that a proxy holds
back past any of these limits would still run.

`reason` and `status` in the service's own replies are never redacted.

codecalc allows a cancel 70 seconds and a `DELETE` 40, more than the service's
own Docker calls can take. During recovery only a failed connection, a missing
credential or an unanswered health check makes it leave all other runs of the
service for a later start; a request that gets no answer costs that run only.
Recovery starts no new request to a remote service after 5 minutes.

A run that finished but whose `DELETE` never succeeded gets it again at each
start, from the same service. Its record is kept until then. At most 256 such
records of the configured service are kept: past that the oldest are deleted and
named on stderr, and a container they left stays until the strict service
restarts. Records of another service are left alone.

A run record holds a digest of the service's scheme, host and port, and of the
path if the URL has one, but not of the credential. Do not put a secret in the
path: the digest is not salted. Only the service with that address recovers the
run. A record from before this is recovered where a service still has its
container, and left otherwise. Each start names the records it leaves for these
reasons; such a file can be deleted once nothing of the run is running at its
service any more.

The Linux service profile uses a digest-pinned executor image under Docker's
explicitly registered gVisor `runsc` runtime. It supports Linux x86_64 and
ARM64; gVisor's default `systrap` platform avoids requiring KVM. Landlock may
still harden local execution, but it is not evidence for the gVisor boundary.

### Boundary evidence, and what is measured where

The executor image is built by `docker/executor.Dockerfile` (multi-stage,
minimal, non-root, tini as an init so `codecalc-exec` is never PID 1) and
carries `codecalc-exec` plus its `blocknet.so` shim and a python3 runtime.
`scripts/build_executor_image.sh` builds it locally; `scripts/gvisor_conformance.sh`
builds it and runs the hostile-workload conformance. For the PRODUCTION execution
path the image is published to GHCR and pinned by digest — see the image-residual
note below.

What is PROVEN, on a runsc-capable host (measured on Cave, Docker 29.7.2 + runsc,
ARM64), by `tests/test_gvisor_conformance.py`:

- The workload genuinely runs under `runsc`, confirmed OUT OF BAND by
  `docker inspect .HostConfig.Runtime` — never a string the payload printed.
- A **fork bomb** is bounded by `--pids-limit`; the container terminates, is not
  OOM-killed, and leaves no host processes.
- A **memory bomb** is OOM-killed by the cgroup memory limit (exit 137), not the
  host.
- A **descendant tree** is entirely destroyed on cancellation — no leaked host
  processes or containers.
- **Egress** is blocked by `--network=none`; **filesystem** writes outside the
  bounded tmpfs are blocked by the read-only root with no host bind.

`codecalc doctor` (and the strict service at startup) call the runtime's host
probe and surface these prerequisites; `doctor --deep` adds a real startup
canary. `DockerGVisorRuntime.recover_orphans()` reconciles owned orphan
containers by their immutable run-identity label; it is invoked by the remote
strict execution service (which lives out of this repo) at that service's
startup, not by codecalc itself.

### Published, digest-pinned image (image residual — CLOSED, operator-gated)

A **registry-published, multi-architecture, DIGEST-PINNED image** is now produced
by the `publish-executor-image` workflow. One operator `workflow_dispatch`:

1. builds `docker/executor.Dockerfile` for `linux/amd64` AND `linux/arm64`
   (buildx + QEMU) and pushes it to `ghcr.io/the-40-thieves/codecalc-exec`
   (lowercase org, GHCR), authenticated with the built-in `GITHUB_TOKEN` and
   `packages: write` — no external secret; and
2. commits the immutable index digest into `docker/executor-image.lock` as
   `ghcr.io/the-40-thieves/codecalc-exec@sha256:<digest>` on a review branch.
   GitHub signs the bot commit. The workflow checks the signature, the bot's
   DCO trailer and the one-file diff before linking to the branch.

Dispatch on `main`. Open the PR from the run summary, compare the digest to
the build output and wait for all required checks. The default pin changes
only after merge. An unchanged digest needs no PR. A retry for the same
digest reuses a matching branch. Inspect conflicting edits before retrying.

`published_strict_image()` reads that lock as the production default;
`strict_execution_config()` builds the `GVisorConfig` from it. When the lock holds
no digest yet (placeholder/absent — the shipped state until the first dispatch),
the execution path **fails closed** with `StrictImageUnavailable` ("no published
strict image; run the publish-executor-image workflow"), never falling back to the
mutable local tag. `GVisorConfig` still refuses a mutable reference outright.
`strict_image()` keeps the local `codecalc-exec:strict` tag for DIAGNOSTICS
(`doctor`, `check_prerequisites`, the startup canary), which do not require a digest.

Publication requires a manual dispatch. A pull request or push cannot publish an image.

RESIDUALS, stated plainly:

- **GitHub CI cannot exercise this**: hosted runners have no `runsc`, so the
  conformance suite SKIPS there (green, with a printed reason). It is proven on
  Cave / a runsc host, not on GitHub runners.
- `--pids-limit` under gVisor bounds HOST-side tasks (the sandbox and gofer
  count too), so the process limit must leave headroom for gVisor's baseline
  (~48 is the floor on Cave); a runc-appropriate limit of 24 is too low for the
  sandbox to start.

## Versioning policy

The interface uses semantic versioning independently of the execution-result
contract:

- MAJOR: removes or changes an operation, field, capability meaning, or error
  behavior.
- MINOR: adds an optional capability, descriptor field, or request field with a
  backward-compatible default.
- PATCH: documentation and implementation corrections that do not change the
  provider wire or call contract.

A provider with an unsupported MAJOR interface version must not be registered.
Consumers ignore unknown descriptor fields and capability keys, treating
unknown capabilities as unsupported.

## Trust boundary

CodeCalc owns request normalization, provider selection, result contracts,
receipts, policy, and verification. A provider owns only the enforcement it
advertises. Provider capabilities are claims to be checked by the conformance
suite; they do not expand CodeCalc's guarantee unless that provider passes the
corresponding tests.

CodeCalc guarantees canonical requests/results, explicit unsupported errors,
credential redaction, and provider provenance. Piston owns the isolation,
installed runtimes, configured ceilings, availability, and cleanup of its
remote job environment. A successful conformance run checks observable API
behavior; it is not an audit of the remote host's sandbox configuration.
