"""The MCPB bundle (mcpb/) matches the package it packages.

Standalone, like the other suites: a check() accumulator, sys.exit(1) on any
failure. scripts/check_version.py is the cross-file version-consistency gate
(pyproject.toml, Cargo.toml, CHANGELOG.md, README.md, the Dockerfile, and now
mcpb/manifest.json + mcpb/pyproject.toml — see that script's own docstring);
this suite is the complementary check that mcpb/manifest.json is itself a
STRUCTURALLY VALID MCPB manifest, not just a JSON file with the right version
number in it. A manifest that parses and agrees on version but is missing a
required key, or points `mcp_config` at the wrong dependency, would pass
check_version.py and still produce a broken .mcpb — this is the gate that
would catch that class of drift, since `mcpb validate` itself (the packaging
tool's own schema check) needs network access (`npx`) and is not run here.
"""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import re
import subprocess
import sys
import time
import tomllib

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import __version__
from scripts import build_mcpb

MCPB_DIR = REPO_ROOT / "mcpb"
MANIFEST_PATH = MCPB_DIR / "manifest.json"
MCPB_PYPROJECT_PATH = MCPB_DIR / "pyproject.toml"
STUB_SERVER_PATH = MCPB_DIR / "src" / "server.py"

#: Same shape as scripts/check_version.py's extractor; group 2 is a PEP 508
#: marker, if there is one.
_DEPENDENCY_PIN_RE = re.compile(r"^codecalc\[full\]==([^\s;]+)(?:\s*;\s*(.*))?$")

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


# ── manifest.json parses ─────────────────────────────────────────────────────
manifest: dict = {}
try:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    check("mcpb/manifest.json parses as JSON", True)
except (OSError, json.JSONDecodeError) as exc:
    check("mcpb/manifest.json parses as JSON", False, f"-> {exc}")

# ── required top-level keys (the ones mcpb validate would also reject on) ───
for key in ("manifest_version", "name", "version", "description", "author", "server"):
    check(f"manifest has top-level {key!r}", key in manifest, f"-> keys: {sorted(manifest)}")

server = manifest.get("server", {})
for key in ("type", "entry_point", "mcp_config"):
    check(f"manifest.server has {key!r}", key in server, f"-> server keys: {sorted(server)}")

# ── the "uv" runtime type, and the mcp_config that actually launches it ─────
# See mcpb/manifest.json's own comments for why "uv" (not the legacy "python"
# type, which expects vendored site-packages) is the right choice here: it
# lets Claude Desktop's own managed uv/Python resolve the published
# `codecalc[full]` wheel — including its bundled Rust executor binary — from
# PyPI on first launch, so nothing is vendored into the bundle.
check("server.type is 'uv'", server.get("type") == "uv", f"-> {server.get('type')!r}")
check("server.entry_point is the stub script", server.get("entry_point") == "src/server.py",
      f"-> {server.get('entry_point')!r}")
mcp_config = server.get("mcp_config", {})
check("mcp_config.command is 'uv'", mcp_config.get("command") == "uv",
      f"-> {mcp_config.get('command')!r}")
check("mcp_config.args resolves the bundle dir and the stub script",
      mcp_config.get("args") == ["run", "--directory", "${__dirname}", "src/server.py"],
      f"-> {mcp_config.get('args')!r}")

# ── the stub the manifest's entry_point actually points at exists ──────────
check("mcpb/src/server.py (the declared entry_point) exists on disk",
      STUB_SERVER_PATH.is_file(), f"-> {STUB_SERVER_PATH}")

# ── version agreement (the fast, structural half; scripts/check_version.py
# is the cross-repo gate that also covers pyproject.toml/Cargo.toml/etc.) ───
check("manifest.json version matches codecalc.__version__",
      manifest.get("version") == __version__,
      f"-> manifest={manifest.get('version')!r} codecalc={__version__!r}")

mcpb_pyproject: dict = {}
try:
    mcpb_pyproject = tomllib.loads(MCPB_PYPROJECT_PATH.read_text(encoding="utf-8"))
    check("mcpb/pyproject.toml parses as TOML", True)
except (OSError, tomllib.TOMLDecodeError) as exc:
    check("mcpb/pyproject.toml parses as TOML", False, f"-> {exc}")

deps = mcpb_pyproject.get("project", {}).get("dependencies", [])
pin_match = next((m for d in deps if (m := _DEPENDENCY_PIN_RE.match(d))), None)
check("mcpb/pyproject.toml pins the running codecalc[full] version",
      pin_match is not None and pin_match.group(1) == __version__,
      f"-> deps={deps!r}, expected version {__version__!r}")

# ── nothing excludes Windows on ARM64 any more ──────────────────────────────
# Until 0.14.0 a marker here, a guard in the stub and a note in the manifest all
# refused that platform, because cryptography had no win_arm64 wheel. They have
# to go together: the marker alone would leave codecalc uninstalled there and
# the stub failing on a bare ModuleNotFoundError. Whether the bundle really
# starts on that platform is mcpb-windows-arm64.yml's job, on a native runner.
check("mcpb/pyproject.toml's codecalc[full] pin carries no marker",
      pin_match is not None and pin_match.group(2) is None,
      f"-> marker={pin_match.group(2) if pin_match else None!r}")
check("the manifest does not say Windows on ARM64 is unsupported",
      bool(manifest) and "ARM64" not in manifest.get("long_description", ""))

# The stub, RUN with the platform patched to Windows on ARM64 and a stand-in
# `codecalc.server`, so that reaching main() is observed rather than inferred.
_WIN_ARM64_PROBE = (
    "import sys, runpy, types\n"
    "server = types.ModuleType('codecalc.server')\n"
    "server.main = lambda: print('REACHED main()')\n"
    "sys.modules['codecalc'] = types.ModuleType('codecalc')\n"
    "sys.modules['codecalc.server'] = server\n"
    "import platform\n"
    "sys.platform = 'win32'\n"
    "platform.machine = lambda: 'ARM64'\n"
    f"runpy.run_path({str(STUB_SERVER_PATH)!r}, run_name='__main__')\n"
)
_probe = subprocess.run([sys.executable, "-c", _WIN_ARM64_PROBE],
                        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
check("mcpb/src/server.py starts the server on a simulated Windows ARM64",
      _probe.returncode == 0 and _probe.stdout.strip() == "REACHED main()",
      f"-> exit_code={_probe.returncode} stdout={_probe.stdout!r} stderr={_probe.stderr!r}")

# ── user_config, if declared, is well-formed (title/description on every
# entry — an MCPB field that renders directly in Claude Desktop's install UI,
# so a missing one is a UI bug, not just an internal inconsistency) ─────────
user_config = manifest.get("user_config", {})
check("manifest declares at least one user_config field", len(user_config) > 0,
      f"-> {sorted(user_config)}")
for field_name, field in user_config.items():
    check(f"user_config.{field_name} has a 'type'", "type" in field, f"-> {field}")
    check(f"user_config.{field_name} has a 'title'", "title" in field, f"-> {field}")
    check(f"user_config.{field_name} has a 'description'", "description" in field, f"-> {field}")

# ── the manifest discloses first-launch network behaviour ──────────────────
# There is no vendored fallback: `uv run` resolves `codecalc[full]` (~120 MB)
# from PyPI on first launch, and an offline first launch fails rather than
# degrading. That is worth a user reading BEFORE they install, not just in
# this repo's own README, so it belongs in the manifest's own long_description
# (rendered on Claude Desktop's install screen).
long_description = manifest.get("long_description", "")
check("manifest.long_description discloses the first-launch network dependency",
      "network" in long_description.lower() or "pypi" in long_description.lower(),
      f"-> {long_description!r}")


# ── scripts/build_mcpb.py: retry is scoped to the network step only ────────
# The bug: build_mcpb.run() used to retry ANY subprocess.CalledProcessError
# three times with linear backoff. That was added so a transient `npx` fetch
# of the pinned mcpb CLI would not fail a release, but it also retried
# `mcpb validate`/`mcpb pack` SEMANTIC failures, so a genuinely broken
# manifest took three attempts and ~6s to report instead of failing on the
# first non-zero exit. The fix splits the helper in two: retry_run() (used
# only to warm npx's cache of the pinned CLI, the one network step) retries;
# run() (used for validate/pack, both local once the CLI is cached) does not.
#
# subprocess.run is monkeypatched with a fake so both call counts are
# directly assertable without touching the real network or shelling out to
# npx; time.sleep is monkeypatched to a no-op so the backoff (2s + 4s) does
# not actually pause this suite.
_real_subprocess_run = subprocess.run
_real_sleep = time.sleep
build_mcpb.time.sleep = lambda _seconds: None


def _fake_subprocess_run(always_fail: bool, fail_count: int = 0):
    """Fails the first `fail_count` calls (or every call, if always_fail),
    then succeeds. Returns (fake, calls) where calls['n'] is the count."""
    calls = {"n": 0}

    def fake(args, check=True):
        calls["n"] += 1
        if always_fail or calls["n"] <= fail_count:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0)

    return fake, calls


# 1. run() (the validate/pack path): a semantic failure is attempted exactly
#    once — no retry — and its CalledProcessError propagates immediately.
fake, calls = _fake_subprocess_run(always_fail=True)
build_mcpb.subprocess.run = fake
try:
    build_mcpb.run(["npx", "-y", "@anthropic-ai/mcpb@2.1.2", "validate", "mcpb"])
    check("run() raises on a validate-style failure", False, "-> no exception raised")
except subprocess.CalledProcessError:
    check("run() raises on a validate-style failure", True)
check("run() attempts a semantic failure exactly once (no retry)", calls["n"] == 1,
      f"-> attempts={calls['n']}")

# 2. retry_run() (the npx cache-warm path): a failure that never clears is
#    retried up to ATTEMPTS times, then raised.
fake, calls = _fake_subprocess_run(always_fail=True)
build_mcpb.subprocess.run = fake
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        build_mcpb.retry_run(["npx", "-y", "@anthropic-ai/mcpb@2.1.2", "--version"])
    check("retry_run() raises once retries are exhausted", False, "-> no exception raised")
except subprocess.CalledProcessError:
    check("retry_run() raises once retries are exhausted", True)
check(f"retry_run() attempts exactly ATTEMPTS ({build_mcpb.ATTEMPTS}) times",
      calls["n"] == build_mcpb.ATTEMPTS, f"-> attempts={calls['n']}")

# 3. retry_run() sanity check: a transient failure that clears before
#    ATTEMPTS is exhausted recovers instead of raising.
fake, calls = _fake_subprocess_run(always_fail=False, fail_count=build_mcpb.ATTEMPTS - 1)
build_mcpb.subprocess.run = fake
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        build_mcpb.retry_run(["npx", "-y", "@anthropic-ai/mcpb@2.1.2", "--version"])
    check("retry_run() recovers once the transient failure clears", True)
except subprocess.CalledProcessError as exc:
    check("retry_run() recovers once the transient failure clears", False, f"-> {exc}")
check("...after retrying exactly ATTEMPTS times", calls["n"] == build_mcpb.ATTEMPTS,
      f"-> attempts={calls['n']}")

build_mcpb.subprocess.run = _real_subprocess_run
build_mcpb.time.sleep = _real_sleep


print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== MCPB MANIFEST OK ===")
sys.exit(1 if FAILS else 0)
