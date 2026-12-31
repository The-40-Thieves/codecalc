"""`codecalc setup`: guided onboarding, and its non-destructive
default above everything else.

The property this file exists to prove: default mode is READ-ONLY. Every
other check here is secondary to "run it with no flags and nothing on disk
changes" — a setup command that could silently write to a stranger's real
client config on first run would be worse than no setup command at all.

Every filesystem check runs against a `tempfile.TemporaryDirectory()` used as
BOTH `home` and `cwd` (via setup.py's injectable `home=`/`cwd=` seams), never
against the real HOME of whatever machine runs this suite — a test that wrote
to a developer's actual `~/.config/Claude/...` to prove "nothing gets written"
would be exactly backwards.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import doctor, executor, parsing, prefetch, server, setup

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def _all_files(root: pathlib.Path) -> list[pathlib.Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


# ── 1. default mode writes NOTHING ──────────────────────────────────────────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    cwd = pathlib.Path(d) / "cwd"
    home.mkdir()
    cwd.mkdir()
    before = _all_files(pathlib.Path(d))
    check("a clean temp tree starts with zero files", before == [], f"-> {before}")

    buf = io.StringIO()
    code = setup.run_setup(client="claude-code", do_write=False, out=buf,
                           home=home, cwd=cwd, platform="linux")
    after = _all_files(pathlib.Path(d))
    check("default (no --write) run creates NO files on disk", after == [],
          f"-> {after}")
    check("default run still prints a config block",
          '"mcpServers"' in buf.getvalue())
    check("default run exits 0 or 1 (a real verdict, not a crash)",
          code in (0, 1), f"-> {code}")
    check("default run tells the reader nothing was written",
          "nothing was written" in buf.getvalue() or code == 1,
          "-> reminder missing and verdict was not not-ready")


# ── 2. --write MERGES into an existing config, preserving other servers ────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    cwd = pathlib.Path(d) / "cwd"
    home.mkdir()
    cwd.mkdir()

    mcp_path = cwd / ".mcp.json"
    seeded = {
        "mcpServers": {
            "other-server": {"command": "foo", "args": ["--bar"]},
        },
        "unrelatedTopLevelKey": {"nested": True},
    }
    mcp_path.write_text(json.dumps(seeded, indent=2), encoding="utf-8")

    buf = io.StringIO()
    setup.run_setup(client="claude-code", do_write=True, out=buf,
                    home=home, cwd=cwd, platform="linux")

    written = json.loads(mcp_path.read_text(encoding="utf-8"))
    check("codecalc entry was added", "codecalc" in written.get("mcpServers", {}),
          f"-> keys={list(written.get('mcpServers', {}))}")
    check("the PRE-EXISTING server entry survives byte-for-byte",
          written.get("mcpServers", {}).get("other-server") == seeded["mcpServers"]["other-server"],
          f"-> {written.get('mcpServers', {}).get('other-server')!r}")
    check("an unrelated top-level key survives untouched",
          written.get("unrelatedTopLevelKey") == seeded["unrelatedTopLevelKey"],
          f"-> {written.get('unrelatedTopLevelKey')!r}")

    backup_path = cwd / ".mcp.json.codecalc-bak"
    check("a .codecalc-bak backup of the ORIGINAL file exists", backup_path.is_file())
    if backup_path.is_file():
        backup = json.loads(backup_path.read_text(encoding="utf-8"))
        check("the backup is the pre-write content, not the merged content",
              backup == seeded, f"-> {backup}")
        check("the backup does NOT contain codecalc (that would mean it "
              "was written to before the backup was taken)",
              "codecalc" not in backup.get("mcpServers", {}))

    check("--write reports success in its output", "wrote" in buf.getvalue())


# ── 3. invalid-JSON existing config is refused, not corrupted ──────────────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    bad_path = pathlib.Path(d) / "bad.mcp.json"
    original = "{not valid json at all"
    bad_path.write_text(original, encoding="utf-8")

    result = setup.write_config(bad_path, "claude-code")
    check("write_config refuses on unparsable JSON", result["ok"] is False,
          f"-> {result}")
    check("no backup file was created for a refused write",
          not (pathlib.Path(d) / "bad.mcp.json.codecalc-bak").exists())
    check("the original file is byte-for-byte UNCHANGED",
          bad_path.read_text(encoding="utf-8") == original,
          f"-> {bad_path.read_text(encoding='utf-8')!r}")

# A JSON value that parses but is not an object (a list, a string) must also
# be refused — merging a `codecalc` key into a JSON array makes no sense and
# would otherwise raise deep inside merge_config instead of being reported.
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    list_path = pathlib.Path(d) / "list.mcp.json"
    list_path.write_text("[1, 2, 3]", encoding="utf-8")
    result = setup.write_config(list_path, "claude-code")
    check("write_config refuses a non-object top level", result["ok"] is False,
          f"-> {result}")
    check("...and leaves the file untouched",
          list_path.read_text(encoding="utf-8") == "[1, 2, 3]")

# A config that parses, and IS an object, but whose OWN client section is not
# an object (`{"mcpServers": [1, 2, 3]}`) must also be refused — and refused
# BEFORE the backup is written, or a malformed section leaves an orphan
# `.codecalc-bak` next to a file that was never actually touched (
# review, FIX 2).
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    shape_path = pathlib.Path(d) / "bad-shape.mcp.json"
    original = json.dumps({"mcpServers": [1, 2, 3]})
    shape_path.write_text(original, encoding="utf-8")

    result = setup.write_config(shape_path, "claude-code")
    check("write_config refuses a non-object CLIENT SECTION",
          result["ok"] is False, f"-> {result}")
    check("...naming the bad key in the error",
          "mcpServers" in (result["error"] or ""), f"-> {result['error']}")
    check("no backup file was created (refused before backup, not after)",
          not (pathlib.Path(d) / "bad-shape.mcp.json.codecalc-bak").exists())
    check("the original file is byte-for-byte UNCHANGED",
          shape_path.read_text(encoding="utf-8") == original,
          f"-> {shape_path.read_text(encoding='utf-8')!r}")

    # The string-section shape ({"servers": "x"}) is the same defect for a
    # different client key — checked once more so the validation is proven
    # keyed off THIS client's own section, not hardcoded to "mcpServers".
    str_path = pathlib.Path(d) / "bad-shape.vscode.json"
    str_path.write_text(json.dumps({"servers": "not an object"}), encoding="utf-8")
    result = setup.write_config(str_path, "vscode")
    check("write_config refuses a STRING client section too (vscode/'servers')",
          result["ok"] is False, f"-> {result}")
    check("no backup for the vscode case either",
          not (pathlib.Path(d) / "bad-shape.vscode.json.codecalc-bak").exists())


# ── 3c. the write is ATOMIC: temp-file-then-replace, never a truncating ────
# in-place write (review, FIX 1). Proven two ways: (a) a normal
# write leaves no stray .tmp file behind and the config is correct, and (b)
# instrumenting Path.replace shows the write actually landed in a SIBLING
# temp file in the SAME directory, with the real target still holding its
# OLD content right up until the atomic rename — the property that makes a
# crash mid-write leave either the old file or the new file, never a
# truncated one.
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    d_path = pathlib.Path(d)
    target = d_path / ".mcp.json"
    target.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}),
                      encoding="utf-8")

    real_replace = pathlib.Path.replace
    spy: dict = {}

    def _spy_replace(self, dest, _real=real_replace, _spy=spy):
        if pathlib.Path(dest) != target.resolve():
            return _real(self, dest)  # the backup goes through a rename too
        _spy["tmp_dir"] = self.parent
        _spy["dest_dir"] = pathlib.Path(dest).parent
        _spy["tmp_existed"] = self.exists()
        _spy["dest_old_content"] = pathlib.Path(dest).read_text(encoding="utf-8")
        return _real(self, dest)

    pathlib.Path.replace = _spy_replace
    try:
        result = setup.write_config(target, "claude-code")
    finally:
        pathlib.Path.replace = real_replace

    check("atomic write reports success", result["ok"] is True, f"-> {result}")
    check("the temp file lived in the SAME directory as the target "
          "(same filesystem -> os.replace is atomic)",
          spy.get("tmp_dir") == spy.get("dest_dir"),
          f"-> tmp_dir={spy.get('tmp_dir')} dest_dir={spy.get('dest_dir')}")
    check("the temp file existed as a real file before the rename",
          spy.get("tmp_existed") is True)
    check("the TARGET still held its OLD content right up until the atomic "
          "rename (proves the write went to a separate file, never in-place)",
          "other" in spy.get("dest_old_content", "")
          and "codecalc" not in spy.get("dest_old_content", ""),
          f"-> {spy.get('dest_old_content')!r}")
    check("no leftover .tmp file remains after a successful write",
          list(d_path.glob("*.tmp")) == [], f"-> {list(d_path.glob('*.tmp'))}")
    check("the target now holds the merged content",
          "codecalc" in target.read_text(encoding="utf-8")
          and "other" in target.read_text(encoding="utf-8"))


# ── 3d. an unknown --client fails CLEANLY (no traceback, no file touched) ──
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    cwd = pathlib.Path(d) / "cwd"
    home.mkdir()
    cwd.mkdir()
    before = _all_files(pathlib.Path(d))

    buf = io.StringIO()
    code = setup.run_setup(client="not-a-real-client", do_write=True, out=buf,
                           home=home, cwd=cwd, platform="linux")
    out = buf.getvalue()
    check("an unknown --client exits NON-ZERO", code != 0, f"-> exit {code}")
    check("...specifically 2 (a usage error, distinct from not-ready's 1)",
          code == 2, f"-> exit {code}")
    check("...and names the valid clients in a ONE-LINE message",
          all(c in out for c in setup.CLIENTS), f"-> {out!r}")
    check("...with no traceback reaching the caller",
          "Traceback" not in out, f"-> {out!r}")
    check("...and NOTHING was written, even with --write requested",
          _all_files(pathlib.Path(d)) == before,
          f"-> {_all_files(pathlib.Path(d))}")

# Same check at the real CLI boundary (subprocess, real stderr) — a unit
# call into run_setup proves the function; this proves argv parsing in
# server.py's dispatch doesn't reintroduce a traceback on the way in.
_cli_bad_client = subprocess.run(
    [sys.executable, "-m", "codecalc", "setup", "--client=not-a-real-client"],
    capture_output=True, text=True, cwd=REPO_ROOT,
)
check("CLI: `codecalc setup --client=bogus` exits non-zero",
      _cli_bad_client.returncode != 0, f"-> exit {_cli_bad_client.returncode}")
check("CLI: ...with no traceback on stderr",
      "Traceback" not in _cli_bad_client.stderr, f"-> {_cli_bad_client.stderr!r}")
check("CLI: ...and a one-line message naming the valid clients",
      all(c in _cli_bad_client.stdout for c in setup.CLIENTS),
      f"-> {_cli_bad_client.stdout!r}")


# ── 4. verdict is `degraded` when the backend is the python fallback ───────
_saved_rust = executor._rust
executor._rust = None
try:
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        home = pathlib.Path(d) / "home"
        cwd = pathlib.Path(d) / "cwd"
        home.mkdir()
        cwd.mkdir()
        buf = io.StringIO()
        code = setup.run_setup(client="claude-code", do_write=False, out=buf,
                               home=home, cwd=cwd, platform="linux")
        out = buf.getvalue()
        check("python-fallback backend reports DEGRADED in the verdict line",
              "verdict: DEGRADED" in out, f"-> {out.splitlines()[-4:] if out else []}")
        check("...and exits 0 (degraded still works, unlike not-ready)",
              code == 0, f"-> exit {code}")
        check("...and names the weaker guarantee",
              "no_net" in out, "-> no_net not mentioned")
finally:
    executor._rust = _saved_rust


# ── 4b. tool-surface recommendation names the real group counts AND real ───
# group membership, and is suppressed once CODECALC_TOOLS is already set.
# Counts AND the displayed membership are both read from
# server.TOOL_GROUPS/PRESETS rather than hardcoded, so this test (like
# setup.py's own line) tracks the real registry instead of a second,
# driftable copy — cross-vendor review caught an earlier version of this test
# that asserted only the counts, so a renamed/regrouped preset would have
# passed silently even though the printed group LIST had gone stale.
_saved_tools_env = os.environ.pop("CODECALC_TOOLS", None)
try:
    _core_n = sum(1 for g in server.TOOL_GROUPS.values()
                  if g in server.PRESETS["core"])
    _dev_n = sum(1 for g in server.TOOL_GROUPS.values()
                 if g in server.PRESETS["dev"])
    _core_groups = ", ".join(sorted(server.PRESETS["core"]))
    _dev_groups = ", ".join(sorted(server.PRESETS["dev"]))

    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        home = pathlib.Path(d) / "home"
        cwd = pathlib.Path(d) / "cwd"
        home.mkdir()
        cwd.mkdir()
        buf = io.StringIO()
        setup.run_setup(client="claude-code", do_write=False, out=buf,
                        home=home, cwd=cwd, platform="linux")
        out = buf.getvalue()
        check("unset CODECALC_TOOLS: setup recommends the core preset with "
              "the real tool count",
              f"CODECALC_TOOLS=core ({_core_n} tools" in out, f"-> {out}")
        check("...and the dev preset with the real tool count",
              f"CODECALC_TOOLS=dev ({_dev_n} tools" in out, f"-> {out}")
        check("...and the core preset's REAL group membership, not a "
              "hardcoded description",
              _core_groups in out, f"-> want {_core_groups!r} in {out!r}")
        check("...and the dev preset's REAL group membership",
              _dev_groups in out, f"-> want {_dev_groups!r} in {out!r}")
        check("...and points at the README section",
              "Reducing the tool surface" in out)

    os.environ["CODECALC_TOOLS"] = "core"
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        home = pathlib.Path(d) / "home"
        cwd = pathlib.Path(d) / "cwd"
        home.mkdir()
        cwd.mkdir()
        buf = io.StringIO()
        setup.run_setup(client="claude-code", do_write=False, out=buf,
                        home=home, cwd=cwd, platform="linux")
        check("CODECALC_TOOLS already set: the recommendation is not repeated",
              "tool surface:" not in buf.getvalue())
finally:
    if _saved_tools_env is None:
        os.environ.pop("CODECALC_TOOLS", None)
    else:
        os.environ["CODECALC_TOOLS"] = _saved_tools_env


# ── 4c. a broken/absent codecalc.server import must not break setup ────────
# The tip is a nudge, not core functionality: a library caller who reaches
# run_setup() without codecalc.server ever having been imported (no CLI
# entry point; `mcp` not installed) must still get a working `codecalc
# setup` — the tip silently absent, everything else unaffected. Simulated by
# swapping BOTH `sys.modules["codecalc.server"]` and the `codecalc.server`
# attribute on the package object for a broken stand-in — `from . import
# server` inside setup.py resolves via the package attribute first (already
# set by every earlier test importing the real module), so patching only
# sys.modules is not enough to make the swap take effect.
# attribute swap described above
import importlib  # local import: the package object itself, for the
import types  # local import: only this section needs it

_codecalc_pkg = importlib.import_module("codecalc")

_fake_server = types.ModuleType("codecalc.server")  # no TOOL_GROUPS/PRESETS
_saved_server_module = sys.modules["codecalc.server"]
_saved_server_attr = _codecalc_pkg.server
sys.modules["codecalc.server"] = _fake_server
_codecalc_pkg.server = _fake_server
try:
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        home = pathlib.Path(d) / "home"
        cwd = pathlib.Path(d) / "cwd"
        home.mkdir()
        cwd.mkdir()
        buf = io.StringIO()
        code = setup.run_setup(client="claude-code", do_write=False, out=buf,
                               home=home, cwd=cwd, platform="linux")
        out = buf.getvalue()
        check("a broken codecalc.server import does not crash run_setup()",
              code in (0, 1), f"-> exit {code}")
        check("...the tool-surface tip is silently absent, not a traceback",
              "tool surface" not in out and "Traceback" not in out,
              f"-> {out}")
        check("...and the rest of setup's output still completes (verdict "
              "line present)",
              "verdict:" in out, f"-> {out}")
finally:
    sys.modules["codecalc.server"] = _saved_server_module
    _codecalc_pkg.server = _saved_server_attr


# ── 5. client auto-detect + explicit --client ───────────────────────────────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    cwd = pathlib.Path(d) / "cwd"
    home.mkdir()
    cwd.mkdir()

    none_found = setup.detect_client(None, platform="linux", home=home, cwd=cwd)
    check("no client files present -> client is None, not a guess",
          none_found["client"] is None, f"-> {none_found}")
    check("...and reports zero found, not ambiguous",
          none_found["found"] == [] and none_found["ambiguous"] is False)

    explicit = setup.detect_client("zed", platform="linux", home=home, cwd=cwd)
    check("--client always wins, even with no file on disk yet",
          explicit["client"] == "zed", f"-> {explicit}")
    check("...and resolves to zed's real config path",
          explicit["path"] == home / ".config" / "zed" / "settings.json",
          f"-> {explicit['path']}")

    # Seed exactly one client's config; auto-detect must find that one.
    vscode_dir = cwd / ".vscode"
    vscode_dir.mkdir()
    (vscode_dir / "mcp.json").write_text("{}", encoding="utf-8")
    single = setup.detect_client(None, platform="linux", home=home, cwd=cwd)
    check("exactly one config present -> auto-detected",
          single["client"] == "vscode", f"-> {single}")

    # Seed a second client's config; now it must refuse to guess.
    (cwd / ".mcp.json").write_text("{}", encoding="utf-8")
    ambiguous = setup.detect_client(None, platform="linux", home=home, cwd=cwd)
    check("two configs present -> ambiguous, client stays None",
          ambiguous["client"] is None and ambiguous["ambiguous"] is True,
          f"-> {ambiguous}")
    check("...and both are named in `found`",
          set(ambiguous["found"]) == {"vscode", "claude-code"},
          f"-> {ambiguous['found']}")
    # --client still wins outright over an ambiguous auto-detect.
    forced = setup.detect_client("cursor", platform="linux", home=home, cwd=cwd)
    check("--client overrides an ambiguous auto-detect",
          forced["client"] == "cursor", f"-> {forced}")

try:
    setup.detect_client("not-a-real-client")
    check("  ...(unreachable: expected ValueError)", False)
except ValueError:
    check("  detect_client('not-a-real-client') raises ValueError", True)


# ── 6. emitted JSON is valid and has the right shape per client ────────────
_EXPECTED_KEY = {
    "claude-desktop": "mcpServers",
    "claude-code": "mcpServers",
    "cursor": "mcpServers",
    "vscode": "servers",
    "zed": "context_servers",
}
for client_name in setup.CLIENTS:
    config = setup.build_client_config(client_name)
    # Round-trips through json.dumps/loads without error == "valid JSON",
    # the same standard build_client_config itself is held to when printed.
    reparsed = json.loads(json.dumps(config))
    check(f"{client_name}: config round-trips through JSON", reparsed == config,
          f"-> {config}")
    expected_key = _EXPECTED_KEY[client_name]
    check(f"{client_name}: top-level key is '{expected_key}'",
          expected_key in config and list(config) == [expected_key],
          f"-> keys={list(config)}")
    entry = config[expected_key].get("codecalc")
    check(f"{client_name}: has a 'codecalc' entry under '{expected_key}'",
          isinstance(entry, dict), f"-> {config[expected_key]}")
    check(f"{client_name}: entry has 'command' and 'args'",
          entry is not None and "command" in entry and "args" in entry,
          f"-> {entry}")
    check(f"{client_name}: 'command' is a non-empty string",
          isinstance(entry, dict) and isinstance(entry.get("command"), str)
          and entry["command"] != "")


# ── config_path: cross-platform, derived, never a literal machine path ─────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    cwd = pathlib.Path(d) / "cwd"
    home.mkdir()
    cwd.mkdir()

    mac_path = setup.config_path("claude-desktop", platform="darwin", home=home, cwd=cwd)
    check("claude-desktop on macOS uses ~/Library/Application Support",
          "Library" in mac_path.parts and "Application Support" in mac_path.parts,
          f"-> {mac_path}")

    win_path = setup.config_path("claude-desktop", platform="win32", home=home,
                                 appdata=str(home / "AppData" / "Roaming"), cwd=cwd)
    check("claude-desktop on Windows uses %APPDATA%\\Claude",
          win_path == home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json",
          f"-> {win_path}")

    linux_path = setup.config_path("claude-desktop", platform="linux", home=home, cwd=cwd)
    check("claude-desktop on Linux falls back to ~/.config/Claude",
          linux_path == home / ".config" / "Claude" / "claude_desktop_config.json",
          f"-> {linux_path}")

    zed_path = setup.config_path("zed", platform="linux", home=home, cwd=cwd)
    check("zed uses ~/.config/zed/settings.json",
          zed_path == home / ".config" / "zed" / "settings.json", f"-> {zed_path}")

    cursor_path = setup.config_path("cursor", platform="linux", home=home, cwd=cwd)
    check("cursor is PROJECT-scoped (cwd, not home)",
          cursor_path == cwd / ".cursor" / "mcp.json", f"-> {cursor_path}")

    vscode_path = setup.config_path("vscode", platform="linux", home=home, cwd=cwd)
    check("vscode is PROJECT-scoped (cwd, not home)",
          vscode_path == cwd / ".vscode" / "mcp.json", f"-> {vscode_path}")

    try:
        setup.config_path("not-a-client")
        check("config_path rejects an unknown client", False)
    except ValueError:
        check("config_path rejects an unknown client", True)


# ── skill_destination: known conventions only, honest about the rest ───────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    cwd = pathlib.Path(d) / "cwd"
    home.mkdir()
    cwd.mkdir()

    cc_dest = setup.skill_destination("claude-code", home=home, cwd=cwd)
    check("claude-code skill destination is PROJECT-scoped",
          cc_dest == cwd / ".claude" / "skills" / "codecalc" / "SKILL.md",
          f"-> {cc_dest}")
    cd_dest = setup.skill_destination("claude-desktop", home=home, cwd=cwd)
    check("claude-desktop skill destination is USER-scoped",
          cd_dest == home / ".claude" / "skills" / "codecalc" / "SKILL.md",
          f"-> {cd_dest}")
    for client_name in ("cursor", "vscode", "zed"):
        none_dest = setup.skill_destination(client_name, home=home, cwd=cwd)
        check(f"{client_name} has NO fabricated skill destination "
              "(no known convention)", none_dest is None, f"-> {none_dest}")


# ── write_skill: same non-destructive care as write_config ─────────────────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    dest = pathlib.Path(d) / "nested" / "skills" / "codecalc" / "SKILL.md"
    result = setup.write_skill(dest)
    check("write_skill creates parent directories and the file",
          result["ok"] is True and dest.is_file(), f"-> {result}")
    check("no backup on a first write (nothing to back up)",
          result["backup"] is None)

    original_bytes = dest.read_bytes()
    dest.write_text("PRE-EXISTING CONTENT THAT MUST BE BACKED UP", encoding="utf-8")
    result2 = setup.write_skill(dest)
    check("write_skill backs up an existing destination before overwriting",
          result2["ok"] is True and result2["backup"] is not None, f"-> {result2}")
    if result2["backup"]:
        backup_bytes = pathlib.Path(result2["backup"]).read_bytes()
        check("the backup holds the OVERWRITTEN content",
              backup_bytes == b"PRE-EXISTING CONTENT THAT MUST BE BACKED UP")
        check("the destination now holds the real SKILL.md again",
              dest.read_bytes() == original_bytes)


# ── canaries and command resolution (fast, no filesystem writes needed) ────
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    buf = io.StringIO()
    os.environ["CODECALC_CAPABILITY_POLICY"] = "deny-everything"
    try:
        code = setup.run_setup(client="claude-code", do_write=True, out=buf,
                               home=pathlib.Path(d), cwd=pathlib.Path(d), platform="linux")
    finally:
        del os.environ["CODECALC_CAPABILITY_POLICY"]
    check("a policy that the server does not start with: setup says so, writes nothing and is not ready",
          code == 1 and not list(pathlib.Path(d).iterdir()) and "deny-everything" in buf.getvalue()
          and "NOT-READY" in buf.getvalue(), f"-> {code} {buf.getvalue()[-400:]}")

canaries = setup.run_canaries()
check("execute_code canary passes on this host",
      canaries["execute_code"]["ok"] is True, f"-> {canaries['execute_code']}")
check("evaluate_expression canary passes on this host",
      canaries["evaluate_expression"]["ok"] is True,
      f"-> {canaries['evaluate_expression']}")

cmd = setup.resolve_command()
check("resolve_command reports a known kind",
      cmd["kind"] in ("source", "console_script", "uvx"), f"-> {cmd['kind']}")
check("resolve_command's command is an absolute path or a bare executable name",
      isinstance(cmd["command"], str) and cmd["command"] != "")
# This suite runs from a checkout (executor/Cargo.toml exists in this repo),
# so the source branch specifically must be the one detected here.
check("running from THIS checkout is detected as a 'source' install",
      cmd["kind"] == "source", f"-> {cmd}")
check("...and PYTHONPATH points at the repo root",
      cmd["env"].get("PYTHONPATH") == str(REPO_ROOT), f"-> {cmd['env']}")


# ── compute_verdict: the three states directly ──────────────────────────────
ok_client = {"client": "claude-code", "ambiguous": False, "found": []}
ok_canaries = {"execute_code": {"ok": True}, "evaluate_expression": {"ok": True}}
verdict, reasons = setup.compute_verdict(
    client=ok_client, canaries=ok_canaries, backend_kind="rust",
    workspace_writable=True)
check("everything healthy -> READY with no reasons",
      verdict == "ready" and reasons == [], f"-> {verdict}, {reasons}")

verdict, reasons = setup.compute_verdict(
    client=ok_client, canaries=ok_canaries, backend_kind="python",
    workspace_writable=True)
check("python backend only -> DEGRADED", verdict == "degraded", f"-> {verdict}")

bad_canaries = {"execute_code": {"ok": False}, "evaluate_expression": {"ok": True}}
verdict, reasons = setup.compute_verdict(
    client=ok_client, canaries=bad_canaries, backend_kind="rust",
    workspace_writable=True)
check("a failing canary -> NOT-READY", verdict == "not-ready", f"-> {verdict}")

no_client = {"client": None, "ambiguous": False, "found": []}
verdict, reasons = setup.compute_verdict(
    client=no_client, canaries=ok_canaries, backend_kind="rust",
    workspace_writable=True)
check("no client resolved -> NOT-READY", verdict == "not-ready", f"-> {verdict}")

verdict, reasons = setup.compute_verdict(
    client=ok_client, canaries=ok_canaries, backend_kind="rust",
    workspace_writable=False)
check("unwritable workspace -> NOT-READY", verdict == "not-ready", f"-> {verdict}")


# ── prefetch.main(argv): an explicit vector, never a stale sys.argv ────────
# The bug this closes (GH #339, THE-1096): `setup --write` calls
# `prefetch.main()` in-process. `main()` used to fall back to `sys.argv[1:]`
# for its OWN argparse call — which, from inside `setup`, is `setup`'s own
# arguments (`['setup', '--write']`), not prefetch's — so argparse rejected
# them and raised `SystemExit(2)` before setup ever reached the config
# write. `main(argv)` must take an explicit vector so the two entrypoints'
# arguments can never be confused, while the console-script entry point
# (`codecalc-prefetch-grammars`, called with no argument) keeps parsing the
# real `sys.argv` exactly as before.
_grammar_calls: list[str] = []


def _stub_grammar_available(name: str) -> bool:
    """Stands in for `parsing._grammar_available` — the function `main()`'s
    per-grammar loop actually calls to warm the cache. Records that it was
    reached and reports success WITHOUT downloading anything, so this test
    proves `main(argv)` reads `argv`, not whether a real grammar fetch
    works (that is what the real prefetch does, on a real network, and is
    out of scope for a suite that must run in a temp HOME with no network)."""
    _grammar_calls.append(name)
    return True


_stub_grammar_available.cache_clear = lambda: None  # main() clears the real
                                                     # (lru_cache'd) one between
                                                     # attempts; the stub needs
                                                     # the same no-op method.

with tempfile.TemporaryDirectory(prefix="codecalc-prefetch-test-") as _pd:
    _saved_argv = sys.argv
    _saved_grammar_available = parsing._grammar_available
    _saved_cache_dir = prefetch.cache_dir
    sys.argv = ["codecalc", "setup", "--write"]
    parsing._grammar_available = _stub_grammar_available
    # Read-only in the real code (only ever printed), but pinned to a temp
    # path anyway so this test touches nothing under the real HOME even
    # indirectly.
    prefetch.cache_dir = lambda: str(pathlib.Path(_pd) / "grammar-cache")
    try:
        _raised: BaseException | None = None
        _returned = None
        try:
            _returned = prefetch.main([])
        except (Exception, SystemExit, KeyboardInterrupt) as exc:  # proving NO exception escapes, of any kind
            _raised = exc
        check("prefetch.main([]) ignores setup's sys.argv "
              "(['setup', '--write']) and does not raise",
              _raised is None, f"-> raised {_raised!r}")
        check("...and returns an int exit code",
              isinstance(_returned, int), f"-> {_returned!r}")
        check("...having actually reached the per-grammar warm step (not "
              "short-circuited before argv was even used)",
              len(_grammar_calls) > 0, f"-> {_grammar_calls}")
    finally:
        sys.argv = _saved_argv
        parsing._grammar_available = _saved_grammar_available
        prefetch.cache_dir = _saved_cache_dir

_saved_argv = sys.argv
sys.argv = ["codecalc-prefetch-grammars", "--print-cache-dir"]
_saved_stdout = sys.stdout
sys.stdout = io.StringIO()
try:
    _cache_code = prefetch.main()
    _cache_out = sys.stdout.getvalue()
finally:
    sys.stdout = _saved_stdout
    sys.argv = _saved_argv
check("prefetch.main() with no argument still parses sys.argv "
      "(the console-script entry point's behavior is unchanged) and "
      "prints the cache dir",
      _cache_code == 0 and _cache_out.strip() != "",
      f"-> code={_cache_code} out={_cache_out!r}")


# ── setup --write on a COLD cache still writes config + skill (GH #339) ────
# `doctor._grammar_cache` is the exact seam `doctor.report()` (which
# `run_setup` calls at its top) reads the grammar-cache status through, so
# forcing it "cold" here exercises the real code path rather than a
# reimplementation of it. `prefetch.main` is monkeypatched to fail WITHOUT
# touching the network — this test proves the ORDERING (config/skill land
# no matter what prefetch does), not whether a real download succeeds.
def _cold_grammar_cache() -> dict:
    return {"extra_installed": True, "cached": False, "path": "/nonexistent",
            "grammars": 0, "detail": "forced cold for test"}


def _with_cold_cache_and_failing_prefetch(prefetch_main, *, client="claude-code"):
    """Run `setup --write` against a fresh temp home/cwd with a forced-cold
    grammar cache and `prefetch.main` swapped for `prefetch_main`.

    Returns (exit_code, output, config_written, skill_written) — computed
    INSIDE the `TemporaryDirectory` block, before it is cleaned up on exit
    (a `return` of the `Path`s themselves would point at already-deleted
    files by the time the caller inspects them)."""
    saved_grammar_cache = doctor._grammar_cache
    saved_prefetch_main = prefetch.main
    doctor._grammar_cache = _cold_grammar_cache
    prefetch.main = prefetch_main
    try:
        with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
            home = pathlib.Path(d) / "home"
            cwd = pathlib.Path(d) / "cwd"
            home.mkdir()
            cwd.mkdir()
            buf = io.StringIO()
            code = setup.run_setup(client=client, do_write=True, out=buf,
                                   home=home, cwd=cwd, platform="linux")
            cfg_path = cwd / ".mcp.json"
            skill_path = cwd / ".claude" / "skills" / "codecalc" / "SKILL.md"
            config_written = (cfg_path.is_file() and "codecalc" in
                              json.loads(cfg_path.read_text(encoding="utf-8"))
                              .get("mcpServers", {}))
            skill_written = skill_path.is_file()
            return code, buf.getvalue(), config_written, skill_written
    finally:
        doctor._grammar_cache = saved_grammar_cache
        prefetch.main = saved_prefetch_main


def _raise_systemexit_2(argv=None):
    raise SystemExit(2)


_code, _out, _cfg_written, _skill_written = _with_cold_cache_and_failing_prefetch(_raise_systemexit_2)
check("cold cache + prefetch raising SystemExit(2): setup does NOT crash "
      "(exits 0 or 1, a real verdict)",
      _code in (0, 1), f"-> exit {_code}")
check("...the client config was STILL written",
      _cfg_written, f"-> {_out}")
check("...the skill was STILL copied",
      _skill_written, f"-> {_out}")
check("...the existing failure branch reports the mapped exit code",
      "✗ prefetch exited 2" in _out, f"-> {_out}")
check("...setup still reaches and prints its final verdict",
      "verdict:" in _out, f"-> {_out}")


def _raise_runtime_error(argv=None):
    raise RuntimeError("simulated network failure")


_code2, _out2, _cfg_written2, _skill_written2 = _with_cold_cache_and_failing_prefetch(_raise_runtime_error)
check("cold cache + prefetch raising a plain Exception: setup does NOT crash",
      _code2 in (0, 1), f"-> exit {_code2}")
check("...the exception is reported on one line",
      "✗ prefetch raised RuntimeError: simulated network failure" in _out2,
      f"-> {_out2}")
check("...and the existing failure branch STILL fires (mapped to exit 1)",
      "✗ prefetch exited 1" in _out2, f"-> {_out2}")
check("...the client config was STILL written",
      _cfg_written2, f"-> {_out2}")
check("...the skill was STILL copied",
      _skill_written2, f"-> {_out2}")
check("...setup still reaches and prints its final verdict",
      "verdict:" in _out2, f"-> {_out2}")


# ── a partly filled grammar cache is completed by `setup --write` (THE-2206) ──
# A tool call no longer downloads a missing grammar, so setup cannot take one
# cached grammar to mean the cache is warm.
_saved_missing = prefetch.missing_grammars


def _partly_filled_setup(missing: list[str]) -> tuple[list[int], str]:
    calls: list[int] = []
    saved_cache, saved_main = doctor._grammar_cache, prefetch.main
    doctor._grammar_cache = lambda: {"extra_installed": True, "cached": True,
                                     "path": "/nonexistent", "grammars": 3, "detail": None}
    prefetch.main = lambda argv=None: calls.append(1) or 0
    prefetch.missing_grammars = lambda: missing
    try:
        with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
            buf = io.StringIO()
            setup.run_setup(client="claude-code", do_write=True, out=buf,
                            home=pathlib.Path(d), cwd=pathlib.Path(d), platform="linux")
            return calls, buf.getvalue()
    finally:
        doctor._grammar_cache, prefetch.main = saved_cache, saved_main
        prefetch.missing_grammars = _saved_missing


_calls, _text = _partly_filled_setup(["python", "ruby"])
check("setup --write with grammars missing from a partial cache prefetches",
      _calls == [1], f"-> {_calls}")
check("...and says how many are missing",
      "2 grammar(s) not downloaded" in _text and "regex fallback" in _text, f"-> {_text}")
_calls, _text = _partly_filled_setup([])
check("setup --write with every grammar cached does not prefetch",
      _calls == [] and "grammar cache: 3 cached" in _text, f"-> {_calls} {_text}")
_, _out3, _, _ = _with_cold_cache_and_failing_prefetch(_raise_runtime_error)
check("setup's cold-cache warning no longer promises a download on first call",
      "will download" not in _out3 and "regex fallback" in _out3, f"-> {_out3}")


# ── the --client hint: named right after the detected-client line ──────────
# GH #339 observation 3: a machine with more than one client installed only
# ever heard about the one auto-detected; `--client=NAME` was in `--help`
# but not in the human-facing output. (review, finding 2: the
# earlier version of this line printed `--client=a,b,c,d` — a
# comma-joined list is not itself a value `--client=` accepts, since it
# takes exactly ONE client at a time; `--client` is a placeholder now, with
# the real names listed separately.)
with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    cwd = pathlib.Path(d) / "cwd"
    home.mkdir()
    cwd.mkdir()
    buf = io.StringIO()
    setup.run_setup(client="claude-code", do_write=False, out=buf,
                    home=home, cwd=cwd, platform="linux")
    out = buf.getvalue()
    check("detected-client output names the OTHER clients to re-run with",
          "other clients: re-run with --client=NAME" in out, f"-> {out[:400]}")
    _others_expected = [c for c in setup.CLIENTS if c != "claude-code"]
    _hint_line = next((ln for ln in out.splitlines() if "other clients:" in ln), "")
    check("...listing every other client this command supports, from the "
          "real CLIENTS table (not a hardcoded second copy)",
          all(c in _hint_line for c in _others_expected), f"-> {_hint_line!r}")
    check("...and NOT the detected client itself, in the NAME list",
          "claude-code" not in _hint_line.split("NAME:", 1)[-1], f"-> {_hint_line!r}")
    check("...printed --client=NAME, never a literal comma-joined value "
          "(which --client would reject as unknown)",
          f"--client={','.join(setup.CLIENTS)}" not in out
          and f"--client={','.join(_others_expected)}" not in out,
          f"-> {_hint_line!r}")
    # `--client=NAME` is a placeholder, but every actual name it names must
    # itself be one `--client=` accepts — proven at the real CLI boundary,
    # not just against setup.CLIENTS (which is the very table a typo in
    # both places would still agree with).
    for _name in _others_expected:
        _client_cli = subprocess.run(
            [sys.executable, "-m", "codecalc", "setup", f"--client={_name}"],
            capture_output=True, text=True, cwd=REPO_ROOT,
        )
        check(f"...--client={_name} (from the hint) is itself ACCEPTED, "
              "not the unknown-client error",
              f"unknown client {_name!r}" not in _client_cli.stdout,
              f"-> {_client_cli.stdout[:200]}")


# ── the CLI surface: `codecalc setup --help` lists it, subprocess round-trip ─
help_out = subprocess.run([sys.executable, "-m", "codecalc", "--help"],
                          capture_output=True, text=True, cwd=REPO_ROOT)
check("`codecalc --help` lists the setup subcommand",
      "setup" in help_out.stdout, f"-> {help_out.stdout[:200]}")

cli = subprocess.run(
    [sys.executable, "-m", "codecalc", "setup", "--client=zed"],
    capture_output=True, text=True, cwd=REPO_ROOT,
)
check("`codecalc setup --client=zed` runs end-to-end without a traceback",
      "Traceback" not in cli.stderr, f"-> stderr={cli.stderr[:300]}")
check("...and prints a verdict line",
      "verdict:" in cli.stdout, f"-> {cli.stdout[-200:]}")
check("...and exits 0 or 1, never a crash code",
      cli.returncode in (0, 1), f"-> exit {cli.returncode}")


# ── a folder this user cannot read is not a crash (THE-2135) ───────────────
# `codecalc setup` run from such a folder: looking for `.mcp.json` there raised
# PermissionError before Python 3.14.
if os.name == "nt":
    print("SKIP unreadable folder — needs POSIX modes")
else:
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        home = pathlib.Path(d) / "home"
        cwd = pathlib.Path(d) / "locked"
        zed = setup.config_path("zed", platform="linux", home=home, cwd=cwd)
        zed.parent.mkdir(parents=True)
        zed.write_text("{}", encoding="utf-8")
        cwd.mkdir()
        cwd.chmod(0o000)
        try:
            if os.access(cwd, os.X_OK):
                print("SKIP unreadable folder — this user (root) reads everything")
            else:
                try:
                    detected, crash = setup.detect_client(
                        platform="linux", home=home, cwd=cwd), ""
                except OSError as exc:
                    detected, crash = {}, f"{type(exc).__name__}: {exc}"
                check("detect_client survives an unreadable folder",
                      not crash, f"-> {crash}")
                check("...and still finds the config it can read",
                      detected.get("client") == "zed", f"-> {detected}")
                buf = io.StringIO()
                try:
                    code, crash = setup.run_setup(
                        do_write=False, out=buf, home=home, cwd=cwd,
                        platform="linux"), ""
                except OSError as exc:
                    code, crash = None, f"{type(exc).__name__}: {exc}"
                check("`codecalc setup` from there prints a verdict",
                      code in (0, 1) and "verdict:" in buf.getvalue(),
                      f"-> {crash or code}")
        finally:
            cwd.chmod(0o755)


# ── --write onto a path that cannot be read or written refuses (THE-2135) ───
def _setup_write(home: pathlib.Path, cwd: pathlib.Path) -> tuple[int | None, str]:
    """`setup --client=claude-code --write`; (None, the exception) on a crash."""
    buf = io.StringIO()
    real_prefetch = prefetch.main
    prefetch.main = lambda argv=None: 0
    try:
        code = setup.run_setup(client="claude-code", do_write=True, out=buf,
                               home=home, cwd=cwd, platform="linux")
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        prefetch.main = real_prefetch
    return code, buf.getvalue()


def _check_refused(label: str, home: pathlib.Path, cwd: pathlib.Path) -> None:
    code, out = _setup_write(home, cwd)
    check(f"{label}: --write refuses with a message, not a traceback",
          "refused to write" in out and "cannot read or write" in out,
          f"-> {out[-300:]}")
    check(f"{label}: ...and exits non-zero", code == 1, f"-> {code}")
    check(f"{label}: ...and the verdict says why",
          "verdict: NOT-READY" in out and "was not written" in out,
          f"-> {out[-300:]}")


with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    home.mkdir()

    cwd = pathlib.Path(d) / "is-a-directory"
    (cwd / ".mcp.json").mkdir(parents=True)
    _check_refused("config path is a directory", home, cwd)
    check("...and leaves no temp file behind", list(cwd.glob("*.tmp")) == [],
          f"-> {list(cwd.glob('*.tmp'))}")

    cwd = pathlib.Path(d) / "not-utf8"
    cwd.mkdir()
    (cwd / ".mcp.json").write_bytes(b"\xff\xfe{")
    _check_refused("config is not UTF-8", home, cwd)
    check("...and the file is untouched",
          (cwd / ".mcp.json").read_bytes() == b"\xff\xfe{")

    # The config writes, the skill cannot: `.claude` is a file.
    cwd = pathlib.Path(d) / "no-skill"
    cwd.mkdir()
    (cwd / ".claude").write_text("", encoding="utf-8")
    code, out = _setup_write(home, cwd)
    check("an unwritable skill destination is a message, not a traceback",
          code == 1 and "could not copy skill" in out, f"-> {code} {out[-300:]}")

if os.name == "nt":
    print("SKIP unreadable and read-only config — needs POSIX modes")
else:
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        home = pathlib.Path(d) / "home"
        home.mkdir()
        seeded = '{"mcpServers": {"other": {"command": "x"}}}'
        for label, locked_name, mode in (
                ("unreadable folder", "", 0o000),
                ("unreadable config", ".mcp.json", 0o000),
                ("read-only folder", "", 0o555)):
            cwd = pathlib.Path(d) / label.replace(" ", "-")
            cwd.mkdir()
            (cwd / ".mcp.json").write_text(seeded, encoding="utf-8")
            locked = cwd / locked_name if locked_name else cwd
            locked.chmod(mode)
            try:
                if os.access(locked, os.W_OK):
                    print(f"SKIP {label} — this user (root) writes everything")
                    continue
                _check_refused(label, home, cwd)
            finally:
                locked.chmod(0o755)
            check(f"{label}: ...and the config is exactly as it was",
                  (cwd / ".mcp.json").read_text(encoding="utf-8") == seeded
                  and list(cwd.glob("*.tmp")) == [])


# ── review of the --write refusals (THE-2135) ──────────────────────────────
def _call(fn, *args) -> dict:
    """The result dict, or `{"crash": ...}` when the call raised."""
    try:
        return fn(*args)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"crash": f"{type(exc).__name__}: {exc}"}


def _full_disk(*targets: pathlib.Path):
    """Writes to `targets` stop halfway and renames onto them fail, as on a
    full disk. Returns the undo."""
    real_write, real_replace = pathlib.Path.write_bytes, pathlib.Path.replace
    wanted = {t.resolve() for t in targets}

    def _write(self, data):
        if self.resolve() in wanted:
            real_write(self, data[: len(data) // 2])
            raise OSError(28, "No space left on device")
        return real_write(self, data)

    def _replace(self, dest):
        if pathlib.Path(dest).resolve() in wanted:
            raise OSError(28, "No space left on device")
        return real_replace(self, dest)

    pathlib.Path.write_bytes, pathlib.Path.replace = _write, _replace

    def _undo() -> None:
        pathlib.Path.write_bytes, pathlib.Path.replace = real_write, real_replace

    return _undo


_SEEDED = '{"mcpServers": {"other": {"command": "x"}}}'

with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
    home = pathlib.Path(d) / "home"
    home.mkdir()

    # A backup name that is a link out of the folder: our own refusal.
    if os.name != "nt":
        cwd = pathlib.Path(d) / "escaping-backup"
        skill = cwd / "skills" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("mine", encoding="utf-8")
        (cwd / ".mcp.json").write_text(_SEEDED, encoding="utf-8")
        for target in (cwd / ".mcp.json", skill):
            target.with_name(target.name + ".codecalc-bak").symlink_to(home / "elsewhere")
        for label, result in (
                ("config", _call(setup.write_config, cwd / ".mcp.json", "claude-code")),
                ("skill", _call(setup.write_skill, skill))):
            check(f"a {label} backup link leaving the folder is `ok: false`",
                  result.get("ok") is False and "escapes" in result.get("error", ""),
                  f"-> {result}")
        code, out = _setup_write(home, cwd)
        check("...and `setup --write` exits 1 without a traceback", code == 1,
              f"-> {code} {out[-200:]}")
        check("...and nothing outside was written", not (home / "elsewhere").exists())
    result = _call(setup.write_config, pathlib.Path(d) / "a\x00b", "claude-code")
    check("a NUL byte in the path is `ok: false`",
          result.get("ok") is False, f"-> {result}")

    # The disk fills after the backup was taken.
    cwd = pathlib.Path(d) / "full"
    skill = cwd / ".claude" / "skills" / "codecalc" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("mine", encoding="utf-8")
    (cwd / ".mcp.json").write_text(_SEEDED, encoding="utf-8")
    undo = _full_disk(cwd / ".mcp.json", skill)
    try:
        config_result = _call(setup.write_config, cwd / ".mcp.json", "claude-code")
        skill_result = _call(setup.write_skill, skill)
        code, out = _setup_write(home, cwd)
    finally:
        undo()
    for label, result, target, before in (
            ("config", config_result, cwd / ".mcp.json", _SEEDED),
            ("skill", skill_result, skill, "mine")):
        backup = target.with_name(target.name + ".codecalc-bak").resolve()
        check(f"full disk: the {label} is left whole",
              target.read_text(encoding="utf-8") == before,
              f"-> {target.read_text(encoding='utf-8')[:60]!r}")
        check(f"full disk: the {label} result names the backup already written",
              result.get("ok") is False and result.get("backup") == str(backup),
              f"-> {result}")
        check(f"full disk: ...and `setup --write` prints it for the {label}",
              f"(backup: {backup})" in out, f"-> {out[-400:]}")
    check("full disk: no temp file is left", not list(cwd.rglob("*.tmp")),
          f"-> {list(cwd.rglob('*.tmp'))}")

    # A degraded host keeps its reasons when a write is refused.
    cwd = pathlib.Path(d) / "degraded"
    (cwd / ".mcp.json").mkdir(parents=True)
    real_rust = executor._rust
    executor._rust = None
    try:
        code, out = _setup_write(home, cwd)
    finally:
        executor._rust = real_rust
    reasons = out.split("verdict:")[-1]
    check("a refused write on a degraded host keeps both reasons",
          "was not written" in reasons and "python fallback" in reasons,
          f"-> {reasons}")

# A config that cannot be looked at may be the client the person meant.
if os.name == "nt":
    print("SKIP unreadable candidate — needs POSIX links")
else:
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        home = pathlib.Path(d) / "home"
        cwd = pathlib.Path(d) / "cwd"
        cwd.mkdir(parents=True)
        zed = setup.config_path("zed", platform="linux", home=home, cwd=cwd)
        zed.parent.mkdir(parents=True)
        zed.write_text("{}", encoding="utf-8")
        hidden = cwd / ".mcp.json"
        hidden.symlink_to(".mcp.json")  # a link loop: unreadable even to root

        real_prefetch = prefetch.main
        prefetch.main = lambda argv=None: 0
        try:
            outputs = {}
            for do_write in (False, True):
                buf = io.StringIO()
                code = setup.run_setup(do_write=do_write, out=buf, home=home,
                                       cwd=cwd, platform="linux")
                outputs[do_write] = (code, buf.getvalue())
        finally:
            prefetch.main = real_prefetch
        code, out = outputs[False]
        check("dry run still reports the client it can read",
              "client: zed (detected)" in out, f"-> {out[:300]}")
        code, out = outputs[True]
        check("--write without --client refuses when a candidate is unreadable",
              code == 1 and zed.read_text(encoding="utf-8") == "{}",
              f"-> {code} {zed.read_text(encoding='utf-8')[:60]!r}")
        check("...writes no skill either", not (home / ".claude").exists())
        check("...names the path and asks for --client",
              str(hidden) in out.split("verdict:")[-1]
              and "--client" in out.split("verdict:")[-1], f"-> {out[-300:]}")
        code, out = _setup_write(home, cwd.parent / "other")
        check("...and an explicit --client still writes", "✓ wrote" in out,
              f"-> {out[-300:]}")


# The config may hold a key: neither it nor its backup is readable by others.
if os.name != "nt":
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        config = pathlib.Path(d) / ".mcp.json"
        config.write_text(_SEEDED, encoding="utf-8")
        config.chmod(0o600)
        for label in ("a new", "a readable older"):
            result = setup.write_config(config, "claude-code")
            backup = pathlib.Path(result["backup"])
            check(f"{label} config backup is readable by its owner only",
                  backup.stat().st_mode & 0o777 == 0o600
                  and config.stat().st_mode & 0o777 == 0o600,
                  f"-> {oct(backup.stat().st_mode)} {oct(config.stat().st_mode)}")
            backup.chmod(0o644)

# The skill holds no secret: it keeps the mode a plain write would give it.
if os.name != "nt":
    with tempfile.TemporaryDirectory(prefix="codecalc-setup-test-") as d:
        umask = os.umask(0o022)
        try:
            dest = pathlib.Path(d) / "skills" / "SKILL.md"
            setup.write_skill(dest)
            fresh = dest.stat().st_mode & 0o777
            dest.chmod(0o664)
            setup.write_skill(dest)
            replaced = dest.stat().st_mode & 0o777
            dest.write_text("mine", encoding="utf-8")
            dest.chmod(0o444)
            refused = None if os.access(dest, os.W_OK) else setup.write_skill(dest)
        finally:
            os.umask(umask)
        if refused is None:
            print("SKIP read-only skill file — this user (root) writes everything")
        else:
            check("a read-only skill file is refused and left alone",
                  refused["ok"] is False and dest.read_text(encoding="utf-8") == "mine", refused)
        check("a copied skill file is readable like any new file, and keeps its mode",
              (fresh, replaced) == (0o644, 0o664), f"-> {fresh:o} {replaced:o}")


print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== SETUP IS NON-DESTRUCTIVE AND CORRECT ===")
for f in FAILS:
    print(f"  {f}")
sys.exit(1 if FAILS else 0)
