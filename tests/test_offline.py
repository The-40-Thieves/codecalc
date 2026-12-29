"""codecalc works fully offline, connects only when asked, and never sends
anything that was not turned on. This asserts the structural half of that rule:
which modules COULD reach a network at all, and that no others can.

The rule and its history: docs/design/2026-12-28-network-rule.md. The other
half, that a default install opens no socket while its basic tools RUN, is
tests/test_default_no_sockets.py.

The package used to contain two outbound paths: an LLM client that shipped user
code to a configured gateway, and a context7 documentation fetch. Both are gone.

The LLM went because the caller of this server IS a language model — asking it
to configure a second, weaker one to write translations was backwards, and it
made the two most distinctive tools the only two that failed on a fresh install.
context7 went for the same reason from the other direction: the calling model
already has documentation access of its own, so the tool duplicated a capability
its only user already had, in the one module that could still leak.

The opt-in Piston provider deliberately needs HTTP. Its wire code is isolated
under ``codecalc/provider_adapters`` and is activated only by explicit provider
configuration; top-level contract and service modules remain offline-capable.
Shared projects are the second such case: a Postgres driver, allowed in one file,
``codecalc/project/database.py``, and shipped as the optional ``projects`` extra.

EVERY MODULE IS SCANNED, not only the top level. This file used to glob
``codecalc/*.py``, so moving a client into any subfolder was enough to pass it.
Now each file that may import a client is named below, with what it may import.

WHAT THIS FILE DOES NOT PROVE, stated because the banner used to overreach.
It reads the source of one Python package. It cannot say anything about what a
CHILD PROCESS does, and three tool paths deliberately reach the network through
one:

  - install_package runs uv/npm/gem/cargo, which fetch from their registries
  - runtimes_status / update_runtimes shell out to mise/rustup/swiftly/npm
  - executed code reaches the network unless no_net is requested AND the native
    executor is present to apply the shim

AND A FOURTH PATH THAT IS NOT A CHILD PROCESS, which went unnoticed for so
long:

  - `tree-sitter-language-pack` ships a ~5 MB extension and, asked for a grammar
    that is not cached, DOWNLOADS it in-process. `analyze_complexity` did that
    the first time a language was analysed (28 grammars, 89 MB). Since THE-2206
    only the prefetch command does; tests/test_parsing_vs_regex.py watches that
    an analysis on an empty cache opens no connection.

The assertions below cover this package's own modules: none outside the named
adapters imports a socket-capable module or a database driver. `parsing.py` imports tree_sitter_language_pack, which
is not socket/urllib/http, so a structural read of THIS package cannot see it.
That is the gap — the disclaimer above scoped itself to child processes, and an
in-process fetch inside a DEPENDENCY falls between "our imports" and "what a
subprocess does".

The lesson generalises past this one package: "no outbound client in our source"
is a claim about our source, not about our process. Any dependency may fetch at
runtime, and no amount of reading codecalc/ will reveal it.

So "codecalc makes no network calls" remains false at the level a user cares
about. The enforced claim is narrower: core modules contain no outbound client,
and everything that can connect is an isolated, opt-in adapter.

These are STRUCTURAL assertions, deliberately. A test that watched for traffic
would only prove nothing happened to fire during the test; reading the source
proves there is nothing to fire. And unlike the suite this replaced, none of it
needs the internet — so it cannot skip, and a skip can never be mistaken for a
pass.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

PKG = REPO_ROOT / "codecalc"

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


MODULES = sorted(PKG.rglob("*.py"))
SOURCES = {p.relative_to(PKG).as_posix(): p.read_text(encoding="utf-8") for p in MODULES}
check("the package has modules to scan", len(MODULES) > 10, f"-> {len(MODULES)}")
check("  ...including those in subfolders",
      any("/" in name for name in SOURCES), f"-> {sorted(n for n in SOURCES if '/' in n)}")

# ═══ only the named adapters can reach a network ═══════════════════════════
#: Every stdlib route to the network. `socket` is included even though the
#: sandbox's own no-net shim talks about it — the shim is C, and no Python
#: module here should be constructing sockets either.
NETWORK_IMPORTS = (
    "urllib.request", "urllib3", "http.client", "httplib", "requests",
    "httpx", "httpcore", "aiohttp", "socket", "_socket", "ftplib", "smtplib",
    "telnetlib", "xmlrpc.client", "websockets", "websocket", "mcp.client",
)
#: Names that connect although the module they come from is allowed: asyncio is
#: everywhere, and `jwt` is needed for more than its key client. Listed by name,
#: so a client borrowed from an adapter that may have it is seen as well.
NETWORK_NAMES = (
    "urlopen", "urlretrieve", "PyJWKClient", "open_connection", "create_connection",
    "open_unix_connection", "create_unix_connection", "create_datagram_endpoint",
    "connect_tcp", "connect_unix",
)
#: Postgres drivers, and the wrappers that load one. A driver opens its socket
#: in C (libpq) or in its own module, so nothing in NETWORK_IMPORTS sees it.
#: All of them, not only the one codecalc uses: a second one is the likelier slip.
DRIVER_IMPORTS = (
    "psycopg", "psycopg_binary", "psycopg_c", "psycopg_pool", "psycopg2",
    "psycopg2cffi", "asyncpg", "aiopg", "pg8000", "postgresql", "pg", "pgdb",
    "psqlpy", "adbc_driver_postgresql", "pyodbc", "sqlalchemy", "sqlmodel", "peewee",
)
#: The whole allowance: which file or folder may import what. A folder ends in
#: "/". Adding a line here is the decision to let one more place connect.
#:
#: The driver gets ONE file rather than the project folder. Outside a
#: transaction, pg8000 sends a query with parameters in several round trips, and
#: a transaction-mode pooler can hand the later ones to a server connection that
#: holds another client's query: measured through PgBouncer 1.24 with 20 threads,
#: 2,952 of 3,000 answers were another thread's, with no error. database.py
#: therefore offers transactions and nothing else, which only helps if nobody
#: can go around it.
MAY_IMPORT = {
    "provider_adapters/piston.py": ("urllib.request", "urlopen"),
    "auth/oauth_verifier.py": ("urllib.request", "urlopen", "PyJWKClient"),
    "project/database.py": ("pg8000",),
}
#: Calls that may be given a driver's name because they do not import it:
#: `optional.have` only asks whether it is installed.
_ONLY_ASKS = {"have"}


def _matches(name: str, banned: tuple[str, ...]) -> bool:
    return any(name == b or name.startswith(b + ".") for b in banned)


def _called(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else (
        node.func.id if isinstance(node.func, ast.Name) else "")


def reaches(src: str) -> set[str]:
    """Every module and connecting name this source gets hold of, by a name
    written in it.

    Parsed, not matched as text: a comment about the no-net shim's "socket" is
    not a network call, and `from urllib import request` is one, which a
    pattern over the word after `from` cannot see.

    WHAT IT CANNOT SEE: a name put together at runtime ("http" + "x"), a
    socket opened inside a dependency or through ctypes, and what a child
    process does. tests/test_default_no_sockets.py watches some of that.
    """
    found: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                found.add(node.module or "")
                found.update(f"{node.module}.{alias.name}" for alias in node.names)
            # The bare name as well: `from codecalc.project.database import
            # pg8000` borrows the driver from the one place that may import it.
            found.update(alias.name for alias in node.names
                         if alias.name in NETWORK_NAMES or alias.name in DRIVER_IMPORTS)
        elif isinstance(node, ast.Attribute) and node.attr in NETWORK_NAMES:
            found.add(node.attr)
        elif isinstance(node, ast.Call) and _called(node) not in _ONLY_ASKS:
            # Any call at all, not only import_module: it can be renamed, or
            # given `name=`. A module's name has no other use as an argument.
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                        and _matches(arg.value, DRIVER_IMPORTS + NETWORK_IMPORTS):
                    found.add(arg.value)
    return found


def offending(name: str, src: str) -> list[str]:
    """What `src`, saved as codecalc/`name`, reaches without being allowed to."""
    allowed = tuple(m for where, mods in MAY_IMPORT.items()
                    if name == where or (where.endswith("/") and name.startswith(where))
                    for m in mods)
    return sorted(i for i in reaches(src)
                  if _matches(i, NETWORK_IMPORTS + NETWORK_NAMES + DRIVER_IMPORTS)
                  and not _matches(i, allowed))


# The scan is watched failing first, on every spelling it claims to catch.
for spelling in ("import pg8000", "from pg8000 import dbapi", "import pg8000.dbapi as r",
                 "import asyncpg", "def f():\n    import psycopg.rows",
                 "importlib.import_module('pg8000')", "__import__('psycopg2')",
                 "importlib.import_module(name='pg8000')",
                 "from importlib import import_module as im\nim('pg8000.dbapi')",
                 "load = importlib.import_module\nload('pg8000')",
                 "optional.require('pg8000')", "from .project.database import pg8000",
                 "from codecalc.project.database import pg8000",
                 "from codecalc.project.database import pg8000 as p",
                 "import socket", "import _socket", "import httpcore",
                 "from urllib import request", "from http import client",
                 "importlib.import_module('socket')",
                 "asyncio.open_connection('a', 1)", "loop.create_connection(f, 'a', 1)",
                 "from asyncio import open_connection", "jwt.PyJWKClient('u')",
                 "from .provider_adapters.piston import urlopen",
                 "piston.urlopen('u')"):
    check(f"seeded: {spelling!r} in a core module is caught",
          bool(offending("seeded.py", spelling)))
    check("  ...and in a new subfolder", bool(offending("elsewhere/seeded.py", spelling)))
for harmless in ("# import pg8000", "x = 'pg8000'", "from urllib.parse import urlsplit",
                 "from .project import tools", "optional.have('pg8000')",
                 "asyncio.run(main())", "jwt.decode(token)"):
    check(f"seeded: {harmless!r} does not connect", not offending("seeded.py", harmless))
check("seeded: the database module may import its driver",
      not offending("project/database.py", "import pg8000.dbapi"))
for elsewhere, spelling in (("project/database.py", "import httpx"),
                            ("project/database.py", "import psycopg"),
                            ("project/jobs.py", "import pg8000"),
                            ("database.py", "import pg8000")):
    check(f"seeded: {spelling!r} in codecalc/{elsewhere} is caught",
          bool(offending(elsewhere, spelling)))

for name, src in SOURCES.items():
    bad = offending(name, src)
    check(f"module {name} imports nothing it may not connect with", not bad, f"-> {bad}")
for where in MAY_IMPORT:
    check(f"the allowance for codecalc/{where} still names something that exists",
          (PKG / where).exists())

# ═══ the two removed modules stay removed ══════════════════════════════════
for gone in ("llm.py", "context7.py"):
    check(f"codecalc/{gone} does not exist", not (PKG / gone).exists())

for mod in ("llm", "context7"):
    try:
        __import__(f"codecalc.{mod}")
        check(f"importing codecalc.{mod} fails", False, "-> it imported")
    except ImportError:
        check(f"importing codecalc.{mod} fails", True)

# ═══ no configuration surface for an outbound service ══════════════════════
ALL_SRC = " ".join(SOURCES.values())
#: A READ, not a mention. complexity.py's docstring names
#: CODECALC_COMPLEXITY_LLM to say it was removed, and a check that bans the
#: string fails on the sentence explaining the fix — the third time today an
#: assertion has matched prose instead of code.
_READS = re.compile(r"""environ(?:\.get)?\(?\[?\s*['"]([A-Z_]+)['"]""")
_read_vars = set(_READS.findall(ALL_SRC))
for var in ("CODECALC_LLM_GATEWAY", "CODECALC_LLM_API_KEY", "CODECALC_LLM_MODEL",
            "CODECALC_COMPLEXITY_LLM", "LITELLM_AGENT_KEY"):
    check(f"{var} is not read anywhere", var not in _read_vars,
          f"-> env vars actually read: {sorted(_read_vars)}")

# No hardcoded endpoint can survive either — check_portability.py already bans
# private addresses; this bans public ones in the package itself.
#
# `"{" not in u` excludes an f-string TEMPLATE, not a literal: this regex runs
# over raw SOURCE text, so `f"http://{host}:*"` (server.py's serve-http
# DNS-rebinding allowed_hosts/origins, built from whatever `--host` the
# operator actually bound — GH #211) is captured with its `{host}`
# placeholder still unresolved. No genuine hardcoded phone-home URL can
# contain an unresolved `{...}`, so this narrows the ban to what it is meant
# to catch without exempting anything a literal endpoint could hide behind.
#: Two more exemptions, same shape as example.com/localhost/127.0.0.1 above —
#: named explicitly rather than pattern-matched, so adding a THIRD exemption
#: later requires a THIRD name here, never a widened pattern that could
#: swallow a genuine phone-home URL by accident.
#:
#:   "http://www.w3.org/2000/svg"  — the SVG root element's XML namespace
#:     attribute (server.py's `_svg_icon`). A namespace declaration is not a
#:     fetch: no HTTP client in this codebase, nor any SVG renderer, ever
#:     resolves it as an address — it is a literal string every valid
#:     standalone SVG document carries, checked at
#:     https://www.w3.org/TR/SVG11/struct.html#SVGElement.
#:   "https://github.com/The-40-Thieves/codecalc"  — `_WEBSITE_URL`, this
#:     repository's own homepage, published verbatim as `MCPServer`'s
#:     `website_url=` metadata field (2025-11-25+). A client MAY show it to
#:     a human as a link; codecalc's own runtime never issues a request to
#:     it — the same "never fetched by this package" property example.com
#:     is exempted for.
_URL_EXEMPTIONS = (
    "example.com", "localhost", "127.0.0.1",
    "http://www.w3.org/2000/svg",
    "https://github.com/The-40-Thieves/codecalc",
)
urls = sorted({u for u in re.findall(r"https?://[^\s\"'`)]+", ALL_SRC)
               if not any(exempt in u for exempt in _URL_EXEMPTIONS) and "{" not in u})
check("no outbound URL is embedded in the package", not urls, f"-> {urls[:3]}")

# ═══ the tools that replaced them need no network ══════════════════════════
# The verification gates run PROGRAMS, which is the point: the caller writes the
# translation or the optimisation, and the executor decides by running it.
from codecalc import optimization, server, translation

for fn in (translation.verify_translation, optimization.verify_optimization):
    src = pathlib.Path(fn.__code__.co_filename).read_text(encoding="utf-8")
    check(f"{fn.__name__} lives in a module with no network import",
          not any(n in src for n in ("urllib.request", "import requests", "import httpx")))

tool_count = SOURCES["server.py"].count("\n@mcp.tool")
check("the server still exposes its full tool surface", tool_count >= 47,
      f"-> {tool_count}")
for required in ("verify_translation", "verify_optimization", "execute_code",
                 "compare_edge_cases"):
    check(f"{required} is still served", hasattr(server, required))

# ═══ and the executor's own no-net shim is untouched ═══════════════════════
# Removing outbound calls from the PACKAGE says nothing about code the sandbox
# runs on a caller's behalf. That still reaches the network unless --no-net is
# passed, and the shim is what enforces it.
shim = REPO_ROOT / "executor" / "blocknet.c"
check("the sandbox's no-net shim still exists", shim.is_file())
check("  ...and still blocks only the network families",
      "AF_INET" in shim.read_text(encoding="utf-8"))

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else
      "\n=== ONLY THE NAMED ADAPTERS CAN CONNECT ===")
sys.exit(1 if FAILS else 0)
