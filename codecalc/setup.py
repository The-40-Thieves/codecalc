"""`codecalc setup`: guided onboarding to a working MCP connection.

The gap this fills: README.md documents every piece a stranger needs — which
extra to install, which JSON key their client wants, where the config file
lives, what `codecalc doctor` reports — but reading and assembling all of that
by hand is the ~30-minute version of a task that should take under 10. This
walks the same ground `codecalc doctor` already measures (backend, extras,
grammar cache, workspace) plus what doctor does not: which client is present
on THIS machine, the exact config block in THAT client's shape, and two real
canaries proving the connection would actually work — then reduces all of it
to one verdict: `ready` / `degraded` / `not-ready`.

REUSE, NOT REIMPLEMENT: the executor-backend/extras/grammar-cache/workspace
checks all come from `doctor.report()`. This module adds only what doctor does
not already know — client detection, per-client config shape, and canaries —
and renders them alongside doctor's own findings.

NON-DESTRUCTIVE BY DEFAULT, the most important property here. Without
`--write` this only prints: the config block, the exact file path, the skill
destination. Nothing on disk changes — not the client config, not a skill
file, not a grammar cache. `--write` is what turns each of those into an
action, and even then only after a backup (see `write_config`/`write_skill`),
and never by asking a caller to trust an in-place overwrite: `merge_config`
touches only the `codecalc` key under the client's own top-level key and
leaves every other key in the file exactly as it was.

Every path below is DERIVED from `Path.home()`, `os.environ`, `Path.cwd()`
and `__file__` — never a literal machine path — because this module ships in
the wheel to every install; a hardcoded path here would fail
`scripts/check_portability.py` and be wrong on every machine but the one it
was written on.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

from . import capabilities, doctor, executor, logic, optional, registry

#: Every client this command knows how to configure. Ordered to match the
#: README's own client-config table, so `--client` help text and detection
#: probe order both read the same as the docs a user already has open.
CLIENTS: tuple[str, ...] = ("claude-desktop", "claude-code", "cursor", "vscode", "zed")

#: The top-level JSON key each client expects the server entry under. Three
#: different spellings for the same concept — README.md states this table in
#: prose; this is the machine-readable copy `build_client_config` reads from,
#: so the two cannot drift the way the tool/language counts once did before
#: check_claims.py existed for them.
_CLIENT_KEY: dict[str, str] = {
    "claude-desktop": "mcpServers",
    "claude-code": "mcpServers",
    "cursor": "mcpServers",
    "vscode": "servers",
    "zed": "context_servers",
}

#: Where each client's shipped-skill destination is a KNOWN convention.
#: Claude Code and Claude Desktop both read project/user `skills/` trees;
#: Cursor, VS Code and Zed have no equivalent "drop a SKILL.md here" feature
#: as of this writing — inventing a path for those would be a guess dressed
#: up as a fact, so they are deliberately absent from this table and
#: `skill_destination` reports that honestly instead of fabricating one.
_SKILL_DEST: dict[str, str] = {
    "claude-code": "project",  # <cwd>/.claude/skills/codecalc/SKILL.md
    "claude-desktop": "user",  # <home>/.claude/skills/codecalc/SKILL.md
}


# ── client detection & config paths ─────────────────────────────────────────

def config_path(client: str, *, platform: str = sys.platform,
                home: Path | None = None, appdata: str | None = None,
                cwd: Path | None = None) -> Path:
    """Where `client`'s MCP config file lives, cross-platform.

    Mirrors README.md's own client-config section — this derives the same
    paths the docs already state rather than inventing a second source of
    truth for them. `home`/`appdata`/`cwd`/`platform` are injectable so tests
    exercise every platform branch without touching a real HOME or APPDATA.
    """
    if client not in CLIENTS:
        raise ValueError(f"unknown client {client!r}; choose one of {CLIENTS}")
    home = home if home is not None else Path.home()
    cwd = cwd if cwd is not None else Path.cwd()
    appdata = appdata if appdata is not None else os.environ.get("APPDATA", "")

    if client == "claude-desktop":
        if platform == "darwin":
            return (home / "Library" / "Application Support" / "Claude"
                    / "claude_desktop_config.json")
        if platform.startswith("win"):
            base = Path(appdata) if appdata else home / "AppData" / "Roaming"
            return base / "Claude" / "claude_desktop_config.json"
        # Linux: Anthropic ships Claude Desktop for macOS/Windows only, but
        # the unofficial Linux build follows the same ~/.config/<App>
        # convention Zed uses below — the best available default, named as
        # such rather than presented as documented upstream.
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    if client == "claude-code":
        # Project-scoped, per README ("Claude Code (.mcp.json)").
        return cwd / ".mcp.json"
    if client == "cursor":
        return cwd / ".cursor" / "mcp.json"
    if client == "vscode":
        return cwd / ".vscode" / "mcp.json"
    # client == "zed"
    if platform.startswith("win"):
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "Zed" / "settings.json"
    return home / ".config" / "zed" / "settings.json"


def _config_state(path: Path) -> str:
    """"file", "absent" or "unreadable", for one client's config path.

    Not `is_file()`: on an unreadable folder it raised before Python 3.14
    (`codecalc setup` ended in a PermissionError) and answers False from 3.14,
    which loses the difference between no config and one that cannot be seen
    (THE-2135).
    """
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return "absent"
    except OSError:
        return "unreadable"
    return "file" if stat.S_ISREG(mode) else "absent"


def detect_client(explicit: str | None = None, *, platform: str = sys.platform,
                  home: Path | None = None, appdata: str | None = None,
                  cwd: Path | None = None) -> dict:
    """Which client to configure.

    `explicit` always wins (and need not already exist on disk — a client
    setup is creating a config for the first time is the common case, not the
    exception). Otherwise every known client's config path is probed for an
    EXISTING file; exactly one match resolves it, zero or several leave
    `client: None` so the caller asks the user to pass `--client` rather than
    guess which of several installed clients they meant.

    `unreadable` lists the config paths that could not be looked at: one of
    them may belong to the client meant, so `run_setup` does not `--write` to
    an auto-detected client while there is one.
    """
    if explicit is not None:
        if explicit not in CLIENTS:
            raise ValueError(f"unknown client {explicit!r}; choose one of {CLIENTS}")
        return {
            "client": explicit,
            "path": config_path(explicit, platform=platform, home=home,
                                appdata=appdata, cwd=cwd),
            "found": [], "ambiguous": False, "unreadable": [],
        }
    paths = {c: config_path(c, platform=platform, home=home, appdata=appdata,
                            cwd=cwd)
             for c in CLIENTS}
    states = {c: _config_state(path) for c, path in paths.items()}
    found = [c for c in CLIENTS if states[c] == "file"]
    unreadable = [str(paths[c]) for c in CLIENTS if states[c] == "unreadable"]
    if len(found) == 1:
        return {
            "client": found[0],
            "path": config_path(found[0], platform=platform, home=home,
                                appdata=appdata, cwd=cwd),
            "found": found, "ambiguous": False, "unreadable": unreadable,
        }
    return {"client": None, "path": None, "found": found,
            "ambiguous": len(found) > 1, "unreadable": unreadable}


def skill_destination(client: str, *, home: Path | None = None,
                      cwd: Path | None = None) -> Path | None:
    """Where to copy `codecalc/SKILL.md` for `client`, or None when this
    client has no known skills convention (see `_SKILL_DEST`)."""
    scope = _SKILL_DEST.get(client)
    if scope is None:
        return None
    home = home if home is not None else Path.home()
    cwd = cwd if cwd is not None else Path.cwd()
    root = cwd if scope == "project" else home
    return root / ".claude" / "skills" / "codecalc" / "SKILL.md"


# ── command/args: uvx vs console script vs a source checkout ───────────────

def _is_source_checkout() -> bool:
    """True when this process is running from a codecalc git checkout.

    `pyproject.toml` and `executor/Cargo.toml` sitting beside the `codecalc/`
    package directory is a fingerprint only a checkout has — an installed
    wheel's `codecalc/` lives in `site-packages` with neither file next to
    it. Derived from `__file__`, so this is true on whichever machine is
    actually running it and never a literal path.
    """
    root = Path(__file__).resolve().parent.parent
    return (root / "pyproject.toml").is_file() and (root / "executor" / "Cargo.toml").is_file()


def resolve_command() -> dict:
    """The command/args/env a client config should launch codecalc with.

    Three cases, most-specific first:

    - `source`: running from a git checkout — `uvx` would fetch whatever is
      on PyPI, not the code in this tree, so this uses the absolute venv
      interpreter plus `-m codecalc` and points `PYTHONPATH` at the checkout,
      matching README's own "Run the server" config example.
    - `console_script`: `codecalc` already resolves on PATH (a prior `uvx
      tool install`, `pipx install`, or `pip install` into an active venv) —
      README's bare "Installed with pip install codecalc" form.
    - `uvx`: neither of the above — README's own default recommendation for
      a reader who has installed nothing yet.
    """
    if _is_source_checkout():
        root = Path(__file__).resolve().parent.parent
        return {"kind": "source", "command": sys.executable,
                "args": ["-m", "codecalc"], "env": {"PYTHONPATH": str(root)}}
    exe = registry.server_which("codecalc")
    if exe:
        return {"kind": "console_script", "command": exe, "args": [], "env": {}}
    return {"kind": "uvx", "command": "uvx", "args": ["codecalc[full]"], "env": {}}


def build_server_entry() -> dict:
    """The `{"command": ..., "args": ..., ["env": ...]}` block for the
    `codecalc` server, independent of which client's key it sits under."""
    cmd = resolve_command()
    entry: dict = {"command": cmd["command"], "args": cmd["args"]}
    if cmd["env"]:
        entry["env"] = cmd["env"]
    return entry


def build_client_config(client: str) -> dict:
    """A full config document containing ONLY the codecalc entry — what
    `--write` merges into, and what default mode prints standalone."""
    if client not in CLIENTS:
        raise ValueError(f"unknown client {client!r}; choose one of {CLIENTS}")
    return {_CLIENT_KEY[client]: {"codecalc": build_server_entry()}}


# ── --write: merge, never overwrite ─────────────────────────────────────────

def merge_config(existing: dict, client: str) -> dict:
    """`existing` with ONLY the `codecalc` entry under this client's own
    top-level key added or replaced. Every other key — other MCP servers,
    unrelated client settings — passes through byte-for-byte unchanged."""
    key = _CLIENT_KEY[client]
    merged = dict(existing)
    section = dict(merged.get(key) or {})
    section["codecalc"] = build_server_entry()
    merged[key] = section
    return merged


#: The remedy line every refusal below ends with. `codecalc setup` (without
#: `--write`) always prints the exact config block BEFORE attempting a write
#: (see `run_setup`), so a refused write is never a dead end — the block to
#: paste in by hand already went to the terminal.
_MANUAL_REMEDY = ("fix it by hand, or run `codecalc setup` (without --write) "
                  "and copy the printed config block into the file yourself")


def _validate_client_section(existing: dict, client: str) -> str | None:
    """None if `existing`'s section for `client` (its own top-level key) is
    absent or a JSON object; otherwise an error string.

    Checked BEFORE the backup is written. Without this, a config shaped like
    `{"mcpServers": [1, 2, 3]}` passes the top-level-is-a-dict check, a
    backup gets written, and `merge_config`'s `dict(merged.get(key) or {})`
    raises `TypeError` on the list — leaving an orphan `.codecalc-bak` next
    to a file that was never actually touched. Refusing here means the
    caller never gets a backup for a write that was always going to fail.
    """
    key = _CLIENT_KEY[client]
    section = existing.get(key)
    if section is None or isinstance(section, dict):
        return None
    return (f"existing config's {key!r} key is a {type(section).__name__}, "
            f"not a JSON object; refusing to write — {_MANUAL_REMEDY}")


class _UnsafePath(ValueError):
    """A target or backup path the writers refuse to use."""


def _validated_target_path(raw: Path) -> Path:
    """Resolve `raw` safely and reject NUL bytes or directory-only segments."""
    if "\x00" in str(raw):
        raise _UnsafePath("path contains NUL byte")
    resolved = raw.resolve(strict=False)
    if not resolved.name or resolved.name in (".", ".."):
        raise _UnsafePath(f"invalid target filename: {raw}")
    return resolved


def _sibling_backup_path(target: Path) -> Path:
    """Derive `<target>.codecalc-bak` strictly inside `target.parent`."""
    backup = (target.parent / f"{target.name}.codecalc-bak").resolve(strict=False)
    if backup.parent != target.parent:
        raise _UnsafePath(f"backup path escapes target directory: {backup}")
    return backup


#: What a path that cannot be read or written raises, and our own refusal of
#: one. RuntimeError is a link loop under `resolve()` before Python 3.13.
_WRITE_REFUSALS = (OSError, RuntimeError, UnicodeDecodeError, _UnsafePath)


def _replace_file(target: Path, payload: str | bytes, *, private: bool = True) -> None:
    """Put `payload` at `target` through a sibling temp file and a rename, so
    a failure part-way (a full disk) leaves `target` as it was.

    The temp file is readable by its owner only, which suits a config that may
    hold a key. `private=False` keeps the mode of the file it replaces, or uses
    the one a new file normally gets.
    """
    fd, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        binary = isinstance(payload, bytes)
        with os.fdopen(fd, "wb" if binary else "w",
                       encoding=None if binary else "utf-8") as f:
            f.write(payload)
        if not private:
            if target.exists():
                mode = stat.S_IMODE(target.stat().st_mode)
            else:
                umask = os.umask(0o077)
                os.umask(umask)
                mode = 0o666 & ~umask
            tmp_path.chmod(mode)
        tmp_path.replace(target)  # atomic on the same filesystem (POSIX + Windows)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def write_config(path: Path, client: str) -> dict:
    """`_write_config`, refusing (`ok: false`) a path it cannot read or write.

    Those raised out of `codecalc setup --write` as a traceback (THE-2135).
    The config itself is only ever replaced whole, so it is left as it was.
    """
    written: dict[str, str] = {}
    try:
        return _write_config(path, client, written)
    except _WRITE_REFUSALS as exc:
        return {"ok": False, "path": str(path), "backup": written.get("backup"),
                "error": f"cannot read or write it ({type(exc).__name__}: {exc}); "
                         f"the config was not changed — {_MANUAL_REMEDY}"}


def _write_config(path: Path, client: str, written: dict[str, str]) -> dict:
    """Write the merged config to `path`, backing up first. Refuses rather
    than corrupts on unparsable existing JSON, and writes ATOMICALLY so a
    hard interruption mid-write can never leave `path` truncated.

    Three cases:
    - `path` does not exist: create it with just the codecalc entry.
    - `path` exists, parses as JSON (or is empty), and its own client
      section (if present) is a JSON object: back it up to
      `<path>.codecalc-bak`, THEN write the merge — the backup happens
      before any byte of the real file changes.
    - `path` exists and either does NOT parse, or its top level or client
      section is not a JSON object: refuse. Writing a best-effort guess over
      a file this cannot understand is how a user's real config gets
      corrupted; reporting the problem and touching nothing — no backup, no
      write — is the only safe move (`ok: false`).

      This is also the JSONC case: VS Code's `mcp.json` and Zed's
      `settings.json` both routinely carry `//` comments and trailing
      commas, which `json.loads` rejects. codecalc does not ship a JSONC
      parser and does not strip comments — a JSONC file always lands in
      this refusal branch, unmodified, comments and all. That refusal (not
      a successful parse-and-merge) is *how* a commented file's comments
      survive: this never claims to merge into one.

    The write itself is temp-file-then-`os.replace`, not an in-place
    truncating write: the merged JSON is written to a sibling temp file in
    the SAME directory (so the replace is atomic on one filesystem) and only
    then renamed over `path`. A crash between those two steps leaves the
    temp file orphaned and `path` exactly as it was — never a half-written
    `path`, which a plain `Path.write_text` cannot promise.
    """
    target = _validated_target_path(path)
    backup: Path | None = None
    if target.is_file():
        raw = target.read_text(encoding="utf-8")
        try:
            existing = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as exc:
            return {"ok": False, "path": str(target), "backup": None,
                    "error": f"existing config is not valid JSON ({exc}); "
                             f"refusing to write — {_MANUAL_REMEDY} (this is "
                             "expected for a JSONC file with comments or "
                             "trailing commas, e.g. VS Code's mcp.json or "
                             "Zed's settings.json — codecalc never strips or "
                             "parses those, only refuses to touch them)"}
        if not isinstance(existing, dict):
            return {"ok": False, "path": str(target), "backup": None,
                    "error": "existing config's top level is not a JSON "
                             f"object; refusing to write — {_MANUAL_REMEDY}"}
        section_error = _validate_client_section(existing, client)
        if section_error is not None:
            return {"ok": False, "path": str(target), "backup": None,
                    "error": section_error}
        backup = _sibling_backup_path(target)
        _replace_file(backup, raw)  # the original may hold a key
        written["backup"] = str(backup)
    else:
        existing = {}
        target.parent.mkdir(parents=True, exist_ok=True)

    merged = merge_config(existing, client)
    payload = json.dumps(merged, indent=2) + "\n"

    _replace_file(target, payload)
    return {"ok": True, "path": str(target), "backup": str(backup) if backup else None,
            "error": None}


def write_skill(dest: Path) -> dict:
    """`_write_skill`, refusing (`ok: false`) a path it cannot read or write."""
    written: dict[str, str] = {}
    try:
        return _write_skill(dest, written)
    except _WRITE_REFUSALS as exc:
        return {"ok": False, "path": str(dest), "backup": written.get("backup"),
                "error": f"cannot read or write it ({type(exc).__name__}: {exc})"}


def _write_skill(dest: Path, written: dict[str, str]) -> dict:
    """Copy `codecalc/SKILL.md` to `dest`, backing up any file already
    there. Same care as `write_config`: never a silent overwrite."""
    target = _validated_target_path(dest)
    src = Path(__file__).resolve().parent / "SKILL.md"
    if not src.is_file():
        return {"ok": False, "path": str(target), "backup": None,
                "error": f"{src} does not exist in this install"}
    backup: Path | None = None
    if target.is_file():
        # The replacement below needs only the folder, so ask the file itself:
        # one made read-only is meant to stay as it is.
        with target.open("r+b"):
            pass
        backup = _sibling_backup_path(target)
        backup.write_bytes(target.read_bytes())
        written["backup"] = str(backup)
    target.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(target, src.read_bytes(), private=False)
    return {"ok": True, "path": str(target), "backup": str(backup) if backup else None,
            "error": None}


# ── canaries: real calls, in-process, no server spawned ────────────────────

def run_canaries() -> dict:
    """A real `execute_code` and a real `evaluate_expression`, called
    in-process against the same functions the MCP tools call — proof the
    connection would actually work, not just that the process starts.

    Deliberately calls `executor.execute_own`/`logic.evaluate_expression`
    directly rather than spawning `codecalc.server` and speaking MCP over a
    pipe to itself: this needs to know THIS process's backend/extras worked,
    which a subprocess round-trip would only re-measure indirectly and much
    more slowly.
    """
    exec_result = executor.execute_own("python3", 'print("codecalc-setup-canary")', timeout=10)
    exec_ok = bool(exec_result.get("ok")) and "codecalc-setup-canary" in (exec_result.get("stdout") or "")

    expr_result = logic.evaluate_expression("sqrt(144) + 2**10")
    expr_ok = bool(expr_result.get("ok"))

    return {
        "execute_code": {"ok": exec_ok, "result": exec_result},
        "evaluate_expression": {"ok": expr_ok, "result": expr_result},
    }


# ── verdict ──────────────────────────────────────────────────────────────

def compute_verdict(*, client: dict, canaries: dict, backend_kind: str,
                    workspace_writable: bool) -> tuple[str, list[str]]:
    """One of `ready`/`degraded`/`not-ready`, plus WHY.

    `not-ready`: something is broken enough that a connection would not work
    at all — no writable workspace, a failing canary, or no client resolved
    to configure. `degraded`: the connection works but with a known-weaker
    guarantee (the python fallback backend, no `no_net` enforcement). `ready`:
    neither.
    """
    blocking: list[str] = []
    if not workspace_writable:
        blocking.append("workspace is not writable — nothing can execute here")
    if not canaries["execute_code"]["ok"]:
        blocking.append("execute_code canary failed")
    if not canaries["evaluate_expression"]["ok"]:
        blocking.append("evaluate_expression canary failed")
    if client["client"] is None:
        if client["ambiguous"]:
            blocking.append(
                f"multiple client configs found ({', '.join(client['found'])}) — "
                "pass --client to say which one")
        else:
            blocking.append(
                f"no client config detected — pass --client=NAME "
                f"(one of {', '.join(CLIENTS)})")
    if blocking:
        return "not-ready", blocking

    weak: list[str] = []
    if backend_kind != "rust":
        weak.append("execution backend is the python fallback — no_net and "
                    "peak_memory_kb are not enforced")
    if weak:
        return "degraded", weak
    return "ready", []


# ── the command itself ──────────────────────────────────────────────────

def _safe_printer(out):
    """Return a line-printing callable that degrades unencodable glyphs cleanly."""
    def _write(*args: object) -> None:
        text = " ".join(str(x) for x in args)
        try:
            print(text, file=out)
        except UnicodeEncodeError:
            enc = getattr(out, "encoding", None) or "ascii"
            safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
            print(safe, file=out)
    return _write


def run_setup(client: str | None = None, do_write: bool = False, *,
             out=None, home: Path | None = None, cwd: Path | None = None,
             platform: str | None = None, appdata: str | None = None) -> int:
    """Print (and, with `do_write`, apply) a full onboarding walkthrough.

    `home`/`cwd`/`platform`/`appdata` are the same injectable seams
    `detect_client`/`config_path` take, threaded through so a test can run
    the WHOLE command against a temp directory tree without touching the
    real HOME or the real client configs on the machine running the suite.
    Left at their defaults (None), each falls back to the live environment —
    exactly what a person running `codecalc setup` at a shell wants.

    Returns the process exit code: 0 for `ready`/`degraded`, 1 for
    `not-ready`, 2 for a bad `--client` value — the last mirrors
    `codecalc-prefetch-grammars`' own use of 2 for "a different problem with
    a different fix", distinct from the healthy/unhealthy 0/1 `codecalc
    doctor` already uses.
    """
    out = out or sys.stdout
    p = _safe_printer(out)

    platform = platform if platform is not None else sys.platform

    # Validated FIRST, before doctor.report() or anything else runs: an
    # unknown --client is a typo, not a broken host, and should fail fast
    # with a one-line message rather than a ValueError traceback out of
    # detect_client below (review). No file is touched either way.
    if client is not None and client not in CLIENTS:
        p(f"codecalc setup: unknown client {client!r}; choose one of "
          f"{', '.join(CLIENTS)}")
        return 2

    rep = doctor.report(deep=False)

    p("codecalc setup")
    p()

    # 1. client detection
    detected = detect_client(client, platform=platform, home=home,
                             appdata=appdata, cwd=cwd)
    if detected["client"] is not None:
        origin = "explicit --client" if client else "detected"
        p(f"✓ client: {detected['client']} ({origin}) -> {detected['path']}")
        others = [c for c in CLIENTS if c != detected["client"]]
        if others:
            # NAME here is a placeholder, not a literal accepted value —
            # `--client=` takes exactly ONE of CLIENTS at a time, so
            # printing a comma-joined list after `=` would itself be an
            # unrecognized client (review).
            p(f"  other clients: re-run with --client=NAME "
              f"(NAME: {', '.join(others)})")
    elif detected["ambiguous"]:
        p(f"⚠ client: AMBIGUOUS — config files found for "
          f"{', '.join(detected['found'])}")
        p(f"  pass --client=NAME to pick one ({', '.join(CLIENTS)})")
    else:
        p("⚠ client: none detected")
        p(f"  pass --client=NAME ({', '.join(CLIENTS)}), or create the client "
          "first and re-run")
        for c in CLIENTS:
            p(f"    {c:16} "
              f"{config_path(c, platform=platform, home=home, appdata=appdata, cwd=cwd)}")

    # 2. executor backend
    backend_kind = rep["backend"]["kind"]
    if backend_kind == "rust":
        p(f"✓ executor: rust ({rep['backend']['binary']}) — full sandbox, no_net enforced")
    else:
        p("⚠ executor: python-fallback — DEGRADED: no_net and peak_memory_kb "
          "are not enforced")
        p("  build the native executor: cargo build --release --manifest-path "
          "executor/Cargo.toml && mkdir -p bin && cp "
          "executor/target/release/codecalc-exec bin/")

    # 3. extras / grammar cache
    for extra in rep["extras"]:
        if extra["installed"]:
            p(f"✓ extra: {extra['name']}")
        elif extra["name"] in optional.OPT_IN_EXTRAS:
            p(f"  extra: {extra['name']} not installed (opt-in) — {extra['remedy']}")
        else:
            p(f"⚠ extra: {extra['name']} MISSING — {extra['remedy']}")
    # Prefetching itself (the network call) is deliberately NOT triggered
    # here — see step 6 below, which runs it only after the client config
    # and skill are already on disk (GH #339, THE-1096).
    gc = rep["grammar_cache"]
    # One cached grammar is not a warm cache: a tool call downloads nothing, so
    # whatever is missing stays missing until prefetch runs (THE-2206).
    missing: list[str] = []
    if gc["extra_installed"]:
        from . import prefetch
        missing = prefetch.missing_grammars()
    incomplete = gc["extra_installed"] and (bool(missing) or not gc["cached"])
    if incomplete:
        state = ("COLD" if not gc["cached"]
                 else f"INCOMPLETE, {len(missing)} grammar(s) not downloaded")
        p(f"⚠ grammar cache: {state} — analyze_complexity uses the regex "
          "fallback for a grammar that is not downloaded")
        p("  warm it: codecalc-prefetch-grammars  (or, from source: "
          "python scripts/prefetch_grammars.py)")
    elif gc["extra_installed"]:
        p(f"✓ grammar cache: {gc['grammars']} cached at {gc['path']}")

    # 4. client config
    # A `--write` that did not write makes the verdict `not-ready`: a script
    # must not read exit 0 as "configured".
    unwritten: list[str] = []
    # Before anything is written. The canaries run a fixed program outside the policy,
    # so they cannot show this.
    try:
        capabilities.policy_from_env()
    except ValueError as exc:
        unwritten.append(f"the server does not start with this setting, so nothing was written: {exc}")
        do_write = False
    # Auto-detection that could not see every candidate may have picked the
    # wrong client, so it reports and does not write.
    guessed = do_write and client is None and bool(detected["unreadable"])
    if guessed:
        unwritten.append(
            "no client config or skill was written: could not read "
            f"{', '.join(detected['unreadable'])} — pass --client=NAME")
        do_write_client = False
    else:
        do_write_client = do_write
    if detected["client"] is not None:
        config = build_client_config(detected["client"])
        p(f"\n  MCP client config ({_CLIENT_KEY[detected['client']]}) for "
          f"{detected['path']}:")
        p(json.dumps(config, indent=2))
        if do_write_client:
            result = write_config(detected["path"], detected["client"])
            if result["ok"]:
                bak = f" (backup: {result['backup']})" if result["backup"] else " (new file)"
                p(f"✓ wrote {result['path']}{bak}")
            else:
                bak = f" (backup: {result['backup']})" if result["backup"] else ""
                p(f"✗ refused to write {result['path']}: {result['error']}{bak}")
                unwritten.append(f"the client config was not written to {result['path']}")

    # 5. skill
    skill_path = rep["skill_file"]
    p(f"\n  skill file: {skill_path or '(MISSING from this install)'}")
    if detected["client"] is not None:
        dest = skill_destination(detected["client"], home=home, cwd=cwd)
        if dest is not None:
            p(f"  destination for {detected['client']}: {dest}")
            if do_write_client and skill_path:
                result = write_skill(dest)
                if result["ok"]:
                    bak = f" (backup: {result['backup']})" if result["backup"] else " (new file)"
                    p(f"✓ copied skill to {result['path']}{bak}")
                else:
                    bak = f" (backup: {result['backup']})" if result["backup"] else ""
                    p(f"✗ could not copy skill: {result['error']}{bak}")
                    unwritten.append(f"the skill was not copied to {result['path']}")
        else:
            p(f"  {detected['client']} has no known skills-directory convention — "
              "if it supports project/custom instructions, add SKILL.md's "
              "calling rules there by hand")

    # 6. grammar prefetch — the one step above that is network-dependent and
    # can fail for reasons that have nothing to do with codecalc (a blip, a
    # firewall). Run LAST of the --write actions, after the client config and
    # skill are already safely on disk (steps 4-5): neither depends on the
    # grammar cache, so a slow or failing prefetch must never be the reason
    # `setup --write` leaves a fresh install unconfigured (GH #339, THE-1096).
    if do_write and incomplete:
        from . import prefetch
        p("\n  running codecalc-prefetch-grammars (--write)...")
        try:
            code = prefetch.main([])
        except SystemExit as exc:
            # `main([])` still parses an (empty) argv and can still exit
            # non-zero on a real prefetch failure (see prefetch.py's exit
            # codes) — that SystemExit is expected here and must not
            # propagate and kill `setup` the way the unpatched bug did.
            code = 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
        except Exception as exc:
            # Anything else prefetch might raise is advisory too: report it
            # on one line and let the existing failure branch below fire,
            # rather than letting setup's own verdict die over it.
            p(f"  ✗ prefetch raised {type(exc).__name__}: {exc}")
            code = 1
        p("  ✓ grammar cache warmed" if code == 0
          else f"  ✗ prefetch exited {code}")

    # 7. canaries
    canaries = run_canaries()
    ec = canaries["execute_code"]
    ee = canaries["evaluate_expression"]
    p(f"\n{'✓' if ec['ok'] else '✗'} canary: execute_code (python3) "
      f"{'passed' if ec['ok'] else 'FAILED — ' + str(ec['result'])}")
    p(f"{'✓' if ee['ok'] else '✗'} canary: evaluate_expression "
      f"{'passed' if ee['ok'] else 'FAILED — ' + str(ee['result'])}")

    # 8. security level
    p(f"\n  security: default rlimit sandbox is ALWAYS on "
      f"({backend_kind} backend). Strict isolation (gVisor+Docker on Linux, "
      "AppContainer on Windows) is opt-in and currently "
      f"{'available' if rep['strict_runtime']['available'] else 'UNAVAILABLE'} "
      "on this host — see `codecalc doctor` for detail.")

    # 9. tool surface — a non-breaking nudge, not a change to the default
    # (that stays CODECALC_TOOLS unset = every tool).
    #
    # The literal "CODECALC_TOOLS" below (matching server.TOOLS_ENV's own
    # value) is checked BEFORE importing server.py, deliberately: importing
    # it builds the full 53-tool MCP registry and needs the `mcp` package,
    # which is heavier than anything else this module touches (module
    # docstring: REUSE, NOT REIMPLEMENT — doctor/executor/logic only). A
    # caller who already set CODECALC_TOOLS never pays for that import.
    #
    # The import itself is further scoped to a try/except: a caller using
    # this module as a library, without codecalc.server ever having been
    # imported first (no CLI entry point; `mcp` not installed), would
    # otherwise crash `run_setup()` over a nudge. Silently skipping the tip
    # is correct here — a recommendation is not something `codecalc setup`
    # should ever fail over — whereas every OTHER finding in this function
    # (client detection, canaries, verdict) is load-bearing and does not get
    # this treatment.
    #
    # Preset MEMBERSHIP (which groups core/dev expand to) and the tool
    # COUNTS are both read from server.py's live TOOL_GROUPS/PRESETS, not
    # hardcoded, so a future change to what "core" or "dev" contains cannot
    # leave this line describing a preset that no longer matches. Which TWO
    # presets to recommend (core, dev) is still a deliberate editorial
    # choice, not something to derive.
    if not os.environ.get("CODECALC_TOOLS", "").strip():
        try:
            from . import server as server_module
            total_n = len(server_module.TOOL_GROUPS)
            core_groups = sorted(server_module.PRESETS["core"])
            dev_groups = sorted(server_module.PRESETS["dev"])
            core_n = sum(1 for g in server_module.TOOL_GROUPS.values()
                         if g in server_module.PRESETS["core"])
            dev_n = sum(1 for g in server_module.TOOL_GROUPS.values()
                        if g in server_module.PRESETS["dev"])
        except Exception:
            pass
        else:
            p(f"\n  tool surface: {total_n} tools registered by default "
              "(CODECALC_TOOLS unset). No need for sessions, package "
              "installs or code execution? Set "
              f"CODECALC_TOOLS=core ({core_n} tools: "
              f"{', '.join(core_groups)}) or "
              f"CODECALC_TOOLS=dev ({dev_n} tools: {', '.join(dev_groups)}) "
              "to cut what the client loads on connect — see README's "
              "\"Reducing the tool surface\".")

    verdict, reasons = compute_verdict(
        client=detected, canaries=canaries, backend_kind=backend_kind,
        workspace_writable=rep["workspace"]["writable"])
    if unwritten:
        reasons = unwritten + reasons
        verdict = "not-ready"
    p(f"\nverdict: {verdict.upper()}")
    for r in reasons:
        p(f"  - {r}")
    if not do_write and verdict != "not-ready":
        p("\n(nothing was written — re-run with --write to apply the config "
          "and skill changes above)")

    return 0 if verdict != "not-ready" else 1
