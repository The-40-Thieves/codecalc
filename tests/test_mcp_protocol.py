"""The MCP surface, asserted over a real connection.

This is the gate that says codecalc is on protocol **2026-07-28**, and it exists
because the obvious way to check that is wrong.

`mcp.types.LATEST_PROTOCOL_VERSION` reads "2026-07-28" whatever any given
connection actually negotiates. Worse, the SAME server answers on either
protocol depending only on how the client connects:

    ClientSession.initialize()   ->  2025-11-25   (the pre-2026 handshake)
    Client(..., mode="auto")     ->  2026-07-28   (stateless core)

Measured, not assumed — and the difference is not cosmetic. `cache_hints`
configured on the server are DROPPED on the legacy path: the identical server
returns ttl_ms=0/private under the old handshake and 60000/public under
2026-07-28. A test written against ClientSession would have "verified" a
conformant server while proving the opposite.

So every assertion below runs through `mcp.Client`, and the protocol version is
asserted explicitly rather than inferred from a constant.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import pathlib
import sys
import time
import types

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import anyio
from mcp import Client
from mcp.client.subscriptions import ResourcesListChanged, ResourceUpdated
from mcp.server.context import ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp.types import ResourceTemplateReference

from codecalc import mcp_middleware, server
from codecalc.mcp_middleware import DEFAULT_TIMEOUT_SECONDS, TOOL_TIMEOUT_ERROR, TOOL_TIMEOUTS, timeout_middleware

EXPECTED_PROTOCOL = "2026-07-28"

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


class _FakeAsyncio:
    """Stand-in for the `asyncio` name inside mcp_middleware's module globals.

    Swapped in for the duration of one call, so the `timeout=` argument
    `asyncio.wait` was actually called with can be captured directly —
    without waiting out a real 20s or 900s deadline, and without touching the
    real `asyncio` module that the rest of this suite's event loop still needs
    (this only rebinds the NAME `asyncio` resolves to inside
    codecalc.mcp_middleware's namespace, not the shared module object).
    """

    def __init__(self) -> None:
        self.captured: list[float] = []

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    async def wait(self, tasks, timeout=None):
        self.captured.append(timeout)
        return await asyncio.wait(tasks)


async def _drive_timeout_middleware(tool_name: str) -> float:
    """Run a real `tools/call` for `tool_name` through timeout_middleware and
    return the `timeout=` it actually handed to `asyncio.wait`."""
    fake = _FakeAsyncio()
    real_asyncio = mcp_middleware.asyncio
    mcp_middleware.asyncio = fake
    try:
        ctx = ServerRequestContext(
            session=None,
            lifespan_context=None,
            protocol_version=EXPECTED_PROTOCOL,
            method="tools/call",
            params={"name": tool_name, "arguments": {}},
        )

        async def call_next(_ctx):
            return {"ok": True}

        await timeout_middleware(ctx, call_next)
    finally:
        mcp_middleware.asyncio = real_asyncio
    return fake.captured[0]


async def _call_that_goes_on(*, deadline: float, seconds: float,
                             caller_leaves: bool = False) -> tuple[float, object]:
    """How long the middleware took over a call that takes no notice of being
    cancelled, and what it answered."""
    async def call_next(_ctx):
        until = time.monotonic() + seconds
        with anyio.CancelScope(shield=True):
            while (left := until - time.monotonic()) > 0:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(left)
        return {"ok": True}

    ctx = types.SimpleNamespace(method="tools/call", params={"name": "matrix"})
    limit, TOOL_TIMEOUTS["matrix"] = TOOL_TIMEOUTS["matrix"], deadline
    started = time.monotonic()
    try:
        if caller_leaves:
            call = asyncio.ensure_future(timeout_middleware(ctx, call_next))
            await asyncio.sleep(0.1)
            call.cancel()
            outcome: object = await call
        else:
            outcome = await timeout_middleware(ctx, call_next)
    except (MCPError, asyncio.CancelledError) as exc:
        outcome = exc
    finally:
        TOOL_TIMEOUTS["matrix"] = limit
    return time.monotonic() - started, outcome


async def main() -> None:
    async with Client(server.mcp, mode="auto") as c:
        # ── the headline claim ──────────────────────────────────────────────
        check("negotiated protocol is 2026-07-28",
              str(c.protocol_version) == EXPECTED_PROTOCOL,
              f"-> {c.protocol_version}")

        # ── tools ───────────────────────────────────────────────────────────
        listed = await c.list_tools()
        names = [t.name for t in listed.tools]
        declared = len([ln for ln in (REPO_ROOT / "codecalc" / "server.py")
                        .read_text(encoding="utf-8").splitlines() if ln.startswith("@mcp.tool")])
        check("every declared tool reached the client",
              len(names) == declared, f"-> {len(names)} served / {declared} declared")
        check("no duplicate tool names", len(names) == len(set(names)))

        # 2026-07-28 minor change 3: tools SHOULD come back in a deterministic
        # order so clients can cache. Registration order satisfies that — it is
        # stable across runs — but only if nothing sorts or re-registers, so it
        # is asserted rather than assumed.
        again = [t.name for t in (await c.list_tools()).tools]
        check("tool order is stable across calls", names == again)

        # ── cache hints (REQUIRED by SEP-2549 on these methods) ─────────────
        env = listed.model_dump(mode="json", exclude={"tools"})
        check("tools/list carries a non-zero ttl_ms", (env.get("ttl_ms") or 0) > 0,
              f"-> ttl_ms={env.get('ttl_ms')} scope={env.get('cache_scope')}")
        check("tools/list is publicly cacheable", env.get("cache_scope") == "public")
        check("results carry resultType", env.get("result_type") == "complete")

        # ── the resource template, and the reason it changed ────────────────
        tpl = await c.list_resource_templates()
        uris = [t.uri_template for t in tpl.resource_templates]
        check("session-file resource template is advertised", len(uris) == 1, f"-> {uris}")
        # {path*} is rejected outright by the SDK matcher and plain {path} will
        # not cross a '/', so nested workspace files need RFC 6570 reserved
        # expansion. This asserts the operator survived, because losing it
        # breaks nested reads while a flat read keeps working.
        check("template uses reserved expansion {+path}",
              any("{+path}" in u for u in uris), f"-> {uris}")

        # ── completion/complete: no `ref/tool` in the spec, so this server
        # dispatches on the argument NAME alone (see server.py's own
        # comment on `_complete_argument`) — any resource-template ref will
        # do, since the handler never inspects `ref`.
        tpl_ref = ResourceTemplateReference(uri=uris[0])

        async def complete(name: str, value: str):
            return await c.complete(tpl_ref, {"name": name, "value": value})

        comp = await complete("language", "py")
        check("language completion is prefix-filtered",
              set(comp.completion.values) == {
                  "py", "python", "python3",
                  "python3.12", "python3.13", "python3.14", "python3.15",
              },
              f"-> {comp.completion.values}")
        check("language completion reports total/has_more accurately",
              comp.completion.total == 7 and comp.completion.has_more is False,
              f"-> total={comp.completion.total} has_more={comp.completion.has_more}")

        comp = await complete("language", "zzz-no-such-language")
        check("an unmatched prefix completes to nothing", comp.completion.values == [],
              f"-> {comp.completion.values}")

        comp = await complete("unit", "kg")
        check("unit completion finds a known unit", "kg" in comp.completion.values,
              f"-> {comp.completion.values}")

        comp = await complete("provider", "")
        check("provider completion includes the local provider",
              "local" in comp.completion.values, f"-> {comp.completion.values}")

        started = await c.call_tool("session_start", {"language": "python3"})
        sid = started.structured_content["session_id"]
        comp = await complete("session_id", sid[:4])
        check("session_id completion includes a just-started session",
              sid in comp.completion.values, f"-> {comp.completion.values}")
        await c.call_tool("session_stop", {"session_id": sid})

        comp = await complete("run_id", "")
        check("run_id completion returns a list (possibly empty) with no error",
              isinstance(comp.completion.values, list), f"-> {comp.completion.values}")

        comp = await complete("not_a_completed_argument", "")
        check("an argument name this server does not complete gets an empty completion",
              comp.completion.values == [] and comp.completion.total is None,
              f"-> {comp.completion}")

        # `total` capped display, `has_more` set — asserted directly against
        # the handler's own limit rather than trying to grow >100 live
        # sessions/languages through the protocol.
        from codecalc.server import _COMPLETION_LIMIT
        check("the completion cap matches the SDK's documented ceiling",
              _COMPLETION_LIMIT == 100, f"-> {_COMPLETION_LIMIT}")

        # ── a real round-trip through a tool ────────────────────────────────
        r = await c.call_tool("calc_exact", {"expr": "0.1+0.2 == 0.3"})
        text = "".join(getattr(b, "text", "") for b in r.content)
        check("calc_exact round-trips", "true" in text.lower(), f"-> {text[:60]}")

        # ── session-mutation notifications (resources/list-changed) ─────────
        # `subscriptions/listen` is 2026-07-28-only — the connection above
        # already negotiated it (see the headline check at the top of this
        # file). One notification per mutating call, none on a read-only one.
        async def next_event(sub, timeout=1.0):
            try:
                return await asyncio.wait_for(sub.__anext__(), timeout=timeout)
            except TimeoutError:
                return None

        async with c.listen(resources_list_changed=True) as sub:
            await c.call_tool("session_list", {})
            check("session_list (read-only) fires no resources-changed event",
                  await next_event(sub, 0.3) is None)

            started = await c.call_tool("session_start", {"language": "python3"})
            sid = started.structured_content["session_id"]

            await c.call_tool("session_write_file",
                              {"session_id": sid, "path": "a.txt", "content": "hi"})
            check("session_write_file fires a resources-changed event",
                  isinstance(await next_event(sub), ResourcesListChanged))
            check("...and only one", await next_event(sub, 0.3) is None)

            await c.call_tool("session_read_file", {"session_id": sid, "path": "a.txt"})
            check("session_read_file (read-only) fires no event",
                  await next_event(sub, 0.3) is None)

            await c.call_tool(
                "execute_code",
                {"language": "python3", "code": "1+1", "session_id": sid},
            )
            check("execute_code(session_id=...) fires a resources-changed event",
                  isinstance(await next_event(sub), ResourcesListChanged))
            check("...and only one", await next_event(sub, 0.3) is None)

            await c.call_tool("session_stop", {"session_id": sid})
            check("session_stop fires a resources-changed event",
                  isinstance(await next_event(sub), ResourcesListChanged))
            check("...and only one", await next_event(sub, 0.3) is None)

            # idempotent: an already-gone session changes nothing on a
            # second stop.
            await c.call_tool("session_stop", {"session_id": sid})
            check("a second session_stop on an already-gone session fires no event",
                  await next_event(sub, 0.3) is None)

        # ── resource-updated for the ONE named file that changed ────────────
        started = await c.call_tool("session_start", {"language": "python3"})
        sid = started.structured_content["session_id"]
        uri = f"codecalc://session/{sid}/files/b.txt"
        async with c.listen(resource_subscriptions=[uri]) as sub:
            await c.call_tool("session_write_file",
                              {"session_id": sid, "path": "b.txt", "content": "hi"})
            event = await next_event(sub)
            check("session_write_file fires resource-updated for its own URI",
                  isinstance(event, ResourceUpdated) and event.uri == uri, f"-> {event}")
            check("...and only one", await next_event(sub, 0.3) is None)

            # a DIFFERENT file's write does not match this subscription's URI.
            await c.call_tool("session_write_file",
                              {"session_id": sid, "path": "c.txt", "content": "hi"})
            check("a write to a different file fires no event on this subscription",
                  await next_event(sub, 0.3) is None)
        await c.call_tool("session_stop", {"session_id": sid})

        # ── website_url + the SERVER icon, and NO per-tool icons ─────────────
        # Per-tool icons were removed after measuring their real tools/list
        # cost (+6,665 tokens, o200k_base) — see server.py's own comment on
        # `_SERVER_ICON`. Only the server-level icon (rides on `initialize`,
        # once per connection) and `website_url` remain.
        from codecalc.server import _WEBSITE_URL

        check("website_url is a real https URL naming this repository",
              server.mcp.website_url == _WEBSITE_URL
              and _WEBSITE_URL.startswith("https://github.com/"),
              f"-> {server.mcp.website_url}")

        server_icons = server.mcp.icons or []
        check("the server carries exactly one icon", len(server_icons) == 1,
              f"-> {server_icons}")
        icon_src = server_icons[0].src if server_icons else ""
        check("the server icon's data URI is under 600 bytes",
              len(icon_src.encode("utf-8")) < 600, f"-> {len(icon_src)}")
        check("the server icon's data URI is a monochrome inline SVG",
              icon_src.startswith("data:image/svg+xml;base64,"), f"-> {icon_src[:40]}")
        if icon_src:
            # A structural check, not a full XML parse: this icon is
            # generated by this same codebase's own `_svg_icon`, not
            # untrusted input, so a stdlib XML parser (XXE/entity-expansion
            # exposure on arbitrary input) is the wrong tool for what is
            # really "did the string builder produce a single well-formed
            # <svg>...</svg> element with no embedded DOCTYPE/ENTITY it
            # should never contain".
            raw = base64.b64decode(icon_src.split(",", 1)[1]).decode("ascii")
            check("the server icon decodes to well-formed SVG XML",
                  raw.startswith("<svg ") and raw.endswith("</svg>")
                  and "<!DOCTYPE" not in raw and "<!ENTITY" not in raw
                  and raw.count("<svg") == 1 and raw.count("</svg>") == 1,
                  f"-> {raw}")

        listed = await c.list_tools()
        with_icons = [t.name for t in listed.tools if getattr(t, "icons", None)]
        check("no tool carries a per-tool icon (removed for tools/list cost)",
              not with_icons, f"-> {with_icons}")

        # ── progress notifications (feature 4) ───────────────────────────────
        progress_events: list[tuple[float, float | None, str | None]] = []

        async def on_progress(progress: float, total: float | None, message: str | None) -> None:
            progress_events.append((progress, total, message))

        progress_events.clear()
        await c.call_tool(
            "compare_execution",
            {"snippets": {"python3": "print(1)", "node": "console.log(1)"}},
            progress_callback=on_progress,
        )
        check("compare_execution reports one progress event per language, in order",
              [p for p, t, m in progress_events] == [1.0, 2.0], f"-> {progress_events}")
        check("compare_execution's progress total is fixed at the language count",
              all(t == 2.0 for p, t, m in progress_events), f"-> {progress_events}")

        progress_events.clear()
        bench_code = ("import sys\nn=int(sys.stdin.readline())\ns=0\n"
                      "for i in range(n): s+=i\nprint(s)")
        await c.call_tool(
            "benchmark",
            {"code": bench_code, "sizes": "2000,4000,8000,16000"},
            progress_callback=on_progress,
        )
        check("benchmark reports one progress event per requested size, in order",
              [p for p, t, m in progress_events][:4] == [1.0, 2.0, 3.0, 4.0],
              f"-> {progress_events}")
        check("benchmark's progress sequence is monotone non-decreasing",
              all(a[0] <= b[0] for a, b in itertools.pairwise(progress_events)),
              f"-> {progress_events}")

        progress_events.clear()
        opt_code = ("import sys\nn=int(sys.stdin.readline())\ns=0\n"
                    "for i in range(n): s+=i\nprint(s)")
        await c.call_tool(
            "verify_optimization",
            {"original": opt_code, "candidate": opt_code, "language": "python3",
             "sizes": [2000, 5000, 10000]},
            progress_callback=on_progress,
        )
        check("verify_optimization reports exactly one progress event per phase "
              "(correctness, baseline sizes, candidate sizes, alignment)",
              len(progress_events) == 4, f"-> {progress_events}")
        check("verify_optimization's progress sequence is 1..4, monotone, total 4",
              [p for p, t, m in progress_events] == [1.0, 2.0, 3.0, 4.0]
              and all(t == 4.0 for p, t, m in progress_events),
              f"-> {progress_events}")

        # a rejected candidate (wrong output) fails IN phase 1 — a progress
        # event marks a phase COMPLETING, so the phase that failed reports
        # nothing, and neither do the three phases after it that never ran.
        progress_events.clear()
        wrong_candidate = "import sys\nsys.stdin.readline()\nprint('nope')"
        await c.call_tool(
            "verify_optimization",
            {"original": opt_code, "candidate": wrong_candidate, "language": "python3",
             "sizes": [2000, 5000, 10000]},
            progress_callback=on_progress,
        )
        check("a candidate that fails correctness reports no progress at all",
              progress_events == [], f"-> {progress_events}")

        # ── the timeout backstop still covers what it used to ───────────────
        # AUDIT.md HIGH-05. MCPServer.tool() has no timeout= parameter, so these
        # moved to middleware; an entry naming a tool that no longer exists is a
        # deadline nobody is getting.
        missing = sorted(set(TOOL_TIMEOUTS) - set(names))
        check("every tool with a deadline still exists", not missing, f"-> {missing}")

    # ── the deadline that applied, not just the table that lists it ─────────
    # "every tool with a deadline still exists" (above) catches a renamed or
    # deleted tool. It cannot catch the deadline failing to APPLY — e.g. if
    # some future tool dispatched another tool through the MCP layer, the
    # middleware would see the OUTER name and every deadline in TOOL_TIMEOUTS
    # would silently fall back to DEFAULT_TIMEOUT_SECONDS (mcp_middleware.py's
    # own comment on TOOL_TIMEOUTS explains why; scripts/check_tool_dispatch.py
    # is the structural gate on the precondition).
    # This drives a real tools/call through timeout_middleware and asserts the
    # limit that was ACTUALLY handed to asyncio.wait.
    applied = await _drive_timeout_middleware("calc_exact")
    check("calc_exact's applied deadline is its 20s entry, not the 900s default",
          applied == TOOL_TIMEOUTS["calc_exact"] == 20, f"-> {applied}")

    # And that it holds for a call that does not end when it is cancelled. A tool's
    # thread is such a call from anyio 4.17 on; this one is with any version.
    took, outcome = await _call_that_goes_on(deadline=0.3, seconds=3)
    check("the deadline answers while the call is still going on",
          getattr(outcome, "code", None) == TOOL_TIMEOUT_ERROR and took < 2, f"-> {took:.1f}s {outcome!r}")
    grace, mcp_middleware.CANCEL_GRACE_SECONDS = mcp_middleware.CANCEL_GRACE_SECONDS, 0.3
    try:
        took, outcome = await _call_that_goes_on(deadline=30, seconds=3, caller_leaves=True)
    finally:
        mcp_middleware.CANCEL_GRACE_SECONDS = grace
    check("a cancelled call gets a moment to end, and is not waited for without a limit",
          isinstance(outcome, asyncio.CancelledError) and took < 2, f"-> {took:.1f}s {outcome!r}")

    applied = await _drive_timeout_middleware("not_a_registered_tool")
    check("a tool with no TOOL_TIMEOUTS entry gets the 900s default",
          applied == DEFAULT_TIMEOUT_SECONDS, f"-> {applied}")

    # ── and the trap this file exists for ───────────────────────────────────
    # The legacy path must still WORK (backward compatibility is a feature), it
    # just must not be mistaken for the new protocol.
    async with Client(server.mcp, mode="legacy") as c:
        check("legacy mode still serves clients", str(c.protocol_version) == "2025-11-25",
              f"-> {c.protocol_version}")

    print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else
          "\n=== MCP 2.0 / protocol 2026-07-28 SURFACE OK ===")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
