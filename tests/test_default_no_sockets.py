"""A default install opens no socket while its basic tools run.

tests/test_offline.py reads the source and says which files COULD connect. This
file runs the tools and says none of them DID, which is the half a user cares
about: codecalc works fully offline and connects only when asked
(docs/design/2026-12-28-network-rule.md).

HOW IT WATCHES. `sys.addaudithook` sees every socket Python opens, connects or
resolves a name for, in this process and in every child it FORKS (the guarded
symbolic tools are forked), and cannot be removed once added. Forked children
cannot append to a list in this process, so events go to a file. A database
driver written in C opens its socket where no audit event is raised, so loading
one is watched for as well.

`analyze_complexity` IS WATCHED DIFFERENTLY. Its grammars are downloaded inside a
compiled dependency, where no audit event is raised, so it runs in a child
process whose proxy is a listener in this file. Nothing may show up there, with
an empty cache or a warm one. Asking the dependency itself for a grammar has to
show up, or the listener would prove nothing.

WHAT IT DOES NOT SEE, so nobody reads more into it:

  - the program a caller submits. It runs in a separate process and may use the
    network unless `no_net` is on. The programs submitted here do not try.
  - the other processes codecalc starts itself: the native executor, a
    session's worker, the solver. On Windows, where there is no fork, a new
    process does not inherit the hook either. Those that are Python are covered
    by the source scan in tests/test_offline.py.
  - a connection made inside a compiled dependency, other than the grammars above.

Every served tool must be listed below, either with arguments to run it with or
as one that connects by design. A new tool fails here until someone has decided
which it is.
"""

from __future__ import annotations

import asyncio
import atexit
import importlib
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

# A default install: nothing configured. The runtime PATH stays, because it
# says where languages are installed and turns nothing on.
for _var in [v for v in os.environ if v.startswith("CODECALC_") and v != "CODECALC_RUNTIME_PATH"]:
    del os.environ[_var]

# Sessions, run records and the audit log go into the home folder, and not into
# the real one. The grammars that somebody downloaded are looked for where they are.
_GRAMMARS = subprocess.run(
    [sys.executable, "-c", "from codecalc import prefetch; print(prefetch.cache_dir() or '')"], capture_output=True,
    text=True, cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, timeout=60).stdout.strip()  # fmt: skip
# The pack is told the folder above its own.
_GRAMMARS = _GRAMMARS.partition("tree-sitter-language-pack")[0]
_HOME = tempfile.mkdtemp(prefix="codecalc-home-")
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


#: The same names as DRIVER_IMPORTS in tests/test_offline.py.
DRIVERS = (
    "psycopg", "psycopg_binary", "psycopg_c", "psycopg_pool", "psycopg2",
    "psycopg2cffi", "asyncpg", "aiopg", "pg8000", "postgresql", "pg", "pgdb",
    "psqlpy", "adbc_driver_postgresql", "pyodbc", "sqlalchemy", "sqlmodel", "peewee",
)

_fd, _log_name = tempfile.mkstemp(prefix="codecalc-sockets-")
os.close(_fd)
LOG = pathlib.Path(_log_name)
_out = os.open(LOG, os.O_WRONLY | os.O_APPEND)
_INET = (socket.AF_INET, socket.AF_INET6)


def _loopback(address: object) -> bool:
    return isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1")


def _watch(event: str, args: tuple) -> None:
    seen = ""
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
                   "socket.getnameinfo", "socket.sendto", "socket.sendmsg"):
        seen = f"{event} {args[1:] if event.startswith('socket.send') else args}"
    elif event == "socket.__new__" and args[1] in _INET and sys.platform != "win32":
        # Windows has no AF_UNIX socketpair, so asyncio's own wake-up pipe
        # there is a loopback AF_INET pair. Only its bind/connect address can
        # tell it from a real connection.
        seen = f"{event} family={args[1]}"
    elif event in ("socket.connect", "socket.bind") and isinstance(args[1], tuple) \
            and not (sys.platform == "win32" and _loopback(args[1])):
        seen = f"{event} {args[1]}"
    if seen:
        os.write(_out, f"{os.getpid()} {seen}\n".encode())


class _DriverWatch:
    """Sees a driver being imported, by any route and installed or not.

    The "import" audit event is not enough: importlib.import_module, which
    `optional.require` uses, does not raise it. Every import asks sys.meta_path
    first. So does `optional.have`, which loads nothing, hence the look at who
    is asking.
    """

    @staticmethod
    def find_spec(name: str, path: object = None, target: object = None) -> None:
        if name.split(".")[0] in DRIVERS \
                and sys._getframe(2).f_code.co_name == "_find_and_load_unlocked":
            os.write(_out, f"{os.getpid()} import {name}\n".encode())


sys.addaudithook(_watch)
sys.meta_path.insert(0, _DriverWatch)


def events() -> list[str]:
    return LOG.read_text(encoding="utf-8").splitlines()


def drain() -> list[str]:
    found = events()
    os.truncate(LOG, 0)
    return found


# ═══ the watcher is watched failing first ══════════════════════════════════
def _reach() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))     # TEST-NET-1; UDP connect sends nothing


try:
    _reach()
except OSError:
    pass        # no route here: that it was tried is what counts
check("CONTROL: a socket opened here is seen", any("192.0.2.1" in e for e in drain()))
if hasattr(os, "fork"):
    _pid = os.fork()
    if _pid == 0:
        try:
            _reach()
        finally:
            os._exit(0)
    os.waitpid(_pid, 0)
    check("CONTROL: a socket opened in a forked child is seen",
          any("192.0.2.1" in e and not e.startswith(f"{os.getpid()} ") for e in drain()))
from codecalc import optional

for _route, _load in (("optional.require", optional.require),
                      ("importlib.import_module", importlib.import_module),
                      ("__import__", __import__)):
    for _name in [m for m in sys.modules if m.split(".")[0] in DRIVERS]:
        del sys.modules[_name]
    try:
        _load("pg8000")
    except ImportError:
        pass
    check(f"CONTROL: loading a database driver with {_route} is seen",
          any("import pg8000" in e for e in drain()))
for _name in [m for m in sys.modules if m.split(".")[0] in DRIVERS]:
    del sys.modules[_name]
optional.have("pg8000")
check("CONTROL: asking whether one is installed is not loading it", not drain())

# ═══ the server starts, and every basic tool runs ══════════════════════════
from _mcp_client import data, in_process

importlib.import_module("codecalc.server")
check("importing the server opens no socket and loads no database driver", not (_e := drain()),
      f"-> {_e[:3]}")

#: Connects by design, and says so in its own description.
CONNECTS = {
    "install_package": "runs a package manager",
    "runtimes_status": "asks each version manager what is newest",
    "update_runtimes": "same, then updates",
}
#: Checked by itself below: its dependency could connect unseen by the hook.
APART = {"analyze_complexity"}
ADD = "def f(a, b):\n    return a + b\n"
ECHO = "print(int(input()) + 1)"
#: Arguments that make each tool do its real work. `{sid}` and `{run}` are
#: filled in from the session and the run started first.
BASIC: dict[str, dict] = {
    "list_languages": {},
    "list_execution_providers": {},
    "execute_code": {"language": "python3", "code": "print(6*7)"},
    "execute_code_stream": {"language": "python3", "code": "print(6*7)"},
    "trace_execution": {"language": "python3", "code": ADD + "print(f(1, 2))\n"},
    "branch_reachability": {"language": "python3",
                            "code": "def f(x):\n    if x > 5 and x < 3:\n        return 1\n    return 0\n"},
    "session_list": {},
    "session_write_file": {"session_id": "{sid}", "path": "main.py", "content": "print(42)\n"},
    "session_files": {"session_id": "{sid}"},
    "session_read_file": {"session_id": "{sid}", "path": "main.py"},
    "session_run": {"session_id": "{sid}", "entry_file": "main.py"},
    "session_artifacts": {"session_id": "{sid}"},
    "session_snapshot": {"session_id": "{sid}", "action": "save"},
    "session_delete_file": {"session_id": "{sid}", "path": "main.py"},
    "run_inspect": {"run_id": "{run}"},
    "run_cancel": {"run_id": "{run}"},
    "session_stop": {"session_id": "{sid}"},
    "evaluate_expression": {"expression": "integrate(x**2, x)"},
    "truth_table": {"expression": "a and not b"},
    "z3_check": {"smt2": "(declare-const x Int)(assert (> x 5))(check-sat)"},
    # A ring of five: the smallest plan that needs the solver.
    "plan_order": {"steps": [{"id": str(i), "exclusive_with": [str((i + 1) % 5)]} for i in range(5)]},
    "matrix": {"rows": [[1, 2], [3, 4]], "op": "det"},
    "benchmark": {"code": "n = int(input())\nprint(sum(range(n)))", "sizes": "1000,2000,4000"},
    "compare_execution": {"snippets": {"python3": "print(42)"}},
    "convert_units": {"value": 1, "from_unit": "km", "to_unit": "m"},
    "physical_constants": {},
    "list_units": {},
    "calc_exact": {"expr": "0.1 + 0.2"},
    "compare_threshold": {"a": "0.1", "op": "<", "b": "0.2"},
    "percentage": {"part": "1", "total": "3"},
    "percent_change": {"from_value": "1", "to_value": "3"},
    "calc_stats": {"nums": [1, 2, 3]},
    "percentiles": {"nums": [1, 2, 3]},
    "collision_probability": {"items": 1000, "bits": 64},
    "data_sizes": {"n": 1048576},
    "human_duration": {"seconds": 90},
    "epoch_time": {"n": "1700000000"},
    "bits": {"mode": "analysis", "n": "255"},
    "radix_convert": {"value": "255"},
    "float_repr": {"x": 0.1},
    "algebraic_equiv": {"a": "(x+1)**2", "b": "x**2 + 2*x + 1"},
    "symbolic": {"op": "solve_linear", "system": "x + y = 10; x - y = 2", "variables": "x, y"},
    "verify_translation": {"source_code": ECHO, "source_language": "python3",
                           "target_code": ECHO, "target_language": "python3",
                           "inputs": ["1", "2"]},
    "compare_edge_cases": {"snippets": {"python3": ECHO}},
    "verify_optimization": {"original": ECHO, "candidate": ECHO, "language": "python3",
                            "inputs": ["1", "2"]},
    "extract_function": {"code": ADD + "print(f(1, 2))\n", "language": "python3",
                         "function_name": "f"},
}
#: Started before the loop, because other tools need the id they return.
STARTED = {"session_start": {"language": "python3"},
           "run_submit": {"language": "python3", "code": "print(42)"}}


async def call(client, tool: str, args: dict) -> tuple[bool, object]:
    """Whether it did its work, and what it said. A tool can say no in its answer,
    and the protocol can say it for the tool."""
    result = await client.call_tool(tool, args)
    r = data(result)
    return not (result.is_error or (isinstance(r, dict) and r.get("ok") is False)), r


async def main() -> None:
    async with in_process() as client:
        served = {t.name for t in (await client.list_tools()).tools}
        listed = set(BASIC) | set(STARTED) | set(CONNECTS) | APART
        check("every served tool is run here or named as one that connects",
              served == listed, f"-> not listed: {sorted(served - listed)}; "
                                f"listed but not served: {sorted(listed - served)}")
        check("starting a client opens no socket", not (e := drain()), f"-> {e[:3]}")

        refused, _ = await call(client, "percentage", {"part": []})
        check("CONTROL: a call that the protocol refuses is not taken for one that worked", not refused)
        drain()

        ids = {}
        for tool, field, key in (("session_start", "session_id", "{sid}"),
                                 ("run_submit", "run_id", "{run}")):
            worked, r = await call(client, tool, STARTED[tool])
            ids[key] = r.get(field, "") if worked else ""
            check(f"{tool} works and opens no socket", bool(ids[key]) and not (e := drain()),
                  f"-> {r if not ids[key] else e[:3]}")
        # run_cancel says no to a run that is still going, so let it end first.
        until, state = time.monotonic() + 60, None
        while state not in ("finished", "cleaned") and time.monotonic() < until:
            _, r = await call(client, "run_inspect", {"run_id": ids["{run}"]})
            state = r.get("state")
            await asyncio.sleep(0.05)
        check("the submitted run ends", state in ("finished", "cleaned"), f"-> {r}")

        # A tool that was refused proves nothing about what it does when it
        # works, so each call must succeed as well.
        for tool, args in BASIC.items():
            args = {k: ids.get(v, v) if isinstance(v, str) else v for k, v in args.items()}
            worked, r = await call(client, tool, args)
            e = drain()
            check(f"{tool} works and opens no socket", worked and not e,
                  f"-> {e[:3] if e else ('' if worked else str(r)[:300])}")


asyncio.run(main())
check("no basic tool loaded a database driver",
      not [m for m in sys.modules if m.split(".")[0] in DRIVERS])

# ═══ analyze_complexity: watched through a proxy ══════════════════════════
_listener = socket.create_server(("127.0.0.1", 0))
_asked: list[str] = []


def _listen() -> None:
    while True:
        try:
            client, _ = _listener.accept()
        except OSError:
            return
        with client:
            client.settimeout(5)
            line = b""
            try:
                while b"\n" not in line and (more := client.recv(1024)):
                    line += more
            except OSError:
                pass
            _asked.append(line.split(b"\r\n")[0].decode("ascii", "replace"))


threading.Thread(target=_listen, daemon=True).start()
_CACHE_VAR = "TREE_SITTER_LANGUAGE_PACK_CACHE_DIR"
_ANALYSE = """
import json
from codecalc import server
print(json.dumps(server.analyze_complexity("for i in range(n):\\n    pass", "python3")))
"""
_DOWNLOAD = "import tree_sitter_language_pack as p; p.get_language('python')"


def child(cache: str | None, *args: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    """How it ended, and what it asked the network for."""
    _asked.clear()
    proxy = f"http://127.0.0.1:{_listener.getsockname()[1]}"
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    env |= dict.fromkeys(("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "ALL_PROXY"), proxy)
    env["PYTHONPATH"] = str(REPO_ROOT)
    if cache:
        env[_CACHE_VAR] = cache
    p = subprocess.run([sys.executable, *args], capture_output=True, text=True,
                       cwd=REPO_ROOT, env=env, timeout=120)
    return p, list(_asked)


def analyse(cache: str | None) -> tuple[dict, list[str]]:
    p, asked = child(cache, "-c", _ANALYSE)
    return (json.loads(p.stdout.splitlines()[-1]) if p.returncode == 0
            else {"error": p.stderr[-300:]}), asked


if optional.have("tree_sitter_language_pack"):
    with tempfile.TemporaryDirectory(prefix="codecalc-cold-") as _cold:
        r, asked = analyse(_cold)
        p, fetched = child(_cold, "-c", _DOWNLOAD)
    check("CONTROL: a grammar download is seen connecting",
          any(line.startswith("CONNECT ") for line in fetched),
          f"-> {fetched or 'nothing'}; {p.stderr[-300:]}")
    check("with an empty cache, analyze_complexity connects to nothing", not asked, f"-> {asked}")
    check("  ...and still answers",
          r.get("ok") is True and r.get("analysis") == "regex-fallback", f"-> {r}")
    r, asked = analyse(_GRAMMARS)
    if r.get("analysis") == "tree-sitter":
        check("with the grammar cached, analyze_complexity connects to nothing",
              not asked, f"-> {asked}")
    else:
        # Not a pass: nothing was cached, so there is no warm case to look at.
        print("SKIP analyze_complexity with a warm cache: no python grammar is cached here "
              f"(codecalc-prefetch-grammars fetches it) {r.get('error', '')}")
else:
    print("SKIP analyze_complexity: the 'parsing' extra is not installed")
_listener.close()

# ═══ codecalc without the `projects` extra ═════════════════════════════════
# The driver is made unimportable rather than assumed absent, so this holds on
# a machine that has it.
_WITHOUT = f"""
import importlib, pathlib, pkgutil, sys
class NoDriver:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {DRIVERS!r}:
            raise ModuleNotFoundError(f"No module named {{name!r}}", name=name)
sys.meta_path.insert(0, NoDriver())
import codecalc.server, codecalc.doctor, codecalc.project
for m in pkgutil.iter_modules(codecalc.project.__path__):
    importlib.import_module("codecalc.project." + m.name)
from codecalc import optional
try:
    optional.require("pg8000")
except optional.MissingExtra as exc:
    print(exc)
"""
_p = subprocess.run([sys.executable, "-c", _WITHOUT], capture_output=True, text=True,
                    cwd=REPO_ROOT, env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, timeout=120)
check("without the driver, the server and the project package still import",
      _p.returncode == 0, f"-> {_p.stderr[-400:]}")
check("  ...and asking for it names the extra to install",
      "pip install 'codecalc[projects]'" in _p.stdout, f"-> {_p.stdout.strip()!r}")
check("  ...without claiming that codecalc[full] brings it",
      "[full]" not in _p.stdout, f"-> {_p.stdout.strip()!r}")

os.close(_out)
LOG.unlink()
print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else
      "\n=== A DEFAULT INSTALL OPENS NO SOCKET ===")
sys.exit(1 if FAILS else 0)
