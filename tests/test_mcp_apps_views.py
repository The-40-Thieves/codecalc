"""MCP Apps (`io.modelcontextprotocol/ui`) views for verify_translation and
verify_optimization: docs/design/2026-09-08-mcp-apps-verification-views.md
has the spec facts this file checks against.

Five things, in order:

  1. the two `ui://` resources are listed and readable, with the exact
     spec-mandated MIME type (`text/html;profile=mcp-app`, imported from
     the SDK's own `mcp.server.apps.APP_MIME_TYPE`, not retyped here)
  2. each document is well-formed HTML (walked with `html.parser`, stdlib,
     not a lenient regex) and embeds no external reference of any of the
     four shapes HTML/CSS/SVG can carry one in — a `src`/`href`/`xlink:href`
     attribute, or a `url(...)`/`@import` inside a `<style>` block or a
     `style="..."` attribute — self-contained per the ticket's own
     constraint, checked structurally. Also asserts neither served document
     contains the screenshot-only `__CODECALC_SAMPLE__` hook at all (see
     `codecalc/apps_views.debug_html_with_sample_hook`) and that the
     postMessage listener checks `event.source` before trusting a message.
  3. both documents stay under the self-imposed size ceiling
     (`apps_views.MAX_VIEW_BYTES`)
  4. `tools/list`'s `_meta.ui.resourceUri` on the two bound tools matches
     the spec shape exactly and points at a resource that is actually
     registered — the same invariant `mcp.server.apps.Apps.tools()` enforces
     for its own tool/resource bindings, checked here by hand because this
     server does not use that extension class (see the design doc for why)
  5. `tools/call` on both tools keeps its result: a LIVE call against THIS
     server (deterministic for verify_translation; schema/key-shape only for
     verify_optimization, whose timings are never bit-for-bit reproducible
     across runs by construction) equals a known-good expectation

Standalone runner (check()/FAILS/sys.exit), no pytest — the repo convention.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _mcp_client import data, in_process
from mcp.server.apps import APP_MIME_TYPE

from codecalc import apps_views

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


# ═══ 1-3: structural checks on the two HTML documents themselves ═══════════

#: `url(...)` / `@import ...` inside a `<style>` block or a `style="..."`
#: attribute — the two CSS shapes an external reference can take that a
#: plain `src`/`href` attribute scan never sees.
_CSS_URL_RE = re.compile(r"""url\(\s*['"]?([^'")]+)""")
_CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\()?['"]?([^'");]+)""")


class _ExternalRefFinder(HTMLParser):
    """Collects every external-reference-shaped value the parser sees:
    `src`/`href`/`xlink:href` attributes, and `url(...)`/`@import` inside
    `<style>` text or a `style="..."` attribute (SVG and CSS both allow an
    external reference nothing in a plain attribute scan would catch).

    A regex over raw HTML would miss attributes split across lines or using
    single quotes; `html.parser` (stdlib, the same module the ticket names)
    tokenizes properly regardless of quoting/formatting. html.parser already
    lower-cases tag/attribute names, so `xlink:href` (SVG, always lowercase
    in valid markup) needs no case-folding here.
    """

    _REF_ATTRS = frozenset({"src", "href", "xlink:href"})

    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []
        self.tags_seen: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags_seen.append(tag)
        if tag == "style":
            self._in_style = True
        for name, value in attrs:
            if not value:
                continue
            if name in self._REF_ATTRS:
                self.refs.append(value)
            elif name == "style":
                self.refs.extend(_CSS_URL_RE.findall(value))
                self.refs.extend(_CSS_IMPORT_RE.findall(value))

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._in_style = False

    def handle_data(self, text: str) -> None:
        if self._in_style:
            self.refs.extend(_CSS_URL_RE.findall(text))
            self.refs.extend(_CSS_IMPORT_RE.findall(text))


def _is_external(ref: str) -> bool:
    return ref.startswith(("http://", "https://", "//"))


for tool_name, uri in sorted(apps_views.UI_RESOURCE_URIS.items()):
    html = apps_views.VIEWS_BY_URI[uri]
    size = len(html.encode("utf-8"))
    check(f"{tool_name}: view stays under {apps_views.MAX_VIEW_BYTES} bytes",
          size <= apps_views.MAX_VIEW_BYTES, f"-> {size} bytes")

    parser = _ExternalRefFinder()
    try:
        parser.feed(html)
        parse_ok = True
    except Exception as exc:  # pragma: no cover -- failure path itself is the assertion
        parse_ok = False
        check(f"{tool_name}: view parses as HTML", False, f"-> {exc}")
    if parse_ok:
        check(f"{tool_name}: view parses as HTML", True)
        external = [r for r in parser.refs if _is_external(r)]
        check(f"{tool_name}: view has no external src/href/xlink:href or "
              "style url()/@import", not external, f"-> {external}")
        check(f"{tool_name}: view has a <script> tag", "script" in parser.tags_seen)

    # The screenshot-only sample hook must never reach the served resource —
    # it is built by a SEPARATE function (apps_views.debug_html_with_sample_hook)
    # that this module never calls when constructing VIEWS_BY_URI.
    check(f"{tool_name}: served view carries no __CODECALC_SAMPLE__ hook",
          "__CODECALC_SAMPLE__" not in html)

    # The postMessage listener must check `event.source` before trusting a
    # message — a static source check, since simulating a real cross-frame
    # postMessage attack needs a browser, not html.parser. Kept string-based
    # (not a full JS parse) deliberately: the exact guard shape is asserted,
    # not merely "the substring appears somewhere in a docstring".
    has_source_guard = "event.source !== window.parent" in html
    check(f"{tool_name}: message listener checks event.source against window.parent",
          has_source_guard, "" if has_source_guard else "-> guard string not found")
    has_embedded_guard = "window.parent !== window" in html
    check(f"{tool_name}: message listener is gated on being embedded at all",
          has_embedded_guard, "" if has_embedded_guard else "-> guard string not found")


# A refused request has `error` and nothing to compare: the view says why, escaped.
# The view's own script runs in Node, on a document that is only what it uses.
_NODE_DOM = """
const fs = require('fs');
const root = {innerHTML: ''};
const host = {postMessage() {}};
let listen;
global.window = {parent: host, addEventListener: (_, f) => { listen = f; }};
global.document = {getElementById: () => root};
const [html, result] = JSON.parse(fs.readFileSync(0, 'utf8'));
const script = [...html.matchAll(/<script>([\\s\\S]*?)<\\/script>/g)].map(m => m[1]).join('\\n');
new Function(script)();
listen({source: host, data: {jsonrpc: '2.0', method: 'ui/notifications/tool-result', params: {structuredContent: result}}});
process.stdout.write(root.innerHTML);
"""
_NODE = shutil.which("node")
for tool_name, uri in sorted(apps_views.UI_RESOURCE_URIS.items()):
    if _NODE is None:
        print(f"SKIP {tool_name}: a refused request in the view (no node)")
        continue
    for _result, _want, _not in (
            ({"ok": False, "error": "mask <b> is not valid", "code": "validation", "remedy": "fix & retry"},
             ("mask &lt;b&gt; is not valid", "validation", "fix &amp; retry"), ("matched", "ACCEPTED", "<table")),
            ({"ok": True, "passed": True, "accepted": True, "matched": 1, "cases": []}, ("pass",), ("undefined",))):
        _shown = subprocess.run([_NODE, "-e", _NODE_DOM], input=json.dumps([apps_views.VIEWS_BY_URI[uri], _result]),
                                capture_output=True, text=True, encoding="utf-8", timeout=60)
        check(f"{tool_name}: the view of {'a refusal says why' if not _result['ok'] else 'a result is as it was'}",
              all(w in _shown.stdout for w in _want) and not any(n in _shown.stdout for n in _not),
              f"-> {_shown.stdout[:200]!r} {_shown.stderr[:300]!r}")


# ═══ live checks: resources/list, resources/read, tools/list _meta ════════

async def _live_checks() -> None:
    async with in_process() as client:
        resources = {r.uri: r for r in (await client.list_resources()).resources}
        for _tool_name, uri in sorted(apps_views.UI_RESOURCE_URIS.items()):
            check(f"resources/list carries {uri}", uri in resources)
            if uri not in resources:
                continue
            r = resources[uri]
            check(f"{uri}: mime_type is {APP_MIME_TYPE!r}", r.mime_type == APP_MIME_TYPE,
                  f"-> {r.mime_type!r}")

            read = await client.read_resource(uri)
            check(f"{uri}: resources/read returns exactly one content block",
                  len(read.contents) == 1, f"-> {len(read.contents)}")
            block = read.contents[0]
            check(f"{uri}: content mime_type is {APP_MIME_TYPE!r}",
                  getattr(block, "mime_type", None) == APP_MIME_TYPE,
                  f"-> {getattr(block, 'mime_type', None)!r}")
            text = getattr(block, "text", None)
            check(f"{uri}: content is served as text (not a base64 blob)",
                  isinstance(text, str) and len(text) > 0)
            check(f"{uri}: served content matches the registered document byte-for-byte",
                  text == apps_views.VIEWS_BY_URI[uri])

        tools = {t.name: t for t in (await client.list_tools()).tools}
        for tool_name, uri in sorted(apps_views.UI_RESOURCE_URIS.items()):
            check(f"tools/list carries {tool_name}", tool_name in tools)
            if tool_name not in tools:
                continue
            meta = getattr(tools[tool_name], "meta", None) or {}
            ui_meta = meta.get("ui")
            check(f"{tool_name}: _meta.ui is present", isinstance(ui_meta, dict), f"-> {ui_meta!r}")
            if not isinstance(ui_meta, dict):
                continue
            check(f"{tool_name}: _meta.ui has ONLY resourceUri (no visibility override)",
                  set(ui_meta) == {"resourceUri"}, f"-> {sorted(ui_meta)}")
            resource_uri = ui_meta.get("resourceUri")
            check(f"{tool_name}: _meta.ui.resourceUri uses the ui:// scheme",
                  isinstance(resource_uri, str) and resource_uri.startswith("ui://"),
                  f"-> {resource_uri!r}")
            check(f"{tool_name}: _meta.ui.resourceUri matches apps_views.UI_RESOURCE_URIS",
                  resource_uri == uri, f"-> {resource_uri!r} vs {uri!r}")
            check(f"{tool_name}: _meta.ui.resourceUri names a REGISTERED resource",
                  resource_uri in resources, f"-> {resource_uri!r} not in {sorted(resources)}")

        # no tool other than the two bound ones carries a `ui` _meta key
        leaked = {n for n, t in tools.items()
                 if n not in apps_views.UI_RESOURCE_URIS
                 and isinstance(getattr(t, "meta", None), dict)
                 and "ui" in t.meta}
        check("no tool outside verify_translation/verify_optimization carries _meta.ui",
              not leaked, f"-> {sorted(leaked)}")

        # ── tools/call: unchanged behaviour, live half ──────────────────────
        # Deterministic: identical python3 source on both sides, one fixed
        # input. Any regression in what the CALL (not just the listing)
        # returns would show up here as a value mismatch.
        translation_result = data(await client.call_tool("verify_translation", {
            "source_code": "print(1 + 1)", "source_language": "python3",
            "target_code": "print(1 + 1)", "target_language": "python3",
            "test_inputs": [""],
        }))
        # `stdout_raw` is exactly what the child process wrote, before
        # NORMALIZE_TOLERANCE folds line-ending noise — and on windows-latest
        # a python3 child's text-mode `print()` writes CRLF, so `stdout_raw`
        # is legitimately '2\r\n' there against '2\n' everywhere else (both
        # are the SAME tolerated fold `_normalize` already treats as a
        # match: `stdout` — the normalized field — is '2' on every platform,
        # which is what actually decided `outcome: match` here). Comparing
        # `stdout_raw` after undoing that one specific, already-documented
        # fold keeps this assertion an EXACT match (not a laxer "close
        # enough") while not being a false CI failure on Windows.
        actual_cases = [
            {**c, "source": {**c["source"], "stdout_raw": c["source"]["stdout_raw"].replace("\r\n", "\n")},
                  "target": {**c["target"], "stdout_raw": c["target"]["stdout_raw"].replace("\r\n", "\n")}}
            for c in (translation_result.get("cases") or [])
        ]
        expected_case = {
            "input": "", "outcome": "match", "reason": "", "match": True,
            "source": {"ok": True, "phase": "run", "stdout": "2", "stdout_raw": "2\n", "stderr": ""},
            "target": {"ok": True, "phase": "run", "stdout": "2", "stdout_raw": "2\n", "stderr": ""},
        }
        check("verify_translation: tools/call result unchanged (deterministic case)",
              actual_cases == [expected_case]
              and translation_result.get("passed") is True
              and translation_result.get("grade") == "cross_checked",
              f"-> {translation_result}")

        # verify_optimization's timings are never bit-for-bit reproducible
        # across runs (wall-clock measurement) — this checks the SHAPE
        # (every key `optimization.verify_optimization`/`grades.
        # grade_verify_optimization` are documented to emit) is exactly
        # what the tool has always emitted; the schema
        # itself is asserted here on a real call so a key silently renamed
        # or dropped would still fail loudly, on live output.
        optimization_result = data(await client.call_tool("verify_optimization", {
            "original": "print(sum(range(200)))", "candidate": "print(sum(range(200)))",
            "language": "python3", "sizes": [50, 60],
        }))
        expected_top_keys = {
            "ok", "accepted", "reason", "speedup", "inference", "min_speedup",
            "verification", "language", "grade", "grade_basis", "grade_rules_version",
            "contract_version", "outputs_compared",
        }
        check("verify_optimization: tools/call top-level keys unchanged",
              set(optimization_result) == expected_top_keys,
              f"-> {sorted(optimization_result)}")
        expected_inference_keys = {
            "test", "alternative", "alpha", "effective_alpha", "correction",
            "per_size", "sizes_rejecting", "sizes_total", "sizes_below_floor",
            "decision_basis",
        }
        check("verify_optimization: tools/call inference keys unchanged",
              set(optimization_result.get("inference", {})) == expected_inference_keys,
              f"-> {sorted(optimization_result.get('inference', {}))}")


asyncio.run(_live_checks())


print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL MCP APPS VIEW TESTS PASS ===")
sys.exit(1 if FAILS else 0)
