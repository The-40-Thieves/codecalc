"""The published contract is valid, and the product satisfies it.

`scripts/check_contract.py` answers "does the published schema match the module
that generates it". That check is structural and stdlib-only, because gates in
this repo run on a bare checkout. It cannot answer the two questions that need
dependencies and a running product:

  1. Is `docs/contract/result-v1.schema.json` a VALID JSON Schema 2020-12
     document? A generated file can match its generator perfectly and still be
     a schema no validator will load.

  2. Do real results actually validate against it? A schema is a claim about
     the product. Nothing so far has run the product and checked the claim.

POSITIVE AND NEGATIVE CONTROLS, BOTH.
A validator that accepts everything passes every assertion below while proving
nothing, which is this repository's most-repeated defect: an instrument that
reports its own inability to measure as a result. So `check_rejects` runs first
and asserts the validator REJECTS a deliberately malformed result. If that
control fails, every acceptance below is vacuous and the suite says so rather
than printing a column of PASS.

WHY jsonschema IS FAIR GAME HERE AND NOT IN THE GATE
`jsonschema` arrives as a transitive dependency of `mcp`, so it is present
wherever codecalc's dependencies are installed and absent on a bare checkout.
That is exactly the line between this file and `scripts/check_contract.py`, and
the split is deliberate rather than a workaround.
"""

from __future__ import annotations

import asyncio
import copy
import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import run_state_dir
from _mcp_client import data, over_stdio
from jsonschema import Draft202012Validator

from codecalc import contract, errors, executor, solver_process

FAILS: list[str] = []

SCHEMA_PATH = REPO_ROOT / "docs" / "contract" / "result-v1.schema.json"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


# ── the schema loads at all ────────────────────────────────────────────────
check("the published schema file exists", SCHEMA_PATH.exists(),
      f"-> {SCHEMA_PATH.relative_to(REPO_ROOT)}")

published = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

try:
    Draft202012Validator.check_schema(published)
    _schema_valid, _why = True, ""
except Exception as exc:  # a malformed schema is the failure this catches
    _schema_valid, _why = False, f"-> {type(exc).__name__}: {exc}"
check("the published schema is a valid JSON Schema 2020-12 document",
      _schema_valid, _why)

# Compared with the two identifier keys removed. `$schema` and `$id` are
# injected by scripts/check_contract.py rather than living in the package —
# tests/test_offline.py bans public URL literals from codecalc/, and holding
# them here would be the first exception to the ban that keeps this package
# free of an LLM client and a docs fetch. Their VALUES are gated by the byte
# comparison in check_contract.py; what this asserts is that every other field
# in the published document still comes from the module.
_published_body = {k: v for k, v in published.items() if k not in ("$schema", "$id")}
check("the published file matches what contract.py builds right now",
      _published_body == contract.build_schema(),
      "-> run `python scripts/check_contract.py --write`")
check("the published file carries both identifier keys",
      published.get("$schema") and published.get("$id"),
      f"-> $schema={bool(published.get('$schema'))} $id={bool(published.get('$id'))}")

validator = Draft202012Validator(published)


def errors_for(result: dict) -> list[str]:
    return [f"{list(e.path)}: {e.message}" for e in validator.iter_errors(result)]


def check_stamped(label: str, result: dict) -> None:
    """Both halves of the stamp invariant — every tool result is supposed to
    carry BOTH `ok` and `contract_version`, but this file used to gate only
    the second: five call sites checked `carries contract_version` and none
    checked `ok`, which is exactly the gap `translation.aggregate()` had
    (see `codecalc/translation.py`) — a result missing `ok` entirely could
    still pass every one of those checks. Schema validation (`errors_for`)
    now catches this too, since `ok` is back in the top-level `required`
    list, but this is a DIRECT assertion independent of the schema: it
    catches a result missing `ok` even if the schema itself were wrong.
    """
    check(f"{label} carries ok", isinstance(result, dict) and "ok" in result,
          f"-> {result.get('ok') if isinstance(result, dict) else type(result).__name__}")
    check(f"{label} carries contract_version",
          isinstance(result, dict)
          and result.get("contract_version") == contract.CONTRACT_VERSION,
          f"-> {result.get('contract_version') if isinstance(result, dict) else type(result).__name__}")


# ── THE CONTROL. Everything below is vacuous if this fails ─────────────────
# A result with a verdict outside the enum and a missing required field. If the
# validator accepts this, it accepts anything, and every PASS after it means
# only that the validator ran.
_bogus = {
    "ok": True, "contract_version": "1.0.0", "language": "python3",
    "phase": "run", "backend": "rust", "platform": "linux",
    "stdout": "", "stderr": "", "exit_code": 0, "timed_out": False,
    "verdict": "DEFINITELY_NOT_A_VERDICT",
    "output_truncated": False, "output_error": None,
    "duration_ms": 1, "compile_ms": 0, "total_ms": 1, "cpu_ms": 1,
    # A placeholder, not a real path. Written without a /tmp prefix on purpose:
    # ruff's S108 flags a hardcoded temp path even inside a fixture, and this
    # field's value is irrelevant to what the control asserts.
    "peak_memory_kb": 1, "unenforced": [], "workdir": "(placeholder)",
}
_control_rejected = bool(errors_for(_bogus))
check("CONTROL: the validator REJECTS an invalid verdict",
      _control_rejected,
      "-> accepted it; every assertion below is vacuous" if not _control_rejected else "")

_bogus_missing = {"ok": True, "contract_version": "1.0.0", "verdict": "OK"}
check("CONTROL: the validator REJECTS an envelope missing required fields",
      bool(errors_for(_bogus_missing)))

_bogus_version = {"ok": False, "error": "x", "contract_version": "one point oh"}
check("CONTROL: the validator REJECTS a malformed contract_version",
      bool(errors_for(_bogus_version)))


# ── every execution status the product can produce ─────────────────────────
_truncating = 'print("x" * 200000)'

STATUS_CASES = [
    ("OK   success",
     lambda: executor.execute("python3", 'print("42")'), "OK"),
    ("RTE  program exited non-zero",
     lambda: executor.execute("python3", "import sys; sys.exit(3)"), "RTE"),
    ("TLE  wall-clock timeout",
     lambda: executor.execute("python3", "import time; time.sleep(5)", timeout=1), "TLE"),
    ("OLE  output over the cap",
     lambda: executor.execute("python3", _truncating, max_output_kb=1), "OLE"),
]

for _label, _call, _want_verdict in STATUS_CASES:
    _r = _call()
    _errs = errors_for(_r)
    check(f"{_label} validates against the published schema", not _errs,
          f"-> {_errs[:2]}")
    check(f"{_label} is classified {_want_verdict}",
          _r.get("verdict") == _want_verdict, f"-> {_r.get('verdict')}")
    check_stamped(_label, _r)

# the rejected shape: no verdict, because nothing ran
_rejected = executor.execute("nosuchlang", "x")
check("a rejected request validates against the published schema",
      not errors_for(_rejected), f"-> {errors_for(_rejected)[:2]}")
check("a rejected request carries NO verdict",
      "verdict" not in _rejected, f"-> {_rejected.get('verdict')}")
check_stamped("a rejected request", _rejected)

# BOTH backends, because the contract's whole claim is that they agree. The
# fallback is forced the same way scripts/check_parity.py forces it.
_saved = executor._rust
executor._rust = None
try:
    _fb = executor.execute("python3", 'print("42")')
finally:
    executor._rust = _saved
check("the pure-Python fallback validates against the same schema",
      not errors_for(_fb), f"-> {errors_for(_fb)[:2]}")
check("the fallback identifies itself as backend=python",
      _fb.get("backend") == "python", f"-> {_fb.get('backend')}")

# TYPE parity, which the key-set diff structurally cannot see.
#
# scripts/check_parity.py runs both backends and compares `set(result)`. That
# catches a missing field and is blind to a field whose TYPE differs, which is
# how this was found: the fallback returns peak_memory_kb=None while the native
# executor returns an int, both backends carrying the key, key sets identical,
# gate green. A caller doing arithmetic on it crashes on one backend only.
#
# The divergence is legitimate and is now IN the contract (null means "not
# measured", and `unenforced` says why) rather than being smoothed away. What
# this asserts is that any such divergence is one the published schema already
# permits, so it cannot be introduced silently again.
_saved2 = executor._rust
_pairs = []
for _label2, _kw in [
    ("success", {"language": "python3", "code": 'print("42")'}),
    ("failure", {"language": "python3", "code": "import sys; sys.exit(3)"}),
    ("timeout", {"language": "python3", "code": "import time; time.sleep(5)", "timeout": 1}),
]:
    _rust_r = executor.execute(**_kw)
    executor._rust = None
    try:
        _py_r = executor.execute(**_kw)
    finally:
        executor._rust = _saved2
    _pairs.append((_label2, _rust_r, _py_r))

for _label2, _rust_r, _py_r in _pairs:
    check(f"both backends' {_label2} results validate",
          not errors_for(_rust_r) and not errors_for(_py_r),
          f"-> rust={errors_for(_rust_r)[:1]} python={errors_for(_py_r)[:1]}")
    _mismatch = {k: (type(_rust_r[k]).__name__, type(_py_r[k]).__name__)
                 for k in set(_rust_r) & set(_py_r)
                 if type(_rust_r[k]) is not type(_py_r[k])}
    # Not "there must be none" — peak_memory_kb legitimately differs. The claim
    # is that every difference is one the schema already declares, which the
    # validation above proves, and that the set has not GROWN unnoticed.
    check(f"{_label2}: every type divergence is a declared one",
          set(_mismatch) <= {"peak_memory_kb", "exit_code"},
          f"-> {_mismatch}")

# The asymmetry the docs promise: MLE is native-only. Asserted against the
# fallback's own classifier rather than against prose about it.
check("the fallback cannot emit a native-only verdict",
      all(v not in {executor._fallback_verdict(rc, to, tr)
                    for rc in (0, 1, -9) for to in (True, False) for tr in (True, False)}
          for v in contract.NATIVE_ONLY_VERDICTS),
      f"-> native-only is {list(contract.NATIVE_ONLY_VERDICTS)}")


# ── the byte counts behind output_truncated ───────────────────────────────
#
# `output_truncated` is a boolean, so "printed 9 KiB" and "printed 4 MB" were
# the same answer and there was no way to size a retry. These assert the count
# is the ORIGINAL size, on both backends, which is the whole claim — and the
# reason it could not simply be len(stdout): both backends deliberately stop
# buffering at the cap, so the received string can never answer it.
_BIG = 'print("x" * 200000)'
#: 200000 characters plus the line terminator the CHILD writes, which is two
#: bytes on Windows and one everywhere else. Hardcoding 200001 failed on both
#: Windows runners with `200002 (program wrote 200001)` — a Linux assumption in
#: a test, not a defect in the code, which is what every previous first-time
#: Windows gating in this repo has turned up.
_EOL_BYTES = 2 if sys.platform.startswith("win") else 1
_EXPECTED_BYTES = 200000 + _EOL_BYTES

_saved4 = executor._rust
_rust_trunc = executor.execute("python3", _BIG, max_output_kb=1)
executor._rust = None
try:
    _py_trunc = executor.execute("python3", _BIG, max_output_kb=1)
    _py_quiet = executor.execute("python3", "pass")
finally:
    executor._rust = _saved4
_rust_quiet = executor.execute("python3", "pass")

for _label4, _r4 in (("rust", _rust_trunc), ("python", _py_trunc)):
    check(f"{_label4}: truncated output is flagged", _r4.get("output_truncated") is True)
    # A LOWER BOUND, not the original size. The two backends enforce the cap
    # differently — the fallback kills the process the moment its drain crosses
    # it, the native executor lets it run on under a file-size ceiling — so the
    # only claim that holds for both is "at least this much, and more than we
    # gave you".
    #
    # The first version of this asserted both backends reported exactly 200001.
    # That passed because `print` emits everything in one burst; a program
    # writing the same total slowly measured 204800 on native and 65536 on the
    # fallback. The assertion was not wrong about this program, it was wrong
    # about what the field means, and it would have failed as a flake later.
    check(f"{_label4}: stdout_bytes exceeds what was delivered",
          (_r4.get("stdout_bytes") or 0) > len(_r4.get("stdout") or ""),
          f"-> {_r4.get('stdout_bytes')} vs len(stdout)={len(_r4.get('stdout') or '')}")
    check(f"{_label4}: stdout_bytes is a plausible lower bound",
          0 < (_r4.get("stdout_bytes") or 0) <= _EXPECTED_BYTES,
          f"-> {_r4.get('stdout_bytes')} (program wrote {_EXPECTED_BYTES})")

# Where the backends MUST agree: an untruncated run. Then the count is exact and
# nothing about enforcement differs, so a divergence here would be a real defect
# rather than the documented consequence of two cap strategies.
_rust_small = executor.execute("python3", 'print("x" * 100)')
_saved5 = executor._rust
executor._rust = None
try:
    _py_small = executor.execute("python3", 'print("x" * 100)')
finally:
    executor._rust = _saved5
check("untruncated: both backends report the SAME exact size",
      _rust_small.get("stdout_bytes") == _py_small.get("stdout_bytes") == 100 + _EOL_BYTES,
      f"-> rust={_rust_small.get('stdout_bytes')} python={_py_small.get('stdout_bytes')} "
      f"(expected {100 + _EOL_BYTES} with a {_EOL_BYTES}-byte terminator)")
check("untruncated: the count equals the delivered length",
      _rust_small.get("stdout_bytes") == len(_rust_small.get("stdout") or ""),
      f"-> {_rust_small.get('stdout_bytes')} vs {len(_rust_small.get('stdout') or '')}")

# 0 is a real measurement and must not be confused with "not measured". A
# program that prints nothing is the case that would have been papered over if
# the absent value had been spelled 0 rather than null.
for _label4, _r4 in (("rust", _rust_quiet), ("python", _py_quiet)):
    check(f"{_label4}: a silent program reports 0, not null",
          _r4.get("stdout_bytes") == 0, f"-> {_r4.get('stdout_bytes')!r}")

# The counts describe the PROGRAM's output, not the field beside them. On a
# timeout `stderr` carries codecalc's own kill message while the child wrote
# nothing, and conflating the two would make the count meaningless.
_tle = executor.execute("python3", "import time; time.sleep(5)", timeout=1)
check("a timeout's stderr_bytes counts the CHILD, not our kill message",
      _tle.get("stderr_bytes") == 0 and len(_tle.get("stderr") or "") > 0,
      f"-> stderr_bytes={_tle.get('stderr_bytes')} len(stderr)={len(_tle.get('stderr') or '')}")


# ── every error category, not just the ones that are easy to reach ─────────
# The criterion is "contract tests cover every status and error category". A
# loop over the four codes that happen to be reachable from a tool call would
# satisfy the sentence and not the intent, so this iterates ALL_CODES and fails
# on any that the schema will not accept.
_uncovered = []
for _code in sorted(errors.ALL_CODES):
    _res = contract.stamp(errors.error_result(_code, f"synthetic {_code} for contract coverage"))
    _errs = errors_for(_res)
    if _errs:
        _uncovered.append((_code, _errs[0]))
    check(f"error category {_code!r} validates", not _errs, f"-> {_errs[:1]}")
    check(f"error category {_code!r} carries an actionable remedy",
          bool(_res.get("remedy")))

check("every code in the taxonomy is covered by this suite",
      not _uncovered and len(errors.ALL_CODES) >= 8,
      f"-> {len(errors.ALL_CODES)} codes, uncovered={_uncovered}")

# An unknown code must degrade rather than escape into a published result: the
# schema's enum is closed, so a code that bypassed error_result's validation
# would produce a result the schema rejects. Both halves asserted.
_degraded = contract.stamp(errors.error_result("not_a_real_code", "x"))
check("an unknown code degrades to internal", _degraded["code"] == errors.INTERNAL,
      f"-> {_degraded['code']}")
check("...and the degraded result still validates", not errors_for(_degraded))


# ── the provenance distinction survives the guard boundary ────────────────
# Regression floor for the defect this slice fixed: guarded_call rebuilt a bare
# {ok, error} and DISCARDED the code chosen at the raise site, after which
# ensure_code re-derived one from the message and marked it code_inferred.
# Measured before the fix: 1 of 6 codes came back wrong (FileNotFoundError ->
# internal instead of runtime_unavailable), and 6 of 6 were mislabelled.
from codecalc import guarded

_PROVENANCE_CASES = {
    errors.VALIDATION: ValueError("x must be a positive integer"),
    errors.TIMEOUT: TimeoutError("solver deadline"),
    errors.RESOURCE_EXHAUSTED: MemoryError("out of memory"),
    errors.PERMISSION_DENIED: PermissionError("path escapes the jail"),
    errors.RUNTIME_UNAVAILABLE: FileNotFoundError("ghc"),
    errors.INTERNAL: OSError("ioctl failed on the pty"),
}
for _want, _exc in _PROVENANCE_CASES.items():
    def _raise(_e=_exc):
        raise _e

    _got = errors.ensure_code(dict(guarded.guarded_call(_raise)))
    check(f"raise-site {_want!r} survives guarded_call",
          _got.get("code") == _want, f"-> {_got.get('code')}")
    check(f"...and is NOT relabelled as inferred ({_want})",
          _got.get("code_inferred") is None, f"-> {_got.get('code_inferred')}")

# The OOM path answers with a constant built at import time; it must carry the
# code, or the one failure we are most certain about arrives codeless.
check("the pre-built OOM payload carries resource_exhausted",
      json.loads(guarded._OOM_PAYLOAD).get("code") == errors.RESOURCE_EXHAUSTED,
      f"-> {json.loads(guarded._OOM_PAYLOAD).get('code')}")


# ── EVERY execution surface, not just executor.execute ────────────────────
#
# This block exists because the first version of this suite did not have it,
# and a cross-vendor review found three surfaces returning results that the
# published schema rejected — while every check above passed.
#
#   compact_result       rebuilds the dict after executor.execute returns
#   native streaming     returns the executor's own JSON directly
#   session workers      never call executor.execute at all
#
# The pattern is worth naming: the suite tested the function I had reasoned
# about, and the claim was about the product. Reaching these needs the SERVER
# surface, not the executor module, which is the only reason testing the
# module felt like testing the contract.
from codecalc import server

_sid = server.session_start("python3").get("session_id")
try:
    _SURFACES = [
        ("server: full envelope",
         lambda: server.execute_code("python3", 'print("42")')),
        ("server: compact",
         lambda: server.execute_code("python3", 'print("42")', compact=True)),
        ("server: rejected",
         lambda: server.execute_code("nosuchlang", "x")),
        ("server: timeout",
         lambda: server.execute_code("python3", "import time; time.sleep(5)", timeout=1)),
        # A COMPILED language, deliberately. scripts/check_parity.py diffs the
        # two backends using python3 — interpreted — so nothing this repo
        # compares ever compiles, and the fallback's compile-failure branch
        # returned 9 keys against the native backend's 19 without any gate
        # noticing. Both compile branches are exercised here.
        ("server: rust compile failure",
         lambda: server.execute_code("c", "int main(){ bad }")),
    ]
    # Sessions need a worker process this host can actually start. Where it
    # cannot, these are appended as a SKIP with the real reason rather than as
    # failures: a runner without a usable worker cannot exercise the session
    # shape, and reporting that as a broken contract is the "skip reading as a
    # pass" mistake inverted. The dead-worker RESULT shape is still covered —
    # by the schema, which now accepts it, and by the probe below.
    _probe = server.execute_code("python3", 'print("42")', session_id=_sid) if _sid else {}
    _worker_alive = _probe.get("backend") == "session-worker" and _probe.get("ok") is True
    if _worker_alive:
        _SURFACES += [
            ("server: session worker", lambda: _probe),
            ("server: session worker, failing",
             lambda: server.execute_code("python3", "import sys; sys.exit(3)", session_id=_sid)),
        ]
    else:
        print(f"SKIP session-worker surfaces — no usable worker on this host "
              f"(session_start -> {str(_probe.get('error'))[:60]!r})")
        # The degraded result is itself a shape a caller receives, so it is
        # validated here even though the healthy path could not be.
        check("a dead session worker's result still validates",
              not errors_for(_probe) if _probe else True,
              f"-> {errors_for(_probe)[:1] if _probe else 'no session'}")
    for _label3, _call3 in _SURFACES:
        _r3 = _call3()
        _e3 = errors_for(_r3)
        check(f"{_label3} validates", not _e3, f"-> {_e3[:1]}")
        check_stamped(_label3, _r3)

    # The fallback's compile path, forced. Its own branch, because forcing the
    # fallback and compiling are two independent conditions and the bug lived
    # at their intersection.
    _saved3 = executor._rust
    executor._rust = None
    try:
        # 60s: the first gcc start on a cold hosted Windows runner can outlast
        # the 10s default, and a TLE has other keys than a compile error.
        _fb_compile = server.execute_code("c", "int main(){ bad }", timeout=60)
        _fb_compact = server.execute_code("python3", "print(1)", compact=True)
    finally:
        executor._rust = _saved3
    check("fallback COMPILE failure validates", not errors_for(_fb_compile),
          f"-> {errors_for(_fb_compile)[:1]}")
    check("fallback compile failure reports a verdict",
          _fb_compile.get("verdict") in contract.VERDICTS,
          f"-> {_fb_compile.get('verdict')}")
    check("fallback compact validates", not errors_for(_fb_compact))

    # Key-set parity on the COMPILE path, which check_parity cannot reach.
    _rust_compile = server.execute_code("c", "int main(){ bad }", timeout=60)
    check("both backends agree on the compile-failure key set",
          set(_rust_compile) == set(_fb_compile),
          f"-> rust-only={sorted(set(_rust_compile) - set(_fb_compile))} "
          f"python-only={sorted(set(_fb_compile) - set(_rust_compile))}")
finally:
    if _sid:
        server.session_stop(_sid)

# ── session_snapshot: the tenth shape, added in 1.14.0 ─────────────────────
# The same "run it for real, not just the module" reasoning as the block
# above: `session_snapshot_result` is a NEW branch, and the only way to know
# the schema accepts what the tool actually emits — for all four actions, not
# just the one most likely to be exercised by hand — is to call it.
_snap_sid = server.session_start("bash").get("session_id")
try:
    if _snap_sid:
        server.session_write_file(_snap_sid, "a.txt", "hi")
        _save = server.session_snapshot(_snap_sid, action="save", label="t")
        check("session_snapshot save validates", not errors_for(_save),
              f"-> {errors_for(_save)[:1]}")
        check_stamped("session_snapshot save", _save)

        _list = server.session_snapshot(_snap_sid, action="list")
        check("session_snapshot list validates", not errors_for(_list),
              f"-> {errors_for(_list)[:1]}")

        _restore = server.session_snapshot(
            _snap_sid, action="restore", snapshot_id=_save.get("snapshot_id"))
        check("session_snapshot restore validates", not errors_for(_restore),
              f"-> {errors_for(_restore)[:1]}")
        try:
            _delete = server.session_snapshot(
                _snap_sid, action="delete", snapshot_id=_save.get("snapshot_id"))
            check("session_snapshot delete validates", not errors_for(_delete),
                  f"-> {errors_for(_delete)[:1]}")

            # A failure (unknown action) matches `rejected`, not the new shape.
            _bad = server.session_snapshot(_snap_sid, action="bogus")
            check("session_snapshot bad action validates as rejected",
                  not errors_for(_bad), f"-> {errors_for(_bad)[:1]}")
            check("...and carries no `action` key of its own",
                  "action" not in _bad, f"-> {sorted(_bad)}")
        finally:
            if _restore.get("session_id"):
                server.session_stop(_restore["session_id"])
    else:
        print("SKIP session_snapshot surfaces — could not start a bash session")
finally:
    if _snap_sid:
        server.session_stop(_snap_sid)

# The failure path carries an allowlist, not everything-but-one. A synthetic
# outcome with a `value` proves the allowlist rather than the absence of a
# current producer that would populate it.
_real_run_guarded = guarded.run_guarded
guarded.run_guarded = lambda *a, **k: {"ok": False, "value": "LEAKED",
                                       "error": "x", "code": errors.INTERNAL}
try:
    _leak = guarded.guarded_call(lambda: None)
finally:
    guarded.run_guarded = _real_run_guarded
check("guarded_call cannot forward a stale 'value'", "value" not in _leak,
      f"-> {sorted(_leak)}")
check("...while still carrying the error contract",
      _leak.get("code") == errors.INTERNAL and _leak.get("ok") is False)


# ── MCP round-trip: the SERIALISED response, not the dict in this process ──
async def main() -> None:
    async with over_stdio() as c:
        r = await c.call_tool("execute_code", {"language": "python3",
                                               "code": 'print("42")'})
        payload = data(r)
        check("execute_code round-trips as a dict", isinstance(payload, dict),
              f"-> {type(payload).__name__}")
        if isinstance(payload, dict):
            _errs = errors_for(payload)
            check("the SERIALISED success response validates", not _errs,
                  f"-> {_errs[:2]}")
            check_stamped("the serialised response", payload)

        # A failure over the wire, because serialisation is where a null or a
        # missing key would show up differently from the in-process dict.
        r2 = await c.call_tool("execute_code", {"language": "python3",
                                               "code": "import time; time.sleep(5)",
                                               "timeout": 1})
        payload2 = data(r2)
        if isinstance(payload2, dict):
            _errs2 = errors_for(payload2)
            check("the SERIALISED timeout response validates", not _errs2,
                  f"-> {_errs2[:2]}")
            check("the serialised timeout is classified TLE",
                  payload2.get("verdict") == "TLE", f"-> {payload2.get('verdict')}")

        # A rejected request over the wire: the short shape has to survive
        # serialisation too, and it is the one the schema treats differently.
        r3 = await c.call_tool("execute_code", {"language": "nosuchlang",
                                               "code": "x"})
        payload3 = data(r3)
        if isinstance(payload3, dict):
            _errs3 = errors_for(payload3)
            check("the SERIALISED rejection validates", not _errs3,
                  f"-> {_errs3[:2]}")
            check("the serialised rejection carries a code",
                  payload3.get("code") in errors.ALL_CODES,
                  f"-> {payload3.get('code')}")


asyncio.run(main())


# ── background-run responses validate too (shapes, F2) ─────────────
# run_submit / run_inspect (while active) / run_cancel return responses that are
# stamped `contract_version` but matched NONE of the four published shapes: a
# run_submit reply is {ok, run_id, provider_id, started_at, deadline, state} —
# no verdict, no backend, no error. A stamped response the schema rejects is a
# document the product fails, which is the exact defect this suite exists to
# catch. The run lifecycle shape closes it.
import time as _time

from codecalc import providers as _providers
from codecalc import run_supervisor as _run_supervisor_mod

_run_reg = _providers.ProviderRegistry(default_provider_id="local")
_run_reg.register(_providers.LocalExecutionProvider())
_old_sup = server._run_supervisor
with run_state_dir("codecalc-contract-run-") as _run_root:
    server._run_supervisor = _run_supervisor_mod.RunSupervisor(
        _run_reg, state_dir=pathlib.Path(_run_root))
    try:
        _submitted = server.run_submit("python3", "print('bg')", timeout=10)
        check("a run_submit response validates against the published schema",
              not errors_for(_submitted), f"-> {errors_for(_submitted)[:2]}")
        check_stamped("the run_submit response", _submitted)
        _rid = _submitted.get("run_id", "")
        _terminal = None
        for _ in range(200):
            _ins = server.run_inspect(_rid)
            if _ins.get("state") in {"finished", "cleaned", "recovered"}:
                _terminal = _ins
                break
            # a non-terminal run_inspect is ALSO a published shape
            check("a non-terminal run_inspect validates", not errors_for(_ins),
                  f"-> {errors_for(_ins)[:2]}")
            _time.sleep(0.02)
        check("a terminal run_inspect validates against the published schema",
              _terminal is not None and not errors_for(_terminal),
              f"-> {errors_for(_terminal)[:2] if _terminal else 'never terminal'}")
        _cancelled = server.run_cancel(_rid)
        check("a run_cancel response validates against the published schema",
              not errors_for(_cancelled), f"-> {errors_for(_cancelled)[:2]}")
    finally:
        server._run_supervisor = _old_sup


# ── verification-tool shapes validate too (contract 1.5.0) ─────────────────
# `verify_translation`, `verify_optimization` and `compare_edge_cases` were
# always stamped `contract_version` at the same MCP tool boundary as every
# other tool, but matched NONE of the five execution shapes above — the same
# defect `run_lifecycle` closed for the background-run tools, except
# docs/contract/README.md scoped it OUT of the "exactly one branch matches"
# claim instead of closing it. These run the REAL tools against fixture
# code — not synthetic dicts — and validate the actual output.
#
# Neither tool has a `compact` mode (only `execute_code` does), so there is
# no compact variant to cover here.

# translation_verification: a pass and a mismatch carry the SAME key set —
# only `grade`/`passed`/`reason` differ in value — so both are asserted.
# `ok` is true on BOTH: translation.aggregate() sets it unconditionally
# (fixed in review — it used to set no `ok` at all), because `ok` means "the
# tool completed and produced a real answer", never the verdict, the same
# distinction verify_optimization's own {"ok": True, "accepted": False}
# early return already draws.
_t_pass = server.verify_translation("print(1)", "python3", "print(1)", "python3",
                                    test_inputs=[""])
check("a passing verify_translation validates against the published schema",
      not errors_for(_t_pass), f"-> {errors_for(_t_pass)[:2]}")
check("...and carries ok=true", _t_pass.get("ok") is True, f"-> {_t_pass.get('ok')}")
check_stamped("a passing verify_translation", _t_pass)
check("...and is graded cross_checked", _t_pass.get("grade") == "cross_checked",
      f"-> {_t_pass.get('grade')}")

_t_mismatch = server.verify_translation("print(1)", "python3", "print(2)", "python3",
                                        test_inputs=[""])
check("a mismatching verify_translation validates against the published schema",
      not errors_for(_t_mismatch), f"-> {errors_for(_t_mismatch)[:2]}")
check("...and STILL carries ok=true — ok is not the verdict",
      _t_mismatch.get("ok") is True and _t_mismatch.get("passed") is False,
      f"-> ok={_t_mismatch.get('ok')} passed={_t_mismatch.get('passed')}")
check_stamped("a mismatching verify_translation", _t_mismatch)
check("...and is graded ungraded, not a softened pass",
      _t_mismatch.get("grade") == "ungraded" and _t_mismatch.get("passed") is False,
      f"-> grade={_t_mismatch.get('grade')} passed={_t_mismatch.get('passed')}")

# edge_case_comparison: the success shape gets the new branch; the refusal
# (no snippets given) already matched `rejected` and must keep doing so.
_edge_ok = server.compare_edge_cases({"python3": "print(input())"})
check("a compare_edge_cases success validates against the published schema",
      not errors_for(_edge_ok), f"-> {errors_for(_edge_ok)[:2]}")
check_stamped("a compare_edge_cases success", _edge_ok)
_edge_err = server.compare_edge_cases({})
check("a compare_edge_cases refusal still validates as `rejected`",
      not errors_for(_edge_err) and "divergence_count" not in _edge_err,
      f"-> {errors_for(_edge_err)[:2]} keys={sorted(_edge_err)}")
check_stamped("a compare_edge_cases refusal", _edge_err)

# comparison_rows (contract 1.10.0): compare_execution's result matched none
# of the branches above — the identical gap edge_case_comparison closed for
# its sibling tool. `_c_rows`'s python3 row is a plain success; `errors.
# stamp_row`'s error/code/remedy classification for a failing row is
# exercised live, on both backends, in tests/test_platform_contract.py —
# this only has to prove the SHAPE (including an empty-snippets call, which
# has no refusal of its own here and still returns comparison_rows).
_c_rows = server.compare_execution({"python3": "print(1)"})
check("a compare_execution result validates against the published schema",
      not errors_for(_c_rows), f"-> {errors_for(_c_rows)[:2]}")
check_stamped("a compare_execution result", _c_rows)
check("...and one row cannot differ from itself, nor was its output cut",
      _c_rows.get("outputs_differ") is False and _c_rows.get("output_truncated") == 0,
      f"-> {_c_rows}")
check("...and carries no `code`/`error` on a row that ran fine",
      not ({"code", "error"} & _c_rows["results"][0].keys()),
      f"-> {_c_rows['results'][0]}")
_c_empty = server.compare_execution({})
check("compare_execution with no snippets is STILL comparison_rows (count=0), not `rejected`",
      not errors_for(_c_empty) and _c_empty.get("count") == 0,
      f"-> {errors_for(_c_empty)[:2]} keys={sorted(_c_empty)}")
check_stamped("an empty compare_execution", _c_empty)

# translation_verification: a side that could not run names why (1.26.0)
_t_unknown = server.verify_translation("print(1)", "python3", "x", "nosuchlang", test_inputs=[""])
_t_side = (_t_unknown.get("cases") or [{}])[0].get("target", {})
check("a verify_translation whose target has no such language validates",
      not errors_for(_t_unknown), f"-> {errors_for(_t_unknown)[:2]}")
check("...and that side carries the taxonomy's fields",
      _t_side.get("code") == "validation" and _t_side.get("error") and _t_side.get("remedy"),
      f"-> {_t_side}")

# loosened, and refused (1.26.0)
_t_loose = server.verify_translation("print('t7 0.1')", "python3", "print('t8 0.1000000001')", "python3",
                                     test_inputs=[""], mask=["t[0-9]"],
                                     float_tolerance={"rel": 1e-6, "why": "printing"})
check("a loosened verify_translation validates and is graded with its reasons",
      not errors_for(_t_loose) and _t_loose["grade"] == "cross_checked"
      and "t[0-9]" in _t_loose["grade_basis"] and "printing" in _t_loose["grade_basis"],
      f"-> {errors_for(_t_loose)[:2]} {_t_loose.get('grade_basis')}")
_t_gen = server.verify_translation("print(input())", "python3", "print(input())", "python3",
                                   generate_inputs=True, min_inputs=8, canary_code="print(2)")
check("a verify_translation with generated inputs and a canary validates",
      not errors_for(_t_gen) and _t_gen["canary"]["caught"] is True
      and len(_t_gen["generated_inputs"]["inputs"]) == 8, f"-> {errors_for(_t_gen)[:2]}")
for _tool, _args in ((server.verify_translation, ("print(1)", "python3", "print(1)", "python3")),
                     (server.verify_optimization, ("print(1)", "print(1)", "python3"))):
    _t_bad = _tool(*_args, mask=["("])
    check(f"a refused mask on {_tool.__name__} validates as `rejected`",
          not errors_for(_t_bad) and _t_bad["code"] == "validation", f"-> {_t_bad}")

# benchmark_result (1.26.0): each of the four ways an estimate is decided, with
# only the timing stubbed, and a refusal and a failure, which are `rejected`.
_real_measure = server.tools._measure


def _bench(times):
    def timed(language, code, sizes, *a, **k):
        return [{"n": n, "ok": True, "duration_ms": t, "all_runs_ms": [t], "stdout": "",
                 "stderr": "", "outputs_differ": None if n == sizes[1] else False,
                 "output_truncated": n == sizes[1]} for n, t in zip(sizes, times, strict=True)], None
    server.tools._measure = timed
    try:
        return server.benchmark("x", sizes=",".join(str(100 * 2 ** i) for i in range(len(times))))
    finally:
        server.tools._measure = _real_measure


for _basis, _times in (("noise-floor", [50, 50, 51]), ("curve-fit", [100, 200, 400, 800]),
                       ("ratio-median", [100, 110, 120, 140, 180, 260]),
                       ("inconclusive", [100, 200, 400])):
    _b = _bench(_times)
    check(f"a {_basis} benchmark validates against the published schema",
          _b.get("estimate_basis") == _basis and not errors_for(_b),
          f"-> {_b.get('estimate_basis')} {errors_for(_b)[:2]}")
    check_stamped(f"a {_basis} benchmark", _b)
    check("...as `benchmark_result`, which requires what it always carries",
          bool(errors_for({k: v for k, v in _b.items() if k != "runs"})))
    for _key, _wrong in (("outputs_differ", "no"), ("output_truncated", True)):
        check(f"...and which describes `{_key}`, on the result and on a size",
              _b[_key] == {"outputs_differ": None, "output_truncated": 1}[_key]
              and bool(errors_for({k: v for k, v in _b.items() if k != _key}))
              and bool(errors_for({**_b, _key: _wrong}))
              and bool(errors_for({**_b, "runs": [{**_b["runs"][0], _key: "no"}, *_b["runs"][1:]]})))
for _why, _b in (("a refused", server.benchmark("x", sizes="1,2")),
                 ("a failed", server.benchmark("raise SystemExit(3)", sizes="1,2,3"))):
    check(f"{_why} benchmark validates as `rejected`",
          _b.get("ok") is False and _b.get("code") and not errors_for(_b), f"-> {errors_for(_b)[:2]}")
check("...a failed one keeps its evidence", {"runs", "detail"} <= _b.keys(), f"-> {sorted(_b)}")

# optimization_verification: the correctness-failure early return never
# measures speed, so `speedup`/`inference` are correctly absent.
_o_not_equiv = server.verify_optimization("print(1)", "print(2)", "python3")
check("a not-equivalent verify_optimization validates against the published schema",
      not errors_for(_o_not_equiv), f"-> {errors_for(_o_not_equiv)[:2]}")
check("...and never measures speed",
      "speedup" not in _o_not_equiv and "inference" not in _o_not_equiv,
      "-> a faster wrong answer is not an optimisation")
check_stamped("a not-equivalent verify_optimization", _o_not_equiv)

# A measurement failure (`{ok: false, error, code}`, no `accepted` key) must
# fall through to `rejected` rather than double-matching a new branch.
# Triggered fast (no timeout wait): correct on the small correctness-check
# inputs, asserts on the larger timing size.
_GUARDED = 'n = int(input() or 0)\nassert n < 1000, "boom"\nprint(n)'
_o_measure_fail = server.verify_optimization(_GUARDED, _GUARDED, "python3", sizes=[2000])
check("a verify_optimization measurement failure validates as `rejected`",
      not errors_for(_o_measure_fail)
      and _o_measure_fail.get("ok") is False
      and "accepted" not in _o_measure_fail,
      f"-> {errors_for(_o_measure_fail)[:2]} keys={sorted(_o_measure_fail)}")
check_stamped("a verify_optimization measurement failure", _o_measure_fail)

# The full accepted path needs a REAL, measurable speedup — gated behind a
# built native executor for the same reason
# tests/test_translation_verify.py gates its own live timing assertions: the
# pure-Python fallback's spawn overhead can swamp a modest algorithmic win.
# This exists to prove the SHAPE validates, not to re-litigate the
# significance test itself (already covered live there).
#
# Four sizes, not two: two counted sizes is still <= `_FWER_UNANIMITY_MAX`,
# so `_accept_decision` demands BOTH reject (unanimity) — one size's ratio
# happening to land only borderline-significant under jitter (an
# `optimization.stats.mann_whitney_u` sample that overlaps by chance at
# REPEATS=5) fails the whole call, exactly the false-reject shape the 2026-09-08 hosted-runner incident
# fixed in tests/test_translation_verify.py's calibrated live test (see its
# comment for the full incident). Four sizes lands this call in the
# Bonferroni-corrected MAJORITY regime instead (3-of-4 at alpha/4), the
# same regime the tool's own default `sizes=None` call uses — measured
# directly (10 runs, `nice -n 19`, real host contention): the two-size
# version accepted 10/10 in this run but stays structurally exposed;
# the four-size version also accepted 10/10 (9/10 landing on
# `correction: bonferroni`, one run dropping to 3 counted sizes and still
# unanimous) while adding under 3s of wall time.
if executor._rust:
    _SLOW = ("n = int(input() or 0)\ntotal = 0\n"
             "for i in range(n):\n    total += i\nprint(total)")
    _FAST = "n = int(input() or 0)\nprint(n*(n-1)//2 if n > 0 else 0)"
    _o_accepted = server.verify_optimization(_SLOW, _FAST, "python3",
                                             sizes=[500000, 1000000, 1500000, 2000000])
    check("an accepted verify_optimization validates against the published schema",
          not errors_for(_o_accepted), f"-> {errors_for(_o_accepted)[:2]}")
    check("...and is graded cross_checked",
          _o_accepted.get("accepted") is True and _o_accepted.get("grade") == "cross_checked",
          f"-> accepted={_o_accepted.get('accepted')} grade={_o_accepted.get('grade')}")
    check_stamped("an accepted verify_optimization", _o_accepted)
else:
    print("SKIP accepted verify_optimization shape check (no native executor built)")


# ── the REQUEST contract, on every OS this runs on ──────────────
# `scripts/check_contract.py` recomputes the golden vectors too, but only ever
# on a Linux gate runner. The vectors' central claim is that the canonical bytes
# are the same EVERYWHERE — so recomputing them here, where the suite runs on
# the full OS matrix, is the part of the claim the gate structurally cannot
# make. It also answers the question the stdlib-only gate cannot: whether the
# published request schema is a document a validator will actually load.
SPEC_SCHEMA_PATH = REPO_ROOT / "docs" / "contract" / "computation-spec-v1.schema.json"
SPEC_VECTORS_PATH = REPO_ROOT / "docs" / "contract" / "computation-spec-v1.vectors.json"

check("the published request schema exists", SPEC_SCHEMA_PATH.exists(),
      f"-> {SPEC_SCHEMA_PATH.relative_to(REPO_ROOT)}")
check("the golden vectors exist", SPEC_VECTORS_PATH.exists(),
      f"-> {SPEC_VECTORS_PATH.relative_to(REPO_ROOT)}")

if SPEC_SCHEMA_PATH.exists() and SPEC_VECTORS_PATH.exists():
    from codecalc import providers, spec_identity

    _spec_schema = json.loads(SPEC_SCHEMA_PATH.read_text(encoding="utf-8"))
    try:
        Draft202012Validator.check_schema(_spec_schema)
        _loads = True
    except Exception as exc:  # ANY failure to load counts, so this is broad
        _loads = False
        print(f"     schema rejected by the validator: {exc}")
    check("the published request schema is a loadable 2020-12 document", _loads)

    _spec_validator = Draft202012Validator(_spec_schema)

    # NEGATIVE CONTROL FIRST, for the same reason as above: a validator that
    # accepts anything makes every acceptance below vacuous.
    _sample = json.loads(spec_identity.canonical_bytes(
        providers.ComputationSpec(language="python3", code="print(1)")))
    check("the request validator REJECTS an unknown field",
          not _spec_validator.is_valid(
              {**_sample, "spec": {**_sample["spec"], "surprise": 1}}))
    check("the request validator REJECTS a missing field",
          not _spec_validator.is_valid(
              {**_sample,
               "spec": {k: v for k, v in _sample["spec"].items() if k != "no_net"}}))

    _vectors = json.loads(SPEC_VECTORS_PATH.read_text(encoding="utf-8"))["vectors"]
    _bad_bytes = [v["name"] for v in _vectors
                  if spec_identity.canonical_bytes(
                      providers.ComputationSpec(**v["kwargs"])).decode() != v["canonical"]]
    _bad_hash = [v["name"] for v in _vectors
                 if spec_identity.spec_hash(
                     providers.ComputationSpec(**v["kwargs"])) != v["spec_hash"]]
    _invalid = [v["name"] for v in _vectors
                if not _spec_validator.is_valid(json.loads(v["canonical"]))]
    check(f"all {len(_vectors)} golden vectors reproduce their bytes on this OS",
          not _bad_bytes, f"-> {_bad_bytes}")
    check(f"all {len(_vectors)} golden vectors reproduce their hash on this OS",
          not _bad_hash, f"-> {_bad_hash}")
    check("every golden canonical document validates against the schema",
          not _invalid, f"-> {_invalid}")


# ── the gate itself exists ────────────────────────────────────────────────
# Same floor as tests/test_features.py:274. A gate destroyed by an editing
# accident raises nothing and every check it performed silently stops
# happening — which has already happened once in this repo, to check_claims.py.
_gate = REPO_ROOT / "scripts" / "check_contract.py"
check("the contract gate exists", _gate.exists(), f"-> {_gate}")
if _gate.exists():
    _src = _gate.read_text(encoding="utf-8")
    check("the gate still checks the schema is in sync", "--write" in _src)
    check("the gate still cross-checks both backends' verdicts",
          "rust_verdicts" in _src and "python_verdicts" in _src)
    check("the gate still recomputes the golden vectors",
          "SPEC_VECTORS_PATH" in _src and "canonical_bytes" in _src)


# ── plan_order (1.27.0): each outcome, and both kinds of refusal ───────────
_steps = [{"id": "a", "cost": 1}, {"id": "b", "depends_on": ["a"], "cost": 0.5}]
_ring = [{"id": str(i), "exclusive_with": [str((i + 1) % 5)]} for i in range(5)]
_plans = {"graph": server.plan_order(_steps), "solver": server.plan_order(_ring),
          "cyclic": server.plan_order([{**_steps[0], "depends_on": ["b"]}, _steps[1]]),
          "refused": server.plan_order([]),
          "too large": server.plan_order([{"id": str(i)} for i in range(1001)])}
_run, solver_process.run = solver_process.run, lambda *a, **k: {"ok": True, "waves": None}
try:
    _plans["unknown"] = server.plan_order(_ring)
finally:
    solver_process.run = _run
for _pname, _plan in _plans.items():
    check(f"plan_order ({_pname}) validates against the published schema",
          not errors_for(_plan), f"-> {errors_for(_plan)[:2]} {_plan}")
    check_stamped(f"plan_order ({_pname})", _plan)
check("...and they are what their names say",
      [_plans[k].get("proven_by") for k in ("graph", "solver")] == ["graph", "solver"]
      and [_plans[k].get("outcome") for k in ("cyclic", "unknown", "refused")] == ["cyclic", "unknown", None]
      and _plans["too large"].get("code") == "resource_exhausted", f"-> {_plans}")


# ── execution_trace (1.13.0): accepted, refused-language, compile-error ────
# `oneOf`'s own "exactly one branch matches" semantics means `errors_for`
# returning empty IS the proof: if a trace result matched `execution_trace`
# AND `execution_envelope` at once (the double-match `execution_envelope`'s
# own `not: {required: [events]}` clause exists to prevent — see
# codecalc/contract.py), the validator would report a `oneOf` failure here,
# not silently accept it.
from codecalc import tracing

for _tlabel in ("rust", "python"):
    _saved_trace = executor._rust
    if _tlabel == "python":
        executor._rust = None
    try:
        _accepted = tracing.execute_trace(
            "python3", 'x = 1\nfor i in range(3):\n    x += i\nprint(x)\n')
        check(f"{_tlabel}: an accepted trace_execution result validates "
              f"against the published schema (execution_trace, not "
              f"execution_envelope)",
              not errors_for(_accepted), f"-> {errors_for(_accepted)[:2]}")
        check(f"{_tlabel}: the accepted result carries events/branches",
              isinstance(_accepted.get("events"), list) and _accepted["events"]
              and isinstance(_accepted.get("branches"), dict),
              f"-> events={len(_accepted.get('events') or [])} "
              f"branches={_accepted.get('branches')}")
        check_stamped(f"{_tlabel} accepted trace_execution", _accepted)

        _refused = tracing.execute_trace("ruby", "puts 1")
        check(f"{_tlabel}: a refused-language trace_execution result "
              f"validates as `rejected` (no verdict, carries error)",
              not errors_for(_refused), f"-> {errors_for(_refused)[:2]}")
        check(f"{_tlabel}: the refused result carries no verdict",
              "verdict" not in _refused, f"-> {_refused.get('verdict')}")
        check_stamped(f"{_tlabel} refused trace_execution", _refused)
        check_stamped(f"{_tlabel} trace_execution of text with a lone surrogate",
                      tracing.execute_trace("python3", "print(1)", stdin="\ud800"))

        _compile_err = tracing.execute_trace("python3", "def broken(\n    pass\n")
        check(f"{_tlabel}: a compile-error trace_execution result still "
              f"validates as execution_trace (it ran, and failed)",
              not errors_for(_compile_err), f"-> {errors_for(_compile_err)[:2]}")
        check(f"{_tlabel}: a compile error carries an empty trace "
              f"(nothing executed)",
              _compile_err.get("events") == [] and _compile_err.get("branches") == {}
              and _compile_err.get("verdict") == "RTE",
              f"-> events={_compile_err.get('events')} "
              f"branches={_compile_err.get('branches')} "
              f"verdict={_compile_err.get('verdict')}")
        check_stamped(f"{_tlabel} compile-error trace_execution", _compile_err)

        # (1.18.0, GH #321/THE-1086) An event whose own detail is too big
        # (a call with more than 200 changed locals) is still admitted as a
        # bounded stub, with `detail_dropped: true` — schema-validate that
        # shape explicitly, since `_execution_trace_only_properties`'s
        # `events[].detail_dropped` and `truncated_reason`'s new enum
        # member are otherwise only exercised implicitly.
        _over_cap_params = ", ".join(f"a{i}" for i in range(205))
        _over_cap_args = ", ".join("1" for _ in range(205))
        _over_cap = tracing.execute_trace(
            "python3",
            f"def big({_over_cap_params}): return 1\nprint(big({_over_cap_args}))\n",
        )
        check(f"{_tlabel}: an over-cap trace_execution result still "
              f"validates against the published schema",
              not errors_for(_over_cap), f"-> {errors_for(_over_cap)[:2]}")
        check(f"{_tlabel}: truncated_reason is the new event_detail_over_cap "
              f"member, not one of the pre-1.18.0 values",
              _over_cap.get("truncated") is True
              and _over_cap.get("truncated_reason") == "event_detail_over_cap",
              f"-> truncated={_over_cap.get('truncated')} "
              f"reason={_over_cap.get('truncated_reason')}")
        check(f"{_tlabel}: the stub event carries detail_dropped=true, "
              f"empty locals, and its own real step/line/func",
              any(e.get("detail_dropped") is True and e.get("locals") == {}
                  and e.get("func") == "big" and e.get("line") == 1
                  for e in (_over_cap.get("events") or [])),
              f"-> events={_over_cap.get('events')}")
        check(f"{_tlabel}: the REAL parser output obeys the invariant "
              f"itself — no event has BOTH detail_dropped and non-empty "
              f"locals (the schema's own if/then, checked against actual "
              f"output rather than only against hand-forged data below)",
              all(not (e.get("detail_dropped") and e.get("locals"))
                  for e in (_over_cap.get("events") or [])),
              f"-> events={_over_cap.get('events')}")
        check(f"{_tlabel}: the stub is accepted, not discarded — "
              f"discarded_events stays 0 and events_consistent stays true",
              _over_cap.get("discarded_events") == 0
              and _over_cap.get("events_consistent") is True,
              f"-> discarded_events={_over_cap.get('discarded_events')} "
              f"events_consistent={_over_cap.get('events_consistent')}")
        check_stamped(f"{_tlabel} over-cap trace_execution", _over_cap)

        # ── negative controls (round-two cross-vendor review, GH #321/
        # THE-1086): `detail_dropped` was `{"type": "boolean"}`, which
        # admits `false` — a value the parser never emits — right alongside
        # the documented "present and true, or absent" convention. A test
        # that only checked real parser output (above) could not catch
        # that gap: the parser was never going to hand it a `false` to
        # check in the first place. These probe the SCHEMA directly with
        # deliberately-forged data, the same "hand it something that ought
        # to fail" idiom the CONTROL block at the top of this file uses.
        _forged_false = copy.deepcopy(_over_cap)
        for _ev in _forged_false["events"]:
            if _ev.get("detail_dropped"):
                _ev["detail_dropped"] = False
                break
        else:
            check(f"{_tlabel}: over-cap result actually has a stub event "
                  f"to forge (existence floor for the two checks below)",
                  False, "-> no event carried detail_dropped=true")
        check(f"{_tlabel}: CONTROL — detail_dropped: false FAILS schema "
              f"validation (const: true, not a bare boolean — a strict "
              f"client checking `if event.get(\"detail_dropped\")` would "
              f"otherwise silently treat false the same as true)",
              bool(errors_for(_forged_false)), f"-> {errors_for(_forged_false)[:2]}")

        _forged_nonempty = copy.deepcopy(_over_cap)
        for _ev in _forged_nonempty["events"]:
            if _ev.get("detail_dropped"):
                _ev["locals"] = {"x": "1"}
                break
        check(f"{_tlabel}: CONTROL — detail_dropped: true together with "
              f"non-empty locals on the SAME event FAILS schema validation "
              f"(the schema's own if/then: detail_dropped present implies "
              f"locals is empty, so a client cannot receive both a "
              f"dropped-detail marker and detail to read)",
              bool(errors_for(_forged_nonempty)),
              f"-> {errors_for(_forged_nonempty)[:2]}")
    finally:
        executor._rust = _saved_trace

_warn_envelope = {
    "ok": True, "contract_version": contract.CONTRACT_VERSION,
    "language": "python3", "phase": "run", "backend": "python",
    "platform": sys.platform, "stdout": "", "stderr": "",
    "exit_code": 0, "timed_out": False, "verdict": "OK",
    "output_truncated": False, "output_error": None,
    "stdout_bytes": 0, "stderr_bytes": 0,
    "duration_ms": 0, "compile_ms": 0, "total_ms": 0, "cpu_ms": 0,
    "peak_memory_kb": None, "unenforced": ["strict_profile_not_requested"],
    "workdir": "",
    "warnings": ["implicit PEP 723 dependencies installed before sandbox step"],
}
check("envelope with warnings validates against result-v1 schema",
      not errors_for(_warn_envelope), f"-> {errors_for(_warn_envelope)[:2]}")
_warn_compact = {
    "ok": True, "contract_version": contract.CONTRACT_VERSION,
    "verdict": "OK", "stdout": "", "exit_code": 0,
    "warnings": ["implicit PEP 723 dependencies installed before sandbox step"],
}
check("compact_result with warnings validates against result-v1 schema",
      not errors_for(_warn_compact), f"-> {errors_for(_warn_compact)[:2]}")


print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else
      "\n=== ALL CONTRACT TESTS PASS ===")
for _f in FAILS:
    print(f"  {_f}")
sys.exit(1 if FAILS else 0)
