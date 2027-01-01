"""MCP server exposing codecalc as model-usable tools.

Built on the official SDK (`mcp` 2.0), protocol revision **2026-07-28**.

Transport: stdio by default (what LiteLLM / Claude Desktop / any MCP client
spawns). Run:  python -m codecalc.server

A note on verifying the protocol version, because it is easy to get wrong:
`mcp.types.LATEST_PROTOCOL_VERSION` reads "2026-07-28" regardless of what any
given connection negotiates. A client that connects with the OLD
`ClientSession.initialize()` handshake negotiates **2025-11-25** against this
same server — 2026-07-28 removed that handshake in favour of a stateless core.
Only `mcp.Client` (mode "auto" or "2026-07-28") actually gets you the new
protocol. tests/test_mcp_protocol.py asserts the negotiated value from a real
connection for exactly that reason.
"""

from __future__ import annotations

import base64
import dataclasses
import functools
import inspect
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Annotated, Any

import anyio
from mcp.server import CacheHint, MCPServer
from mcp.server.apps import APP_MIME_TYPE
from mcp.server.mcpserver import Context
from mcp.types import (
    Completion,
    EmbeddedResource,
    Icon,
    ImageContent,
    InputRequiredResult,
    ResourceLink,
    TextContent,
    TextResourceContents,
    ToolAnnotations,
)
from pydantic import Field

from . import (
    __version__,
    apps_views,
    capabilities,
    complexity,
    confirmation,
    contract,
    doctor,
    errors,
    exact,
    execution_service,
    executor,
    grades,
    linalg,
    logic,
    ops,
    optimization,
    optional,
    packages,
    providers,
    registry,
    run_supervisor,
    runtimes,
    sessions,
    tools,
    tracing,
    translation,
    units,
)
from . import (
    audit as audit_module,
)
from . import (
    branch_reachability as branch_reachability_module,
)
from . import (
    dependencies as dependencies_module,
)
from . import (
    plan_order as plan_order_module,
)
from .mcp_middleware import (
    end_abandoned_solver_middleware,
    redact_validation_errors_middleware,
    timeout_middleware,
)

#: Bearer token for the Streamable HTTP transport. Unset means the
#: transport is loopback-only: `serve-http` REFUSES a non-loopback bind
#: without it, because a token-less bind on a routable interface exposes 53
#: unauthenticated code-execution tools to whatever the interface reaches.
#: stdio ignores this entirely — auth is HTTP middleware, and an MCP client
#: spawning the server over stdio is already inside the trust boundary.
HTTP_TOKEN_ENV = "CODECALC_HTTP_TOKEN"  # noqa: S105 -- the env var's NAME, not a credential

#: What the auth metadata advertises as this server's own URL. Only consulted
#: when a token is set. Loopback default rather than a public placeholder: the
#: package bans public URL literals (tests/test_offline.py), and the operator
#: binding a real interface knows the real URL.
HTTP_URL_ENV = "CODECALC_HTTP_URL"

#: Off by default. Set, `serve-http` validates bearer tokens as JWTs against
#: this OAuth/OIDC issuer instead of the static `CODECALC_HTTP_TOKEN` above —
#: see `_http_auth`'s precedence rule when BOTH are set. This is the resource
#: server (RS) role only: codecalc never runs its own `/authorize`/`/token`
#: endpoints, so there is no dynamic client registration surface to secure.
OAUTH_ISSUER_ENV = "CODECALC_OAUTH_ISSUER"

#: Expected `aud` claim, and the RFC 8707 "resource" this server advertises at
#: its own `/.well-known/oauth-protected-resource`. Defaults to this server's
#: own resource URL (`CODECALC_HTTP_URL` + `/mcp`) — the common case where the
#: token was minted specifically for this server, not shared with others.
OAUTH_AUDIENCE_ENV = "CODECALC_OAUTH_AUDIENCE"

#: Override the JWKS endpoint. Unset, it is discovered once at startup from
#: the issuer's `/.well-known/openid-configuration` (`codecalc/auth/`).
OAUTH_JWKS_URL_ENV = "CODECALC_OAUTH_JWKS_URL"

#: Space-separated scopes a token must carry. Unset, any successfully
#: verified token is accepted regardless of scope.
OAUTH_SCOPES_ENV = "CODECALC_OAUTH_SCOPES"


def _static_token_auth() -> dict:
    """Constructor kwargs for the static `CODECALC_HTTP_TOKEN` path, or {}.

    NO NETWORK, ever — this is deliberately blind to `CODECALC_OAUTH_ISSUER`,
    so it is safe to call at import time regardless of which subcommand is
    about to run: `doctor`, `--help`, `serve-strict`, the bare stdio server,
    or `serve-http` itself before its own OAuth-aware recomputation. See
    `_http_auth()` below for the superset that DOES know about the issuer,
    and why it must never be the thing the module-level `mcp = MCPServer(...)`
    call is built from.

    The token comparison is constant-time: a timing oracle on an auth check
    is the classic way a static token leaks.
    """
    import hmac

    from mcp.server.auth.provider import AccessToken, TokenVerifier
    from mcp.server.auth.settings import AuthSettings
    from pydantic import AnyHttpUrl

    static_token = os.environ.get(HTTP_TOKEN_ENV, "")
    if not static_token:
        return {}

    base = os.environ.get(HTTP_URL_ENV, "").strip() or "http://127.0.0.1:8000"

    class _StaticTokenVerifier(TokenVerifier):
        async def verify_token(self, presented: str) -> AccessToken | None:
            if not hmac.compare_digest(presented.encode(), static_token.encode()):
                return None
            return AccessToken(token=presented, client_id="codecalc-operator",
                               scopes=["codecalc"])

    return {
        "token_verifier": _StaticTokenVerifier(),
        "auth": AuthSettings(
            issuer_url=AnyHttpUrl(base),
            resource_server_url=AnyHttpUrl(base.rstrip("/") + "/mcp"),
            required_scopes=["codecalc"],
            # The static AccessToken carries no resource indicator to check.
            validate_token_resource=False,
        ),
    }


def _http_auth(*, oauth_issuer: str | None = None, oauth_audience: str | None = None,
                oauth_jwks_url: str | None = None, oauth_scopes: str | None = None) -> dict:
    """Constructor kwargs wiring bearer auth into the server, or {}. OAuth-aware
    superset of `_static_token_auth()` above — the ONLY function that may build
    the OAuth-issuer path, because doing so performs a REAL NETWORK CALL (JWKS
    discovery, `codecalc/auth/oauth_verifier.py`) whenever an issuer ends up
    configured.

    CALLED EXACTLY ONCE PER `serve-http` INVOCATION, from that command's own
    branch of `main()`, after argv is parsed — NEVER at module import. That is
    why the module-level `mcp = MCPServer(..., **_static_token_auth())` a few
    lines below uses the issuer-blind helper instead of this one: `doctor`,
    `--help`, `serve-strict`, and the bare stdio server all import this same
    module, and an operator whose shell profile sets `CODECALC_OAUTH_ISSUER`
    for `serve-http` sets it for THOSE invocations too — none of which touch
    HTTP auth at all. A DNS lookup and an HTTP round trip on every `codecalc
    doctor` because of a variable that command never reads is exactly the
    "declared but not enforced where it matters" failure this repo's own
    AUDIT.md keeps finding, pointed at network access instead of a permission.

    Every `oauth_*` keyword left `None` falls back to its environment
    variable — `serve-http`'s CLI flags are what pass these explicitly, so a
    flag overrides the env only where actually given. `main()`'s serve-http
    branch calls this — and reassigns `mcp.settings.auth`/`mcp._token_verifier`
    from the result via `_apply_oauth_auth()` below, right before `mcp.run()`
    — ONLY when an issuer ends up configured; when it does not, `mcp` keeps
    exactly what `_static_token_auth()` already gave it at import, untouched.
    `Settings` is a plain pydantic model — mutable — and the SDK only reads
    `.settings.auth`/`._token_verifier` lazily, inside `streamable_http_app()`,
    which does not run until `mcp.run` is called; that laziness is what makes
    reassigning them there, instead of at import, actually take effect.

    Precedence when BOTH `CODECALC_HTTP_TOKEN` and an issuer are configured:
    **the issuer wins**. Only a JWT that verifies against it is accepted; the
    static token is not treated as a second valid credential — presenting it
    fails JWT decoding like any other garbage bearer value — and a warning is
    printed to stderr so a leftover token in the environment does not read as
    "also still active". Rationale: an operator who added `--oauth-issuer`
    almost certainly means to move OFF the static token, and silently
    accepting either would leave the weaker credential live with no signal
    that it still works.

    Raises `ValueError` (a malformed or non-HTTPS issuer/JWKS URL, a
    discovery document with no `jwks_uri`) or `OSError` (DNS/connection
    failure reaching the issuer) when an issuer is configured and building it
    fails. `main()`'s serve-http branch is expected to catch both and fail
    closed with a clear message — refusing to start a server no token could
    ever pass beats starting one that is quietly unauthenticated.
    """
    import sys

    from mcp.server.auth.settings import AuthSettings
    from pydantic import AnyHttpUrl

    if oauth_issuer is None:
        oauth_issuer = os.environ.get(OAUTH_ISSUER_ENV, "").strip()

    if not oauth_issuer:
        return _static_token_auth()

    oauth_issuer = oauth_issuer.rstrip("/")

    # Lazy, and from codecalc/auth/ rather than a top-level import: this
    # module is the ONE outbound HTTP path here (JWKS discovery), gated
    # behind explicit `--oauth-issuer` configuration — see
    # codecalc/auth/__init__.py for why it cannot live at top level.
    from .auth.oauth_verifier import JWTTokenVerifier, discover_jwks_uri, require_https_or_loopback

    require_https_or_loopback(oauth_issuer, what="--oauth-issuer")

    base = os.environ.get(HTTP_URL_ENV, "").strip() or "http://127.0.0.1:8000"
    resource_url = base.rstrip("/") + "/mcp"
    if oauth_audience is None:
        oauth_audience = os.environ.get(OAUTH_AUDIENCE_ENV, "").strip()
    oauth_audience = oauth_audience or resource_url
    if oauth_jwks_url is None:
        oauth_jwks_url = os.environ.get(OAUTH_JWKS_URL_ENV, "").strip()
    if oauth_scopes is None:
        oauth_scopes = os.environ.get(OAUTH_SCOPES_ENV, "").strip()
    required_scopes = oauth_scopes.split() if oauth_scopes else None

    if os.environ.get(HTTP_TOKEN_ENV, ""):
        print(
            "codecalc serve-http: both CODECALC_OAUTH_ISSUER and CODECALC_HTTP_TOKEN "
            "are set. The issuer wins — only a JWT that verifies against it is "
            "accepted, and the static CODECALC_HTTP_TOKEN value is REJECTED like "
            "any other invalid bearer token. Unset one to silence this warning.",
            file=sys.stderr,
        )

    jwks_url = oauth_jwks_url or discover_jwks_uri(oauth_issuer)
    return {
        "token_verifier": JWTTokenVerifier(
            issuer=oauth_issuer, audience=oauth_audience, jwks_url=jwks_url,
        ),
        "auth": AuthSettings(
            issuer_url=AnyHttpUrl(oauth_issuer),
            resource_server_url=AnyHttpUrl(oauth_audience),
            required_scopes=required_scopes,
            # JWTTokenVerifier checks `aud` against this exact audience and
            # returns it as the token's resource.
            validate_token_resource=True,
        ),
    }


def _apply_oauth_auth(mcp_server: object, auth_kwargs: dict) -> None:
    """Reassign `mcp_server.settings.auth` / `mcp_server._token_verifier`
    from `_http_auth()`'s (oauth-branch) result.

    A small helper rather than the two assignments inline, and ONLY called
    by `main()`'s serve-http branch when an issuer is actually configured
    (never for the static-token/no-auth path — see that branch's own
    comment for why). The reason for the helper at all:
    tests/test_execution_service.py drives `main()` against lightweight
    `RecordingMCPServer` doubles that expose only `.run()`, and a bare
    `mcp.settings.auth = ...` against one of those failed with a plain
    `AttributeError` three stack frames away from the actual cause. Every
    real caller is `mcp.server.mcpserver.server.MCPServer`, which has both
    attributes; this exists for the day that stops being true — a test
    double, or a future SDK shape change — and turns that into one
    `RuntimeError` naming what is missing, caught by the same fail-closed
    handling as every other OAuth-configuration failure in serve-http's
    branch of `main()`.
    """
    settings = getattr(mcp_server, "settings", None)
    if settings is None or not hasattr(mcp_server, "_token_verifier"):
        raise RuntimeError(
            f"{type(mcp_server).__name__} has no '.settings'/'._token_verifier' "
            "to configure OAuth auth on — expected the real "
            "mcp.server.mcpserver.server.MCPServer"
        )
    settings.auth = auth_kwargs.get("auth")
    mcp_server._token_verifier = auth_kwargs.get("token_verifier")


_provider_registry = providers.configured_registry()
# Unconditional. Previously built only when a "managed_runs"
# provider (today: RemoteStrictExecutionProvider) was configured, because the
# only consumer was ExecutionService.execute()'s managed-provider branch,
# which itself checks `self.supervisor is None` before using it — so building
# one for every OTHER provider selection was a genuine no-op. run_submit/
# run_inspect/run_cancel below are the first consumer that needs a supervisor
# for the DEFAULT `local` provider too (RunSupervisor.start() already runs a
# non-managed provider's plain `execute()` on a thread-pool worker — see its
# own docstring — so nothing about managed_runs is actually required here).
_run_state_dir = Path(os.environ.get(
    "CODECALC_RUN_STATE_DIR", Path.home() / ".codecalc" / "runs"
))


def _positive_int_env(name: str, default: int) -> int:
    """A positive integer from the environment, or `default` — never a raise.

    `int(os.environ.get(NAME, "64"))` defaults only when the variable is
    ABSENT. Set-but-EMPTY is a different thing and a common one: `export
    CODECALC_MAX_ACTIVE_RUNS=` in a shell profile, a blank value in a compose
    file or a systemd `Environment=` line all produce it, and it reached
    `int("")` -> ValueError at MODULE IMPORT with nothing above it to catch —
    the server did not start at all. Non-numeric and non-positive values did
    the same thing one line later, since RunSupervisor rejects a
    max_active_runs that is not positive.

    Falls back rather than refusing to start, because the failure this
    replaces was itself a refusal to start over a knob nobody has to set —
    but LOUDLY on stderr, so an operator who meant to raise the cap is not
    left believing a typo took effect. Same shape as the allowlist
    empty-string handling in `packages`, which treats a blank entry as absent
    instead of as a value.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        import sys
        print(f"codecalc: ignoring {name}={raw!r} — expected a positive "
              f"integer; using the default of {default}", file=sys.stderr)
        return default
    return value


#: Admission cap for run_submit (fix round, review Important #3a).
#: Bounds RunSupervisor's in-memory run table and thread pool against an
#: unbounded burst of submissions, or a caller that never inspects/cancels
#: what it starts — nothing else on this path rejects a submission. 64
#: matches RunSupervisor's own constructor default; the env var lets an
#: operator raise or lower it without a code change, same pattern as
#: CODECALC_RUN_STATE_DIR above.
_max_active_runs = _positive_int_env("CODECALC_MAX_ACTIVE_RUNS", 64)
_run_supervisor = run_supervisor.RunSupervisor(
    _provider_registry, state_dir=_run_state_dir, max_active_runs=_max_active_runs
)


#: How long startup waits for recovery before serving anyway. A remote provider
#: gets over a minute a call and there may be many records, so one that does not
#: answer would otherwise hold the server back past a client's own startup timeout.
_RECOVERY_WAIT_S = 5.0


def _recover_on_start() -> list[str]:
    """Recover runs whose owner died. Called by `main()` when a server is about
    to run, never on import: `codecalc status`, a test, or any other importer
    is not a restart and must not touch the journal.

    The ids recovered within `_RECOVERY_WAIT_S`; empty if it is still going, in
    which case it finishes in the background, or ends with the process and is
    done again at a later start."""
    supervisor = _run_supervisor
    if supervisor is None:
        return []
    recovered: list[str] = []
    worker = threading.Thread(
        target=lambda: recovered.extend(supervisor.recover_orphans()),
        name="codecalc-recover", daemon=True)
    worker.start()
    worker.join(_RECOVERY_WAIT_S)
    return list(recovered)


# one append-only audit sink for broker decisions and security-relevant
# side effects (denied capability, refused install, cleanup). Defaults to
# ~/.codecalc/audit/audit.log; CODECALC_AUDIT_LOG relocates it, or disables it
# when set empty. Best effort — a write failure never fails a run.
def _audit_secrets() -> tuple[str, ...]:
    """The provider-auth credential VALUES to redact by value from audit events.

    Events carry only metadata today, so nothing leaks — but the "redacted of
    secrets" guarantee has to be ARMED to exist. The same env vars the providers
    read for their Authorization headers are registered here, both the whole
    header value and its credential portion (after the scheme), mirroring how
    PistonExecutionProvider / RemoteStrictExecutionProvider build their own
    redaction sets.
    """
    values: set[str] = set()
    for env_name in (providers.STRICT_AUTHORIZATION_ENV,
                     providers.PISTON_AUTHORIZATION_ENV, HTTP_TOKEN_ENV):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            values.add(raw)
            values.add(raw.split(maxsplit=1)[-1])  # the credential after "Bearer "
    return tuple(v for v in values if v)


_audit_log = audit_module.from_env(secrets=_audit_secrets())
_execution_service = execution_service.ExecutionService(
    _provider_registry, supervisor=_run_supervisor, audit=_audit_log
)
_session_service = execution_service.SessionService(audit=_audit_log)


# ── The server's own icon (2025-11-25+) ──────────────────────────────────────
#
# SERVER-LEVEL ONLY. This used to also apply a per-GROUP icon to every tool
# (`Tool.icons`, via `_tool()`'s `d_kwargs.setdefault("icons", ...)`) — pulled
# after measuring the real cost: only 6 DISTINCT icons exist, but `Tool.icons`
# is a per-TOOL field, so each tool's own copy repeats the full base64
# payload on the wire, and base64 tokenizes far worse than prose under a BPE
# encoder. Measured: +6,665 tokens (o200k_base) on the full served
# `tools/list` payload for a server whose whole pitch is that tool SELECTION
# accuracy matters (see README's "Tool-definition token cost" table, and
# #118/`docs/design/2026-08-10-tool-facade.md`'s reasoning against paying
# that kind of cost for anything less than a real fix). The server-level
# icon below survives: it rides on `initialize`, once per CONNECTION, not
# once per tool — a fundamentally different, negligible cost shape.
#
# Inline `data:image/svg+xml;base64,...` — no external URL (a remote `src`
# means every client that renders an icon fetches from wherever this string
# points, which is exactly the phone-home shape tests/test_offline.py exists
# to ban; a self-contained data URI has no such fetch). A single monochrome
# `<path>` (`fill="currentColor"`, so it inherits the client's own theme
# rather than fighting it) in a 16x16 viewBox, evenodd cutout for the hole —
# well under 300 bytes, base64 included.
#
# The SVG namespace attribute below is a literal, plain string — NOT split
# to dodge tests/test_offline.py's outbound-URL scan. That scan bans a
# hardcoded phone-home endpoint; this is an XML namespace declaration every
# valid standalone SVG document carries and nothing in this codebase (or any
# SVG renderer) ever fetches. It is named explicitly in that test's own
# `_URL_EXEMPTIONS` allowlist, the same mechanism already used for
# example.com/localhost/127.0.0.1 — see the comment there for why.
def _svg_icon(path_d: str, *, attrs: str = 'fill="currentColor"', rule: str | None = None) -> Icon:
    ns = "http://www.w3.org/2000/svg"
    fill_rule = f' fill-rule="{rule}"' if rule else ""
    svg = f'<svg xmlns="{ns}" viewBox="0 0 16 16"><path{fill_rule} {attrs} d="{path_d}"/></svg>'
    data = base64.b64encode(svg.encode("ascii")).decode("ascii")
    # `mime_type`/`sizes` both left unset: the `data:image/svg+xml;...` src
    # already states its own MIME type (`mime_type` is documented as an
    # "override if the source MIME type is MISSING or generic" — it is
    # neither here), and an absent `sizes` already means "any size" per
    # `Icon.sizes`'s own docstring. Both fields would only re-state what
    # `src` already carries.
    return Icon(src=f"data:image/svg+xml;base64,{data}")


#: The server's own icon (`MCPServer(icons=[...])`) — a circle with a
#: plus-shaped cutout (evenodd).
_SERVER_ICON = _svg_icon(
    "M8 0a8 8 0 100 16A8 8 0 008 0zm-1.5 4h3v2.5H13v3H9.5V13h-3V9.5H3v-3h3.5z",
    rule="evenodd",
)

#: `website_url` (MCPServer construction below) — a plain literal, NOT split
#: to dodge tests/test_offline.py's outbound-URL scan. It is this
#: repository's own homepage, published as metadata for a client to show a
#: human; codecalc's own runtime never issues a request to it. Named
#: explicitly in that test's `_URL_EXEMPTIONS` allowlist, same mechanism as
#: `_svg_icon`'s xmlns above.
_WEBSITE_URL = "https://github.com/The-40-Thieves/codecalc"

mcp = MCPServer(
    name="codecalc",
    version=__version__,
    icons=[_SERVER_ICON],
    website_url=_WEBSITE_URL,
    # ttlMs/cacheScope became REQUIRED on list and read results in 2026-07-28
    # (SEP-2549). They are a freshness hint that lets a client cache instead of
    # re-listing; "public" is right here because this server has no per-caller
    # authorization, so one client's tool list is every client's.
    #
    # These are silently dropped on a legacy (2025-11-25) connection — verified:
    # the same server returns ttl_ms=0/private under the old handshake and
    # 60000/public under 2026-07-28. Do not read a zero here as "not configured".
    cache_hints={
        "tools/list": CacheHint(ttl_ms=60_000, scope="public"),
        "resources/list": CacheHint(ttl_ms=10_000, scope="public"),
        "resources/templates/list": CacheHint(ttl_ms=60_000, scope="public"),
        # resources/read is per-session workspace content and changes as
        # executed code writes files, so it must not be cached.
        "resources/read": CacheHint(ttl_ms=0, scope="private"),
        "server/discover": CacheHint(ttl_ms=60_000, scope="public"),
    },
    # Redaction outermost: it is the last thing to see a result before it
    # leaves this process, so it runs on whatever the timeout middleware (or
    # anything else in the chain) ultimately returns, not just what the
    # tool handler itself produced.
    middleware=[redact_validation_errors_middleware, timeout_middleware,
                end_abandoned_solver_middleware],
    # Bearer auth for the HTTP transport, absent unless CODECALC_HTTP_TOKEN is
    # set. Inert over stdio either way. The OAuth-issuer path is deliberately
    # NOT built here — `_static_token_auth()`, not `_http_auth()` — because
    # this line runs at IMPORT for every subcommand (doctor, --help, the bare
    # stdio server, ...), and only `serve-http` may pay `_http_auth()`'s real
    # network call (JWKS discovery) when an issuer is configured. See both
    # functions' docstrings.
    **_static_token_auth(),
    # `instructions` is metadata every MCP client receives on connect, before
    # it has called a single tool — the least invasive surface to put backend
    # visibility on. list_languages() was the other candidate and was
    # rejected: it returns a `list[dict]`, one entry per language, with no
    # natural top-level slot for a server-wide field, and a caller only sees
    # it if they think to call that specific tool.
    #
    # Left `None` HERE on purpose: at this point in the module, `_tool()`
    # has not been installed yet and not one `@mcp.tool()` line below has
    # run, so neither `_ACTIVE_GROUPS` nor `TOOL_GROUPS` exist yet either. A
    # PR #299 review caught the first version of this hardcoding "52 tools
    # in 6 groups" and every tool name into a literal built HERE, at import
    # time — correct only for the unconfigured default. A
    # `CODECALC_TOOLS=core` (calculator only) or `dev` process still
    # registers a SUBSET of tools/groups, decided later by `_active_groups()`
    # below, but that static string kept advertising z3_check/execute_code/
    # sessions tools/groups the process never registers. `_install_instructions()`,
    # called at the bottom of this module after the last `@mcp.tool()` line
    # has executed, replaces this with a routing map built from what
    # actually got registered — see it and `_GROUP_ROUTING_TEXT` there.
    instructions=None,
)


# ── Argument completion (completion/complete) ───────────────────────────────
#
# The 2026-07-28 wire only lets a completion request name a PROMPT or a
# RESOURCE TEMPLATE (`mcp_types.CompleteRequestParams.ref:
# ResourceTemplateReference | PromptReference` — no `ref/tool` variant
# exists in the spec), and this server has one resource template
# (`codecalc://session/{session_id}/files/{+path}`) and no prompts. A tool
# argument therefore has no `ref` of its own to hang a completion off — so
# this dispatches on `argument.name` alone, the one thing every caller of
# `mcp.complete()` supplies regardless of which tool or template it is
# completing for, and ignores `ref`/`context` entirely. tests/
# test_mcp_protocol.py drives this the same way a real client would: a raw
# `complete()` call naming the session-file template as `ref` and one of
# the five argument names below.
def _completion_languages() -> list[str]:
    """Every registry key plus every alias, e.g. "py" alongside "python3"."""
    values = set(registry.LANGUAGES)
    for aliases in registry.ALIASES.values():
        values.update(aliases)
    return sorted(values)


def _completion_units() -> list[str]:
    return units.list_units()["units"]


def _completion_providers() -> list[str]:
    return [d["provider_id"] for d in _provider_registry.descriptors()]  # already sorted


def _completion_session_ids() -> list[str]:
    return sorted(s["session_id"] for s in _session_service.list_sessions()["sessions"])


def _completion_run_ids() -> list[str]:
    if _run_supervisor is None:
        return []
    return sorted(_run_supervisor.known_run_ids())


#: argument name -> zero-arg callable returning every candidate value
#: (unsorted callers already sort; unfiltered — the handler below applies
#: the caller's prefix). One entry per tool-argument NAME this server
#: completes, not per tool: several tools share an argument name
#: (`language` alone appears on execute_code, benchmark, session_start...)
#: and this serves all of them from the same list.
_COMPLETERS = {
    "language": _completion_languages,
    "unit": _completion_units,
    "provider": _completion_providers,
    "session_id": _completion_session_ids,
    "run_id": _completion_run_ids,
}

#: `mcp_types.Completion.values`'s own documented ceiling: "Must not exceed
#: 100 items." Enforced here rather than trusted to the SDK, so `total`/
#: `has_more` stay accurate even if a future list of languages or live
#: sessions grows past it.
_COMPLETION_LIMIT = 100


@mcp.completion()
async def _complete_argument(ref, argument, context):
    """Prefix-complete `language`/`unit`/`provider`/`session_id`/`run_id`.

    Prefix-only, and case-sensitive except for unit names, where the point of
    completing `gb` is to be offered `GB` and `Gb` (no fuzzy/substring matching — the SDK's own
    `Completion.values` contract is a ranked list of exact continuations, not
    a search result). `total` is the FULL match count before the 100-item
    cap; `has_more` is only true when the cap actually dropped something, so
    a caller can tell "100 shown, 100 total" (has_more=False) from "100
    shown, 140 total" (has_more=True).
    """
    getter = _COMPLETERS.get(argument.name)
    if getter is None:
        return None
    prefix = argument.value or ""
    try:
        candidates = getter()
    except Exception:
        # A getter reads live server state (sessions, run supervisor,
        # provider registry) — a raise there is this handler's problem to
        # absorb, not a reason to surface a raw internal error to a client
        # that only asked for completions. Same empty shape the SDK itself
        # returns when a completion handler answers `None`.
        return Completion(values=[], total=None, has_more=None)
    if argument.name == "unit":
        low = prefix.lower()
        # A whole name before a longer one (`kw`: kW, not kwh_), then the capitals as
        # typed (`mW` before MW).
        matches = sorted((v for v in candidates if v.lower().startswith(low)),
                         key=lambda v: (v.lower() != low, not v.startswith(prefix)))
    else:
        matches = [v for v in candidates if v.startswith(prefix)]
    values = matches[:_COMPLETION_LIMIT]
    return Completion(values=values, total=len(matches), has_more=len(matches) > len(values))


# ── Session-mutation notifications (resources/list-changed, resource/updated) ─
#
# `ctx.notify_resources_changed()`/`ctx.notify_resource_updated(uri)` are
# coroutines that publish onto a `subscriptions/listen` stream (2026-07-28,
# SEP-2575) — but every tool below is a plain synchronous `def`, which the
# SDK runs via `anyio.to_thread.run_sync` (`mcp_middleware.py`'s own module
# docstring: "the SDK runs them on a worker thread"), not on the event loop
# that owns those coroutines. `anyio.from_thread.run(...)` is the documented
# bridge back from an anyio worker thread to its event loop, blocking this
# worker thread (never the loop) until the notification is published. Best
# effort, same shape as `execute_code_stream`'s own `report_progress`
# wrapper above: a client that never opened a listen stream gets no error
# and no notification, and a publish failure never fails the tool call it
# rode in on.
#
# `resources/list` itself carries a 10s cache TTL (`cache_hints=` on the
# `MCPServer(...)` construction above) — a client that refetches inside that
# window can still see stale content even though the notification arrived
# immediately; the TTL is a caching hint, not a guarantee this notification
# supersedes.
def _notify_resources_changed(ctx: Context) -> None:
    if ctx is None:
        return
    try:
        anyio.from_thread.run(ctx.notify_resources_changed)
    except Exception:
        # Notification is best-effort; caller session does not depend on client ACK.
        pass


def _notify_resource_updated(ctx: Context, uri: str) -> None:
    if ctx is None:
        return
    try:
        anyio.from_thread.run(ctx.notify_resource_updated, uri)
    except Exception:
        # Notification is best-effort; caller session does not depend on client ACK.
        pass


def _sync_progress(ctx: Context):
    """A SYNCHRONOUS `(done, total, message)` callback bound to `ctx`, for
    passing into `tools.benchmark`/`tools.compare_execution`/
    `optimization.verify_optimization` — all three are plain synchronous
    functions with no SDK dependency of their own (see `tools.ProgressFn`'s
    own comment), so the bridge to `ctx.report_progress` (a coroutine) lives
    here, the same `anyio.from_thread.run(...)` pattern
    `_notify_resources_changed` above uses. Returns a no-op when `ctx` is
    None, same as every other best-effort helper in this file.
    """
    if ctx is None:
        return lambda done, total, message: None

    def _progress(done: int, total: int, message: str) -> None:
        try:
            anyio.from_thread.run(ctx.report_progress, float(done), float(total), message)
        except Exception:
            # Progress reporting is best-effort; do not interrupt computation.
            pass

    return _progress


def _coded(fn):
    """Attach an error code to any failing dict a tool returns.

    Wraps at REGISTRATION so all 53 tools are covered by one change instead of
    121 edits at the return sites. The first attempt put this on
    `guarded_call`, which measured 0 of 8 on the most reachable failures
    because those paths return rather than raise — see errors.py.

    Codes attached here are inferred from the message and marked
    `code_inferred: true`. That is a weaker claim than one chosen at a raise
    site, and the label is what keeps the two distinguishable.
    """
    # THE contract stamp goes here too, and this — not executor.execute — is the
    # only place that reaches every result.
    #
    # The first version stamped `contract_version` inside executor.execute,
    # reasoning that both backends pass through it. Both EXECUTOR backends do.
    # Three tool surfaces do not: compact_result rebuilds the dict afterwards,
    # the native streaming path returns the executor's JSON directly, and
    # `execute_code(session_id=...)` routes to a warm worker that never calls
    # executor.execute at all. All three returned unversioned results while the
    # documentation said every result carries a version.
    #
    # This wrapper is applied to all 53 tools, so stamping here makes that claim
    # true by construction. `stamp` uses setdefault, so the executor's own stamp
    # is not overwritten and the two cannot disagree.
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _async(*args, **kwargs):
            return contract.stamp(errors.ensure_code(await fn(*args, **kwargs)))
        return _async

    @functools.wraps(fn)
    def _sync(*args, **kwargs):
        return contract.stamp(errors.ensure_code(fn(*args, **kwargs)))
    return _sync


# Rebind `mcp.tool` rather than renaming 53 decorator lines. The rename was the
# first attempt and broke four suites plus the CI round-trip check, all of which
# count declarations with `grep -c '^@mcp\.tool'` and read 0 against 53 served.
# That identity is load-bearing here, so the change that preserves it is the
# right one: every `@mcp.tool()` below is unchanged and every counter still
# works, while the wrapper is applied underneath.
_mcp_tool = mcp.tool


# ── tool GROUPS, so a client can register a slice of the full ───────────
# surface instead of paying its full ~9.2k-token tools/list cost. This is NOT
# the facade docs/design/2026-08-10-tool-facade.md rejected: every tool a
# group activates keeps its own name, its own typed schema and its own
# approval boundary. A group that is not active simply never calls
# `_mcp_tool(...)` for its tools — they do not exist on this server at all,
# so a client cannot invoke one it cannot see either (the facade's flaw #2:
# hiding a tool from list_tools does not hide it from call_tool). See the
# README's "Reducing the tool surface" section.
KNOWN_GROUPS = frozenset({
    "calculator",   # exact/symbolic arithmetic, units, bit/programmer-mode
    "verification", # equivalence/optimisation proofs, SMT, edge-case diff
    "execution",    # language/runtime discovery, one-shot code execution
    "sessions",     # persistent sessions, workspace files, background runs
    "analysis",     # complexity + benchmarking + function extraction
    "admin",        # package installs, runtime updates
})

#: A named bundle of groups, so an operator can write one word instead of
#: enumerating groups. Preset names are deliberately disjoint from
#: KNOWN_GROUPS — see `_active_groups` — so `CODECALC_TOOLS=core` can never
#: be mistaken for a (nonexistent) group literally named "core".
PRESETS: dict[str, frozenset[str]] = {
    "core": frozenset({"calculator"}),
    "dev": frozenset({"calculator", "execution", "verification", "analysis"}),
    "full": frozenset(KNOWN_GROUPS),  # explicit spelling of the default
}

#: Comma-separated group and/or preset names. Empty/unset = every group, which
#: is also what makes the default registration count the full tool surface —
#: the invariant scripts/check_tool_groups.py and the round-trip tests both
#: depend on.
TOOLS_ENV = "CODECALC_TOOLS"

#: tool name -> its group, populated by `_tool` below as each `@mcp.tool()`
#: line executes. Covers every declared tool regardless of whether its group
#: is active, so `doctor` can describe the groups a caller is NOT seeing —
#: complete only once this module has finished importing.
TOOL_GROUPS: dict[str, str] = {}

#: Tool clusters Glama's public v0.5.0 review named as lexically
#: indistinguishable from a description alone — a model reading `tools/list`
#: could not tell `calc_exact` from `evaluate_expression`, or either from a
#: satisfiability check, without opening the docstrings. Kept as data here,
#: not just prose in each docstring, so tests/test_tool_meta.py can assert
#: every member's description names at least one of its own siblings
#: without hand-copying (and silently drifting from) this exact list.
#:
#: The 2026-09-08 merge folded four bit-twiddling tools into one
#: `bits(mode=...)` tool, and four symbolic-algebra tools into one
#: `symbolic(op=...)` tool — see docs/design/2026-08-10-tool-facade.md's
#: "Scope amendment on tool count". The eight old names stayed registered
#: as deprecated aliases for one minor release and were retired in 0.12.0
#: (CHANGELOG.md). `bits` and `symbolic` now each have no lexically-similar
#: sibling of their own, so the two clusters that existed only to flag
#: `bits`/`symbolic` against their own retired aliases are gone; the one
#: cluster below survives because `solve` is still a `symbolic` op and
#: "z3_check vs. solve for x" is exactly the confusion Glama named.
DESCRIPTION_CLUSTERS: tuple[frozenset[str], ...] = (
    frozenset({"evaluate_expression", "calc_exact", "symbolic", "z3_check"}),
)


# ── Per-tool ToolAnnotations (readOnlyHint/destructiveHint/idempotentHint/ ─
# openWorldHint), so a client can approve or auto-run by the
# tool's actual behaviour instead of by name. Evidence for how the SDK wires
# this: `mcp.server.mcpserver.tools.base.Tool.from_function` takes
# `annotations: ToolAnnotations | None` and stores it on the `Tool`; the
# server's `list_tools()` copies it straight onto the wire `MCPTool.annotations`
# (mcp/server/mcpserver/server.py:490-493, `mcp` 2.0.0, verified against the
# installed venv, not assumed from docs).
#
# GROUP_ANNOTATIONS is the default for every tool in a group; a tool whose
# actual behaviour differs from its group's default gets an entry in
# TOOL_ANNOTATION_OVERRIDES instead of a bespoke `annotations=` at its own
# `@mcp.tool()` line, so a reviewer sees every value in two tables rather than
# scattered across 53 call sites. `_tool()` below resolves
# `TOOL_ANNOTATION_OVERRIDES.get(name, GROUP_ANNOTATIONS[group])`.
#
# `calculator` is 25/25 pure — exact/symbolic arithmetic, unit conversion,
# bit twiddling — none of it touches a filesystem, a subprocess or a socket,
# so the whole group takes the same annotation with zero overrides.
# `admin` is 2/2 the opposite: both tools change the host (package installs,
# runtime upgrades) and both fetch from a registry, so the group default IS
# the honest value for both members too.
#
# The other four groups are mixed, and the override table says why for each
# entry rather than asserting it. Two entries below deliberately depart from
# codecalc's ticket text after reading the code it was written against:
#   * `compare_edge_cases` was proposed alongside `z3_check`/`algebraic_equiv`
#     as read-only, but translation.py:225-260 shows it calls the same `_run`
#     -> `executor.execute` path `verify_translation` does — it EXECUTES every
#     snippet it is given, so it gets verify_translation's annotation, not
#     z3_check's.
#   * `verify_translation`/`verify_optimization` were proposed with
#     `open_world_hint=False` on the claim that "network is refused by
#     default". Measured: neither passes `no_net` to `executor.execute` at
#     all (translation.py:29, optimization.py:315), and `executor.execute`'s
#     own default is `no_net=False` (executor.py:1434-1436) — the same default
#     `execute_code` has. Nothing in this codebase refuses network by default;
#     `open_world_hint=True` is the value that matches what the code does, not
#     what a client might assume from the name "verify".
GROUP_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "calculator": ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    "verification": ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    "execution": ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    "sessions": ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    "analysis": ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    "admin": ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True),
}

#: tool name -> its annotation, for every tool whose behaviour differs from
#: its group's GROUP_ANNOTATIONS default. `_open_world` tools below default
#: `no_net=False` (network reachable) or accept no `no_net` parameter at
#: all — see the module docstring above for the two corrections this made
#: against the ticket text, and the `no_net` reasoning it is built on.
TOOL_ANNOTATION_OVERRIDES: dict[str, ToolAnnotations] = {
    # verification: these three execute caller-supplied code across one or two
    # languages, unlike z3_check/algebraic_equiv's pure symbolic evaluation.
    "verify_translation": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "verify_optimization": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "compare_edge_cases": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    # execution: these three run the caller's code with the network reachable
    # by default (no_net=False); runtimes_status stays read-only (it changes
    # nothing on this machine) but genuinely contacts each package manager's
    # remote index, so open_world_hint is True where the group default is False.
    "execute_code": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "execute_code_stream": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    # trace_execution runs the caller's code through the identical executor
    # path execute_code does (see codecalc/tracing.py) — same reasoning,
    # same override.
    "trace_execution": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "compare_execution": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "runtimes_status": ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True),
    # sessions: session_start/run/run_submit mutate (new session, new run)
    # but do not destroy anything; session_write_file/session_stop/run_cancel
    # DO destroy something irrecoverably — write_file has no existence check
    # (sessions.py's `write_file` overwrites whatever was already at `path`
    # unconditionally, so a second call can permanently discard the first
    # call's content) and session_stop/run_cancel tear down a live resource —
    # the same "irrecoverable loss" reasoning applies to all three.
    # session_stop/run_cancel are also idempotent by construction
    # (sessions.py:1132's `.pop(id, None)`; run_cancel's idempotency on an
    # already-finished run is asserted directly by tests/test_mcp_all.py);
    # session_write_file is idempotent too — the same (session_id, path,
    # content) call twice leaves the file in the same state, no additional
    # effect. session_run and run_submit reach the network the same way
    # execute_code does — session_run takes no `no_net` parameter at all,
    # and run_submit's defaults to False.
    "session_start": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    "session_write_file": ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
    # session_delete_file (GH #325): destroys a file irrecoverably, same
    # bucket as session_write_file/session_stop/run_cancel above.
    # idempotent_hint=True for the same ENVIRONMENT-effect reasoning those
    # two use, not response-identity: the first call removes the file and
    # every call after it finds nothing left to remove (a coded
    # not-found refusal, deliberately — see sessions.delete_file's
    # docstring — not a silent no-op), so the WORKSPACE converges to
    # "file absent" after one call and stays there, the same "no additional
    # effect" state run_cancel's already-finished-run refusal reaches.
    "session_delete_file": ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
    "session_run": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "run_submit": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "session_stop": ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
    "run_cancel": ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
    # session_snapshot is ONE tool covering four actions with different
    # destructive/idempotent shapes: action="save"/"list" destroy nothing
    # (save only ever ADDS a new archive; list only reads), while
    # action="restore" with replace=True wipes an existing workspace before
    # re-extracting into it, and action="delete" permanently removes an
    # archive. ToolAnnotations describes the TOOL, not a per-call argument
    # combination, so this carries the worst case across all four the same
    # way session_write_file's single annotation already covers both "create
    # a new file" (harmless) and "overwrite an existing one" (irrecoverable)
    # under one destructive_hint=True. `idempotent_hint=False` for the same
    # reason session_start has it: action="save" mints a fresh snapshot_id
    # every call even with identical arguments, and action="restore" without
    # replace=True mints a fresh session_id every call — neither settles into
    # a repeatable end state the way action="list"/"delete" alone would.
    "session_snapshot": ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False),
    # analysis: both execute code (benchmark runs the snippet at each size;
    # extract_function runs the extracted program), unlike analyze_complexity's
    # static structural pass.
    "benchmark": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
    "extract_function": ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True),
}

# `run_inspect`, `session_files` and `session_artifacts` are NOT in the table
# above — they take the `sessions` group's read-only default, and stay there
# on purpose despite a real side effect each of them can trigger:
#   * `run_inspect`, on a run whose future has already completed, collects
#     the result and PRUNES the on-disk run journal
#     (run_supervisor.py's `_collect`/`_prune`, called from `inspect()`).
#   * `session_files`/`session_artifacts` both call `sessions.py`'s
#     `_reap_then_note`, which tears down an ALREADY idle-expired worker
#     ("F4: reap an expired worker, never revive it") before listing.
# Neither creates, destroys or changes anything a caller asked for or would
# notice as new state — both are finalizing a run/session that was already
# over (a completed future, an idle-expired worker past its own TTL) as a
# side effect of reading its current state, not a mutation the read caused.
# That is why `read_only_hint` stays True: the judgement is recorded here so
# a future change to either function re-reads this reasoning instead of
# re-deriving it, or worse, assuming no side effect exists at all.


def _default_title(name: str) -> str:
    """A human-readable `title` derived from the tool name.

    `mcp.tool(title=...)` is a first-class SDK kwarg (`Tool.from_function`,
    `mcp/server/mcpserver/tools/base.py`) that reaches the wire as `MCPTool.title`
    — a display string separate from `name` (still the identifier a client
    calls) and from `description` (still the full docstring). Derived rather
    than hand-typed at each of 53 call sites, so it cannot drift from the name
    the way a hand-typed string could.
    """
    return name.replace("_", " ").title()


# ── Server-side policy metadata, `_meta` on the wire. ───────────────────────
# Claude Code's MCP docs (retrieved 2026-09-07; URL in README's "Tool-definition
# token cost" section — tests/test_offline.py bans a literal URL from this
# package, the same ban that keeps codecalc from phoning home):
#   * `anthropic/requiresUserInteraction: true` forces a permission prompt on
#     every call, even under acceptEdits/auto/bypassPermissions (v2.1.199+).
#   * `anthropic/alwaysLoad: true` keeps a tool loaded when a client defers
#     the rest of the surface (tool search / progressive disclosure) — meant
#     for "your 3-5 most frequently used tools".
#   * `anthropic/maxResultSizeChars` caps how much of a result the client
#     keeps before truncating.
# `meta=` is a first-class `mcp.tool()` kwarg in the pinned SDK, wired the
# same way `annotations=` is (`Tool.from_function(meta=...)` ->
# `Tool.meta` -> `list_tools()`'s `_meta=info.meta`,
# mcp/server/mcpserver/server.py:493) — no monkeypatching needed.
_REQUIRES_USER_INTERACTION = frozenset({"install_package", "update_runtimes"})

#: Five tools, matching Anthropic's own guidance ("your 3-5 most frequently
#: used tools") — one calculator entry point (`calc_exact`), one execution
#: entry point (`execute_code`), the two equivalence/optimisation-proof tools
#: verification exists for, and language discovery (`list_languages`), which
#: a client typically needs before it can call any of the others correctly.
#
# COORDINATOR NOTE: `trace_execution` and `branch_reachability` were named as
# candidates for this set, but neither exists as a tool on this branch —
# adding either here (or anywhere) would be a new `@mcp.tool()` with nothing
# to register, which is worse than leaving this comment. Add them to
# `_ALWAYS_LOAD` once they land, not before.
_ALWAYS_LOAD = frozenset({
    "calc_exact", "execute_code", "verify_translation", "verify_optimization", "list_languages",
})

#: The hard ceiling `max_output_kb` is clamped to on every tool that takes it
#: as a caller argument (execute_code, execute_code_stream, run_submit —
#: whose spec is what a terminal run_inspect eventually reports). Nothing in
#: executor.py or providers.py bounds this parameter on its own — the default
#: (executor.MAX_OUTPUT_BYTES, 64 KiB) is just what 0 selects, not a ceiling a
#: caller cannot exceed — so a caller who raised it used to push a tool's
#: real output past whatever this file advertised in `_meta` with no ceiling
#: to stop it. This constant IS that ceiling, chosen from Claude Code's own
#: published limit for the `_meta` field it bounds: "MCP server developers
#: can configure custom output limits for individual tools by specifying
#: _meta['anthropic/maxResultSizeChars'] in the tool's listing, up to a hard
#: maximum of 500,000 characters" (Claude Code MCP docs, retrieved
#: 2026-09-07; URL in README's "Tool-definition token cost" section —
#: tests/test_offline.py bans a literal URL from this package, same as the
#: comment at the top of this section). That 500,000-char limit is on the
#: TEXT result — the serialized `content` text block a client renders as the
#: tool's reply — not on the whole MCP response: every typed tool here
#: (every one below except `session_run`) ALSO carries `structuredContent`
#: with the same JSON, which the SDK's `convert_result` populates whenever
#: `outputSchema` is declared (the spec requires `structuredContent` there
#: and recommends the serialized text copy too — see
#: `tests/test_tool_annotations.py`'s outputSchema assertion) — so the
#: total wire payload for a typed large-result tool approaches TWICE
#: `_MAX_RESULT_SIZE_CHARS` below, which bounds the text half only.
#: `_MAX_RESULT_SIZE_CHARS` is the largest value under the 500,000-char text
#: ceiling this file can compute from a round KiB figure. 240 KiB is ONE
#: combined budget for stdout and stderr together (executor.split_output_budget),
#: so the kept text is at most 240 KiB plus two short truncation markers. The
#: 2x term is headroom on that bound, not two full streams at the ceiling:
#: 2 * 240 * 1024 = 491_520 bytes; +8_000 bytes of envelope
#: (measured at ~500 bytes for the python-fallback backend's 21 fields with
#: both streams empty, rounded up for the rust backend's larger
#: receipt/determinism blocks and for JSON-escaping the exotic fraction of a
#: stream) totals 499_520, under 500_000. `min(x, this)` is the same treatment
#: `execute_code`'s own `timeout = min(timeout, 120)` already gets: a silent
#: clamp, not a disclosed refusal — lowering `max_output_kb` (including to
#: the 64 KiB default) is still honoured exactly as asked, and a run that
#: needs more than 240 KiB of real output belongs in a session instead (see
#: execute_code's docstring: session-scoped output spills to a
#: `codecalc://session/{sid}/files/...` resource, readable in full via
#: session_read_file, with no 240 KiB ceiling of its own).
_MAX_OUTPUT_KB_CEILING = 240
#: The one `max_output_kb` description every tool that takes it serves. The cap
#: is a single budget for stdout and stderr together, and nothing is killed at
#: it: the program runs to exit or timeout (executor.split_output_budget).
_MAX_OUTPUT_KB_FIELD_DOC = (
    "Combined stdout+stderr cap in KiB, split fairly between the two streams; "
    "0 uses the 64 KiB default, hard-clamped to 240. Output past the cap does "
    "not stop the program: it runs to exit or timeout, and the result is OLE "
    "with output_truncated true."
)

#: The character equivalent of the ceiling above (not codecalc's 64 KiB
#: DEFAULT) — bounds the serialized TEXT `content` block only, per
#: `_MAX_OUTPUT_KB_CEILING`'s own comment (which also has the derivation and
#: the 500,000-char client ceiling this stays under); a typed tool's
#: `structuredContent` carries the same JSON again, outside this bound.
_MAX_RESULT_SIZE_CHARS = 2 * _MAX_OUTPUT_KB_CEILING * 1024 + 8_000  # = 499_520

#: The six tools whose result can approach the output cap above:
#: execute_code/execute_code_stream/session_run each run one program,
#: compare_execution runs several, and run_inspect's TERMINAL reply is the
#: same execution envelope execute_code returns once a managed run finishes
#: (run_supervisor hands back the same result shape a synchronous run would
#: have). run_submit is excluded deliberately — its own reply is a small
#: `run_id` handle; it carries no envelope of its own to cap. trace_execution
#: carries the SAME envelope plus a per-line event trace, which is why it
#: also caps `max_events` at a size `codecalc/tracing.py`'s own internal
#: trace-byte ceiling keeps well under this tool's char budget.
_LARGE_RESULT_TOOLS = frozenset({
    "execute_code", "execute_code_stream", "session_run", "compare_execution",
    "run_inspect", "trace_execution",
})


def _tool_meta(name: str) -> dict[str, Any] | None:
    """Server-side `_meta` for one tool, or None for a tool that carries none."""
    meta: dict[str, Any] = {}
    if name in _REQUIRES_USER_INTERACTION:
        meta["anthropic/requiresUserInteraction"] = True
    if name in _ALWAYS_LOAD:
        meta["anthropic/alwaysLoad"] = True
    if name in _LARGE_RESULT_TOOLS:
        meta["anthropic/maxResultSizeChars"] = _MAX_RESULT_SIZE_CHARS
    if name in apps_views.UI_RESOURCE_URIS:
        # MCP Apps (io.modelcontextprotocol/ui): points a supporting host at
        # the ui:// resource below. `visibility` is left unset (spec default
        # ["model", "app"]) — the tool's own text/structured result is
        # unchanged for the model either way; see
        # docs/design/2026-09-08-mcp-apps-verification-views.md.
        meta["ui"] = {"resourceUri": apps_views.UI_RESOURCE_URIS[name]}
    return meta or None


def _active_groups() -> frozenset[str]:
    """The groups this process registers tools for.

    Read once at import (mirrors executor._require_native_or_die: a variable
    that changes what gets REGISTERED has to be decided before the first
    `@mcp.tool()` line runs, not re-read per call like `_idle_ttl_seconds`).

    Unset or blank -> every known group, so a bare checkout with nothing
    configured still serves all 53 tools. An unknown group or preset name is
    a loud `ValueError` that kills the import — never a warning, and never
    "falls back to all" or "falls back to none" — because either silent
    fallback turns a typo into a footgun: one exposes everything the operator
    meant to restrict, the other exposes nothing and looks like a hung
    server.
    """
    raw = os.environ.get(TOOLS_ENV, "").strip()
    if not raw:
        return frozenset(KNOWN_GROUPS)
    names = [n.strip() for n in raw.split(",") if n.strip()]
    groups: set[str] = set()
    unknown: list[str] = []
    for name in names:
        if name in KNOWN_GROUPS:
            groups.add(name)
        elif name in PRESETS:
            groups.update(PRESETS[name])
        else:
            unknown.append(name)
    if unknown:
        raise ValueError(
            f"{TOOLS_ENV} names unknown group/preset {unknown!r}. Known "
            f"groups: {sorted(KNOWN_GROUPS)}. Known presets: {sorted(PRESETS)}. "
            f"Fix the value, or unset {TOOLS_ENV} to expose every tool."
        )
    return frozenset(groups)


_ACTIVE_GROUPS = _active_groups()


def _tool(*d_args, **d_kwargs):
    """Wrap `mcp.tool`, stamping the group taxonomy on registration.

    `group=` is REQUIRED and popped before the real decorator ever sees the
    kwargs — `mcp.tool()` itself does not know this keyword. A missing or
    unknown group is a loud `ValueError` at import, same reasoning as an
    unknown `CODECALC_TOOLS` entry above: scripts/check_tool_groups.py gates
    this statically too, but a change that never runs that gate should still
    fail rather than silently register an ungrouped tool nothing can filter.
    """
    group = d_kwargs.pop("group", None)
    if group not in KNOWN_GROUPS:
        raise ValueError(
            f"@mcp.tool(group=...) got {group!r}, expected one of "
            f"{sorted(KNOWN_GROUPS)}. Every tool must declare a group so "
            f"{TOOLS_ENV} can filter it."
        )

    def deco(fn):
        name = d_kwargs.get("name", fn.__name__)
        TOOL_GROUPS[name] = group
        if group not in _ACTIVE_GROUPS:
            # Recorded above for doctor's benefit, never registered: this is
            # the whole of the enforcement. No entry in `_tool_manager`
            # means absent from `tools/list` AND rejected by `tools/call`.
            return _coded(fn)
        # A per-tool `@mcp.tool(annotations=..., meta=...)`
        # at the call site still wins (`setdefault`) — these are defaults
        # derived from the group/name tables above, not an override of an
        # explicit value a future tool might need.
        d_kwargs.setdefault("annotations", TOOL_ANNOTATION_OVERRIDES.get(name, GROUP_ANNOTATIONS[group]))
        d_kwargs.setdefault("title", _default_title(name))
        tool_meta = _tool_meta(name)
        if tool_meta is not None:
            d_kwargs.setdefault("meta", tool_meta)
        return _mcp_tool(*d_args, **d_kwargs)(_coded(fn))
    return deco


mcp.tool = _tool


@mcp.tool(group="execution")
def list_languages() -> list[dict]:
    """List every language codecalc can execute, with extension, compile flag, and what this machine resolved. `status` is `installed` (its command was found on the sandbox PATH) or `supported` (nothing for it here); `status_basis` is `resolved`, meaning nothing was executed to check. Run `codecalc doctor --deep` to promote a runtime to `available` by actually running it.

    `tier` is a DIFFERENT axis from `status`: `status` says whether THIS
    machine resolved the command (resolution); `tier` says whether codecalc's
    own CI has actually executed this language and asserted on its output
    (reliability) — `tested`, `best_effort` (declared, plausibly works, never
    CI-checked), or `plan_only` (never validated anywhere). A language can be
    `installed` here and still be `best_effort` or worse — that combination is
    exactly "the toolchain resolved and may still be broken"."""
    return executor.catalog()


@mcp.tool(group="execution")
def list_execution_providers() -> list[dict]:
    """List execution providers (execution BACKENDS — local subprocess, gVisor-strict, remote) and their machine-readable capabilities.

    This is about which BACKEND runs your code, not which LANGUAGE it runs —
    a provider's `ready`/`strict` fields are resolution facts about the
    backend itself. Per-language reliability (how much codecalc's CI has
    actually verified a given language's toolchain, vs merely resolved it) is
    a separate axis reported by `list_languages`/`runtimes_status`/`codecalc
    doctor` as `tier`; a `ready` provider says nothing about whether a
    specific language running through it has ever been execution-tested."""
    return _provider_registry.descriptors()


#: What a compact result ALWAYS carries.
#:
#: `stderr` is deliberately NOT in this tuple, and not in _COMPACT_DISCLOSURE
#: either — it is neither always-kept nor truthy-gated, it is FAILURE-gated
#: (#323). `stdout` survives compaction unconditionally because the program's
#: own output is the point of running it at all; `stderr` only earns the same
#: treatment when the run did not succeed, where it stops being a diagnostic
#: a caller can live without and becomes the entire explanation of what went
#: wrong — the same reasoning #117 already applied to `code`/`error`/`remedy`
#: for a REJECTED-before-execution failure. compact_result implements this as
#: its own conditional, right after `stdout` is set, rather than folding it
#: into either tuple above: _COMPACT_ALWAYS has no room for "sometimes", and
#: _COMPACT_DISCLOSURE's truthiness gate would drop a genuinely empty stderr
#: on a failed run (e.g. a bare `sys.exit(7)`) exactly when a caller most
#: needs to be told there was nothing more to see.
_COMPACT_ALWAYS = ("ok", "verdict", "stdout", "exit_code")

#: Disclosure and provenance fields, carried at EVERY verbosity whenever they
#: say something. Provider identity is part of the execution receipt, not a
#: diagnostic detail, so compact mode must retain it too.
#:
#: These are the reason compact mode was a defect rather than a trade-off (#117).
#: The old implementation returned exactly _COMPACT_ALWAYS, so
#: `execute_code(no_net=True, compact=True)` came back as
#: `{"ok": true, "verdict": "OK", ...}` on a platform where the LD_PRELOAD shim
#: cannot be applied — a successful-looking result for a guarantee that was
#: never applied, which is the one thing SECURITY.md puts in scope by name.
#:
#: Splitting by KIND rather than by size is the whole fix: `workdir` and
#: `total_ms` are diagnostics a caller can live without, and `unenforced` is
#: not. An empty `unenforced` is omitted because it costs tokens to say
#: nothing; a non-empty one is the entire point of the field.
#:
#: The `stdout_spill`/`stderr_spill` pair belongs here for the same
#: reason: compact mode already keeps a truncated `stdout` prefix via
#: _COMPACT_ALWAYS, and dropping the pointer to the FULL stream on top of
#: that would make "spill instead of just truncating" true for every caller
#: except the ones who asked for the small reply — exactly backwards, since a
#: compact caller is the one least likely to have the full text any other
#: way.
#:
#: `artifacts_created`/`truncated_inline` belong here for the same reason:
#: `execute_code(session_id=..., compact=True)` runs through `sessions.execute`
#: the same as the non-compact call, so it can leave new files behind just as
#: easily — a compact caller is the one LEAST able to discover them any other
#: way (it has no full-envelope reply to fall back to reading), so dropping
#: this disclosure specifically in the mode whose whole point is fewer tokens
#: would be #117 again, wearing a different field.
#:
#: `dependencies` is the same shape again: it names what a declared install
#: actually did (spec/ok/installer/elapsed_ms, and which entry failed a
#: budget/quota/allowlist refusal), and `compact=True` runs the identical
#: dependency-install path before the identical executor call — dropping it
#: here would silently hide a failed OR unenforced install from the one
#: caller with no full-envelope reply to fall back to reading.
#:
#: `code`/`error`/`remedy`/`code_inferred` belong here for the same reason
#: `unenforced` does, not as an afterthought: they are the ENTIRE content of
#: a "rejected before execution" result (validation, permission_denied, ...)
#: — that shape has no `verdict`/`stdout`/`exit_code` to fall back on, so
#: dropping all four left compact mode with nothing to say about a failure
#: at all. `execute_code` now calls `errors.ensure_code` on its result
#: BEFORE handing it to `compact_result` (see that call site) specifically
#: so these are populated before this list is consulted: before that fix, a
#: codeless failure reached this function first, `compact_result` built a
#: fresh dict that dropped `error` along with everything else not named
#: here, and `_coded`'s own `ensure_code` call — the one every other tool
#: relies on — ran LAST, against the already-compacted dict, with nothing
#: left in it to classify from. `execute_code("nosuchlang", ...,
#: compact=True)` came back `code: "internal"` where `compact=False` on the
#: identical call correctly gave `validation`.
_COMPACT_DISCLOSURE = (
    "unenforced", "output_error", "provider",
    "stdout_spill", "stderr_spill", "stdout_spill_capped", "stderr_spill_capped",
    "artifacts_created", "truncated_inline", "dependencies", "warnings",
    "code", "error", "remedy", "code_inferred",
)

#: The receipt keys compact mode keeps, in the order they are emitted.
#:
#: grew the receipt from provider identity to provider identity PLUS
#: content hashes and determinism inputs. Copied wholesale, that took a compact
#: result from 603 to 1019 bytes — a 69% increase in the one mode whose entire
#: purpose is not spending tokens, and past the bar this file already set when
#: it measured a disclosure at 171 of a 199-token reply and called that a defect.
#:
#: So the same split applies here as to `unenforced`: keep what a caller must
#: ACT on, drop what they can fetch. `limits` stays whole because it is the
#: unapplied-guarantee half that #117 exists for, and `spec_hash` stays because
#: naming which request this was is what added. `provider_version`,
#: `interface_version`, `host_class`, `source_sha256`, `spec_schema_version` and
#: the determinism block are descriptive, unchanged between calls, and one
#: non-compact call away — which the caller is told, rather than left to notice.
#: `session_id` (F6) is kept, not dropped: it is part of what makes a receipt
#: distinguish two runs of the same spec in different sessions, so dropping it in
#: compact mode would reopen F6 for compact session receipts. It is one short
#: uuid or null.
_COMPACT_RECEIPT = ("receipt_version", "provider_id", "session_id", "spec_hash", "limits")


def compact_result(result: dict) -> dict:
    """A small result that cannot hide an unapplied guarantee.

    Public because anything that re-envelopes a result — a facade over the tool
    surface (#118), a future response_format — has to reuse this rather than
    re-derive which fields are droppable. Re-deriving it is how the first
    version lost `unenforced`.

    Callers MUST run `errors.ensure_code` on `result` before passing it here
    — `execute_code` does, immediately before its own `compact_result` call.
    This function builds a FRESH dict naming only `_COMPACT_ALWAYS`/
    `_COMPACT_DISCLOSURE`, so a `code`/`error`/`remedy` chosen after this
    runs would classify from a dict that already lost the `error` text
    needed to classify FROM — that ordering bug is exactly what made
    `execute_code("nosuchlang", ..., compact=True)` come back `code:
    "internal"` where `compact=False` on the identical call correctly gave
    `validation`: `server.py`'s `_coded` wrapper calls `ensure_code` on
    every tool's result, but only AFTER `execute_code` had already compacted
    it, by which point `error` was gone.

    `stderr` is named in neither tuple (#323): it is kept whenever the run
    did not succeed and dropped otherwise, which is a THIRD gate — success/
    failure, not "always" or "truthy" — that `_COMPACT_ALWAYS`/
    `_COMPACT_DISCLOSURE` cannot express. See the comment on `_COMPACT_ALWAYS`
    and the one at this function's `stderr` block for the full reasoning.
    """
    out = {k: result.get(k) for k in _COMPACT_ALWAYS}
    out["stdout"] = result.get("stdout", "")

    # #323: `stderr` is the exact stdout-shaped exception documented on
    # _COMPACT_ALWAYS above — kept, whole and unconditionally (empty string
    # included), whenever the run did not succeed, dropped otherwise. Three
    # independent signals count as "did not succeed", because no single one
    # of them covers every backend's failure shape:
    #   - `ok is False` — the common case, and the only signal a
    #     rejected-before-execution result has (no real exit_code to check).
    #   - a non-zero integer `exit_code` — `sessions.execute` can report a
    #     failed program with `ok` already narrowed away by an outer wrapper,
    #     so `exit_code` is checked independently rather than trusted to agree.
    #   - `verdict` outside {None, "OK"} — the case the first two both miss:
    #     the Rust executor's own `ok` is `exit_code == 0 && !timed_out &&
    #     signal.is_none()` (executor/src/main.rs), so an OLE run (output
    #     truncated, otherwise-clean exit) reports `ok: true, exit_code: 0`
    #     and only `verdict != "OK"` still catches it. `None` is allowed
    #     because `compact_result` is called directly in tests with partial
    #     dicts that never set `verdict` at all.
    if (result.get("ok") is False
            or (isinstance(result.get("exit_code"), int) and result.get("exit_code") != 0)
            or result.get("verdict") not in (None, "OK")):
        out["stderr"] = result.get("stderr", "")

    for key in _COMPACT_DISCLOSURE:
        value = result.get(key)
        # Truthiness, not `is not None`: `unenforced` is [] when everything was
        # applied and `output_error` is None when the streams read cleanly.
        # Both mean "nothing to disclose" and neither is worth the tokens.
        if value:
            out[key] = value

    # Keep WHAT was not applied; drop WHY. Each `unenforced` entry is
    # "<guarantee>: <prose explaining the remedy>", and on a stateful session
    # there are six of them — measured at 171 of a 199-token result, so the
    # disclosure became the whole cost of a "compact" reply.
    #
    # The name is the part a caller must act on: it says which guarantee it did
    # not get. The prose is a remedy, and it is available in full from the same
    # call without `compact`, and from `session_start`. Naming survives; the
    # explanation is the diagnostic half, which is what compact mode is for.
    #
    # `_full` is carried so nothing is silently truncated: the caller is told
    # the explanations exist and where to get them.
    terse = out.get("unenforced")
    if terse:
        out["unenforced"] = [e.split(":", 1)[0].strip() for e in terse]
        out["unenforced_detail"] = "call without compact=True for the reason and remedy of each"

    # Same treatment for the execution receipt. See _COMPACT_RECEIPT.
    receipt = out.get("provider")
    if isinstance(receipt, dict):
        dropped = [key for key in receipt if key not in _COMPACT_RECEIPT]
        out["provider"] = {key: receipt[key] for key in _COMPACT_RECEIPT
                           if key in receipt}
        if dropped:
            out["provider"]["receipt_detail"] = (
                "call without compact=True for " + ", ".join(sorted(dropped)))
    return out


@mcp.tool(group="execution")
def execute_code(
    language: Annotated[str, Field(description="Runtime to execute in, e.g. 'python3', 'node'; see list_languages for the full catalog")],
    code: Annotated[str, Field(description="Source code to run in `language`")],
    stdin: Annotated[str, Field(description="Text piped to the program's standard input; empty means no input")] = "",
    timeout: Annotated[int, Field(description="Wall-clock seconds before the run is killed as TLE; clamped to a 120s ceiling")] = 10,
    session_id: Annotated[str | None, Field(description="Run inside this session's workspace (from session_start) instead of a throwaway sandbox")] = None,
    max_memory_mb: Annotated[int, Field(description="Per-call memory ceiling in MiB; 0 means no explicit limit is set")] = 0,
    max_output_kb: Annotated[int, Field(description=_MAX_OUTPUT_KB_FIELD_DOC)] = 0,
    max_cpu: Annotated[int, Field(description="Per-call CPU-time ceiling in seconds; 0 means no explicit limit is set")] = 0,
    no_net: Annotated[bool, Field(description="Block outbound network access for this run; best-effort on platforms without seccomp")] = False,
    compact: Annotated[bool, Field(description="Drop diagnostic fields (timings, workdir, platform) from the result; safety disclosures are always kept, and stderr is kept whenever the run did not succeed — dropped only on a clean successful run (ok=true, exit_code 0, verdict OK)")] = False,
    provider: Annotated[str | None, Field(description="Execution backend id to use (see list_execution_providers); default picks automatically")] = None,
    dependencies: Annotated[list[str] | None, Field(description="Packages to install before running, e.g. ['requests==2.31.0']; merged with any PEP 723 block")] = None,
    allow_implicit_dependencies: Annotated[bool, Field(description="Opt in to installing packages declared only in a Python PEP 723 '# /// script' block before the sandbox step; default False refuses implicit source-driven installs")] = False,
    ctx: Context = None,
) -> dict[str, Any]:
    """Execute `code` in `language` in a sandbox. Use this, not
    execute_code_stream/run_submit/session_run, for one program whose result
    you can wait for within a 120s cap.

    Returns stdout, stderr, exit_code, duration_ms, cpu_ms, peak_memory_kb,
    verdict (OK/TLE/MLE/OLE/RTE).

    - `session_id`: run inside a session workspace (see session_start); with a
      stateful session (python3/node) interpreter state persists across calls.
      Also reports `artifacts_created` (files just created/modified) since
      that workspace outlives the call; a sessionless run has none. See
      `session_run` for the same field plus inline content blocks.
    - `max_output_kb`: the 240 KiB hard ceiling is what the
      `anthropic/maxResultSizeChars` this tool advertises in its `_meta`
      already assumes — the cap leaves no headroom to raise past it without
      the real result exceeding that hint. A run whose real output needs
      more than 240 KiB belongs in a session instead: leave `max_output_kb`
      at its default (0) with `session_id` set (below), and oversized output
      SPILLS to a full-fidelity file readable via `session_read_file` rather
      than truncating — see the spill paragraph further down. An EXPLICIT
      `max_output_kb`, even under the 240 KiB ceiling, is honoured as a
      literal cap with no spill.
    - `no_net`: Linux enforces in-kernel via a seccomp-bpf filter. macOS /
      no-seccomp kernel: best-effort symbol shim, disclosed in `unenforced`
      when that's the only guarantee that held. See SECURITY.md.
    - `compact`: never drops `unenforced`, `output_error`,
      `artifacts_created`, `dependencies`, or `warnings` — if a guarantee you
      asked for was not applied, or a declared install failed/warned, a compact
      result still says so.
    - `dependencies`: merged with a PEP 723 `# /// script` block for
      python3, deduped by normalized name with this argument winning; the
      only source for node. A PEP 723 block ALONE (with no explicit
      `dependencies` argument) is refused by default unless
      `allow_implicit_dependencies=True` is passed, and implicit installs
      emit a `warnings` entry alongside the audit event — see SECURITY.md.
      Installed BEFORE the sandboxed step, through the same confined
      `install_package` path — never inside the sandbox — and refused
      (`capability_not_requested`) without installing anything when
      `no_net=True` or the capability policy denies or strictly limits
      network. Bounded by a fixed install-time budget separate from
      `timeout` (120s aggregate across every dependency;
      `codecalc.dependencies.DEFAULT_DEPENDENCY_INSTALL_BUDGET_SECONDS`) and,
      session-less, by `CODECALC_SESSION_DISK_QUOTA_MB` on the run's own
      workdir — either one exceeded refuses the run with a stamped, coded
      error naming the ceiling. See the `dependencies` field on the result.

    With `session_id` set and `max_output_kb` left at its default, output that
    would otherwise be truncated is instead SPILLED: the inline
    `stdout`/`stderr` still carry the same truncated prefix as before, and
    `stdout_spill`/`stderr_spill` name a `codecalc://session/{sid}/files/...`
    resource carrying the fuller stream (session_read_file or the resource
    route reads it back) — capped at 4 MiB, `..._spill_capped: true` if even
    that was not enough to hold everything. Passing an EXPLICIT
    `max_output_kb` is honoured as a literal ceiling with no spill, same as
    before. Session-LESS runs (no `session_id`) have no workspace to spill
    into and keep the old truncate-and-drop behaviour.
    """
    # Resource-change notification not documented in the docstring above:
    # the docstring is this tool's served `description`, and
    # scripts/tool_select_eval.py scores tool SELECTION against it — an
    # equivalent paragraph here measurably hurt selection (same reasoning as
    # benchmark's/compare_execution's/verify_optimization's own comments on
    # progress, just above their bodies). With `session_id` set, a
    # successful call fires one `resources/list` change notification (best
    # effort — see `_notify_resources_changed`) once the run has actually
    # written into that session's workspace. See CHANGELOG.md.
    timeout = min(timeout, 120)
    max_output_kb = min(max_output_kb, _MAX_OUTPUT_KB_CEILING)
    spec = providers.ComputationSpec(
        language=language,
        code=code,
        stdin=stdin,
        timeout=timeout,
        max_memory_mb=max_memory_mb,
        max_output_kb=max_output_kb,
        max_cpu=max_cpu,
        no_net=no_net,
    )
    if session_id:
        # Every ceiling documented above is forwarded. They used to stop here:
        # the session branch passed only stdin and timeout, so `no_net=True`
        # silently reached the network and `max_memory_mb` was ignored. What a
        # stateful worker genuinely cannot apply now comes back in `unenforced`.
        result = _execution_service.execute_session(
            _session_service, session_id, spec, provider_id=provider,
            dependencies=dependencies,
            allow_implicit_dependencies=allow_implicit_dependencies,
        )
        if result.get("ok"):
            _notify_resources_changed(ctx)
    else:
        result = _execution_service.execute(
            spec, provider_id=provider, dependencies=dependencies,
            allow_implicit_dependencies=allow_implicit_dependencies,
        )
    if compact:
        # `ensure_code` BEFORE `compact_result`, not after: `compact_result`
        # builds a fresh dict naming only `_COMPACT_ALWAYS`/
        # `_COMPACT_DISCLOSURE`, so a `code`/`error`/`remedy` chosen after
        # compaction would classify from a dict that already lost the
        # `error` text it needed to classify FROM. `_coded`'s own
        # `ensure_code` call (server.py's tool-registration wrapper) still
        # runs afterward, on the compacted dict — harmless: a result that
        # already carries `code` is left untouched (see `ensure_code`'s own
        # docstring), so calling it twice is not calling it twice in any
        # way that matters.
        return compact_result(errors.ensure_code(result))
    return result


@mcp.tool(group="sessions")
def session_start(language: Annotated[str, Field(description="Language for the new session's worker/workspace; default 'python3' gets a stateful REPL")] = "python3") -> dict[str, Any]:
    """Start a persistent session. python3/node get a stateful REPL worker
    (variables/imports persist across execute_code calls); other languages get
    a persistent workspace directory. Returns session_id."""
    return _session_service.start(language)


@mcp.tool(group="sessions")
def session_stop(session_id: Annotated[str, Field(description="Id of the session to stop, as returned by session_start")],
                 keep_snapshots: Annotated[bool, Field(description="Keep this session's saved session_snapshot archives instead of deleting them")] = False,
                 ctx: Context = None) -> dict[str, Any]:
    """Stop a session: kill its REPL worker (if any) and delete its workspace.
    Also deletes every session_snapshot saved for it, unless keep_snapshots=True."""
    # Resource-change notification not documented in the docstring above —
    # same tool_select_eval reasoning as execute_code's own comment. Fires
    # one `resources/list` change notification (best effort) when the
    # workspace was actually removed (`deleted: true`) — a second
    # `session_stop` on an already-gone session is idempotent and changes
    # nothing, so it stays silent. See CHANGELOG.md.
    result = _session_service.stop(session_id, keep_snapshots=keep_snapshots)
    if result.get("ok") and result.get("deleted"):
        _notify_resources_changed(ctx)
    return result


@mcp.tool(group="sessions")
def session_list() -> dict[str, Any]:
    """List active sessions and their languages/state."""
    return _session_service.list_sessions()


@mcp.tool(group="sessions")
def session_files(session_id: Annotated[str, Field(description="Id of the session whose workspace files to list")],
                  path: Annotated[str, Field(description="Subdirectory to list, relative to the workspace root; empty lists the root")] = "",
                  page_size: Annotated[int | None, Field(description="Max entries per page; omit for one unpaginated listing")] = None,
                  cursor: Annotated[str | None, Field(description="Opaque page cursor from a previous session_files call's response, to fetch the next page")] = None) -> dict[str, Any]:
    """List workspace files, optionally using a bounded cursor page. Use
    session_artifacts, not this, for only the files executed code produced;
    use session_read_file for one file's contents."""
    return _session_service.list_files(
        session_id, path, page_size=page_size, cursor=cursor
    )


@mcp.tool(group="sessions")
def session_write_file(session_id: Annotated[str, Field(description="Id of the session workspace to write into")],
                       path: Annotated[str, Field(description="Relative destination path inside the workspace; path escapes (e.g. '../') are refused")],
                       content: Annotated[str, Field(description="Text content to write to `path`, overwriting any existing file")],
                       ctx: Context = None) -> dict[str, Any]:
    """Write a file into a session workspace (relative path, no escapes).
    Use this to seed input data for executed code."""
    # Resource-change notifications not documented in the docstring above —
    # same tool_select_eval reasoning as execute_code's own comment. On
    # success, fires one `resources/list` change notification AND one
    # resource-updated notification for this exact file's
    # `codecalc://session/{session_id}/files/{path}` URI (both best effort)
    # — the second is the one place this server names the specific resource
    # that changed, since every other mutating tool here can touch an
    # unbounded set of files a single URI cannot name. See CHANGELOG.md.
    result = _session_service.write_file(session_id, path, content)
    if result.get("ok"):
        _notify_resources_changed(ctx)
        _notify_resource_updated(ctx, f"codecalc://session/{session_id}/files/{path}")
    return result


@mcp.tool(group="sessions")
def session_delete_file(session_id: Annotated[str, Field(description="Id of the session workspace to delete from")],
                        path: Annotated[str, Field(description="Relative path inside the workspace to delete; path escapes (e.g. '../') are refused")],
                        ctx: Context = None) -> dict[str, Any]:
    """Delete one file (or symlink entry — never the directory or symlink's
    target) from a session workspace. This is the recovery path when a
    session is refused for being over CODECALC_MAX_ARTIFACT_COUNT: neither
    session_write_file (creates/overwrites, never removes) nor session_run/
    execute_code (refused by the same cap) can shrink the count, so this is
    the only in-session way to get back under it short of session_stop
    discarding the whole workspace. Refuses runner-internal paths (the same
    ones session_artifacts excludes) and directories."""
    # Same resource-change notification shape as session_write_file above —
    # a delete changes the resource list AND this specific file's resource,
    # just in the opposite direction (gone, not written). See CHANGELOG.md.
    result = _session_service.delete_file(session_id, path)
    if result.get("ok"):
        _notify_resources_changed(ctx)
        _notify_resource_updated(ctx, f"codecalc://session/{session_id}/files/{path}")
    return result


@mcp.tool(group="sessions")
def session_artifacts(session_id: Annotated[str, Field(description="Id of the session whose executed-code output files to list")]) -> dict[str, Any]:
    """List files created by executed code in a session (excluding runner
    internals like main.py/run.out)."""
    return _session_service.artifacts(session_id)


@mcp.tool(group="sessions")
def session_snapshot(session_id: Annotated[str, Field(description="Id of the session the snapshot belongs to or is restored into")],
                     action: Annotated[str, Field(description="One of 'save', 'restore', 'list', 'delete'; default 'save' archives the workspace")] = "save",
                     snapshot_id: Annotated[str | None, Field(description="Id of an existing snapshot; required for action='restore' or action='delete'")] = None,
                     label: Annotated[str | None, Field(description="Optional human-readable label to store with a new snapshot; only used by action='save'")] = None,
                     replace: Annotated[bool, Field(description="For action='restore', wipe and reuse session_id's own workspace instead of creating a new session")] = False) -> dict[str, Any]:
    """Archive or restore a session's workspace files. `action`:

    - "save": tar.gz the session's current files (same rules as
      session_artifacts: .codecalc-run/ excluded, symlinks/hardlinks
      refused) into a snapshot stored OUTSIDE the workspace, so sandboxed
      code can never read or tamper with it. Returns snapshot_id.
    - "restore": extract snapshot_id's files into a brand-new session
      (default) or, with replace=True, wipe and recreate session_id's OWN
      workspace first. Only files are restored — a python3/node session's
      REPL variables/imports are never part of a snapshot.
    - "list": snapshots saved for session_id, oldest first.
    - "delete": remove one snapshot (snapshot_id required).

    Snapshots are deleted when their session is stopped
    (session_stop(keep_snapshots=True) to keep them)."""
    return _session_service.snapshot(session_id, action, snapshot_id=snapshot_id,
                                     label=label, replace=replace)


@mcp.tool(group="admin")
# NOT SANDBOXED is not a hypothetical: see SECURITY.md and issue #23 for the
# original report of install-time hook risk (npm postinstall, Python build
# backends, Cargo build scripts) that the docstring's warning below exists
# to carry forward to every caller.
async def install_package(language: Annotated[str, Field(description="Language whose package manager installs the package, e.g. 'python3', 'node'")],
                          package: Annotated[str, Field(description="Package name to install via that language's manager (uv pip/npm/gem/go get/cargo add)")],
                          session_id: Annotated[str | None, Field(description="Install into this session's workspace instead of the shared cache; omit for the shared cache")] = None,
                          version: Annotated[str | None, Field(description="Exact version to install; omit to install the manager's default/latest")] = None,
                          ctx: Context = None) -> dict[str, Any] | InputRequiredResult:
    """Install a package for a language (uv pip / npm / gem / go get / cargo add...).

    Asks the caller to confirm before installing (a protocol-level gate, not
    just the `anthropic/requiresUserInteraction` `_meta` hint — see
    codecalc/confirmation.py); a declined or malformed confirmation refuses
    with no install attempted.

    With session_id, executed code in that session can import the result.

    NETWORK: yes, always. The package manager fetches from its registry (PyPI,
    npm, rubygems, crates.io). codecalc opens no socket itself; the child
    process does.

    NOT SANDBOXED: the installer runs as a direct subprocess of the server, so
    install-time hooks (npm postinstall, Python build backends, Cargo build
    scripts) execute with the server user's filesystem access. The environment
    is still restricted to the allowlist, so secrets do not leak, but the
    filesystem is not confined. Do not point this at untrusted input. See
    SECURITY.md.
    """
    echo = {"language": language, "package": package}
    if version:
        echo["version"] = version
    message = (
        f"Install {package}" + (f"=={version}" if version else "") + f" for {language}"
        + (f" into session {session_id}" if session_id else " into the shared cache")
        + "? This runs an unsandboxed installer subprocess that can execute "
          "arbitrary install-time hooks (see SECURITY.md)."
    )
    gate = await confirmation.require_confirmation(
        ctx, tool="install_package", message=message, echo=echo,
        audit_log=_audit_log, session_id=session_id,
    )
    if gate is not None:
        return gate
    # Resource-change notification not documented in the docstring above —
    # same tool_select_eval reasoning as execute_code's own comment. With
    # session_id, a successful install fires one `resources/list` change
    # notification (best effort) — the installed package's files land in
    # that session's workspace, reachable through the session-file resource
    # template. The shared-cache path (no session_id) touches nothing a
    # session-scoped resource can name, so it stays silent. See
    # CHANGELOG.md.
    result = packages.install(language, package, session_id=session_id,
                              version=version, audit=_audit_log)
    # `install_package` is now a native `async def` (#302's confirmation
    # gate needs `await confirmation.require_confirmation(...)`), so it runs
    # directly on the event loop rather than on the worker thread
    # `anyio.to_thread.run_sync` gives a plain synchronous `def` — see
    # `_notify_resources_changed`'s own docstring for why that distinction
    # matters. Awaiting `ctx.notify_resources_changed()` directly here is
    # therefore correct where the thread-bridged sync helper (used by every
    # OTHER tool below, all still plain `def`s) would not be: calling
    # `anyio.from_thread.run(...)` from the loop's own thread has no worker
    # thread to bridge FROM.
    if session_id and result.get("ok") and ctx is not None:
        try:
            await ctx.notify_resources_changed()
        except Exception:
            # Notification is best-effort; return the execution result regardless.
            pass
    return result


@mcp.tool(group="execution")
async def execute_code_stream(
    language: Annotated[str, Field(description="Runtime to execute in, e.g. 'python3', 'node'; see list_languages for the full catalog")],
    code: Annotated[str, Field(description="Source code to run in `language`")],
    stdin: Annotated[str, Field(description="Text piped to the program's standard input; empty means no input")] = "",
    timeout: Annotated[int, Field(description="Wall-clock seconds before the run is killed; clamped to a 300s ceiling (longer than execute_code's)")] = 30,
    max_memory_mb: Annotated[int, Field(description="Per-call memory ceiling in MiB; 0 means no explicit limit is set")] = 0,
    max_output_kb: Annotated[int, Field(description=_MAX_OUTPUT_KB_FIELD_DOC)] = 0,
    max_cpu: Annotated[int, Field(description="Per-call CPU-time ceiling in seconds; 0 means no explicit limit is set")] = 0,
    no_net: Annotated[bool, Field(description="Block outbound network access for this run; best-effort on platforms without seccomp")] = False,
    provider: Annotated[str | None, Field(description="Execution backend id to use (see list_execution_providers); default picks automatically")] = None,
    dependencies: Annotated[list[str] | None, Field(description="Packages to install before running, e.g. ['requests==2.31.0']; merged with any PEP 723 block")] = None,
    allow_implicit_dependencies: Annotated[bool, Field(description="Opt in to installing packages declared only in a Python PEP 723 '# /// script' block before the sandbox step; default False refuses implicit source-driven installs")] = False,
    ctx: Context = None,
) -> dict[str, Any]:
    """Execute code and STREAM progress + partial output as it runs. Use
    this, not execute_code/run_submit/session_run, for the same run when you
    want output while it runs, up to a 300s cap.

    Reports progress notifications to the client while the program runs, so
    agents can see output before the process finishes. Returns the same
    result shape and applies the SAME ceilings as execute_code: max_memory_mb,
    max_output_kb and max_cpu are forwarded to the executor exactly as
    execute_code forwards them, including the same 240 KiB clamp.

    `dependencies`: same as execute_code's (PEP 723 merge, `no_net`/policy
    refusal, 120s budget, workdir quota) — installed before streaming
    starts; a refusal/failed install is the stream's only event.
    """
    # `max_memory_mb`/`max_output_kb`/`max_cpu` used to be silently dropped on
    # this path: the docstring claimed only "the same result shape" as
    # execute_code, which was true of the shape and false of the guarantees —
    # this tool accepted neither a memory nor a CPU bound, so a caller who set
    # them on execute_code and then switched to streaming silently lost both
    # (see the parity assertion in tests/test_bug_sweep.py, #61). The
    # 300s-vs-120s wall-clock split is deliberate (streaming exists for runs
    # long enough to want progress) and is called out in the docstring above
    # rather than left for a reader to discover by comparing two min() calls.
    timeout = min(timeout, 300)
    max_output_kb = min(max_output_kb, _MAX_OUTPUT_KB_CEILING)
    spec = providers.ComputationSpec(
        language=language, code=code, stdin=stdin, timeout=timeout,
        max_memory_mb=max_memory_mb, max_output_kb=max_output_kb,
        max_cpu=max_cpu, no_net=no_net,
    )

    async def report_progress(value: int, message: str) -> None:
        if ctx is None:
            return
        try:
            await ctx.report_progress(
                progress=float(value), total=None, message=message
            )
        except Exception:
            # Progress notification is best-effort; keep streaming stdout/stderr.
            pass

    return await _execution_service.execute_stream(
        spec, provider_id=provider, dependencies=dependencies,
        allow_implicit_dependencies=allow_implicit_dependencies,
        on_progress=report_progress
    )


@mcp.tool(group="execution")
def trace_execution(
    language: Annotated[str, Field(description="Runtime to trace; only 'python3' is supported, any other value is refused")],
    code: Annotated[str, Field(description="Source code to trace line by line")],
    stdin: Annotated[str, Field(description="Text piped to the program's standard input; empty means no input")] = "",
    timeout: Annotated[int, Field(description="Wall-clock seconds before the run is killed; clamped to a 120s ceiling")] = 30,
    max_events: Annotated[int, Field(description="Max trace events to record before truncating; the run's own stdout/exit code are unaffected")] = 2000,
    max_memory_mb: Annotated[int, Field(description="Per-call memory ceiling in MiB; 0 means no explicit limit is set")] = 0,
    max_output_kb: Annotated[int, Field(description=_MAX_OUTPUT_KB_FIELD_DOC)] = 0,
    max_cpu: Annotated[int, Field(description="Per-call CPU-time ceiling in seconds; 0 means no explicit limit is set")] = 0,
    no_net: Annotated[bool, Field(description="Block outbound network access for this run; best-effort on platforms without seccomp")] = False,
    provider: Annotated[str | None, Field(description="Execution backend id; only 'local' (the default) is supported here")] = None,
) -> dict[str, Any]:
    """Debug WHY, line by line, for the ONE input you actually ran it on:
    which statements fired, in what order, with what variable values at
    each step, and which if/elif/while/for/try branch was taken versus
    never taken. Want just the printed output instead? Use execute_code.

    Returns `events`: ordered `{step, line, event, func, locals}`, one entry
    per traced line/call/return/exception in YOUR code only (library
    internals excluded). `locals` on each entry is only the names that
    changed since the previous step in that same call — not a full dump
    every line. A `return` entry also carries `return_value`; an
    `exception` entry carries `exception_type`/`exception_message`.

    Also returns `branches` (hit count per if/elif/while/for/try line),
    `lines_executed` / `lines_never_executed` (coverage from a static parse),
    and `truncated`/`truncated_reason` when `max_events` or an internal
    size ceiling stopped RECORDING early (the underlying stdout/exit code
    are unaffected either way). `truncated_reason` is also
    `"event_detail_over_cap"` when one event's OWN detail (e.g. a call with
    more than 200 changed locals) was too large to admit — that ONE event is
    still present in `events`, as a bounded stub (`locals: {}`,
    `detail_dropped: true`), so its real `step`/`line`/`func` still count
    toward `lines_executed`/`branches` exactly like any other event; only
    its own detail, never the rest of the trace, was dropped.

    TRUST: the trace is produced BY the traced program at its OWN privilege
    — a debugging aid, not an attestation of behaviour, exactly as
    trustworthy as that program's own stdout. `discarded_events` /
    `events_consistent` are a best-effort tamper/corruption signal (never a
    guarantee) computed independently of the file's own content —
    `events_consistent` requires `discarded_events == 0` among its
    conditions, since an honest run never produces one.
    `unenforced` may additionally note "only the main thread is traced"
    (sys.settrace is per-thread) or, fallback backend only, an OLE
    `exit_code` race.

    For a structural Big-O guess with nothing executed, use
    analyze_complexity.
    """
    timeout = min(timeout, 120)
    max_output_kb = min(max_output_kb, _MAX_OUTPUT_KB_CEILING)
    return tracing.execute_trace(
        language, code, stdin=stdin, timeout=timeout, max_events=max_events,
        max_memory_mb=max_memory_mb, max_output_kb=max_output_kb,
        max_cpu=max_cpu, no_net=no_net, provider=provider,
    )


@mcp.tool(group="execution")
def branch_reachability(
    language: Annotated[str, Field(description="Source language of `code`; only python3 functions are analyzed")],
    code: Annotated[str, Field(description="Python3 function source to analyze for reachable/dead branches")],
    inputs: Annotated[dict[str, str] | None, Field(description="Parameter name -> 'int'/'bool'/'str', to narrow or override an unannotated parameter's inferred type")] = None,
    timeout: Annotated[int, Field(description="Wall-clock seconds before the z3 solver call is abandoned")] = 30,
    max_branches: Annotated[int, Field(description="Max branches to analyze before stopping; default 64")] = 64,
) -> dict[str, Any]:
    """Which if/elif/else arms and while/for loops of this python3
    function can ever run, which are dead code, and what inputs reach
    each — decided with z3, without running the program.

    Use trace_execution instead to see what happened on one run. Use
    z3_check, not this, when you already have an SMT-LIB2 script to solve
    directly rather than Python source to translate.

    Unannotated parameters default to int. Each branch reports
    `verdict` (reachable/dead/unknown), a `witness` when reachable, and
    `boundary_inputs` (min/max/equality-edge for each comparison in its own
    guard) — every input dict is shaped to drop straight into
    compare_edge_cases's `test_inputs`. Refuses, naming the construct and
    line, prior to any z3 call: floats, attribute access, comprehensions,
    try/except, imports, data-dependent loop bounds, and anything else
    outside `+ - * // %`, `and/or/not`, `== != < <= > >=`, and
    `abs/min/max/len` on int/bool/str. A `for` loop of at most 32
    iterations is unrolled exactly; a longer `for`, or a `while`, is
    checked one iteration at a time — a branch can still come back
    reachable there, but never `dead`, and anything past the loop that
    depends on what it computed comes back `unknown` rather than a guess.
    """
    return branch_reachability_module.analyze(
        language, code, inputs=inputs, timeout=timeout, max_branches=max_branches,
    )


#: Keys a terminal run_inspect() result carries BEYOND execute_code's own
#: result shape (fix round, review Important #2): RunHandle's own
#: fields, RunSupervisor's state bookkeeping, and the one best-effort
#: disclosure (`cleanup_error`) that appears only if a provider's own
#: cleanup() fails. Named explicitly, not left implicit, so the key-set
#: parity test in tests/test_execution_service.py has one place to compare
#: against instead of a second hardcoded copy of this list — the exact
#: pattern that let `provider` silently go missing from run_inspect in the
#: first place (execute_code and run_inspect drifted because nothing
#: compared their shapes).
_RUN_EXTRA_KEYS = frozenset({
    "run_id", "provider_id", "started_at", "deadline", "state", "cleaned",
    "cleanup_error",
})


@mcp.tool(group="sessions")
def run_submit(
    language: Annotated[str, Field(description="Runtime to execute in, e.g. 'python3', 'node'; see list_languages for the full catalog")],
    code: Annotated[str, Field(description="Source code to run in `language`")],
    stdin: Annotated[str, Field(description="Text piped to the program's standard input; empty means no input")] = "",
    timeout: Annotated[int, Field(description="Wall-clock seconds before the run is killed; clamped to a 120s ceiling, same as execute_code")] = 30,
    max_memory_mb: Annotated[int, Field(description="Per-call memory ceiling in MiB; 0 means no explicit limit is set")] = 0,
    max_output_kb: Annotated[int, Field(description=_MAX_OUTPUT_KB_FIELD_DOC)] = 0,
    max_cpu: Annotated[int, Field(description="Per-call CPU-time ceiling in seconds; 0 means no explicit limit is set")] = 0,
    no_net: Annotated[bool, Field(description="Block outbound network access for this run; best-effort on platforms without seccomp")] = False,
    provider: Annotated[str | None, Field(description="Execution backend id to use (see list_execution_providers); default picks automatically")] = None,
    dependencies: Annotated[list[str] | None, Field(description="Packages to install before running, e.g. ['requests==2.31.0']; merged with any PEP 723 block")] = None,
    allow_implicit_dependencies: Annotated[bool, Field(description="Opt in to installing packages declared only in a Python PEP 723 '# /// script' block before the sandbox step; default False refuses implicit source-driven installs")] = False,
) -> dict[str, Any]:
    """Submit code for BACKGROUND execution; returns a run_id immediately.
    Use this, not execute_code/execute_code_stream/session_run, when you do
    not want to hold the call open — poll run_inspect(run_id), and
    run_cancel(run_id) to stop it early.

    Same request shape as execute_code minus `session_id` (a run is a
    standalone process, not a session workspace). `timeout` bounds the WORK
    itself, not how long you wait to collect it.

    This call's own reply carries no output — a small run_id handle — so
    the `anthropic/maxResultSizeChars` hint lives on `run_inspect` instead,
    which returns the full envelope, same shape execute_code returns,
    once the run lands.

    Admission is capped (CODECALC_MAX_ACTIVE_RUNS, default 64): past that
    many runs still running/cancelling at once, this returns a
    resource_exhausted error rather than growing without bound — call
    run_inspect/run_cancel to make room, or wait for one to finish.

    Retention: see run_inspect.

    `dependencies`: same semantics as execute_code's own. A refusal is
    returned directly with no run created. Otherwise this call still
    returns immediately: the install itself runs on the background worker,
    ahead of the code, and a failed install becomes the run's own terminal
    error — readable via run_inspect(run_id) like any other outcome.
    """
    if _run_supervisor is None:
        return errors.error_result(
            errors.INTERNAL, "run supervisor unavailable",
            provider_error="run_supervisor_unavailable",
        )
    timeout = min(timeout, 120)
    max_output_kb = min(max_output_kb, _MAX_OUTPUT_KB_CEILING)
    spec = providers.ComputationSpec(
        language=language, code=code, stdin=stdin, timeout=timeout,
        max_memory_mb=max_memory_mb, max_output_kb=max_output_kb,
        max_cpu=max_cpu, no_net=no_net,
    )
    # fix round (CRITICAL): broker the background run through the SAME
    # path execute_code uses, BEFORE any work starts. Previously run_submit
    # called start(spec) directly, so a policy the sync path enforced
    # (deny-network, strict) was silently bypassed on the background path. The
    # provider is resolved here so the broker can read its enforcement
    # capabilities; a rejection (escalation / strict-unenforceable) returns
    # pre-start with no run created, and the decision is threaded into the run
    # so run_inspect's terminal receipt carries the same `capabilities` block.
    # Resolve against the SUPERVISOR's own registry (not the module-level one):
    # start() selects from `self.registry`, so brokering the same registry keeps
    # the two consistent — in production they are the same object; a test that
    # swaps in a fake supervisor with its own registry must broker that one.
    try:
        provider_obj = _run_supervisor.registry.select(provider, spec=spec)
    except providers.UnknownProvider as exc:
        return errors.error_result(
            errors.VALIDATION, str(exc), provider_error=exc.code,
            requested_provider=exc.provider_id, available_providers=list(exc.available),
        )

    # Same parse/merge as execute_code's sessionless path, before brokering —
    # a malformed or unopted implicit PEP 723 block is refused regardless of policy.
    dep_specs, dep_parse_error, dep_implicit = execution_service.resolve_and_audit_dependencies(
        _audit_log, spec.language, spec.code, dependencies,
        allow_implicit_dependencies=allow_implicit_dependencies,
    )
    if dep_parse_error is not None:
        return dep_parse_error

    run_spec, decision, rejection = execution_service.broker_run(
        spec, provider_obj, policy=capabilities.policy_from_env(), audit=_audit_log)
    if rejection is not None:
        return rejection

    dep_workdir: str | None = None
    dep_workdir_identity = None
    runner = None
    if dep_specs:
        # Same restriction as execute_code/session_run: the install path only
        # confines a direct subprocess against the LOCAL provider's own
        # workdir contract (see codecalc/dependencies.py's module docstring).
        if provider_obj.provider_id != "local":
            return errors.error_result(
                errors.VALIDATION,
                f"provider {provider_obj.provider_id!r} does not support "
                "per-run dependencies",
                provider_error="unsupported_capability",
                requested_provider=provider_obj.provider_id,
                capability="dependencies",
            )
        policy = capabilities.policy_from_env()
        if dependencies_module.network_refused(no_net=spec.no_net, policy=policy):
            return dependencies_module.refusal_result(spec.no_net, policy)
        # Only an empty directory is created here, synchronously — cheap,
        # no network — so run_submit's "returns immediately" promise stays
        # true. The actual fetch happens inside `_install_then_execute`,
        # BELOW, submitted to the supervisor's OWN worker thread: doing the
        # install here instead (as an earlier version of this change did)
        # meant a slow install blocked this call, and left the workdir owned
        # by nothing once a run_id existed but no `_Run` had it yet, with no
        # way for a fire-and-forget caller or a server restart to ever
        # release it. Owning it on the run record from the moment `start()`
        # returns is what fixes both.
        dep_workdir = tempfile.mkdtemp(prefix="codecalc-deps-")
        dep_workdir_identity = executor._dir_identity(dep_workdir)
        run_spec = dataclasses.replace(run_spec, workdir=dep_workdir)

        def _install_then_execute(_run_spec: providers.ComputationSpec = run_spec) -> dict:
            """Runs on the supervisor's worker thread, not this call's own
            stack — see run_supervisor.RunSupervisor.start's `runner`
            parameter. `_run_spec` is bound as a default at DEFINITION time
            (this closure is built fresh per call, submitted once, never
            reused in a loop) purely so a reader does not have to check for
            a late-binding hazard that cannot actually occur here; every
            other name it closes over (`spec`, `dep_specs`, `dep_workdir`,
            `provider_obj`, `_audit_log`) is likewise never reassigned after
            this point in `run_submit`."""
            entries, failure = dependencies_module.install_dependencies(
                spec.language, dep_specs, session_id=None,
                workdir=dep_workdir, audit=_audit_log)
            if failure is not None:
                # Never reached the provider — raised, not returned, so
                # `_collect()`'s exception path reports it via
                # `CodedRunFailure` (the ALREADY-coded failure, verbatim) and
                # never calls attach_receipt: a receipt claims "this ran",
                # which this did not.
                failed_payload = execution_service.attach_dependency_metadata(
                    dict(failure), entries, dep_specs, dep_implicit=dep_implicit)
                raise run_supervisor.CodedRunFailure(failed_payload)
            result = dict(provider_obj.execute(_run_spec))
            return execution_service.attach_dependency_metadata(
                result, entries, dep_specs, dep_implicit=dep_implicit)

        runner = _install_then_execute

    try:
        handle = _run_supervisor.start(
            run_spec, provider_id=provider_obj.provider_id,
            capability_decision=decision, receipt_spec=spec,
            runner=runner, workdir=dep_workdir, workdir_identity=dep_workdir_identity)
    except run_supervisor.TooManyActiveRuns as exc:
        if dep_workdir is not None:
            executor._rmtree_checked(dep_workdir, dep_workdir_identity)
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"{exc.active} runs are already active against a limit of "
            f"{exc.limit}; call run_inspect/run_cancel to free one up, or "
            "wait for one to finish, then retry",
            active_runs=exc.active, limit=exc.limit,
        )
    except run_supervisor.RunStateUnavailable as exc:
        if dep_workdir is not None and os.path.lexists(dep_workdir):
            executor._rmtree_checked(dep_workdir, dep_workdir_identity)
        return exc.as_result()
    except Exception:
        # ANY OTHER failure between creating the workdir and a run record
        # actually owning it (LOW, cross-vendor review) leaves nothing else
        # to release it — `start()` raising here means no `_Run` was ever
        # inserted, so neither `_collect()` nor `recover_orphans()` will
        # ever see this directory. Unless `start()` got as far as owning it:
        # then it has released it itself.
        if dep_workdir is not None and os.path.lexists(dep_workdir):
            executor._rmtree_checked(dep_workdir, dep_workdir_identity)
        raise
    return {
        "ok": True, "run_id": handle.run_id, "provider_id": handle.provider_id,
        "started_at": handle.started_at, "deadline": handle.deadline,
        "state": "running",
    }


@mcp.tool(group="sessions")
def run_inspect(run_id: Annotated[str, Field(description="Id of a background run, as returned by run_submit")]) -> dict[str, Any]:
    """Poll a background run started with run_submit.

    While running: {"ok": True, "state": "running"|"cancelling", "run_id",
    "provider_id", "started_at", "deadline"}.

    Once terminal (`state` "finished"/"cleaned"/"recovered"), this returns
    the SAME result shape execute_code returns — stdout/stderr/exit_code/
    verdict/unenforced/provider (the interface_version/provider_id/limits
    receipt)/... — merged with a small set of run_* extras (run_id,
    provider_id, started_at, deadline, state, cleaned; see server.py's
    _RUN_EXTRA_KEYS). This terminal reply carries the same
    `anthropic/maxResultSizeChars` `_meta` execute_code advertises (see
    server.py's `_LARGE_RESULT_TOOLS`) — it is the same envelope, once the
    run started with run_submit has finished, and run_submit's own
    `max_output_kb` is clamped the same way execute_code's is so that value
    stays true here too. Read `ok` and `verdict` on a terminal result to tell
    a clean finish from a failure; a run stopped by run_cancel is only
    reflected there for a provider that actually supports cancellation (see
    run_cancel's own docstring) — check the result the same way you would
    any other run.

    Retention: a finished run's result stays inspectable for the life of
    this server process — call this as many times as you like; nothing is
    consumed by reading it. What IS released on the first terminal read is
    the PROVIDER's own resources for that run (RunSupervisor.cleanup(),
    idempotent on repeat calls) — the in-memory record of the run itself is
    not evicted; there is no cap or TTL on it here, deliberately: the durable
    state machine, leases and TTL-based eviction are out of this residual's
    scope (see run_supervisor.py's own docstring). A long-lived server that
    calls run_submit very many times will grow this table; the on-disk
    crash-recovery journal underneath it is already bounded
    (RunSupervisor.max_completed), independent of this.
    """
    if _run_supervisor is None:
        return errors.error_result(
            errors.INTERNAL, "run supervisor unavailable",
            provider_error="run_supervisor_unavailable",
        )
    try:
        status = _run_supervisor.inspect(run_id)
    except KeyError:
        return errors.error_result(
            errors.VALIDATION, f"unknown run {run_id!r}",
            provider_error="unknown_run", run_id=run_id,
        )
    if status["state"] not in {"finished", "cleaned", "recovered"}:
        return {"ok": True, **status}
    try:
        result = dict(_run_supervisor.wait(run_id, timeout=0))
    except TimeoutError:
        # Should be unreachable: `status` above already reported a terminal
        # state, so the future backing it is done. Reported rather than
        # assumed, in case RunSupervisor's state machine changes under this.
        return errors.error_result(
            errors.INTERNAL,
            f"run {run_id!r} reported state {status['state']!r} but its "
            "result was not yet collectible",
            provider_error="run_result_not_collectible", run_id=run_id,
        )
    try:
        _run_supervisor.cleanup(run_id)
    except providers.ProviderOperationFailure as exc:
        # Best-effort and disclosed, not fatal: the CALLER's result is
        # already collected above and is correct regardless of whether the
        # provider released its own side of the run. Failing the whole
        # inspect call here would poison every future poll of this run_id
        # over a resource-release problem that has nothing to do with the
        # result being reported.
        result = {**result, "cleanup_error": str(exc)}
    else:
        # The strict service may have reported one with the result. It is
        # settled now.
        result.pop("cleanup_error", None)
    # A run submitted with dependencies carries them on `result` already —
    # `run_supervisor._collect()` attached them the same way it attaches
    # everything else the run's own callable returned (or, on a failed
    # install, `CodedRunFailure` carried them into the terminal error) —
    # nothing left for this tool to merge in itself. The workdir that
    # install used is released by `_collect()` too, on this run's first
    # collection, whichever caller that turns out to be.
    # F9 (cross-vendor): re-read the status AFTER cleanup(). `status` above was
    # captured pre-cleanup, so returning it made the FIRST terminal read report
    # cleaned=false (state "finished") and the NEXT read cleaned=true (state
    # "cleaned") — a spurious change for a caller polling to completion. A
    # successful cleanup advanced the run to "cleaned"; a failed one left it
    # "finished" with cleanup_error already appended above. Either way the fresh
    # status is the accurate one.
    status = _run_supervisor.inspect(run_id)
    return {**result, **status}


@mcp.tool(group="sessions")
def run_cancel(run_id: Annotated[str, Field(description="Id of a background run, as returned by run_submit")]) -> dict[str, Any]:
    """Cancel a background run started with run_submit.

    Idempotent: calling this on a run that is already finished/cleaned
    reports `cancelled: false, state: <its actual terminal state>` rather
    than erroring — matching execute_code's own "no partial result" rule,
    there is nothing partial to hand back either way.

    Propagation depends on the SELECTED PROVIDER (see
    list_execution_providers' `cancel` capability). The built-in `local`
    provider does not support stopping a run once it has started; that is
    reported honestly here rather than silently pretended to have worked —
    the computation keeps running to completion and its result stays
    available via run_inspect, so bound it in advance with run_submit's own
    `timeout` instead. A provider that DOES advertise `cancel: true` reaches
    the full spawned process tree the same way execute_code's own
    cancellation does — RunSupervisor already owns that; this tool only
    calls it.
    """
    if _run_supervisor is None:
        return errors.error_result(
            errors.INTERNAL, "run supervisor unavailable",
            provider_error="run_supervisor_unavailable",
        )
    try:
        result = _run_supervisor.cancel(run_id)
    except KeyError:
        return errors.error_result(
            errors.VALIDATION, f"unknown run {run_id!r}",
            provider_error="unknown_run", run_id=run_id,
        )
    except providers.UnsupportedCapability as exc:
        return errors.error_result(
            errors.VALIDATION,
            f"provider {exc.provider_id!r} does not support cancelling a "
            "run once it has started; the computation continues to "
            "completion and its result stays available via run_inspect",
            provider_error=exc.code, requested_provider=exc.provider_id,
            run_id=run_id,
        )
    except providers.ProviderOperationFailure as exc:
        return errors.error_result(
            errors.INTERNAL, str(exc), provider_error=exc.code,
            requested_provider=exc.provider_id, run_id=run_id,
        )
    return {"ok": True, **result}


@mcp.tool(group="calculator")
def evaluate_expression(expression: Annotated[str, Field(description="Symbolic math expression to evaluate via SymPy, e.g. 'integrate(x**2, x)', 'diff(sin(x)*x, x)', 'series(sin(x), x, 0, 6)', 'sqrt(144) + 2**10'. 'rate' is one name; for a product write x*y, not xy")]) -> dict[str, Any]:
    """Use evaluate_expression, not calc_exact, for something other than
    plain arithmetic on literal values. Symbolically evaluate to a value or
    closed form via sympify: 'sqrt(144) + 2**10'. Not simplification — for
    simplified/factored/expanded forms, use symbolic(op="simplify").

    Also reaches calculus forms no other tool exposes: `diff(expr, x)`
    (derivative), `integrate(expr, x)` / `integrate(expr, (x, a, b))`
    (indefinite/definite), and `series(expr, x, x0, n)` (Taylor expansion) —
    see this parameter's own examples.

    Returns `value` (if the result is a number) or the evaluated
    expression, plus `type`."""
    return logic.evaluate_expression(expression)


@mcp.tool(group="calculator")
def truth_table(expression: Annotated[str, Field(description="Boolean logic expression to tabulate, e.g. 'a and b or not c', 'p xor q', 'a implies b'")]) -> dict[str, Any]:
    """Build the truth table for a boolean expression over and/or/not/xor/
    implies/iff (plus true/false constants and variables): 'a and b or not
    c', 'p xor q', 'a implies b'. Use z3_check, not this, for satisfiability
    over inequalities or non-boolean variables; use evaluate_expression for
    symbolic (non-boolean) math.

    Returns `variables` (sorted names) and `rows` (one dict per assignment,
    each variable name -> bool plus `result`), plus `row_count`,
    `satisfiable` (any row true), and `tautology` (every row true)."""
    return logic.truth_table(expression)


@mcp.tool(group="verification")
def z3_check(smt2: Annotated[str, Field(description="SMT-LIB2 script to check for satisfiability, e.g. '(declare-const x Int)(assert (> x 5))(check-sat)'")]) -> dict[str, Any]:
    """Use z3_check, not symbolic(op="solve"), for satisfiability over
    inequalities, boolean combinations, or several variables at once: sat/
    unsat/unknown plus a model. Example:
    '(declare-const x Int)(assert (> x 5))(check-sat)'. It takes SMT-LIB2 only
    (no DIMACS) and limits push counts and nesting. A script gets one
    (check-sat), with no assumptions or optimization.

    `unsat` is graded `solver_proven` — see `grade_basis` for the engine
    version and timeout bound it was decided within. `sat` is graded
    `ungraded`: it's a real decided answer, just not a proof — reserving
    `solver_proven` for `unsat` means a counterexample can never wear a
    proof grade. `unknown` carries no proof either way and is also graded
    `ungraded`.
    """
    return grades.grade_z3_check(logic.z3_check(smt2))


@mcp.tool(group="verification")
def plan_order(
    steps: Annotated[list[dict[str, Any]], Field(description="The steps, each {id, depends_on?: [ids], exclusive_with?: [ids], cost?: number}. exclusive_with: never in the same wave. Input order breaks ties")],
    max_parallel: Annotated[int | None, Field(description="Most steps in one wave; null means no limit")] = None,
    timeout: Annotated[int, Field(description="Seconds the solver may take, 1 to 120. Only exclusive_with and max_parallel can need it")] = 30,
) -> dict[str, Any]:
    """Put steps or tasks that depend on each other in a valid order, grouped
    into the fewest parallel waves, or name the exact dependency cycle. With a
    cost on each step, also the critical path and slack.

    For a build, migration or work schedule. Use z3_check, not this, for rules
    beyond prerequisites, exclusions and a limit per wave.

    `outcome` is ordered, cyclic or unknown. `wave_count_proven_minimal` says
    whether fewer waves are ruled out, and `proven_by` how: graph or solver.
    unknown: the solver hit `timeout`, and no schedule is given. The proof is
    about the dependencies listed, not about missing ones. `critical_path` and
    `slack` ignore exclusive_with and max_parallel. At most 1,000 steps, or 100
    with exclusive_with or max_parallel.
    """
    return plan_order_module.plan_order(steps, max_parallel=max_parallel, timeout=timeout)


@mcp.tool(group="calculator")
def matrix(rows: Annotated[list[list[int | float | str]], Field(description="Row-major matrix as a JSON array of arrays; each entry is a number or a scalar expression string like 'sqrt(2)' ('xy' is one name, not x*y)")],
          op: Annotated[str, Field(description="Operation to apply: one of det, inverse, eigenvalues, transpose, rank, trace")]) -> dict[str, Any]:
    """Structured matrix operations: det, inverse, eigenvalues, transpose, rank, trace.

    `evaluate_expression` refuses `Matrix([[1,2],[3,4]])` on purpose — `[`/`]`
    are denied there to block subscript-based RCE escapes, and a matrix
    literal is collateral from that (correctly aimed) screen. This tool is
    the structured replacement: `rows` is a JSON array of arrays (row-major),
    never a string to parse. Each entry is either a JSON number, used
    directly, or a scalar expression string ('1/2', 'sqrt(2)', 'x+1'),
    screened per-entry the same way evaluate_expression screens its input
    before anything reaches SymPy. Example: rows=[[1,2],[3,4]], op='det' -> -2.
    """
    return linalg.matrix(rows, op)


@mcp.tool(group="analysis")
def analyze_complexity(code: Annotated[str, Field(description="Source code snippet to analyze structurally for its asymptotic time complexity")],
                       language: Annotated[str, Field(description="Language `code` is written in; default 'python3'")] = "python3") -> dict[str, Any]:
    """Estimate the asymptotic (Big-O) time complexity of a code snippet via static heuristic structural analysis (unmeasured; use benchmark for empirical runtime measurement)."""
    return complexity.analyze(code, language)


@mcp.tool(group="analysis")
def benchmark(code: Annotated[str, Field(description="Program that reads integer N from stdin's first line and does work sized by N")],
              language: Annotated[str, Field(description="Language `code` is written in; default 'python3'")] = "python3",
              sizes: Annotated[str, Field(description="Comma-separated input sizes to run at, e.g. '100,1000,10000,100000' (this default: 4 sizes 10x apart, decided via curve-fit). 3 is the accepted minimum but can only return noise-floor O(1) or an inconclusive estimate — never a growth class, not even exponential, which needs 2+ agreeing doubling ratios (so 4+ sizes) and cannot decide on one; 4+ sizes are needed to trust the curve fit; 5+ DOUBLING sizes (n,2n,4n,8n,16n) are needed for a robust ratio median")] = "100,1000,10000,100000",
              timeout: Annotated[int, Field(description="Wall-clock seconds allowed per size before that run is killed")] = 30,
              ctx: Context = None) -> dict[str, Any]:
    """Empirically measure time complexity by running code at increasing input sizes.

    Contract: the code must read an integer N from stdin (first line) and do work
    sized by N. codecalc runs it at each size in `sizes` and fits the growth
    curve to estimate Big-O (O(1), O(log n), O(n), O(n log n), O(n^2)...). 3
    sizes (the accepted minimum) can only return noise-floor O(1) or
    "inconclusive" — never a growth class, not even exponential; 4+ sizes are
    needed to trust the curve fit, 5+ doubling sizes for a robust ratio
    median — `estimate_basis` names which estimator decided.
    Example python: 'import sys\\nn=int(sys.stdin.readline()); s=0\\nfor i in range(n): s+=i\\nprint(s)'
    """
    # Progress deliberately NOT documented in the docstring above: the
    # docstring is this tool's `description` on the wire, and
    # scripts/tool_select_eval.py scores tool SELECTION against it —
    # measured, adding this paragraph there cost 2 top-1 hits on the `full`
    # baseline (BM25's length normalization dilutes the terms a prompt
    # actually matches on). See CHANGELOG.md and `tools.benchmark`'s own
    # docstring (not served to any client) for what this reports and why an
    # auto-scale retry does not get its own progress sequence.
    return tools.benchmark(code, language=language, sizes=sizes, timeout=timeout,
                           on_progress=_sync_progress(ctx))


@mcp.tool(group="execution")
def compare_execution(snippets: Annotated[dict[str, str], Field(description="Language name -> code; each snippet must be a complete, valid program in its own language")],
                      stdin: Annotated[str, Field(description="Text piped to every snippet's standard input; empty means no input")] = "",
                      timeout: Annotated[int, Field(description="Wall-clock seconds allowed per language before that run is killed")] = 15,
                      dependencies: Annotated[dict[str, list[str]] | None, Field(description="Not supported here; any truthy value is refused — install packages beforehand instead")] = None,
                      ctx: Context = None) -> dict[str, Any]:
    """Run the same code in multiple languages side by side.

    Returns per-language stdout/stderr/exit/duration plus which was fastest
    (none unless their stdout agrees).
    Example: {"python3": "print(6*7)", "node": "console.log(6*7)"}

    This tool fans out across every language with no per-language install
    plumbing behind it; use `install_package`/`execute_code(dependencies=...)`
    beforehand instead. A `# /// script` block in a snippet is likewise never
    installed, but is DISCLOSED (advisory-only), not dropped: a python3 row
    that carries one gets `dependencies: {"status": "unsupported", "reason": ...}`.
    """
    # Progress not documented in the docstring above — same reasoning as
    # benchmark's own comment just above it: the docstring feeds
    # tool_select_eval's BM25 corpus, and this paragraph measurably hurt
    # selection there. Reports once per language, in `snippets`' own
    # iteration order; see CHANGELOG.md.
    if dependencies:
        return errors.error_result(
            errors.VALIDATION,
            "compare_execution does not install per-run dependencies (no "
            "per-language installer here — see this tool's own docstring); "
            "install packages first via install_package or "
            "execute_code(dependencies=...), then compare code that needs "
            "nothing further installed",
            provider_error="unsupported_capability",
            capability="dependencies",
        )
    return tools.compare_execution(snippets, stdin=stdin, timeout=timeout,
                                   on_progress=_sync_progress(ctx))


@mcp.tool(group="execution")
def runtimes_status(languages: Annotated[str, Field(description="Comma-separated languages to check, e.g. 'python3,node,rust'; empty checks all")] = "") -> dict[str, Any]:
    """Check every language runtime for available updates (NON-MUTATING).

    Reports current vs latest version per language, which package manager owns
    it (mise/rustup/swiftly/apt/npm/uv), and the exact command that would run.

    APT ENTRIES: `latest` is the newest version in THIS machine's configured
    apt sources, not upstream's release. `latest_scope` is always "apt-sources"
    on an apt entry, so gcc 13.3 on Ubuntu 24.04 reading "up to date" means
    current for those sources, not newest anywhere. `installed: false` means no
    package of the language is installed and its executable is not on PATH;
    that entry has `current: null` and `latest: null`, and `summary.not_installed`
    counts them.

    Each entry also carries `tier` (registry.RELIABILITY_TIERS) — see
    list_languages for what `tested`/`best_effort`/`plan_only` mean. A
    current, up-to-date toolchain can still be `best_effort`: `tier` is
    orthogonal to whether the update check below found a newer version.

    NETWORK: yes. Non-mutating refers to this machine's runtimes, not to
    traffic — each package manager is asked what the latest version is, and
    they answer by contacting their own remote index.
    """
    return runtimes.status(languages or None)


@mcp.tool(group="admin")
async def update_runtimes(languages: Annotated[str, Field(description="Comma-separated languages to update, e.g. 'python3,node,rust'; empty updates all")] = "",
                          apply: Annotated[bool, Field(description="False (default) is a dry run reporting commands only; True actually runs them and asks for confirmation first")] = False,
                          timeout: Annotated[int, Field(description="Wall-clock seconds allowed for the update commands to complete")] = 600,
                          ctx: Context = None) -> dict[str, Any] | InputRequiredResult:
    """Update language runtimes. SAFE BY DEFAULT: with apply=False this is a
    dry run — it returns the update commands that WOULD run without changing
    anything. Pass apply=True to actually execute them (mise up, rustup update,
    swiftly update latest --assume-yes, apt-get upgrade of language packages, npm -g update, uv tool
    upgrade).

    apply=True asks the caller to confirm first (a protocol-level gate, not
    just the `anthropic/requiresUserInteraction` `_meta` hint — see
    codecalc/confirmation.py); apply=False is never gated, since nothing runs.

    PRIVILEGE: the apt manager updates system packages and its command begins
    with `sudo`. Those commands do NOT run unless the HOST has set
    CODECALC_ALLOW_RUNTIME_APPLY=1; without it they are reported as skipped
    with `ok: false` and the variable named, and the rest still run. Every
    entry carries an `elevated` flag either way. mise/rustup/swiftly/npm/uv
    touch user-owned toolchains and are never gated.

    NETWORK: yes, on both paths. apply=False still asks each manager what the
    latest version is, which is a remote lookup; apply=True additionally
    downloads and installs. "Dry run" bounds what changes on disk, not what is
    sent.
    """
    if apply:
        gate = await confirmation.require_confirmation(
            ctx, tool="update_runtimes",
            message=(
                f"Apply runtime updates for {languages or 'all configured languages'}? "
                "This runs package-manager commands (mise/rustup/npm/uv, and apt "
                "with sudo when CODECALC_ALLOW_RUNTIME_APPLY=1) that change installed toolchains."
            ),
            echo={"languages": languages or "all"}, audit_log=_audit_log,
        )
        if gate is not None:
            return gate
    return runtimes.update(languages or None, apply=apply, timeout=timeout)


@mcp.resource("codecalc://session/{session_id}/files/{+path}",
              name="Session file",
              description="Any file in a codecalc session workspace. Images render inline; text returns as text; other files download.",
              mime_type="application/octet-stream")
def session_file_resource(session_id: str, path: str):
    """MCP resource: session workspace file. str for text, bytes for binary."""
    result = _session_service.read_file(
        session_id, path, max_bytes=sessions.RESOURCE_MAX_BYTES
    )
    if not result.get("ok"):
        raise ValueError(f"no such file: {path}")
    data = result["content_bytes"]
    mime = result["mime_type"]
    if mime.startswith("image/"):
        return data  # bytes -> BlobResourceContents, rendered inline by clients
    try:
        return data.decode("utf-8")  # str -> TextResourceContents
    except UnicodeDecodeError:
        return data


# ── MCP Apps (io.modelcontextprotocol/ui) resources ─────────────────────────
# Two static, self-contained HTML documents (codecalc/apps_views.py) bound to
# verify_translation/verify_optimization via the `_meta.ui.resourceUri` set in
# `_tool_meta` above. `mime_type=APP_MIME_TYPE` is the SDK's own constant, not
# a literal, so a host that requires the exact spec string never sees a typo.
# `resources/list`'s cache hint (10s, public) already covers these the same
# as every other resource — nothing here is per-caller or ever changes at
# runtime, so no override is needed. See
# docs/design/2026-09-08-mcp-apps-verification-views.md for the research this
# is built from.
@mcp.resource(apps_views.UI_RESOURCE_URIS["verify_translation"],
              name="verify_translation view",
              description="Interactive per-case comparison table for a verify_translation result, "
                          "with first-differing-line highlighting. Ignored by hosts without MCP Apps support.",
              mime_type=APP_MIME_TYPE)
def verify_translation_view() -> str:
    return apps_views.VERIFY_TRANSLATION_HTML


@mcp.resource(apps_views.UI_RESOURCE_URIS["verify_optimization"],
              name="verify_optimization view",
              description="Interactive per-size timing chart and significance table for a "
                          "verify_optimization result. Ignored by hosts without MCP Apps support.",
              mime_type=APP_MIME_TYPE)
def verify_optimization_view() -> str:
    return apps_views.VERIFY_OPTIMIZATION_HTML


# Deliberately left untyped (no `-> dict` or `-> dict[str, Any]`): the body
# below returns EITHER a dict OR a raw `ImageContent` (as_image=True, or an
# image file read without it). Measured against the pinned SDK: annotating
# the union as `dict[str, Any] | ImageContent` builds a schema, but a Union
# return always gets wrapped in `{"result": ...}`, which is a wire-shape
# change to a path that already works, and a shape the published contract
# does not document. session_run has the same untyped treatment, for the
# same reason with a list instead of ImageContent — see its own comment.
@mcp.tool(group="sessions")
def session_read_file(session_id: Annotated[str, Field(description="Id of the session whose workspace file to read")],
                      path: Annotated[str, Field(description="Relative path inside the workspace to read")],
                      max_bytes: Annotated[int, Field(description="Max bytes to read from the file; default 65536 (64 KiB)")] = 65536,
                      as_image: Annotated[bool, Field(description="Return the file as an inline image the model can see, instead of text")] = False):
    """Read a file from a session workspace.

    Text files return content. With as_image=True (or for image files), the
    file is returned as an inline image the model can see. Use session_files
    to discover paths; session_artifacts lists what executed code produced.
    """
    result = _session_service.read_file(
        session_id, path, max_bytes=max_bytes, as_image=as_image
    )
    if not result.get("ok"):
        return result
    data = result.pop("content_bytes")
    if result.pop("is_image"):
        # fastmcp's Image(path=...) helper has no counterpart in the official
        # SDK; ImageContent is the protocol type and wants base64 itself.
        # as_image=True on a non-image file is honoured deliberately: the caller
        # is asserting it knows the bytes are renderable, so fall back to PNG
        # rather than refusing.
        return ImageContent(
            type="image",
            data=base64.b64encode(data).decode("ascii"),
            mimeType=(result.pop("mime_type")
                      if result["mime_type"].startswith("image/") else "image/png"),
        )
    result.pop("mime_type")
    return result


#: MIME types `session_run` will inline as an `ImageContent` block, up to
#: `_MAX_INLINE_IMAGE_BYTES` raw (before base64). Anything else — including an
#: oversize file of one of these types — becomes a `ResourceLink` instead.
_INLINE_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_MAX_INLINE_IMAGE_BYTES = 1024 * 1024  # 1 MiB raw

#: MIME types `session_run` will inline as an `EmbeddedResource` (text) block,
#: up to `_MAX_INLINE_TEXT_BYTES`. Same cap execute_code's own stdout capture
#: uses, so a text artifact and a text stream are held to one ceiling, not two.
_INLINE_TEXT_MIMES = frozenset({"text/csv", "text/plain", "text/html", "application/json"})
_MAX_INLINE_TEXT_BYTES = executor.MAX_OUTPUT_BYTES

#: Total content blocks `session_run` attaches beyond the JSON text block —
#: not per-MIME-type, so 9 small images cap out exactly like 9 mixed files.
_MAX_INLINE_BLOCKS = 8

#: Aggregate inline-BYTE budget (images + embedded text combined) across one
#: `session_run` reply. Matches `sessions.RESOURCE_MAX_BYTES` — the same
#: ceiling a single file already can't exceed to be served as a resource at
#: all. An artifact that would fit alone but not alongside earlier ones in the
#: same reply degrades to a `ResourceLink`; only `_MAX_INLINE_BLOCKS` can drop
#: an artifact from the block list outright. Charged in WIRE bytes: an image
#: is base64-encoded for `ImageContent` (~4/3 its raw size), so it draws down
#: this budget by its encoded length, not its raw one — otherwise a reply
#: could carry ~5.33 MiB of actual base64 while the budget only ever saw
#: 4 MiB of raw bytes. Text blocks go over the wire as-is (no base64), so
#: they're still charged raw.
_INLINE_BUDGET_BYTES = sessions.RESOURCE_MAX_BYTES


def _b64_len(raw_size: int) -> int:
    """Exact base64-encoded length of `raw_size` bytes (with padding),
    computed without touching the data — lets the budget be checked before
    a file is read, not after."""
    return ((raw_size + 2) // 3) * 4


def _artifact_block(session_id: str, artifact: dict, budget_left: int):
    """One content block for `artifact`, plus the bytes it drew from the
    inline budget (0 for a `ResourceLink`, which never embeds bytes).

    Mime is read from `artifact["mime"]` (extension-based, from
    `sessions._artifact_mime`) — never sniffed here either. A file that no
    longer matches what was recorded when it was classified (removed, or
    grown past its recorded size) reads back as None from `resource_read` and
    falls through to a `ResourceLink`, same as an ineligible type would.
    """
    path, size, mime = artifact["path"], artifact["size"], artifact["mime"]
    uri = artifact["resource"]
    if (mime in _INLINE_IMAGE_MIMES and size <= _MAX_INLINE_IMAGE_BYTES
            and _b64_len(size) <= budget_left):
        read = sessions.resource_read(session_id, path, max_bytes=size)
        if read is not None:
            data, _mime = read
            b64 = base64.b64encode(data).decode("ascii")
            return ImageContent(type="image", data=b64, mimeType=mime), len(b64)
    elif mime in _INLINE_TEXT_MIMES and size <= _MAX_INLINE_TEXT_BYTES and size <= budget_left:
        read = sessions.resource_read(session_id, path, max_bytes=size)
        if read is not None:
            data, _mime = read
            text = data.decode(errors="replace")
            return (EmbeddedResource(resource=TextResourceContents(
                        uri=uri, mimeType=mime, text=text)),
                    len(text.encode()))
    return ResourceLink(name=path, uri=uri, mimeType=mime, size=size), 0


def _inline_artifact_blocks(session_id: str, artifacts: list[dict]) -> tuple[list, bool]:
    """Content blocks for `artifacts_created`, plus whether the block cap
    (`_MAX_INLINE_BLOCKS`) left any artifact out entirely. See `session_run`.
    """
    blocks = []
    budget_left = _INLINE_BUDGET_BYTES
    truncated = False
    for artifact in artifacts:
        if len(blocks) >= _MAX_INLINE_BLOCKS:
            truncated = True
            break
        block, consumed = _artifact_block(session_id, artifact, budget_left)
        blocks.append(block)
        budget_left -= consumed
    return blocks, truncated


# Deliberately left `-> dict` (not `dict[str, Any]`), same treatment as
# session_read_file: this can return a LIST of content blocks
# (`[TextContent, *artifact blocks]`, see `_inline_artifact_blocks` above)
# when the run created artifacts, not only a dict. Typing the union wraps
# every reply in `{"result": ...}` (measured against the pinned SDK — see
# session_read_file's own comment), and a caller reading the list branch
# would hit the SDK's own output validation instead: "validation error for
# DictModel ... Input should be a valid dictionary". Left untyped, both
# branches pass through unvalidated exactly as before.
@mcp.tool(group="sessions")
def session_run(session_id: Annotated[str, Field(description="Id of the session workspace to run in")],
                entry_file: Annotated[str, Field(description="Relative path of the file to execute; may import other files already in the workspace")],
                language: Annotated[str | None, Field(description="Language to run `entry_file` as; omit to infer it from the session/file")] = None,
                stdin: Annotated[str, Field(description="Text piped to the program's standard input; empty means no input")] = "",
                timeout: Annotated[int, Field(description="Wall-clock seconds before the run is killed")] = 30,
                dependencies: Annotated[list[str] | None, Field(description="Packages to install before running, e.g. ['requests==2.31.0']")] = None,
                allow_implicit_dependencies: Annotated[bool, Field(description="Opt in to installing packages declared only in a Python PEP 723 '# /// script' block before the sandbox step; default False refuses implicit source-driven installs")] = False,
                ctx: Context = None):
    """Run a multi-file program already written into a session workspace
    (via session_write_file). Use this, not
    execute_code/execute_code_stream/run_submit, when `entry_file` may
    import other files already in that workspace (helper.py, data/...).

    Runs as a fresh process in the session workdir (not the REPL worker), so
    relative imports and data files resolve. Returns stdout/stderr/verdict
    plus the entry file's path. Oversized output spills into the session
    workspace the same way execute_code's does — see its docstring for
    `stdout_spill`/`stderr_spill`.

    Reports `artifacts_created` and inlines small ones as extra content
    blocks (image/text/link), capped at 8 blocks / 4 MiB encoded;
    `truncated_inline: true` past either cap. `dependencies` installs
    packages before running, same rule as execute_code's — see its docstring.

    This tool takes no `max_output_kb` (its inline stdout/stderr stay at the
    64 KiB default and spill past that, same as execute_code's session
    branch) but the `anthropic/maxResultSizeChars` `_meta` it advertises
    covers only that text envelope — the JSON result serialized as the
    reply's `content` text block. The inlined artifact blocks above
    (image/text/link, up to 8 of them within the 4 MiB encoded budget) are
    SEPARATE MCP content blocks, outside the text block this hint bounds.

    Every run copies `entry_file`'s own source into the runner's private
    scratch subdirectory before executing it — never into a root-level
    `main.<ext>` file a session's own files could collide with. A session's
    own `main.py` (or the equivalent for another language) at the session
    root is never touched by running a different entry file.
    """
    # Resource-change notification not documented in the docstring above —
    # same tool_select_eval reasoning as execute_code's own comment. Every
    # successful run fires one `resources/list` change notification (best
    # effort) — the entry file's own scratch copy changes on every call,
    # even when `artifacts_created` is empty. See CHANGELOG.md.
    result = _session_service.run_file(
        session_id, entry_file, language=language, stdin=stdin, timeout=timeout,
        dependencies=dependencies,
        allow_implicit_dependencies=allow_implicit_dependencies,
    )
    if result.get("ok"):
        _notify_resources_changed(ctx)
    created = result.get("artifacts_created")
    if not created:
        return result
    # `_coded` (the @mcp.tool registration wrapper, defined earlier in this
    # module) stamps a dict result but cannot see inside a list, so the
    # contract stamp has to happen HERE, before wrapping — see `_coded`'s own
    # docstring for the general rule this is an instance of.
    result = contract.stamp(errors.ensure_code(result))
    blocks, truncated = _inline_artifact_blocks(session_id, created)
    if truncated:
        result["truncated_inline"] = True
    return [TextContent(type="text", text=json.dumps(result)), *blocks]


@mcp.tool(group="calculator")
def convert_units(value: Annotated[float, Field(description="Numeric quantity to convert, in `from_unit`")],
                  from_unit: Annotated[str, Field(description="Source unit alias, e.g. 'mph', 'celsius', 'GB'; capitals matter; see list_units for all aliases")],
                  to_unit: Annotated[str, Field(description="Target unit alias, e.g. 'km/h', 'fahrenheit', 'MiB'; capitals matter; see list_units for all aliases")]) -> dict[str, Any]:
    """Convert a value between units (dimensional analysis via sympy).

    Supports metric/imperial length, mass, time, speed, energy, power, force,
    pressure, temperature (°C/°F/K), volume, area, data sizes, frequency.
    Capitals matter: mW is milliwatt and MW megawatt, MB megabyte and Mb
    megabit. Another spelling is accepted only if it has one meaning.
    Examples: ('60','mph','km/h'), ('100','celsius','fahrenheit'),
    ('1','GB','MiB'). Use list_units for the full alias table.
    """
    return units.convert(value, from_unit, to_unit)


@mcp.tool(group="calculator")
def physical_constants(name: Annotated[str | None, Field(description="Constant to look up, e.g. 'speed_of_light', 'planck', 'avogadro'; omit to list all 22")] = None) -> dict[str, Any]:
    """Look up a physical constant (speed_of_light, planck, avogadro,
    gravity, electron_mass, gas_constant, ...) or list all 22 with values."""
    return units.constants(name)


@mcp.tool(group="calculator")
def list_units() -> dict[str, Any]:
    """List every supported unit alias — all aliases and spellings — for convert_units."""
    return units.list_units()


# ── exact arithmetic & programmer-mode (ported from the Claude calc skill) ──

@mcp.tool(group="calculator")
def calc_exact(expr: Annotated[str, Field(description="Literal arithmetic expression with no symbols, e.g. '2**64 - 1', 'comb(52,5)', '0.1+0.2 == 0.3'")]) -> dict[str, Any]:
    """Use calc_exact, not evaluate_expression, for a literal arithmetic
    expression with no symbols in it. EXACT arithmetic: 0.1 + 0.2 == 0.3 is
    True here (False in plain Python).

    Everything is an exact rational, integers are arbitrary precision. Supports
    + - * / // % ** comparisons, bitwise ops (& | ^ << >> ~) on integers, and
    whitelisted math functions (sqrt, log, sin, ...) plus pi/e/tau. Use BEFORE
    asserting any computed number: thresholds, ratios, overflows, 'X is N% of Y'.
    Examples: '2**64 - 1', 'comb(52,5)', '0.1+0.2 == 0.3', '0xff & 0x0f'.
    """
    return exact.eval_exact(expr)


@mcp.tool(group="calculator")
def compare_threshold(a: Annotated[str, Field(description="Left-hand numeric expression, evaluated exactly")],
                      op: Annotated[str, Field(description="Comparison operator: one of ==, !=, >, >=, <, <= ('=' also accepted for ==)")],
                      b: Annotated[str, Field(description="Right-hand numeric expression, evaluated exactly")]) -> dict[str, Any]:
    """Exact threshold check with a verdict and the shortfall when it fails.
    Use calc_exact, not this, when you want the computed VALUE rather than a
    threshold comparison.

    `a OP b`. Both sides are evaluated exactly and printed as fractions — a
    threshold comparison written out cannot be gotten backwards. Example:
    ('1/25', '>', '0.05').
    """
    return exact.compare_threshold(a, op, b)


@mcp.tool(group="calculator")
def percentage(part: Annotated[str, Field(description="Numerator expression (rationals accepted), evaluated exactly")],
              total: Annotated[str, Field(description="Denominator expression (rationals accepted), evaluated exactly")]) -> dict[str, Any]:
    """Exact share and percentage of PART / TOTAL. Use calc_exact for a
    single arithmetic expression, or compare_threshold to check the result
    against a threshold rather than just compute it."""
    return exact.percentage(part, total)


@mcp.tool(group="calculator")
def percent_change(from_value: Annotated[str, Field(description="Starting value: a number or exact rational (e.g. '3/4', '1e3'), not an expression like '2*3'; no '_' digit separators; must not be zero")],
                   to_value: Annotated[str, Field(description="Ending value: a number or exact rational (e.g. '3/4', '1e3'), not an expression like '2*3'; no '_' digit separators")]) -> dict[str, Any]:
    """Exact percent change from FROM_VALUE to TO_VALUE. Use percentage,
    not this, for PART / TOTAL rather than a before/after change.

    `(to_value - from_value) / abs(from_value) * 100` — the conventional
    finance definition, relative to the MAGNITUDE of the base so a negative
    from_value does not flip the sign (see `note` when it applies). Refuses
    from_value=0 (undefined) rather than returning infinity — report the
    absolute change instead. Returns `percent_exact` (exact rational),
    `percent_decimal` (rounded), `absolute_change`, `direction`
    ("increase"/"decrease"/"unchanged"), and `multiplier` (to_value /
    from_value, exact)."""
    return exact.percent_change(from_value, to_value)


@mcp.tool(group="calculator")
def calc_stats(nums: Annotated[list[float], Field(description="Sample of numbers to summarize (mean, median, sample stdev, coefficient of variation)")]) -> dict[str, Any]:
    """Mean, median, sample stdev, and coefficient of variation (CV) for a
    sample of numbers. Pairs with percentiles for distribution shape
    (p50/p90/p95/p99) on the same sample, and with benchmark or
    verify_optimization, which are common sources of the timing samples this
    tool summarizes. CV > 0.2 flags run-to-run noise that swamps the effect.
    Returns n/mean/median/stdev/cv plus a cv_note.
    """
    return exact.stats(nums)


@mcp.tool(group="calculator")
def percentiles(nums: Annotated[list[float], Field(description="Sample of numbers to compute p50/p90/p95/p99 for, by nearest-rank and linear interpolation")]) -> dict[str, Any]:
    """p50/p90/p95/p99 (the 50th/90th/95th/99th percentile cutoffs) by
    nearest-rank AND linear interpolation. Pairs with calc_stats, which
    gives mean/median/stdev/CV on the same sample instead of these
    distribution points.

    Warns when n < 100 that p99 is just the maximum wearing a label.
    """
    return exact.percentiles(nums)


@mcp.tool(group="calculator")
def collision_probability(items: Annotated[int, Field(description="Number of items being hashed")],
                          bits: Annotated[int, Field(description="Width of the hash in bits, e.g. 32, 64, 128")]) -> dict[str, Any]:
    """Birthday-bound hash collision probability: 1 - exp(-n^2 / (2*2^b)).

    Sizes hashes: 1e6 items into 64 bits is ~2.7e-8; 1e5 into 32 bits is ~0.69
    — the answer to 'can I truncate this to 8 hex chars?' (no).
    """
    return exact.collision_prob(items, bits)


@mcp.tool(group="calculator")
def data_sizes(n: Annotated[int, Field(description="Byte count to express in both binary (KiB/MiB/GiB/TiB, /1024) and decimal (KB/MB/GB/TB, /1000) units")]) -> dict[str, Any]:
    """Byte counts for a plain integer, both binary and decimal — the gap
    between them is where '291 MB' and '277 MiB' silently disagree by 5%.
    For units other than bytes, use convert_units. For a duration, not a
    byte count, use human_duration. Returns `bytes` plus `binary` and
    `decimal` dicts of unit -> value.
    """
    return exact.data_sizes(n)


@mcp.tool(group="calculator")
def human_duration(seconds: Annotated[float, Field(description="Elapsed span in seconds (not a point-in-time timestamp) to humanize, e.g. into '2d 3h 4m 5s'")]) -> dict[str, Any]:
    """Convert a SPAN of elapsed seconds into a humanised duration (e.g.
    '2d 3h 4m 5s') plus per-day and per-30d rates. For an epoch timestamp
    to a calendar date, use epoch_time instead. For byte counts, not
    seconds, use data_sizes. Returns `human`, `per_day`, `per_30d`, and the
    echoed `seconds`."""
    return exact.human_duration(seconds)


@mcp.tool(group="calculator")
def epoch_time(n: Annotated[str, Field(description="Epoch timestamp to convert to ISO 8601 UTC; units (seconds/millis/micros/nanos) are inferred from magnitude")]) -> dict[str, Any]:
    """Epoch seconds/millis/micros/nanos to ISO 8601 UTC (implausible readings
    suppressed)."""
    return exact.epoch_time(n)


def _mode_dispatch_error(tool_name: str, mode_arg: str, mode: str, mode_params: dict,
                          values: dict) -> dict | None:
    """Closed-enum validation shared by `bits`/`symbolic`.

    Both are the 2026-09-08 merge of four single-purpose tools each into one
    `mode`/`op`-selected tool — a same-signature-UNION merge
    (docs/design/2026-08-10-tool-facade.md's "Scope amendment on tool
    count"), not the generic `call_capability(name, args)` facade that
    document's §2 rejects: every mode still resolves to the ORIGINAL
    function with the ORIGINAL validation and result shape, plus one
    additive selector key. `mode_arg` is the caller-facing parameter name
    ("mode" for `bits`, "op" for `symbolic`) used only in the error text.

    Returns an `errors.VALIDATION` result naming the missing or extra
    parameter, or None when `values` holds exactly what `mode_params[mode]`
    calls for — checked with `is None`, never truthiness, so a legitimate
    falsy argument (`n=0`, `align=0`) is never mistaken for "not given".
    """
    if mode not in mode_params:
        return errors.error_result(
            errors.VALIDATION,
            f"{tool_name}: unknown {mode_arg} {mode!r}; expected one of "
            f"{tuple(mode_params)}")
    spec = mode_params[mode]
    allowed = set(spec["required"]) | set(spec["optional"])
    missing = [p for p in spec["required"] if values.get(p) is None]
    if missing:
        return errors.error_result(
            errors.VALIDATION,
            f"{tool_name}({mode_arg}={mode!r}) requires {', '.join(missing)}")
    extra = sorted(p for p, v in values.items() if p not in allowed and v is not None)
    if extra:
        return errors.error_result(
            errors.VALIDATION,
            f"{tool_name}({mode_arg}={mode!r}) does not accept {', '.join(extra)}; "
            f"that parameter belongs to a different {mode_arg}")
    return None


#: mode -> which of `bits`' union parameters that mode requires/accepts.
#: `width` defaults to None at the SIGNATURE level, not bitop's original 64
#: default, so "not given" stays distinguishable from mode="repr"'s own,
#: genuinely different, None default (base_repr's width=None means "skip
#: width analysis", not "use 64") — `bits` itself substitutes 64 for
#: mode="op" below, after this table has already decided width is optional
#: there.
_BITS_MODE_PARAMS = {
    "analysis": {"required": ("n",), "optional": ("align",)},
    "op": {"required": ("a", "op"), "optional": ("b", "width")},
    "widths": {"required": ("n",), "optional": ()},
    "repr": {"required": ("n",), "optional": ("width",)},
}


@mcp.tool(group="calculator")
def bits(mode: Annotated[str, Field(description="Which fact/operation to compute: 'analysis', 'op', 'widths', or 'repr' (each has its own required params)")],
         n: Annotated[int | None, Field(description="The integer to inspect; required by modes 'analysis', 'widths', and 'repr'")] = None,
         align: Annotated[int | None, Field(description="Alignment boundary for mode='analysis'; reports padding needed to reach it")] = None,
         a: Annotated[int | None, Field(description="First operand for mode='op'; required by that mode")] = None,
         op: Annotated[str | None, Field(description="Bit operation for mode='op': and/or/xor/nand/nor/xnor/not/shl/shr/sar/rol/ror")] = None,
         b: Annotated[int | None, Field(description="Second operand for mode='op'; required unless op='not'")] = None,
         width: Annotated[int | None, Field(description="Bit width for mode='op' (8/16/32/64, default 64) or mode='repr' (omit to skip width analysis)")] = None) -> dict[str, Any]:
    """Programmer-mode integer facts and operations, selected by `mode` —
    replaces the four former standalone tools bit_analysis, bitop,
    int_widths and base_repr, retired in 0.12.0 (CHANGELOG.md). Every mode
    returns exactly its former tool's own result, plus `mode` (additive).

    mode="analysis" (was bit_analysis) — facts about a single N: popcount,
    bit length, trailing zeros, power-of-two check, next power of two. Used
    by this mode: `n` (required), `align` (optional).

    mode="op" (was bitop) — combine two integers `a`/`b` with
    and/or/xor/nand/nor/xnor/not/shl/shr/sar/rol/ror at a fixed `width`
    (8/16/32/64). Every result shows unsigned,
    signed (two's complement), hex, octal and binary. shr is logical
    (zero-fill); sar is arithmetic (sign-propagating) — 0x80 shr 1 = 0x40
    (+64) but 0x80 sar 1 = 0xC0 (-64); rol/ror rotate bits around the width
    instead of shifting them out. A left shift that drops bits says
    OVERFLOW and shows the unbounded answer. Used by this mode: `a`, `op`
    (required), `b` (required unless op="not"), `width` (optional).

    mode="widths" (was int_widths) — which widths (i8..i64/u8..u64) hold
    `n`, and the wrapped value where they do not; flags anything past 2^53
    as unable to round-trip through a JS number or JSON float. Used by this
    mode: `n` (required).

    mode="repr" (was base_repr) — hex/oct/bin of `n`; with `width`, two's
    complement and signed-overflow detection. Used by this mode: `n`
    (required), `width` (optional).
    """
    err = _mode_dispatch_error(
        "bits", "mode", mode, _BITS_MODE_PARAMS,
        {"n": n, "align": align, "a": a, "op": op, "b": b, "width": width})
    if err is not None:
        return err
    if mode == "analysis":
        result = exact.bit_analysis(n, align)
    elif mode == "op":
        result = exact.bitop(a, op, b, width if width is not None else 64)
    elif mode == "widths":
        result = exact.int_widths(n)
    else:  # mode == "repr"
        result = exact.base_repr(n, width)
    result["mode"] = mode
    return result


@mcp.tool(group="calculator")
def radix_convert(value: Annotated[str, Field(description="Digit string to convert (fractions with '.' accepted), in `from_base`")],
                  from_base: Annotated[int, Field(description="Base `value` is written in; valid range 2..36, default 10")] = 10,
                  to_base: Annotated[int, Field(description="Base to convert `value` into; valid range 2..36, default 10")] = 10) -> dict[str, Any]:
    """Convert a value between ANY bases 2..36, fractions included; bases that
    cannot represent the fraction (e.g. 0.1 in base 2) are flagged
    non-terminating. `radix_convert('zz', 36, 7)` is one call."""
    return exact.radix_convert(value, from_base, to_base)


@mcp.tool(group="calculator")
def float_repr(x: Annotated[float, Field(description="Value to inspect as binary64: exact stored value, raw bits, ULP, neighbours, and representability")]) -> dict[str, Any]:
    """What binary64 actually stores for X: exact value, raw bits, ULP, both
    neighbours, and whether the literal is representable. `float_repr(0.1)`
    shows 0.1000000000000000055511151231257827...; `float_repr(0.25)` says
    EXACT. Above 2^53 warns consecutive integers are indistinguishable."""
    return exact.float_repr(x)


@mcp.tool(group="verification")
def algebraic_equiv(a: Annotated[str, Field(description="First symbolic expression to compare for algebraic identity; for a product write x*y, not xy, which is one name")],
                    b: Annotated[str, Field(description="Second symbolic expression to compare for algebraic identity")]) -> dict[str, Any]:
    """Are two expressions algebraically identical? 'is (a*b)/c the same as
    a*(b/c)?' answered exactly. Use symbolic(op="simplify"), not this, to
    see one expression's own simplified/factored/expanded forms rather than
    compare two; use verify_translation to compare running PROGRAMS, not
    expressions. Caveat: symbolic identity says nothing about float
    rounding, integer truncation or modular overflow."""
    return exact.algebraic_equiv(a, b)


#: op -> which of `symbolic`' union parameters that op requires/accepts.
#: `var`/`point` default to None at the SIGNATURE level rather than
#: solve_expression/limit_expression's original "x"/"oo" — a real string
#: default is indistinguishable from "the caller explicitly passed the
#: default", which would make `_mode_dispatch_error` unable to reject
#: `op="simplify", var="x"` (var does not belong to simplify) as an extra
#: parameter. The dispatch below substitutes "x"/"oo" itself once validation
#: has already decided the combination is well-formed.
_SYMBOLIC_MODE_PARAMS = {
    "solve": {"required": ("expr",), "optional": ("var",)},
    "solve_linear": {"required": ("system", "variables"), "optional": ()},
    "simplify": {"required": ("expr",), "optional": ()},
    "limit": {"required": ("expr",), "optional": ("var", "point")},
}


@mcp.tool(group="calculator")
def symbolic(op: Annotated[str, Field(description="Which symbolic operation to run: 'solve', 'solve_linear', 'simplify', or 'limit' (each has its own required params)")],
            expr: Annotated[str | None, Field(description="Expression or equation to solve/simplify/take the limit of; required by op='solve'/'simplify'/'limit'. For a product write x*y, not xy, which is one name")] = None,
            var: Annotated[str | None, Field(description="Variable to solve for or take the limit over; optional, default 'x'; used by op='solve'/'limit'")] = None,
            point: Annotated[str | None, Field(description="Point `var` approaches for op='limit'; optional, default 'oo' (infinity). Where the two sides of a finite point differ, `limit` is the right-hand one and `left_limit` the other")] = None,
            system: Annotated[str | None, Field(description="';'-separated equations for op='solve_linear' (non-linear systems work too, e.g. 'x**2 + y**2 = 5; x - y = -1'), e.g. 'x + y = 10; x - y = 2'; required by that op")] = None,
            variables: Annotated[str | None, Field(description="Comma-separated variable names for op='solve_linear', e.g. 'x, y'; required by that op")] = None) -> dict[str, Any]:
    """Symbolic algebra, selected by `op` — replaces the four former
    standalone tools solve_expression, solve_linear, simplify_expression
    and limit_expression, retired in 0.12.0 (CHANGELOG.md). Every op
    returns exactly its former tool's own result, plus `op` (additive).

    op="solve" (was solve_expression) — the roots of one equation:
    'x**2 - 4 = 0', '2*x + 1 = 7'. For a system of several equations, use
    op="solve_linear". For general constraint satisfiability (inequalities,
    boolean constraints, multiple solvers), use z3_check. Returns
    `solutions` as a list of strings alongside the parsed `equation` and
    `variable`. Used by this op: `expr` (required), `var` (optional).

    op="solve_linear" (was solve_linear) — a system of equations sharing
    variables; despite the name, non-linear systems work too (e.g.
    'x**2 + y**2 = 5; x - y = -1'). Example: system='x + y = 10; x - y = 2',
    variables='x, y'. Used by this op: `system`, `variables` (both
    required).

    op="simplify" (was simplify_expression) — simplify, factor, and expand
    an expression — algebraic forms, not solving (use op="solve") and not a
    numeric value (use calc_exact). Returns `simplified`, `factored`, and
    `expanded` as strings alongside the parsed `original`. Used by this op:
    `expr` (required).

    op="limit" (was limit_expression) — asymptotic behaviour: limit of
    `expr` as `var` -> `point`. 'symbolic("limit", "n*log(n)/n**2", "n")'
    returns 0 — settles complexity arguments faster than arguing. Used by
    this op: `expr` (required), `var` (optional), `point` (optional).
    """
    err = _mode_dispatch_error(
        "symbolic", "op", op, _SYMBOLIC_MODE_PARAMS,
        {"expr": expr, "var": var, "point": point, "system": system, "variables": variables})
    if err is not None:
        return err
    if op == "solve":
        result = exact.solve_expression(expr, var if var is not None else "x")
    elif op == "solve_linear":
        vars_ = [v.strip() for v in variables.split(",") if v.strip()]
        result = logic.solve_linear(system, vars_)
    elif op == "simplify":
        result = exact.simplify_expression(expr)
    else:  # op == "limit"
        result = exact.limit_expression(
            expr, var if var is not None else "x", point if point is not None else "oo")
    result["op"] = op
    return result


@mcp.tool(group="verification")
def verify_translation(source_code: Annotated[str, Field(description="Original program, in `source_language`")],
                       source_language: Annotated[str, Field(description="Language of `source_code`")],
                       target_code: Annotated[str, Field(description="Ported program, in `target_language`, to check against `source_code`")],
                       target_language: Annotated[str, Field(description="Language of `target_code`")],
                       test_inputs: Annotated[list[str] | None, Field(description="Inputs to run both programs on and compare, in the program's own input format; PROVEN takes a match on one. Omit to use the default edge-case set")] = None,
                       mask: Annotated[list[str] | None, Field(description="Regexes for volatile text to leave out, e.g. timestamps")] = None,
                       float_tolerance: Annotated[dict[str, Any] | None, Field(description="{rel (max 0.01), abs (max 1e-6), why}: how far apart printed floats may be, and the reason")] = None,
                       generate_inputs: Annotated[bool, Field(description="Also run boundary, huge, reordered and malformed stdin inputs")] = False,
                       min_inputs: Annotated[int | None, Field(description="With generate_inputs, how many different inputs in all; default 20, at most 50")] = None,
                       canary_code: Annotated[str | None, Field(description="`target_code` with one deliberate mistake; tells whether the inputs would notice")] = None) -> dict[str, Any]:
    """PROVE that a port is equivalent: run both programs, compare their output.

    You write the translation — you are the language model. This runs your
    source and your port on the same inputs and reports, per input, whether
    they matched, diverged, or could not be compared (a runtime that is missing
    or a program that failed on both sides alike is INCONCLUSIVE, never a pass;
    `failed_differently` lists exit codes that differ there).

    Use it after porting anything: python3 -> go, node -> rust, a rewritten
    function against the original. Pair with compare_edge_cases to find the
    inputs worth testing.

    Matching tolerates only line-ending/trailing-whitespace noise;
    stdout_raw carries what actually ran.

    `proof` PROVEN means the same stdout on ten or more different inputs that
    were run, one of your test_inputs among them; without test_inputs it is
    PARTLY at best. It says nothing about other inputs, files or stderr: a wrong
    threshold between two tested numbers is not seen.

    A pass is graded `cross_checked` (two independent implementations, run
    and agreeing — see `grade_basis` for which runtimes). A non-pass is
    graded `ungraded`: never a softer positive grade.
    """
    result = translation.verify_translation(
        source_language, source_code, target_language, target_code,
    # The FULL set, not DEFAULT_EDGE_INPUTS[:4]. The slice kept '', '0', '1', '-1'
        # and discarded '10', '100' and '0.1\n0.2' — the multi-digit cases and the
        # float one. Float formatting is among the most common genuine divergences
        # between ports, so the default evidence excluded the input most likely to
        # find a real bug.
        #
        # Demonstrated rather than argued: a python3 -> node port that agrees on
        # every integral sum and differs only in float rendering was CERTIFIED by
        # the old default and rejected by the full set.
        #
        #     D[:4]  passed=True   matched=4 mismatched=0
        #     D      passed=False  mismatched on '0.1\n0.2':
        #                          '0.30000000000000004' vs '0.3'
        #
        # Cost of the change, measured: 0.38s -> 0.67s per call.
        test_inputs or None,  # None: the defaults, which are not the caller's
        mask=mask, float_tolerance=float_tolerance, generate_inputs=generate_inputs,
        min_inputs=min_inputs, canary_code=canary_code)
    if not result["ok"]:  # refused, so there is nothing to grade
        return result
    return grades.grade_verify_translation(result, source_language, target_language)


@mcp.tool(group="verification")
def compare_edge_cases(snippets: Annotated[dict[str, str], Field(description="Language name -> code; provide one correct snippet per language, implementing the same logic")],
                       inputs: Annotated[list[str] | None, Field(description="Inputs to run every snippet on; omit for the default set covering empty/zero/negative/float cases")] = None) -> dict[str, Any]:
    """Run the same logic in N languages on edge-case inputs and flag divergence.

    Default inputs cover empty, zero, negative, and float-precision cases:
    ['', '0', '1', '-1', '10', '100', '0.1\\n0.2']. Returns a per-input
    matrix plus a divergences list where languages disagree on identical
    input. Inputs listed in `inconclusive_inputs` were not fully compared, so
    divergence_count 0 alone is not agreement.
    """
    return translation.compare_edge_cases(snippets, inputs=inputs)


@mcp.tool(group="verification")
def verify_optimization(original: Annotated[str, Field(description="Baseline program to compare against")],
                        candidate: Annotated[str, Field(description="Optimised version of `original`, to prove correct and measurably faster")],
                        language: Annotated[str, Field(description="Language both `original` and `candidate` are written in")],
                        test_inputs: Annotated[list[str] | None, Field(description="Inputs to confirm both programs still agree on, in their own input format; PROVEN takes a match on one. Omit to use the default set")] = None,
                        sizes: Annotated[list[int] | None, Field(description="Input sizes to time both programs at (2-3+ sizes needed for significance); omit for defaults")] = None,
                        min_speedup: Annotated[float, Field(description="Minimum median speedup ratio required to accept the optimisation; default 1.15 (15% faster)")] = optimization.DEFAULT_MIN_SPEEDUP,
                        mask: Annotated[list[str] | None, Field(description="Regexes for volatile text to leave out, e.g. timestamps")] = None,
                        float_tolerance: Annotated[dict[str, Any] | None, Field(description="{rel (max 0.01), abs (max 1e-6), why}: how far apart printed floats may be, and the reason")] = None,
                        generate_inputs: Annotated[bool, Field(description="Also run boundary, huge, reordered and malformed stdin inputs")] = False,
                        canary_code: Annotated[str | None, Field(description="`candidate` with one deliberate mistake; tells whether the inputs would notice")] = None,
                        ctx: Context = None) -> dict[str, Any]:
    """PROVE an optimisation: same outputs, measurably AND SIGNIFICANTLY faster.

    Two gates, in order. Correctness: runs `candidate` against `original` on
    shared inputs — a faster-but-wrong candidate fails here and is never
    timed. Speed: times both at increasing sizes, where their output must
    match as well; accepts only when the
    median ratio clears `min_speedup` AND a one-sided Mann-Whitney U test
    rejects "not faster" at every counted size (2-3), or a
    Bonferroni-corrected majority above that — one size never accepts alone.
    See `inference` for the per-size U statistic, p-value, effect size.

    A rejection names which gate failed and by how much, e.g. "correct, 1.3x
    median, but only 1/4 sizes significant."

    Accepted grades `cross_checked`; any rejection — wrong, not faster
    enough, not significant — grades `ungraded`: correctness alone earns no
    grade for the speed claim this tool answers.
    """
    # Progress not documented in the docstring above — same reasoning as
    # benchmark's/compare_execution's own comments: the docstring feeds
    # tool_select_eval's BM25 corpus, and an equivalent paragraph measurably
    # hurt selection there. Reports once after each of four phases COMPLETES
    # (correctness, baseline sizes, candidate sizes, alignment — see
    # optimization.PROGRESS_PHASES); a phase that fails reports nothing for
    # itself, and later phases never ran. See CHANGELOG.md.
    result = optimization.verify_optimization(
        original, candidate, language, test_inputs=test_inputs,
        sizes=sizes, min_speedup=min_speedup, on_progress=_sync_progress(ctx),
        mask=mask, float_tolerance=float_tolerance, generate_inputs=generate_inputs,
        canary_code=canary_code)
    return grades.grade_verify_optimization(result, result.get("language", language))


@mcp.tool(group="analysis")
def extract_function(code: Annotated[str, Field(description="Source containing the function to extract, plus its imports and helpers")],
                     language: Annotated[str, Field(description="Language `code` is written in; python3 gets ast extraction, others best-effort block extraction")],
                     function_name: Annotated[str, Field(description="Name of the function within `code` to extract into a standalone program")],
                     call: Annotated[str | None, Field(description="Call expression to invoke the extracted function; python3 only, other languages are not run. `random` is seeded again just before it, so a pass can miss a change that the import made to its state")] = None,
                     test_inputs: Annotated[list[str] | None, Field(description="Inputs to run the extracted python3 program with, one run per input")] = None) -> dict[str, Any]:
    """Extract a named function (with its imports + referenced helpers) into a
    standalone program and run it in the sandbox.

    python3 gets ast extraction (pass `call` to choose the call it runs);
    other languages best-effort block extraction, not run. `passed` null means
    no verdict, true that it matched the original. Returns the extracted
    program and per-input runs.
    """
    return optimization.extract_function(code, language, function_name,
                                         call=call, test_inputs=test_inputs)


# ── instructions: a routing map for what THIS process actually registers ───
# Every `@mcp.tool()` line above has now run, so `_ACTIVE_GROUPS` and
# `TOOL_GROUPS` are complete — see the long comment on `instructions=None`
# in the `MCPServer(...)` construction above for why this could not be a
# literal there.

#: Registry entries that are a second spelling of a language already counted,
#: not a language of their own. Mirrors ALIAS_ENTRIES in scripts/check_claims.py
#: — the count this command prints (and the one `_GROUP_ROUTING_TEXT`'s
#: "execution" entry states below) has to agree with the one the README
#: states and the gate enforces, or it is just a fourth opinion. Defined
#: here, ahead of `_tool_groups_report()` below where a caller might expect
#: it, because `_GROUP_ROUTING_TEXT` (immediately below) is a dict literal
#: whose values evaluate immediately and already needs it.
_ALIAS_ENTRIES = {"c++"}

#: One intent-routing sentence per KNOWN_GROUPS member, hand-written (not
#: derived from each tool's own docstring) so this text stays independent
#: of whatever wording the tool-select eval's BM25 scoring is sensitive to
#: on that OTHER surface — `_build_instructions()` below picks only the
#: entries whose key is in `_ACTIVE_GROUPS`, so a `CODECALC_TOOLS=core`
#: process's instructions never names a tool or group it did not register.
_GROUP_ROUTING_TEXT: dict[str, str] = {
    "calculator": (
        "math/logic/units/numbers: evaluate_expression (symbolic, has "
        "variables/calculus) vs calc_exact (exact arithmetic on literal "
        "numbers); symbolic (op=simplify/solve/solve_linear/limit); "
        "truth_table (boolean logic); matrix, calc_stats, percentiles, "
        "percentage, compare_threshold, collision_probability; bits "
        "(mode: one-value facts/op/widths/repr) vs radix_convert "
        "(base-to-base); "
        "float_repr, data_sizes, human_duration (elapsed seconds), "
        "epoch_time (timestamp to date); convert_units, list_units, "
        "physical_constants."
    ),
    "verification": (
        "z3_check (SMT satisfiability) vs symbolic (op=solve, one "
        "equation's roots); algebraic_equiv (symbolic identity); "
        "verify_translation/verify_optimization (prove two programs match "
        "by running both); compare_edge_cases (find divergent inputs); "
        "plan_order (order dependent steps, parallel waves, critical path)."
    ),
    "execution": (
        f"run code ({len(set(registry.LANGUAGES) - _ALIAS_ENTRIES)} "
        "languages): execute_code (one-shot) / execute_code_stream (live "
        "output) / compare_execution (many languages); list_languages, "
        "list_execution_providers, runtimes_status."
    ),
    "sessions": (
        "persistent workspace + background runs: "
        "session_start/session_run/session_stop; "
        "session_files/session_read_file/session_write_file/"
        "session_delete_file/session_artifacts (workspace I/O); "
        "run_submit/run_inspect/run_cancel (async execution)."
    ),
    "analysis": (
        "analyze_complexity (static Big-O) / benchmark (measured Big-O) / "
        "extract_function."
    ),
    "admin": "mutates the host: install_package, update_runtimes.",
}

def _build_instructions() -> str:
    """Routing map for exactly what `_ACTIVE_GROUPS` registered.

    Called once, after every `@mcp.tool()` line has executed (see the call
    site below), so `TOOL_GROUPS`/`_ACTIVE_GROUPS` are both complete and the
    "N tools in K groups" lead sentence is counted from the live registry,
    never a hand-typed number that could drift from it — the same class of
    bug `check_claims.py` exists to catch on the README, now avoided here
    by construction instead. Kept under ~1,800 characters for the default
    (every-group) case; a narrower `CODECALC_TOOLS` only shrinks it further.
    NOT part of the tool-select eval's corpus: scripts/tool_select_eval.py
    scores `"<name> <description>"` per tool from the live registry only
    (`_doc_text`), never `mcp.instructions`.
    """
    active_order = [g for g in ("calculator", "verification", "execution",
                                "sessions", "analysis", "admin") if g in _ACTIVE_GROUPS]
    n_tools = sum(1 for g in TOOL_GROUPS.values() if g in _ACTIVE_GROUPS)
    lead = (
        f"Universal coding & logic calculator, {n_tools} tool"
        f"{'s' if n_tools != 1 else ''} in {len(active_order)} group"
        f"{'s' if len(active_order) != 1 else ''} — pick by intent."
    )
    group_sentences = [f"{g} ({_GROUP_ROUTING_TEXT[g]})" for g in active_order]
    backend_note = (
        f"Execution backend: {executor.backend()} (rust = full sandbox "
        "including no_net; python = fallback, no_net and peak_memory_kb "
        "unenforced — see CODECALC_REQUIRE_NATIVE)."
    )
    return " ".join([lead, *group_sentences, backend_note])


def _install_instructions() -> None:
    """Set `mcp.instructions` from `_build_instructions()`.

    `MCPServer.instructions` is a read-only property backed by
    `self._lowlevel_server.instructions`, which the SDK itself sets with a
    plain `self.instructions = instructions` assignment
    (`mcp/server/lowlevel/server.py`, `mcp` 2.0.0, verified against the
    installed venv) — a plain attribute, not a validated setter, so
    reassigning it post-construction is the SDK's own pattern, not a
    monkeypatch of private state.
    """
    mcp._lowlevel_server.instructions = _build_instructions()


_install_instructions()


def _tool_groups_report() -> dict:
    """What CODECALC_TOOLS did to this process's registered surface.

    Built here rather than in codecalc/doctor.py because the group taxonomy
    (KNOWN_GROUPS/PRESETS/TOOL_GROUPS/_ACTIVE_GROUPS) lives in this module,
    next to the `_tool` wrapper that populates it — doctor.py has no reason
    to import server.py, and making it do so for one field would be a
    circular import for a field this module already has for free.
    """
    by_group: dict[str, list[str]] = {g: [] for g in KNOWN_GROUPS}
    for name, group in TOOL_GROUPS.items():
        by_group[group].append(name)
    for names in by_group.values():
        names.sort()
    return {
        "env_var": TOOLS_ENV,
        "configured": os.environ.get(TOOLS_ENV, "").strip() or None,
        "active_groups": sorted(_ACTIVE_GROUPS),
        "groups": by_group,
        "presets": {name: sorted(members) for name, members in PRESETS.items()},
        "declared_count": len(TOOL_GROUPS),
        "registered_count": len(mcp._tool_manager._tools),
    }


def _doctor(as_json: bool = False, deep: bool = False) -> int:
    """Report what this install actually resolved, before a tool call has to.

    The gap this fills: everything below is discoverable ONLY by making a tool
    call and reading the result — the backend from `execute_code`'s `backend`
    field, the missing runtimes from `list_languages`, the sandbox gaps from
    `unenforced`. An operator wiring up an MCP client has no way to see any of
    it until something has already gone quietly weaker than they expected.

    The report is BUILT in codecalc/doctor.py and only rendered here, so the
    text a human reads and the JSON a script parses cannot drift apart. The
    exit code is the report's own `healthy`, which is deliberately narrow: a
    missing extra or an uninstalled Haskell is a fact about a host, not a
    fault, and exiting non-zero for either would make this useless as the
    install check it is meant to be.

    Writes to STDOUT, which is safe here and nowhere else in this file: stdout
    is the MCP transport, so anything printed during a normal run corrupts the
    protocol stream. This path never starts the server.
    """
    import shutil
    import sys

    rep = doctor.report(deep=deep)
    rep["tool_groups"] = _tool_groups_report()

    if as_json:
        print(json.dumps(rep, indent=2, sort_keys=True))
        return 0 if rep["healthy"] else 1

    print(f"codecalc {rep['codecalc_version']}")
    print(f"  python           {rep['python']['version']} on {rep['python']['platform']}")
    # The result contract is versioned separately from the package on purpose:
    # a package release that changes no field a caller reads should not look
    # like a contract change, and a contract break has to be visible even in a
    # patch release. The doctor JSON is covered by that same version and policy
    # rather than a third number of its own.
    print(f"  result contract  {rep['contract_version']} "
          f"(schema: docs/contract/result-v1.schema.json)")

    print(f"  execution backend {rep['backend']['kind']}")
    if rep["backend"]["kind"] == "rust":
        print(f"    binary         {rep['backend']['binary']}")
    else:
        print("    binary         NOT FOUND — running the pure-Python fallback.")
        print("                   Set CODECALC_REQUIRE_NATIVE=1 to make this a")
        print("                   startup failure instead of a weaker sandbox.")

    print("  execution providers")
    for provider in rep["execution_providers"]:
        readiness = ("ready" if provider["ready"] is True else
                     "UNAVAILABLE" if provider["ready"] is False else "not probed")
        boundary = "strict" if provider["strict"] else "non-strict"
        print(f"    {provider['provider_id']:18} {readiness}, {boundary}")
        if provider["detail"]:
            print(f"      {provider['detail']}")

    strict = rep["strict_runtime"]
    strict_state = ("available" if strict["available"] else "UNAVAILABLE")
    print(f"  strict runtime    {strict_state} "
          f"({strict['runtime']} on Docker + gVisor)")
    if strict["canary"] is not None and strict["canary"]["verified_runsc"]:
        print(f"    canary         ran under {strict['canary']['runtime_observed']} "
              "(verified out of band)")
    if strict["detail"]:
        print(f"    {strict['detail']}")

    sandbox = rep["install_sandbox"]
    print("  install sandbox   " + (f"Landlock ABI {sandbox['landlock_abi']}"
                                    if sandbox["confined"] else
                                    "unavailable (installs are not confined)"))

    # Extras BEFORE runtimes: a caller whose symbolic tools are erroring needs
    # this line, and it is the one thing `doctor` can tell them that no tool
    # result will (a tool result names its own extra; only this names them all).
    for extra in rep["extras"]:
        if extra["installed"]:
            print(f"  extra: {extra['name']:9} installed")
        elif extra["name"] in optional.OPT_IN_EXTRAS:
            print(f"  extra: {extra['name']:9} not installed (opt-in) — {extra['remedy']}")
        else:
            print(f"  extra: {extra['name']:9} MISSING "
                  f"({', '.join(extra['missing'])}) — {extra['remedy']}")

    # Counted the way the README counts, which is the way check_claims.py
    # verifies: `c++` and `cpp` are one language written twice, so a raw
    # len(LANGUAGES) says 32 where every other number in this project says 31.
    summary, total = rep["runtime_summary"], len(rep["runtimes"])
    resolved = total - summary["supported"]
    print(f"  runtimes          {resolved}/{total} resolved "
          f"({rep['status_basis']})")
    if deep:
        # One line, and only under --deep: the budget is what makes a timed-out
        # or skipped probe mean "not measured", so a reader has to see it.
        if rep["deep_budget_exhausted"]:
            print(f"    deep budget EXHAUSTED after {rep['deep_budget_s']:g}s: "
                  f"{rep['deep_skipped']} runtime checks not probed")
        else:
            print(f"    deep budget       {rep['deep_budget_s']:g}s, "
                  f"used {rep['deep_elapsed_ms'] / 1000:.1f}s")
    for state in ("available", "unhealthy", "supported"):
        names = sorted(r["name"] for r in rep["runtimes"] if r["status"] == state)
        if names:
            label = {"available": "verified", "unhealthy": "BROKEN",
                     "supported": "missing"}[state]
            print(f"    {label:14} {', '.join(names)}")

    # `installed` rows that carry a `probe_error` are the deliberately
    # unresolved case (#282's conservative rule): the version probe exited
    # nonzero on an UNCONFIRMED flag, so `status` never moved and nothing
    # above (available/unhealthy/supported) shows them. Named under its own
    # heading rather than folded into "BROKEN" — this is not "broken",
    # it is "the version guess didn't work", and reporting it as broken
    # would be a stronger claim than was measured.
    probe_failed = sorted((r["name"], r["probe_error"]) for r in rep["runtimes"]
                          if r["status"] == "installed" and r.get("probe_error"))
    if probe_failed:
        print("    installed, version probe failed:")
        for name, probe_error in probe_failed:
            print(f"      {name:14} {probe_error}")

    # RELIABILITY, a different axis from the resolution block just
    # printed above. `installed`/`available` there says what THIS host
    # resolved or ran; `tier` here says how much codecalc's own CI has
    # verified — a language can be `installed` above and still be
    # `best_effort` or `plan_only` here, which is exactly "resolves fine,
    # nothing stops it silently breaking". Made visually distinct rather than
    # folded into the block above, because that combination is the whole
    # point of and a reader skimming for BROKEN/missing would
    # otherwise never see it.
    ts = rep["tier_summary"]
    print(f"  reliability tier  {ts.get('tested', 0)} tested, "
          f"{ts.get('best_effort', 0)} best_effort, "
          f"{ts.get('plan_only', 0)} plan_only (codecalc's own CI "
          f"verification — independent of resolution above)")
    _TIER_CAUTION = {
        "tested": None,
        "best_effort": "best_effort — toolchain may be broken; not exercised by codecalc's CI",
        "plan_only": "plan_only — never validated on ANY runner, not even locally",
    }
    for tier in ("tested", "best_effort", "plan_only"):
        names = sorted(r["name"] for r in rep["runtimes"] if r.get("tier") == tier)
        if not names:
            continue
        caution = _TIER_CAUTION[tier]
        suffix = f" — {caution}" if caution else ""
        print(f"    {tier:14} {', '.join(names)}{suffix}")

    # Versions are only read under --deep, so this block is silent without it
    # rather than printing a column of blanks that reads as "no version".
    versioned = [r for r in rep["runtimes"] if r.get("version")]
    if versioned:
        print(f"    versions       {len(versioned)}/{total} read")
        for r in versioned:
            print(f"      {r['name']:14} {r['version']}")

    # Printed unconditionally, including when warm. An operator planning an
    # offline install needs to see the state, and a line that only appears when
    # something is wrong cannot be used to confirm something is right.
    gc = rep["grammar_cache"]
    if not gc["extra_installed"]:
        print("  grammars          parsing extra not installed (regex fallback)")
    elif gc["cached"]:
        print(f"  grammars          {gc['grammars']} cached  {gc['path']}")
    else:
        print(f"  grammars          NONE CACHED — regex fallback until "
              f"codecalc-prefetch-grammars runs  {gc['path']}")

    ws = rep["workspace"]
    print(f"  workspace         {ws['path']}"
          f"{'' if ws['writable'] else '  NOT WRITABLE — ' + str(ws['error'])}")

    # printed unconditionally, same reasoning as the grammar-cache
    # line above — an operator sizing a shared host needs the configured
    # ceilings AND the current usage before a session hits one, not after.
    dq = rep["disk_quota"]
    limits = dq["limits"]
    print(f"  disk quota        {limits['session_disk_quota_mb']:g} MB/session, "
          f"{limits['total_disk_quota_mb']:g} MB total, "
          f"{limits['max_artifact_bytes']} bytes/artifact "
          f"(max {limits['max_artifact_count']}), "
          f"{limits['min_host_free_mb']:g} MB min host free")
    print(f"    usage           {dq['global_usage_bytes']} bytes across "
          f"{len(dq['sessions'])} session(s)"
          + (f", {dq['host_free_bytes']} bytes free on host"
             if dq["host_free_bytes"] is not None else ""))
    # fix round 4: named here too, not just in the refusal message —
    # an operator reading doctor BEFORE anything is stuck should see the
    # recovery path exists, same reasoning as the rest of this section.
    print(f"    recovery        if a session is stuck over quota: "
          f"{sessions._QUOTA_RECOVERY_HINT}")

    # the tool-surface reduction. Printed even when nothing is
    # configured — same reasoning as the grammar-cache and disk-quota lines
    # above — so an operator wondering "why does list_tools only show 25?"
    # gets the answer from doctor rather than from re-reading the README.
    tg = rep["tool_groups"]
    print(f"  tool groups       {tg['registered_count']}/{tg['declared_count']} "
          f"tools registered ({tg['env_var']}="
          f"{tg['configured'] or '(unset — every group)'})")
    for group in sorted(tg["groups"]):
        marker = "*" if group in tg["active_groups"] else " "
        names = tg["groups"][group]
        print(f"    {marker} {group:12} {len(names)} tool(s): {', '.join(names)}")
    print("    presets         " + ", ".join(
        f"{name}={{{','.join(members)}}}" for name, members in sorted(tg["presets"].items())))

    # Where the shipped skill is, because a skill nobody can find is a skill
    # nobody installs. It travels inside the wheel, so this path is correct for
    # a uvx run, a venv, or a checkout without any of them differing.
    print(f"  skill file        {rep['skill_file'] or '(MISSING)'}")
    print("                    copy to your client's skills directory to make "
          "the calling rules apply")

    if rep["remedies"]:
        print("\n  what to do:")
        for r in rep["remedies"]:
            print(f"    - {r}")

    # Absolute paths, because the whole point is that it can be pasted. A
    # relative one resolves against the CLIENT's working directory, which is
    # not something the person pasting it controls or can easily predict.
    exe = shutil.which("codecalc") or sys.executable
    args = [] if shutil.which("codecalc") else ["-m", "codecalc"]
    print("\n  MCP client config (copy into your client's JSON):")
    print(json.dumps({"mcpServers": {"codecalc": {"command": exe, "args": args}}},
                     indent=2))
    return 0 if rep["healthy"] else 1


def _status(as_json: bool = False) -> int:
    """`codecalc status`: read-only operational snapshot. Changes NOTHING.

    Same split as `_doctor`/doctor.py: the report is BUILT in ops.py and only
    RENDERED here, so the text a human reads and the JSON a script parses
    cannot drift apart. Always exits 0 — there is nothing here for a script
    to gate on (no healthy/unhealthy distinction; that is `codecalc doctor`'s
    job), only numbers to read.

    Writes to STDOUT — safe here for the same reason it is safe in `_doctor`:
    this path never starts the MCP server, so nothing is corrupting the
    stdio transport.
    """
    rep = ops.status_report()
    if as_json:
        print(json.dumps(rep, indent=2, sort_keys=True))
        return 0

    print(f"codecalc session status  ({rep['session_root']})")
    print(f"  sessions          {rep['session_count']} total, "
          f"{len(rep['idle_expired_session_ids'])} idle-expired")
    for s in rep["sessions"]:
        flag = "  [idle-expired]" if s["idle_expired"] else ""
        print(f"    {s['session_id']:26} {s['language']:10} "
              f"{s['usage_bytes']:>10} bytes{flag}")

    q = rep["quota"]
    print(f"  disk usage        {rep['global_usage_bytes']} bytes "
          f"({q['total_headroom_bytes']} bytes headroom of "
          f"{q['total_disk_quota_mb']:g} MB total quota)")
    print(f"  per-session cap   {q['session_disk_quota_mb']:g} MB, "
          f"{q['max_artifact_bytes']} bytes/artifact (max {q['max_artifact_count']}), "
          f"{q['min_host_free_mb']:g} MB min host free")
    if rep["host_free_bytes"] is not None:
        print(f"  host free         {rep['host_free_bytes']} bytes")

    al = rep["audit_log"]
    if al["path"] is None:
        print("  audit log         disabled (CODECALC_AUDIT_LOG='')")
    else:
        size = "not yet created" if al["size_bytes"] is None else f"{al['size_bytes']} bytes"
        print(f"  audit log         {al['path']}  {size}  (rotates at {al['max_mb']:g} MB)")

    ts = rep["runtime_tier_summary"]
    print(f"  runtime tiers     {ts.get('tested', 0)} tested, "
          f"{ts.get('best_effort', 0)} best_effort, {ts.get('plan_only', 0)} plan_only "
          f"  backend={rep['backend']}")
    return 0


def _cleanup_cmd(write: bool = False, include_unmarked: bool = False) -> int:
    """`codecalc cleanup [--dry-run|--write] [--include-unmarked]`: reclaim
    disk from abandoned or idle-expired session workspaces under
    SESSION_ROOT.

    `--dry-run` is the DEFAULT (i.e. `write=False` unless `--write` was
    passed): lists what would be removed and reclaims nothing. `--write`
    actually removes. Without `--include-unmarked`, only the on-disk
    `.codecalc-session-expired` marker makes a directory a candidate at
    all — the path with no residual risk. `--include-unmarked` additionally
    considers old, marker-less, session-shaped directories, a heuristic
    with real residual risk for workspace-only sessions (no worker, so no
    liveness lock ever protects them) — see ops.py's module docstring
    before turning this on, and see it for the removal safety discipline
    generally (identity-checked, symlink-refusing, recency-floored, and —
    fix-round CRITICAL — liveness-lock-checked so a session any running
    codecalc server is using is never deleted).

    Always exits 0: a dry run finding nothing to reclaim, or a write that
    reclaimed nothing, are both successful runs of the command, not
    failures of it. `removal_errors` in the JSON (or the printed lines
    above) is how a caller sees that something was refused.
    """
    rep = ops.cleanup(write=write, include_unmarked=include_unmarked)
    mode = "--write" if write else "--dry-run (default; pass --write to actually remove)"
    scope = "+ --include-unmarked" if include_unmarked else "(marker-only; pass --include-unmarked to also sweep old unmarked dirs)"
    print(f"codecalc cleanup  ({rep['session_root']}, {mode}, {scope})")
    for c in rep["candidates"]:
        if c["eligible"]:
            label = "removed" if write and any(
                r["session_id"] == c["session_id"] for r in rep["removed"]) else (
                "REFUSED" if write else "would remove")
            print(f"  {label:12} {c['session_id']:26} {c['size_bytes']:>10} bytes  "
                  f"{c['reason']}")
        else:
            print(f"  skip         {c['session_id']:26} {'':>10}         {c['reason']}")
    if write:
        print(f"\nreclaimed {rep['total_reclaimed_bytes']} bytes across "
              f"{len(rep['removed'])} session(s)")
        if rep["removal_errors"]:
            print(f"{len(rep['removal_errors'])} eligible dir(s) could NOT be removed "
                  f"— see the REFUSED lines above and stderr")
    else:
        print(f"\n{rep['eligible_count']} session(s) would be removed, "
              f"{rep['total_candidate_bytes']} bytes reclaimable "
              f"— pass --write to actually remove")
    return 0


def _keep_owner_rights() -> None:
    """Take out of the umask what it takes from the user: a server whose own new
    files it cannot open can keep neither runs nor snapshots. What it takes from
    others stays. The programs it runs still start with the umask as it was."""
    before = os.umask(0o077)
    os.umask(before & ~0o700)
    if before & 0o700:
        executor.program_umask = before


def main() -> None:
    """stdio MCP server, or `doctor` when asked.

    argv is inspected rather than parsed. A client spawns this with NO
    arguments and speaks MCP on stdin/stdout; anything clever here — a parser
    that prints usage to stdout, or exits on an unrecognised flag — would
    break that in a way that looks like a protocol error. Unrecognised
    arguments are therefore IGNORED and the server starts, which is the
    behaviour that was always there.

    `--help`/`-h` and `--version`/`-V` are the one deliberate exception: a
    human running `codecalc --help` at a shell got no output and a hung
    stdio server instead of usage text (#201) — the "ignore and
    start" rule is right for an MCP client, but silently wrong for a person
    at a terminal. Both are intercepted here, print to stdout, and exit
    WITHOUT starting the server; every other unrecognised argument still
    falls through to the stdio server exactly as before.
    """
    import contextlib
    import signal
    import sys

    # Inherited as ignored from the program that starts this one, it makes the
    # system collect our children by itself, and their exit codes are lost.
    # None on Windows, which has no such signal. Only the main thread may set one.
    sigchld = getattr(signal, "SIGCHLD", None)
    if sigchld is not None and signal.getsignal(sigchld) == signal.SIG_IGN:
        with contextlib.suppress(ValueError):
            signal.signal(sigchld, signal.SIG_DFL)

    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(
            "codecalc: universal coding & logic calculator (MCP server)\n"
            "\n"
            "Usage: codecalc [COMMAND]\n"
            "\n"
            "Commands:\n"
            "  doctor [--json] [--deep]           environment/runtime health report\n"
            "  setup [--client=NAME] [--write]    guided onboarding to a working MCP\n"
            "                                      connection; NAME one of claude-desktop,\n"
            "                                      claude-code, cursor, vscode, zed\n"
            "  status [--json]                    session/workspace operational snapshot (read-only)\n"
            "  cleanup [--dry-run|--write] [--include-unmarked]\n"
            "                                      reclaim disk from abandoned session workspaces\n"
            "  project judge|record [ARGS]        for the owner of a shared project (Linux);\n"
            "                                      asks for its full key. --help lists ARGS\n"
            "  serve-strict [ARGS]                authenticated HTTP execution service\n"
            "  serve-http [--host H] [--port P] [--oauth-issuer URL]\n"
            "             [--oauth-audience URL] [--oauth-jwks-url URL]\n"
            "             [--oauth-scopes \"S1 S2\"]\n"
            "                                      MCP over streamable HTTP; --oauth-issuer\n"
            "                                      validates bearer tokens as JWTs instead of\n"
            "                                      the static CODECALC_HTTP_TOKEN\n"
            "  -h, --help                         show this message and exit\n"
            "  -V, --version                      show the codecalc version and exit\n"
            "\n"
            "With no command (the default), codecalc speaks MCP over stdio — the way an\n"
            "MCP client spawns it."
        )
        raise SystemExit(0)
    if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V"):
        print(f"codecalc {__version__}")
        raise SystemExit(0)
    if len(sys.argv) > 1 and sys.argv[1] in ("doctor", "--check", "--check-install"):
        # Flags read from the REST of argv, still without a parser. `--json`
        # previously did nothing at all: it was accepted, ignored, and the human
        # text printed anyway — a flag that no-ops is worse than one that does
        # not exist, because a script wraps it and parses prose forever.
        rest = sys.argv[2:]
        raise SystemExit(_doctor(as_json="--json" in rest, deep="--deep" in rest))
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        # guided onboarding, built and rendered in codecalc/setup.py
        # for the same reason doctor's report is built there and only
        # rendered here — a script and a human must not be able to disagree
        # about what setup found. `--client` accepts both `--client=NAME` and
        # `--client NAME` (the two spellings README/CONTRIBUTING already use
        # interchangeably for other flags in this repo).
        from . import setup as setup_module
        rest = sys.argv[2:]
        client = None
        for i, arg in enumerate(rest):
            if arg.startswith("--client="):
                client = arg.split("=", 1)[1]
            elif arg == "--client" and i + 1 < len(rest):
                client = rest[i + 1]
        raise SystemExit(setup_module.run_setup(client=client, do_write="--write" in rest))
    if len(sys.argv) > 1 and sys.argv[1] == "status":
        rest = sys.argv[2:]
        raise SystemExit(_status(as_json="--json" in rest))
    if len(sys.argv) > 1 and sys.argv[1] == "cleanup":
        rest = sys.argv[2:]
        # --dry-run is the default (write=False); --write is the one flag
        # that turns it on. A caller passing both gets --write, the same
        # "the stronger flag wins" rule --deep/--json already follow above.
        raise SystemExit(_cleanup_cmd(write="--write" in rest,
                                      include_unmarked="--include-unmarked" in rest))
    if len(sys.argv) > 1 and sys.argv[1] == "project":
        # Only for a person: it asks for the full key of a shared project. Imported
        # here, so that nothing that serves a client has it.
        from .project import owner
        raise SystemExit(owner.main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "serve-strict":
        # the authenticated `/v1` strict execution service — the server
        # half of RemoteStrictExecutionProvider. Its own module and stdlib
        # http.server transport, separate from the MCP serve-http transport
        # above; it does its own bearer-required / non-loopback handling.
        from . import strict_service
        raise SystemExit(strict_service.main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "serve-http":
        rest = sys.argv[2:]
        host = (rest[rest.index("--host") + 1]
                if "--host" in rest and rest.index("--host") + 1 < len(rest)
                else "127.0.0.1")
        port_text = (rest[rest.index("--port") + 1]
                     if "--port" in rest and rest.index("--port") + 1 < len(rest)
                     else "8000")
        # `--oauth-*` flags, same "argv is inspected rather than parsed" style
        # as --host/--port above. None means "the flag was not given" — the
        # signal `_http_auth()` needs to fall back to its own env var — not
        # "the flag was given as an empty string", which --host/--port do not
        # have to distinguish because they always have a hardcoded default.
        def _flag(name: str) -> str | None:
            return rest[rest.index(name) + 1] if name in rest and rest.index(name) + 1 < len(rest) else None

        oauth_issuer_flag = _flag("--oauth-issuer")
        oauth_audience_flag = _flag("--oauth-audience")
        oauth_jwks_url_flag = _flag("--oauth-jwks-url")
        oauth_scopes_flag = _flag("--oauth-scopes")
        # What `_http_auth()` will actually see for the issuer, flag-or-env —
        # needed below by the loopback/auth refusal check, which must treat
        # "--oauth-issuer given on the command line, no env vars at all" as
        # authenticated too, not just the two env vars it used to know about.
        oauth_issuer_effective = (
            oauth_issuer_flag if oauth_issuer_flag is not None
            else os.environ.get(OAUTH_ISSUER_ENV, "").strip()
        )
        # FAIL CLOSED on a routable bind with no auth. The whole
        # 127/8 block and ::1 are loopback — `ipaddress` decides, not a string
        # compare, because 127.0.0.2 is exactly as loopback as 127.0.0.1 and a
        # list of spellings would refuse it wrongly. An unparsable host
        # ("localhost", a DNS name) is loopback only for the names that mean
        # it; anything else is treated as routable, which errs closed.
        import ipaddress
        try:
            parsed_host = ipaddress.ip_address(host)
            loopback = parsed_host.is_loopback
            is_ipv6 = parsed_host.version == 6
        except ValueError:
            loopback = host in ("localhost", "ip6-localhost")
            is_ipv6 = False
        if not loopback and not os.environ.get(HTTP_TOKEN_ENV) and not oauth_issuer_effective:
            print(
                f"codecalc serve-http: refusing to bind {host}: it is not a "
                "loopback address and neither CODECALC_HTTP_TOKEN nor "
                "CODECALC_OAUTH_ISSUER/--oauth-issuer is set. An unauthenticated "
                "bind on a routable interface would expose every execution "
                "tool to that network. Configure one and restart, or bind "
                "127.0.0.1.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        # GH #211: the SDK's OWN DNS-rebinding auto-default
        # (mcp.server.lowlevel.server.py's `streamable_http_app`) only fires
        # for the three literal strings "127.0.0.1"/"localhost"/"::1" — a
        # plain tuple membership test, not the `ipaddress`-based check above.
        # Every OTHER address this process just decided is loopback-safe
        # (127.0.0.2, any other 127/8 address, "ip6-localhost") falls through
        # that tuple, leaves `transport_security=None`, and
        # `TransportSecurityMiddleware.__init__` then defaults DNS-rebinding
        # protection to OFF entirely ("disable... by default for backwards
        # compatibility") — codecalc believed the bind was safe while the
        # transport it handed the request to enforced nothing. Building the
        # settings explicitly from the SAME `host` this process already
        # validated closes the gap by construction: there is no longer a
        # second, narrower definition of "safe" for the SDK to silently fall
        # back to. IPv6 literals are bracketed ("[::1]:*") to match the Host
        # header's own wire form, same as the SDK's own hardcoded default.
        host_for_header = f"[{host}]" if is_ipv6 else host
        from mcp.server.transport_security import TransportSecuritySettings
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"{host_for_header}:*"],
            allowed_origins=[f"http://{host_for_header}:*"],  # NOSONAR -- loopback-only bind validated above
        )
        # Reassigning `mcp.settings.auth`/`mcp._token_verifier` ONLY happens
        # in this `if`, and ONLY when an issuer is actually configured. The
        # static-token/no-auth path must stay byte-identical to what it was
        # before `--oauth-*` existed: `mcp` already carries the right
        # `_static_token_auth()` result from module import (see that
        # function's docstring), and re-touching these two attributes for a
        # result identical to what is already there is not a no-op if `mcp`
        # is not a real `MCPServer` — tests/test_execution_service.py drives
        # `main()` against a `RecordingMCPServer` test double that has
        # neither attribute at all, and unconditionally reassigning them used
        # to raise a bare AttributeError there even on the plain static-token
        # path that never asked for OAuth in the first place.
        if oauth_issuer_effective:
            # FAIL CLOSED: an issuer that cannot be resolved (bad scheme, DNS
            # failure, no `jwks_uri` in its discovery document) must stop
            # `serve-http` from starting at all, with a message on stderr —
            # the alternative is a server that LOOKS authenticated but has no
            # verifier any token could ever satisfy correctly, or worse, one
            # whose behavior on a broken verifier is undefined.
            try:
                auth_kwargs = _http_auth(
                    oauth_issuer=oauth_issuer_flag, oauth_audience=oauth_audience_flag,
                    oauth_jwks_url=oauth_jwks_url_flag, oauth_scopes=oauth_scopes_flag,
                )
                _apply_oauth_auth(mcp, auth_kwargs)
            except (ValueError, OSError, RuntimeError) as exc:
                hint = (
                    " -- --oauth-issuer must use https:// for non-loopback hosts"
                    if isinstance(exc, ValueError) and "https://" in str(exc)
                    else ""
                )
                print(
                    f"codecalc serve-http: could not configure OAuth against the configured issuer "
                    f"({type(exc).__name__}{hint}). Refusing to start — a "
                    "server no token could ever pass is worse than one that "
                    "fails at the command line.",
                    file=sys.stderr,
                )
                raise SystemExit(2) from exc
        _keep_owner_rights()
        _recover_on_start()
        mcp.run(
            transport="streamable-http",
            host=host,
            port=int(port_text),
            json_response=True,
            stateless_http=True,
            transport_security=transport_security,
        )
        return
    _keep_owner_rights()
    _recover_on_start()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
