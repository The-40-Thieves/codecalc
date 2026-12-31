"""Verification-gate tests for verify_translation / verify_optimization.

The bug these exist for: verify_translation() treated "both programs failed" as
a MATCH ("same behavior class"). That made the gate report success for a
translation with no relationship to the source — and it did so most reliably in
the case where verification is least meaningful, namely when the source
program's runtime is missing so it cannot run at all.

    verify_translation('python3', 'import sys; sys.exit(1)',
                       'node',    'process.exit(1)', ['', '0', '1'])
    ->  passed: True, matched 3/3

These tests drive `classify_case`, a PURE function over two executor result
dicts. That split is deliberate: the old logic could only be exercised by
actually running two programs in the sandbox, so it needed a built binary and
two working runtimes, and it was therefore never tested at all. A trust
boundary that can only be checked where the toolchain is installed is not one
that gets checked.
"""

from __future__ import annotations

import fractions
import itertools
import json
import pathlib
import random
import re
import sys
import time
import types

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import comparison, errors, executor, grades, guarded, input_gen, optimization, stats, translation
from codecalc import server as _server
from codecalc.translation import aggregate, classify_case, compare_edge_cases

# Some checks print an emoji, which a Windows console's code page lacks: that
# must not end the run.
sys.stdout.reconfigure(errors="backslashreplace")

FAILS = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def ok(stdout="", **kw):
    return {"ok": True, "phase": "run", "verdict": "OK", "stdout": stdout,
            "stderr": "", "exit_code": 0, **kw}


def rte(stderr="boom", stdout="", **kw):
    return {"ok": False, "phase": "run", "verdict": "RTE", "stdout": stdout,
            "stderr": stderr, "exit_code": 1, **kw}


def compile_error(stderr="syntax error", **kw):
    return {"ok": False, "phase": "compile", "verdict": "RTE", "stdout": "",
            "stderr": stderr, "exit_code": 1, **kw}


def tle(**kw):
    return {"ok": False, "phase": "run", "verdict": "TLE", "stdout": "",
            "stderr": "<killed>", "exit_code": None, "timed_out": True, **kw}


# ── the regression: both-failed must never be positive evidence ─────────────
outcome, _ = classify_case(rte("ZeroDivisionError"), rte("panic: nil map"))
check("both failed -> INCONCLUSIVE, not match", outcome == "inconclusive",
      f"-> {outcome}")

outcome, reason = classify_case(rte(stdout="error: too big"), rte(stdout="value is 7"))
check("two failures after different output are a MISMATCH", outcome == "mismatch" and "different output" in reason,
      f"-> {outcome} {reason!r}")
check("  ...a line ending does not make them differ",
      classify_case(rte(stdout="x\r\n"), rte(stdout="x"))[0] == "inconclusive")
outcome, _ = classify_case(rte(), tle())
check("both failed, different verdicts -> inconclusive", outcome == "inconclusive",
      f"-> {outcome}")

# ── a translation that does not compile is WRONG, never 'equivalent' ────────
outcome, _ = classify_case(rte(), compile_error())
check("target compile error -> MISMATCH even when source failed",
      outcome == "mismatch", f"-> {outcome}")
outcome, _ = classify_case(ok("7"), compile_error())
check("target compile error vs working source -> mismatch", outcome == "mismatch")

# ── a broken SOURCE means we cannot verify, not that we verified ────────────
outcome, _ = classify_case(compile_error(), ok("7"))
check("source compile error -> inconclusive", outcome == "inconclusive")

# ── the empty-output guard (#42): agreeing on NOTHING is not a match ────────
# Observed on windows-latest: compare_execution's harness returned an empty
# stdout for `node` on a snippet that was supposed to print, while sibling
# languages produced the real answer from the same code. That surfaced only
# because a sibling disagreed; the dangerous case is when nothing disagrees
# because BOTH sides silently lost their output the same way. Two ok=True,
# stdout="" results must not read as equivalence any more than two RTEs do.
outcome, reason = classify_case(ok(""), ok(""))
check("both ok but BOTH produced no output -> inconclusive, not match",
      outcome == "inconclusive", f"-> {outcome} {reason!r}")
check("  ...and says why", "no output" in reason.lower(), f"-> {reason!r}")

outcome, _ = classify_case(ok("42"), ok(""))
check("one side produced output, the other silently did not -> mismatch",
      outcome == "mismatch", f"-> {outcome}")
outcome, _ = classify_case(ok(""), ok("42"))
check("  ...regardless of which side is the empty one -> still mismatch",
      outcome == "mismatch", f"-> {outcome}")

# the exact bug-report shape: one language ok=False/empty while siblings ok
outcome, _ = classify_case(ok("42"), rte(stdout=""))
check("a sibling that ran fine vs one that failed empty -> mismatch, not scored a winner",
      outcome == "mismatch", f"-> {outcome}")

# end to end: a whole verification run that only ever agreed on emptiness
# must not pass either, for the same reason an all-inconclusive run doesn't.
r = aggregate([classify_case(ok(""), ok("")) for _ in range(3)])
check("an entire run of empty-vs-empty 'agreement' is NOT a pass",
      r["passed"] is False, f"-> {r['reason']}")

# ── the ordinary cases still behave ─────────────────────────────────────────
outcome, _ = classify_case(ok("42\n"), ok("42"))
check("both ok, same stdout (trailing ws normalised) -> match", outcome == "match")
outcome, _ = classify_case(ok("42"), ok("43"))
check("both ok, different stdout -> mismatch", outcome == "mismatch")
outcome, _ = classify_case(ok("42"), rte())
check("source ok, target failed -> mismatch", outcome == "mismatch")
outcome, _ = classify_case(rte(), ok("42"))
check("source failed, target ok -> mismatch", outcome == "mismatch")

# ── aggregation: inconclusive alone can never pass ──────────────────────────
r = aggregate([("inconclusive", "x"), ("inconclusive", "x"), ("inconclusive", "x")])
check("all inconclusive -> NOT passed", r["passed"] is False, f"-> {r['reason']}")
check("all inconclusive -> says why", "could not" in (r["reason"] or "").lower(),
      f"-> {r['reason']}")

r = aggregate([("match", ""), ("inconclusive", "x")])
check("one real match + one inconclusive -> passed", r["passed"] is True)

r = aggregate([("match", ""), ("mismatch", "differs")])
check("any mismatch -> not passed", r["passed"] is False)

r = aggregate([("match", ""), ("match", "")])
check("all match -> passed", r["passed"] is True)

r = aggregate([])
check("no cases at all -> NOT passed", r["passed"] is False,
      f"-> {r['reason']}")

# ── counts reported honestly ────────────────────────────────────────────────
r = aggregate([("match", ""), ("inconclusive", "x"), ("mismatch", "d")])
check("counts are broken out", (r["matched"], r["inconclusive"], r["mismatched"]) == (1, 1, 1),
      f"-> {r['matched']}/{r['inconclusive']}/{r['mismatched']}")


# ── compare_edge_cases must not hide output-ORDER divergence ────────────────
# The regression: a divergence key built from sorted(stdout.splitlines())
# makes two languages that emit the same lines in a different order compare
# equal, so no divergence is ever reported for exactly the class of bug this
# tool exists to catch (map/dict iteration order, sort stability,
# concurrency). classify_case/_normalize in this same module compare stdout
# order-sensitively; compare_edge_cases must agree by default.
_orig_run = translation._run
try:
    translation._run = lambda lang, code, stdin, timeout=15: {
        "ok": True, "stdout": code, "verdict": "OK", "stderr": ""}

    r = compare_edge_cases({"a": "x\ny\n", "b": "y\nx\n"}, inputs=["i"])
    check("same lines, different order -> IS a divergence by default",
          r["divergence_count"] == 1, f"-> {r['divergence_count']}")
    check("  ...classified as an 'order' divergence, not folded into agreement",
          r["divergences"] and r["divergences"][0]["kind"] == "order",
          f"-> {r.get('divergences')}")

    r = compare_edge_cases({"a": "x\ny\n", "b": "y\nx\n"}, inputs=["i"],
                           order_sensitive=False)
    check("order_sensitive=False restores the old order-insensitive comparison",
          r["divergence_count"] == 0, f"-> {r['divergence_count']}")

    r = compare_edge_cases({"a": "x\ny\n", "b": "x\nz\n"}, inputs=["i"])
    check("a real content difference is still a divergence",
          r["divergence_count"] == 1 and r["divergences"][0]["kind"] == "content",
          f"-> {r.get('divergences')}")

    r = compare_edge_cases({"a": "x\ny\n", "b": "x\ny\n"}, inputs=["i"])
    check("identical output in identical order -> no divergence",
          r["divergence_count"] == 0, f"-> {r['divergence_count']}")
finally:
    translation._run = _orig_run


# ── compare_edge_cases: per-run error/code/remedy classification ───────────
# Same rule compare_execution's rows follow (errors.stamp_row) — a run that
# failed for a REQUEST-level reason (no runtime, a timeout) carries
# error/code/remedy on its OWN entry in results[i]["runs"][lang]; an
# ordinary program failure carries none of the three; the OUTER `ok` stays
# `True`. Deterministic fakes, keyed by language, same pattern as above.
_orig_run = translation._run
try:
    def _fake_run(lang, code, stdin, timeout=15):
        if lang == "lua":
            detail = "runtime unavailable for the run phase: 'lua' not found (No such file or directory)"
            return {"ok": False, "stdout": "", "stderr": detail, "error": detail,
                    "exit_code": None, "verdict": "RTE", "timed_out": False}
        if lang == "node":
            return {"ok": False, "stdout": "", "stderr": "<killed: exceeded wall-clock timeout>",
                    "exit_code": None, "verdict": "TLE", "timed_out": True}
        if lang == "perl":
            return {"ok": False, "stdout": "", "stderr": "syntax error at -e line 1.",
                    "exit_code": 1, "verdict": "RTE", "timed_out": False}
        return {"ok": True, "stdout": code, "verdict": "OK", "stderr": "", "timed_out": False}

    translation._run = _fake_run

    r = compare_edge_cases({"lua": "x", "python3": "x"}, inputs=["i"])
    check("compare_edge_cases outer ok is True even though a language could not run",
          r["ok"] is True, f"-> {r['ok']}")
    _runs = r["results"][0]["runs"]
    check("a missing-runtime run is classified runtime_unavailable",
          _runs["lua"].get("code") == errors.RUNTIME_UNAVAILABLE, f"-> {_runs['lua'].get('code')}")
    check("...and carries error text and a remedy",
          bool(_runs["lua"].get("error")) and _runs["lua"].get("remedy") is not None,
          f"-> {_runs['lua']}")
    check("a working run carries no code/error/remedy",
          not ({"code", "error", "remedy"} & _runs["python3"].keys()),
          f"-> {_runs['python3']}")

    r = compare_edge_cases({"node": "x", "python3": "x"}, inputs=["i"])
    check("a timed-out run is classified timeout",
          r["results"][0]["runs"]["node"].get("code") == errors.TIMEOUT,
          f"-> {r['results'][0]['runs']['node'].get('code')}")

    r = compare_edge_cases({"perl": "x", "python3": "x"}, inputs=["i"])
    check("an ordinary program failure carries no code",
          "code" not in r["results"][0]["runs"]["perl"],
          f"-> {r['results'][0]['runs']['perl']}")
finally:
    translation._run = _orig_run


# ═══ verify_optimization must not certify a MEASURED slowdown ═══════════════
# The accept decision used to be `ratio >= min_speedup`, with neither the
# threshold nor the measured ratio required to be an actual speedup. With
# min_speedup=0 a measured ratio of 0.5 — a 2x SLOWDOWN — cleared `0.5 >= 0` and
# was returned accepted=True: the executor watched the candidate get SLOWER and
# the tool certified it as an accepted optimisation. Driven through the real
# verify_optimization with equivalence and timing stubbed, so the accept path
# itself is exactly what these exercise — no executor required, so they run on
# the fallback matrix too.
_orig_vt843 = optimization.verify_translation
_orig_timed843 = optimization._timed
_orig_turns = optimization._time_in_turns


def _same_times(before, after, *args):
    """Stands in for `_time_in_turns` where the times themselves are made up."""
    return before, after, None


def _printed(sizes):
    """The `outputs` of a `_timed`-shaped stub: both programs print the size."""
    return {n: [ok(str(n))] for n in sizes}


def _timed_stub(min_ms, n=5, sizes=(1000,)):
    """Build a `_timed`-shaped dict with `n` distinct, evenly-spaced runs per
    size, minimum exactly `min_ms` — separated widely enough from whatever
    the OTHER side's stub uses that the two samples do not overlap, so the
    Mann-Whitney test on them is unambiguous (see `_run843`'s docstring for
    when overlap is wanted instead)."""
    runs = [min_ms + i for i in range(n)]
    return {"ok": True, "sizes": list(sizes),
            "durations_ms": [runs[0]] * len(sizes),
            "all_runs_ms": [list(runs) for _ in sizes], "outputs": _printed(sizes)}


def _run843(ratio, min_speedup):
    """Call verify_optimization with a MEASURED before/after that yields `ratio`.

    _speedup's ratio is before/after and keeps only before>1.0, after>0.0; pick
    mins (100*ratio, 100) so the measured pair's median-of-mins ratio is
    exactly `ratio`. Each side gets REPEATS-shaped `all_runs_ms` too (5
    distinct, widely-separated values), so `_infer_speedup` has enough data to
    run — for every `ratio` used below except the "genuine win" case, the
    accept/reject verdict is already decided by the ratio checks before the
    significance test is even consulted, so its exact shape does not matter
    there; for the win case the wide separation this builds makes the test
    unambiguously significant, matching what a REAL 2x win would look like.
    """
    optimization.verify_translation = lambda *a, **k: {"passed": True, "matched": 2, "total": 2}
    # Two sizes: a single counted size can never be accepted
    # (`optimization._MIN_COUNTED_SIZES`), and the "genuine win" case below
    # is here to exercise the accept path, not that floor.
    _seq = iter([_timed_stub(100.0 * ratio, sizes=(1000, 2000)),
                 _timed_stub(100.0, sizes=(1000, 2000))])
    optimization._timed, optimization._time_in_turns = lambda *a, **k: next(_seq), _same_times
    try:
        return optimization.verify_optimization("orig", "cand", "python3",
                                                min_speedup=min_speedup)
    finally:
        optimization.verify_translation = _orig_vt843
        optimization._timed, optimization._time_in_turns = _orig_timed843, _orig_turns


_slow843 = _run843(0.5, 0.0)
check("a measured 2x slowdown (ratio 0.5, min_speedup=0) is NOT accepted",
      _slow843.get("accepted") is False,
      f"-> accepted={_slow843.get('accepted')} {_slow843.get('reason')!r}")
_slow843b = _run843(0.5, 1.15)
check("a measured slowdown is refused even under a real threshold",
      _run843(0.5, 1.15).get("accepted") is False, f"-> {_slow843b.get('reason')!r}")
_tie843 = _run843(1.0, 1.0)
check("an exact tie (ratio 1.0) is NOT a speedup and is not accepted",
      _tie843.get("accepted") is False, f"-> {_tie843.get('reason')!r}")
_nothr843 = _run843(2.0, 1.0)
check("min_speedup<=1 can never accept, even a genuine 2x ratio",
      _nothr843.get("accepted") is False, f"-> {_nothr843.get('reason')!r}")
_win843 = _run843(2.0, 1.15)
check("a genuine 2x win clearing a real min_speedup>1 IS accepted",
      _win843.get("accepted") is True and _win843.get("reason", "").startswith("verified faster"),
      f"-> accepted={_win843.get('accepted')} {_win843.get('reason')!r}")
check("  ...and the inference object names a majority of significant sizes",
      _win843.get("inference", {}).get("sizes_rejecting", 0) > 0
      and _win843["inference"]["sizes_rejecting"] == _win843["inference"]["sizes_total"],
      f"-> {_win843.get('inference')}")
# The pure decision, checked directly for the unmeasurable case.
_empty_inference = {"sizes_total": 0, "sizes_rejecting": 0, "decision_basis": "n/a"}
check("an unmeasurable speedup is never accepted",
      optimization._accept_decision({"ratio": None, "measurable": False}, 1.15,
                                    _empty_inference)[0] is False)


# ═══ a ratio that clears the threshold on NOISE alone is still rejected ═════
# This is the fix #843 above did not have: `ratio >= min_speedup` used to be
# the WHOLE decision, so a measured ratio inflated by noise — the
# min-of-repeats happened to land favourably even though the two full
# distributions overlap heavily and nothing about the candidate is actually
# faster — was certified "verified faster" as long as the arithmetic cleared
# the bar. Measured on this repo: reproduced across 30 LIVE runs of identical
# O(1) code, the median-of-mins ratio ranged 0.71x-1.53x and 2/30 runs
# exceeded the default min_speedup=1.15 and were certified. That is exactly
# the false-accept rate a significance test exists to bound. Built here
# DETERMINISTICALLY (an injected, overlapping full sample) rather than by
# waiting for a live run to get unlucky: the two samples below give a
# median-of-mins ratio that clears min_speedup=1.15, but their FULL
# distributions interleave enough that the one-sided Mann-Whitney test cannot
# reject "after is not faster" at alpha=0.05 — real noise, not a fabricated
# input the accept logic special-cases.
_before_noise = [95, 100, 130, 135, 140]  # min 95
_after_noise = [80, 105, 110, 115, 120]  # min 80 -> ratio 95/80 = 1.1875
_noise_ratio = min(_before_noise) / min(_after_noise)
check("control: the injected ratio clears min_speedup=1.15 on the raw numbers",
      _noise_ratio >= 1.15, f"-> ratio={_noise_ratio}")
_noise_mwu = stats.mann_whitney_u(_after_noise, _before_noise, alternative="less")
check("control: the full samples are NOT significant at alpha=0.05",
      _noise_mwu["p_value"] >= 0.05, f"-> p={_noise_mwu['p_value']}")


def _run_noise():
    optimization.verify_translation = lambda *a, **k: {"passed": True, "matched": 2, "total": 2}
    _seq = iter([
        {"ok": True, "sizes": [1000], "durations_ms": [min(_before_noise)],
         "all_runs_ms": [_before_noise], "outputs": _printed([1000])},
        {"ok": True, "sizes": [1000], "durations_ms": [min(_after_noise)],
         "all_runs_ms": [_after_noise], "outputs": _printed([1000])},
    ])
    optimization._timed, optimization._time_in_turns = lambda *a, **k: next(_seq), _same_times
    try:
        return optimization.verify_optimization("orig", "cand", "python3", min_speedup=1.15)
    finally:
        optimization.verify_translation = _orig_vt843
        optimization._timed, optimization._time_in_turns = _orig_timed843, _orig_turns


_noise845 = _run_noise()
check("a ratio that clears min_speedup on noise alone is NOT accepted",
      _noise845.get("accepted") is False, f"-> {_noise845.get('reason')!r}")
check("  ...even though the median ratio itself did clear the threshold",
      _noise845.get("speedup", {}).get("ratio", 0) >= 1.15,
      f"-> ratio={_noise845.get('speedup', {}).get('ratio')}")
check("an unchanged/noisy candidate is never certified 'verified faster'",
      not (_noise845.get("reason") or "").startswith("verified faster"))
check("and it is never graded cross_checked",
      grades.grade_verify_optimization(_noise845, "python3").get("grade") != grades.CROSS_CHECKED)


# ═══ before/after must be paired by MEASURED SIZE, not by list position ════
# `_timed(original)` and `_timed(candidate)` each auto-scale their own copy
# of `sizes` independently (see `optimization._align_sizes`'s docstring).
# The common case is exactly the one that matters: a slow baseline is
# visible at the default sizes (no rescale), a genuinely fast candidate is
# not (one or more rescales) -- so the two `sizes` lists converge to the
# SAME LENGTH but DIFFERENT VALUES, and `_speedup`/`_infer_speedup` zip
# before/after BY POSITION. Reproduced here with a mocked `tools._measure`:
# the candidate needs one rescale round (1000 -> 10000) that the original
# never does, so an unfixed pairing would compare original@1000 against
# candidate@10000 and label the row "n: 1000" (or "n: 10000", depending on
# which side's list is trusted) -- either way, the WRONG pair of numbers
# under one size.
_ORIG850 = "original code"
_CAND850 = "candidate code"


def _mock_measure850(language, code, sizes, timeout, repeats, deadline=None, on_run=None):
    # original: visible immediately at the default size, no rescale
    if code == _ORIG850 and tuple(sizes) == (1000,):
        return [{"n": 1000, "ok": True, "duration_ms": 500,
                 "all_runs_ms": [498, 499, 500, 501, 502]}], None
    if code == _ORIG850 and tuple(sizes) == (10000,):
        # The BASELINE is never grown by alignment (it cleared the floor at
        # 1000); reaching here means a regression to the version that grew
        # a real-cost baseline to the candidate's rescaled n.
        raise AssertionError("alignment re-measured the BASELINE at the candidate's n")
    # candidate: invisible at 1000 (forces one rescale round), visible at 10000
    if code == _CAND850 and tuple(sizes) == (1000,):
        return [{"n": 1000, "ok": True, "duration_ms": 0.5,
                 "all_runs_ms": [0.4, 0.5, 0.5, 0.6, 0.5]}], None
    if code == _CAND850 and tuple(sizes) == (10000,):
        # Distinct values (no ties): a tie anywhere in the COMBINED sample
        # routes stats.mann_whitney_u to the normal approximation (see
        # stats.py), which optimization._infer_speedup now excludes below
        # `_NORMAL_APPROX_MIN_N` observations a side (#285) -- a tie here
        # would make this position untestable and is not what this section
        # is pinning down (the size/size_after disclosure on a mismatched
        # pairing), so the mock stays exact-method by construction.
        return [{"n": 10000, "ok": True, "duration_ms": 5,
                 "all_runs_ms": [4, 4.5, 5.5, 6, 5.2]}], None
    raise AssertionError(f"unexpected _measure call: code={code!r} sizes={sizes!r}")


_orig_measure850 = optimization.tools._measure
optimization.tools._measure = _mock_measure850
try:
    _before850 = optimization._timed(_ORIG850, "python3", [1000])
    _after850 = optimization._timed(_CAND850, "python3", [1000])
finally:
    optimization.tools._measure = _orig_measure850

check("control: the two sides auto-scaled to DIFFERENT sizes",
      _before850["sizes"] != _after850["sizes"]
      and len(_before850["sizes"]) == len(_after850["sizes"]),
      f"-> before={_before850['sizes']} after={_after850['sizes']}")

optimization.tools._measure = _mock_measure850
try:
    _before850_aligned, _after850_aligned = optimization._align_sizes(
        _before850, _after850, _ORIG850, _CAND850, "python3", 30)
finally:
    optimization.tools._measure = _orig_measure850

check("_align_sizes leaves the floor-clearing BASELINE at its own n (never grown)",
      _before850_aligned["sizes"] == [1000] and _after850_aligned["sizes"] == [10000],
      f"-> before={_before850_aligned['sizes']} after={_after850_aligned['sizes']}")
check("  ...and re-measured neither side (the mock raises if the baseline is asked for 10000)",
      _before850_aligned is _before850 and _after850_aligned is _after850,
      "-> alignment returned the inputs untouched")

_sp850 = optimization._speedup(_before850_aligned, _after850_aligned)
check("_speedup pairs baseline@1000 with candidate@10000 and DISCLOSES n_after",
      _sp850.get("per_size") == [{"n": 1000, "before_ms": 500, "after_ms": 5,
                                  "ratio": 100.0, "n_after": 10000}],
      f"-> {_sp850.get('per_size')}")

_inf850 = optimization._infer_speedup(_before850_aligned, _after850_aligned)
check("_infer_speedup's per-size entry is the mismatched pair, disclosed as size/size_after",
      len(_inf850["per_size"]) == 1 and _inf850["per_size"][0]["size"] == 1000
      and _inf850["per_size"][0].get("size_after") == 10000
      and _inf850["sizes_total"] == 1 and _inf850["sizes_below_floor"] == [],
      f"-> {_inf850.get('per_size')}")
check("  ...built from the two arms' own 5-vs-5 samples (n_before/n_after), not a leftover 1-vs-5",
      _inf850["per_size"][0]["n_before"] == 5 and _inf850["per_size"][0]["n_after"] == 5,
      f"-> {_inf850.get('per_size')}")

# Already-aligned input (the common case, e.g. every measured run in this
# suite's own live sections) must cost no extra `_measure` call.
_calls850 = []


def _counting_measure850(language, code, sizes, timeout, repeats, deadline=None, on_run=None):
    _calls850.append((code, tuple(sizes)))
    return [{"n": n, "ok": True, "duration_ms": 10, "all_runs_ms": [10] * 5} for n in sizes], None


optimization.tools._measure = _counting_measure850
try:
    _same850 = optimization._timed("x", "python3", [1000])
    _calls850.clear()
    optimization._align_sizes(_same850, dict(_same850), "x", "x", "python3", 30)
finally:
    optimization.tools._measure = _orig_measure850
check("aligning two ALREADY-matching sides makes zero extra _measure calls",
      _calls850 == [], f"-> {_calls850}")


# ═══ a genuine O(1) candidate that never clears the floor, paired against a ═
#     floor-clearing baseline, is ACCEPTED — not excluded to sizes_total=0 ══
# History: an earlier version of this fix reacted to the OLD bug (alignment
# forcing a real-cost baseline up to a fast arm's UNVALIDATED, exhausted
# ceiling — see `_align_sizes`'s docstring) by shrinking the exhausted
# candidate back down and marking the position EXCLUDED. Reviewed and found
# WRONG: a baseline that clears the floor at its own n, paired against a
# candidate too fast to register even after exhausting its ENTIRE rescale
# budget (`_MAX_RESCALE_ROUNDS`, 10**4x the default size), is not a
# measurement failure — it is the single most decisive result this tool can
# produce. The exclude-and-shrink version drove `sizes_total` to 0 for
# EXACTLY the genuine-huge-win case this whole auto-scale system exists to
# certify: reproduced here with per-size ratios spanning the reviewer's
# 20x-2400x range, `accepted` must be `True`, not `False` with "no size had
# enough comparable runs".
#
# Built via `_timed` stand-ins (mocking the FUNCTION, not `tools._measure`):
# the baseline is comfortably visible at the default sizes (no rescale
# needed, matching a real O(n) or O(n^2) baseline in practice); the
# candidate has already exhausted `_MAX_RESCALE_ROUNDS` on its own (sizes
# scaled 10**4x) and is STILL below the floor at every one of them — the
# `_timed`-level outcome a genuinely O(1) candidate produces. `_align_sizes`
# must make ZERO `tools._measure` calls here (asserted via the call log): no
# re-measurement is needed OR safe once the candidate has exhausted its
# budget without validating anything.
_ORIG_ASYM = "orig-asym"
_CAND_ASYM = "cand-asym"
_ASYM_BEFORE = {"ok": True, "sizes": [2000, 5000, 10000, 20000],
               "durations_ms": [8.0, 20.0, 50.0, 120.0],
               "all_runs_ms": [[7.6, 7.8, 8.0, 8.2, 8.4],
                               [19.0, 19.5, 20.0, 20.5, 21.0],
                               [48.0, 49.0, 50.0, 51.0, 52.0],
                               [116.0, 118.0, 120.0, 122.0, 124.0]]}
_ASYM_AFTER = {"ok": True,
              "sizes": [n * 10 ** optimization._MAX_RESCALE_ROUNDS
                        for n in (2000, 5000, 10000, 20000)],
              "durations_ms": [0.4, 0.2, 0.1, 0.05],
              "all_runs_ms": [[0.35, 0.38, 0.40, 0.42, 0.45],
                              [0.18, 0.19, 0.20, 0.21, 0.22],
                              [0.08, 0.09, 0.10, 0.11, 0.12],
                              [0.04, 0.045, 0.05, 0.055, 0.06]]}
check("control: every candidate duration is below the visibility floor "
      "(a genuinely O(1) workload, exhausted without ever clearing it)",
      all(d < optimization._VISIBILITY_FLOOR_MS for d in _ASYM_AFTER["durations_ms"]),
      f"-> {_ASYM_AFTER['durations_ms']}")
check("control: every baseline duration clears the floor (no rescale needed)",
      all(d >= optimization._VISIBILITY_FLOOR_MS for d in _ASYM_BEFORE["durations_ms"]),
      f"-> {_ASYM_BEFORE['durations_ms']}")

_calls_asym = []


def _counting_measure_asym(language, code, sizes, timeout, repeats, deadline=None, on_run=None):
    _calls_asym.append((code, tuple(sizes)))
    raise AssertionError(
        f"_align_sizes should not re-measure anything here: code={code!r} sizes={sizes!r}")


_orig_measure_asym = optimization.tools._measure
optimization.tools._measure = _counting_measure_asym
try:
    _before_asym_aligned, _after_asym_aligned = optimization._align_sizes(
        dict(_ASYM_BEFORE), dict(_ASYM_AFTER), _ORIG_ASYM, _CAND_ASYM, "python3", 30)
finally:
    optimization.tools._measure = _orig_measure_asym

check("_align_sizes makes ZERO re-measurement calls for an exhausted "
      "candidate against a floor-clearing baseline",
      _calls_asym == [], f"-> {_calls_asym}")
check("  ...and leaves both sides' sizes exactly as measured (intentionally "
      "mismatched, not forced together)",
      _before_asym_aligned["sizes"] == _ASYM_BEFORE["sizes"]
      and _after_asym_aligned["sizes"] == _ASYM_AFTER["sizes"],
      f"-> before={_before_asym_aligned['sizes']} after={_after_asym_aligned['sizes']}")

_inf_asym = optimization._infer_speedup(_before_asym_aligned, _after_asym_aligned)
check("all 4 positions are comparable — none excluded to sizes_below_floor",
      _inf_asym["sizes_total"] == 4 and _inf_asym["sizes_below_floor"] == [],
      f"-> total={_inf_asym['sizes_total']} below_floor={_inf_asym['sizes_below_floor']}")
check("  ...and each comparable entry discloses the mismatched pairing via size_after",
      all(row["size_after"] > row["size"] for row in _inf_asym["per_size"]),
      f"-> {_inf_asym['per_size']}")

_sp_asym = optimization._speedup(_before_asym_aligned, _after_asym_aligned)
check("_speedup's per-size ratios span the reviewer's 20x-2400x range",
      [row["ratio"] for row in _sp_asym["per_size"]] == [20.0, 100.0, 500.0, 2400.0],
      f"-> {_sp_asym.get('per_size')}")
check("  ...disclosed via n_after (the candidate's larger, unaligned n)",
      all(row["n_after"] > row["n"] for row in _sp_asym["per_size"]),
      f"-> {_sp_asym.get('per_size')}")

_accepted_asym, _reason_asym = optimization._accept_decision(_sp_asym, 1.15, _inf_asym)
check("reviewer repro: ACCEPTED, not excluded to 'no size had enough "
      "comparable runs' (the bug this fix closes)",
      _accepted_asym is True, f"-> accepted={_accepted_asym} {_reason_asym!r}")

# End to end through `verify_optimization` itself, mocking `_timed` (not
# `tools._measure`) so `_align_sizes`/`_speedup`/`_infer_speedup` all run for
# real against these exact numbers.
_orig_vt_asym = optimization.verify_translation
_orig_timed_asym = optimization._timed


def _mock_timed_asym(code, language, sizes, timeout=30, deadline=None):
    if code == _ORIG_ASYM:
        return {**_ASYM_BEFORE, "outputs": _printed(sizes)}
    if code == _CAND_ASYM:
        # it ran at the sizes asked for before it was scaled past them
        return {**_ASYM_AFTER, "outputs": {
            n: [ok(str(n), duration_ms=0) for _ in range(5)] for n in sizes}}
    raise AssertionError(f"unexpected _timed call: code={code!r}")


optimization.verify_translation = lambda *a, **k: {"passed": True, "matched": 2, "total": 2}
optimization._timed, optimization._time_in_turns = _mock_timed_asym, _same_times
try:
    _e2e_asym = optimization.verify_optimization(_ORIG_ASYM, _CAND_ASYM, "python3")
finally:
    optimization.verify_translation = _orig_vt_asym
    optimization._timed, optimization._time_in_turns = _orig_timed_asym, _orig_turns

check("end to end: verify_optimization accepts the reviewer's exhausted-"
      "candidate-vs-floor-clearing-baseline repro",
      _e2e_asym.get("accepted") is True,
      f"-> accepted={_e2e_asym.get('accepted')} {_e2e_asym.get('reason')!r}")
check("  ...inference.sizes_total == 4, sizes_below_floor empty",
      _e2e_asym.get("inference", {}).get("sizes_total") == 4
      and _e2e_asym.get("inference", {}).get("sizes_below_floor") == [],
      f"-> {_e2e_asym.get('inference')}")


# ═══ the auto-scale floor is PER SIZE, not combined across all sizes ═══════
# The bug: `_timed`'s old rescale loop broke out as soon as
# `max(measured) >= 20.0 or min(measured) >= 5.0` ACROSS ALL FOUR sizes
# together, so once the two LARGEST sizes here cleared the floor on their
# own, the loop stopped rescaling even though the two SMALLEST sizes were
# still sitting well under 5ms — real evidence from hosted macOS CI showed
# exactly this shape (see `_VISIBILITY_FLOOR_MS`'s docstring in
# `codecalc/optimization.py`). Reproduced here with a mocked
# `tools._measure`: sizes 100/200 start under the floor, 300/400 start
# comfortably over it. The fix rescales ONLY the lagging positions (asserted
# via the call log below, not just the outcome) and the result is that all
# four sizes clear the floor and all four are decisive, not just the two
# that happened to start big.
_ORIG_RESCUE = "print(1)  # orig-rescue"
_CAND_RESCUE = "print(1)  # cand-rescue"

_RESCUE_TABLE = {
    _ORIG_RESCUE: {
        100: (2.0, [1.8, 1.9, 2.0, 2.1, 2.2]),
        200: (3.0, [2.8, 2.9, 3.0, 3.1, 3.2]),
        300: (100.0, [98, 99, 100, 101, 102]),
        400: (120.0, [118, 119, 120, 121, 122]),
        1000: (20.0, [18, 19, 20, 21, 22]),
        2000: (25.0, [23, 24, 25, 26, 27]),
    },
    _CAND_RESCUE: {
        100: (1.0, [0.8, 0.9, 1.0, 1.1, 1.2]),
        200: (1.5, [1.3, 1.4, 1.5, 1.6, 1.7]),
        300: (10.0, [9, 9.5, 10, 10.5, 11]),
        400: (12.0, [11, 11.5, 12, 12.5, 13]),
        1000: (6.0, [5.6, 5.8, 6.0, 6.2, 6.4]),
        2000: (7.5, [7.0, 7.2, 7.5, 7.8, 8.0]),
    },
}
_rescue_calls = []


def _mock_measure_rescue(language, code, sizes, timeout, repeats, deadline=None, on_run=None):
    _rescue_calls.append((code, tuple(sizes)))
    table = _RESCUE_TABLE[code]
    return [{"n": n, "ok": True, "duration_ms": table[n][0], "all_runs_ms": list(table[n][1])}
            for n in sizes], None


_orig_measure_rescue = optimization.tools._measure
optimization.tools._measure = _mock_measure_rescue
try:
    _before_rescue = optimization._timed(_ORIG_RESCUE, "python3", [100, 200, 300, 400])
    _rescue_calls.clear()
    _after_rescue = optimization._timed(_CAND_RESCUE, "python3", [100, 200, 300, 400])
finally:
    optimization.tools._measure = _orig_measure_rescue

check("control: the two smallest sizes needed one rescale round, the two largest did not",
      _before_rescue["sizes"] == [1000, 2000, 300, 400],
      f"-> {_before_rescue['sizes']}")
check("  ...and only the LAGGING positions were re-measured, never all four",
      _rescue_calls == [(_CAND_RESCUE, (100, 200, 300, 400)),
                        (_CAND_RESCUE, (1000, 2000))],
      f"-> {_rescue_calls}")
check("  ...every size now clears the visibility floor",
      all(d >= optimization._VISIBILITY_FLOOR_MS for d in _before_rescue["durations_ms"])
      and all(d >= optimization._VISIBILITY_FLOOR_MS for d in _after_rescue["durations_ms"]),
      f"-> before={_before_rescue['durations_ms']} after={_after_rescue['durations_ms']}")

_inf_rescue = optimization._infer_speedup(_before_rescue, _after_rescue)
check("the fix makes ALL FOUR sizes decisive, including the two the OLD "
      "combined floor would have left untested",
      _inf_rescue["sizes_total"] == 4 and _inf_rescue["sizes_rejecting"] == 4
      and not _inf_rescue["sizes_below_floor"],
      f"-> {_inf_rescue}")
check("  ...invariant: every size is accounted for in per_size or sizes_below_floor",
      len(_before_rescue["sizes"]) == _inf_rescue["sizes_total"] + len(_inf_rescue["sizes_below_floor"]),
      f"-> len(sizes)={len(_before_rescue['sizes'])} sizes_total={_inf_rescue['sizes_total']} "
      f"sizes_below_floor={len(_inf_rescue['sizes_below_floor'])}")


# ═══ a size that can NEVER clear the floor is disclosed, not silently
#     dropped or folded into the majority vote ═══════════════════════════════
# The disclosure layer: if a size still cannot clear `_VISIBILITY_FLOOR_MS`
# after `_timed` exhausts its rescale budget (e.g. a genuinely O(1)-fast
# workload at every achievable size), it must not be silently excluded —
# `inference.sizes_below_floor` names it, and the majority-of-sizes vote is
# computed over the REMAINING sizes only, never padded or shrunk silently.
_ORIG_NEVER = "print(1)  # orig-never"
_CAND_NEVER = "print(1)  # cand-never"
_NEVER_TABLE = {
    _ORIG_NEVER: {
        10: (8.0, [7.0, 7.5, 8.0, 8.5, 9.0]),
        20: (9.0, [8.0, 8.5, 9.0, 9.5, 10.0]),
        30: (10.0, [9.0, 9.5, 10.0, 10.5, 11.0]),
        # Between the OLD 1ms noise floor `_speedup` already applies and the
        # NEW 5ms visibility floor: clears the former (so it is not dropped
        # by the pre-existing `bb <= 1.0` guard below) but never the latter,
        # by construction (a fixed cost regardless of n, as a genuinely
        # O(1)-fast workload would measure) -- this is what must land in
        # `sizes_below_floor`, not fall through the OLDER, coarser filter.
        **{n: (2.0, [1.8, 1.9, 2.0, 2.1, 2.2])
           for n in (50, 500, 5000, 50000, 500000)},
    },
    _CAND_NEVER: {
        10: (5.5, [5.3, 5.4, 5.5, 5.6, 5.7]),
        20: (6.5, [6.3, 6.4, 6.5, 6.6, 6.7]),
        30: (7.5, [7.3, 7.4, 7.5, 7.6, 7.7]),
        **{n: (1.5, [1.3, 1.4, 1.5, 1.6, 1.7])
           for n in (50, 500, 5000, 50000, 500000)},
    },
}


def _mock_measure_never(language, code, sizes, timeout, repeats, deadline=None, on_run=None):
    table = _NEVER_TABLE[code]
    return [{"n": n, "ok": True, "duration_ms": table[n][0], "all_runs_ms": list(table[n][1])}
            for n in sizes], None


_orig_measure_never = optimization.tools._measure
optimization.tools._measure = _mock_measure_never
try:
    _before_never = optimization._timed(_ORIG_NEVER, "python3", [10, 20, 30, 50])
    _after_never = optimization._timed(_CAND_NEVER, "python3", [10, 20, 30, 50])
finally:
    optimization.tools._measure = _orig_measure_never

check("control: the never-visible size exhausted the rescale budget "
      "(4 rounds, 10^4x) on both sides, so no alignment is needed",
      _before_never["sizes"] == [10, 20, 30, 500000]
      and _after_never["sizes"] == [10, 20, 30, 500000],
      f"-> before={_before_never['sizes']} after={_after_never['sizes']}")

_inf_never = optimization._infer_speedup(_before_never, _after_never)
check("a size that can never clear the floor is named in sizes_below_floor, not tested",
      _inf_never["sizes_below_floor"] == [{"size": 500000, "before_ms": 2.0, "after_ms": 1.5}],
      f"-> {_inf_never.get('sizes_below_floor')}")
check("  ...and the majority rule is computed over the remaining 3 sizes, not padded to 4",
      _inf_never["sizes_total"] == 3 and _inf_never["sizes_rejecting"] == 3,
      f"-> total={_inf_never['sizes_total']} rejecting={_inf_never['sizes_rejecting']}")
check("  ...and decision_basis discloses the exclusion, never silently",
      "excluded" in _inf_never["decision_basis"] and "sizes_below_floor" in _inf_never["decision_basis"],
      f"-> {_inf_never['decision_basis']!r}")
check("  ...invariant: every size is accounted for in per_size or sizes_below_floor",
      len(_before_never["sizes"]) == _inf_never["sizes_total"] + len(_inf_never["sizes_below_floor"]),
      f"-> len(sizes)={len(_before_never['sizes'])} sizes_total={_inf_never['sizes_total']} "
      f"sizes_below_floor={len(_inf_never['sizes_below_floor'])}")


# ═══ a size excluded for an OLDER reason (the pre-existing 1ms noise floor
#     `_speedup` already applies) must ALSO land in sizes_below_floor, not
#     vanish from BOTH per_size and sizes_below_floor ═══════════════════════
# Reviewer repro on PR #275: sizes [10, 20, 30] with before [0.5, 10, 12],
# after [0.3, 4, 5]. Size 10's before_ms (0.5) is at/under the OLDER
# `bb <= 1.0` guard `_speedup` already applies (baseline unmeasurable —
# excluded under the ASYMMETRIC rule too, since it is the baseline that
# fails here). Size 20's after_ms (4) is under the NEWER
# `_VISIBILITY_FLOOR_MS` (5), but its BASELINE (before_ms=10) clears the
# floor fine — under the asymmetric rule (a later fix: a position excludes
# only on the BASELINE's failure, never the candidate's) this is now
# COMPARABLE, not excluded: a baseline visibly costing 10ms against a
# candidate too fast to reach 4ms is decisive evidence, not a measurement
# gap. Size 30 clears everything regardless. `_infer_speedup` used to check
# the OLDER guard first with a bare `continue` -- no `sizes_below_floor`
# entry -- so size 10 disappeared from BOTH `per_size` (correctly excluded)
# AND `sizes_below_floor` (incorrectly not told about); that invariant is
# what this test still pins, on the one size (10) that IS excluded.
_before_1ms = {"sizes": [10, 20, 30], "durations_ms": [0.5, 10, 12],
              "all_runs_ms": [[0.4, 0.45, 0.5, 0.55, 0.6],
                              [9, 9.5, 10, 10.5, 11],
                              [11, 11.5, 12, 12.5, 13]]}
_after_1ms = {"sizes": [10, 20, 30], "durations_ms": [0.3, 4, 5],
             "all_runs_ms": [[0.25, 0.28, 0.3, 0.32, 0.35],
                             [3.8, 3.9, 4, 4.1, 4.2],
                             [4.8, 4.9, 5, 5.1, 5.2]]}
_inf_1ms = optimization._infer_speedup(_before_1ms, _after_1ms)
check("a size excluded by the OLDER 1ms-noise-floor guard (an unmeasurable "
      "BASELINE) is named in sizes_below_floor, not dropped from every field",
      _inf_1ms["sizes_below_floor"] == [{"size": 10, "before_ms": 0.5, "after_ms": 0.3}],
      f"-> {_inf_1ms.get('sizes_below_floor')}")
check("  ...but size 20 (baseline clears the floor, candidate does not) is "
      "now COMPARABLE under the asymmetric rule, not excluded",
      _inf_1ms["sizes_total"] == 2
      and {r["size"] for r in _inf_1ms["per_size"]} == {20, 30},
      f"-> {_inf_1ms.get('per_size')}")
check("  ...invariant: every size is accounted for in per_size or sizes_below_floor",
      len(_before_1ms["sizes"]) == _inf_1ms["sizes_total"] + len(_inf_1ms["sizes_below_floor"]),
      f"-> len(sizes)=3 sizes_total={_inf_1ms['sizes_total']} "
      f"sizes_below_floor={len(_inf_1ms['sizes_below_floor'])}")


# ═══ THE PRIMARY REGRESSION: a deterministic reproduction of the CI ═════════
#     false accept — identical code certified as a verified speedup ═════════
# Reported live (macOS sandbox job, native executor, main): `verify_optimization`
# on IDENTICAL before/after code returned `accepted=True` at a measured ratio
# of 1.21x, sizes [50000, 100000, 150000], `sizes_rejecting` 2/3 — the bare
# "a majority of sizes reject" rule let two false-positive per-size votes
# carry a three-size verdict. Both "rejecting" sizes were a tie routed to the
# normal approximation at REPEATS=5 a side (p=0.023, p=0.047 — a sample size
# stats.py's own module docstring says is "not a number worth calling
# alpha=0.05 against"); the third (p=0.898) plainly did not reject.
#
# The incident's raw timings were never preserved, only its summary
# statistics (u, p, method, sizes_rejecting/sizes_total) — so this rebuilds a
# sample pair that MEASURABLY reproduces the same shape (checked below as
# "control" facts, not assumed) rather than the identical bytes: two sizes
# with a tie-routed normal-approximation p just under 0.05 (u=2.5/p=0.020 and
# u=4.0/p=0.044, both close to the reported 0.023/0.047), and a third with a
# p far from significant (u=18.0/p=0.889, matching the reported 0.898 almost
# exactly) — deliberately built with OVERLAPPING before/after ranges (see
# `optimization._ranges_overlap`), the same "the timer cannot always order
# these" shape a run of literally identical code produces.
_ci843_a1, _ci843_b1 = [20, 20, 20, 20, 44], [40, 42, 44, 46, 48]
_ci843_a2, _ci843_b2 = [21, 21, 21, 44, 46], [42, 44, 46, 48, 50]
_ci843_a3, _ci843_b3 = [40, 44, 47, 48, 49], [41, 42, 43, 45, 46]

_ci843_r1 = stats.mann_whitney_u(_ci843_a1, _ci843_b1, alternative="less")
_ci843_r2 = stats.mann_whitney_u(_ci843_a2, _ci843_b2, alternative="less")
_ci843_r3 = stats.mann_whitney_u(_ci843_a3, _ci843_b3, alternative="less")
check("control: size 1 reproduces the reported shape (tied, normal_approximation, p just under 0.05)",
      _ci843_r1["method"] == "normal_approximation" and _ci843_r1["u"] == 2.5
      and _ci843_r1["p_value"] < 0.05, f"-> {_ci843_r1}")
check("control: size 2 reproduces the reported shape (tied, normal_approximation, p just under 0.05)",
      _ci843_r2["method"] == "normal_approximation" and _ci843_r2["u"] == 4.0
      and _ci843_r2["p_value"] < 0.05, f"-> {_ci843_r2}")
check("control: size 3 reproduces the reported shape (clearly not significant)",
      _ci843_r3["p_value"] > 0.8, f"-> {_ci843_r3}")
check("control: sizes 1 and 2's raw samples OVERLAP (the ambiguous, "
      "below-timer-resolution case) — not just tied within one side",
      optimization._ranges_overlap(_ci843_a1, _ci843_b1)
      and optimization._ranges_overlap(_ci843_a2, _ci843_b2))
_ci843_p = [_ci843_r1["p_value"], _ci843_r2["p_value"], _ci843_r3["p_value"]]
check("control: under the OLD bare-majority rule (no method/overlap exclusion, "
      "no per-size ratio gate, no unanimity/Bonferroni) this reproduction "
      "would have been ACCEPTED — 2 of 3 sizes reject at alpha=0.05, a "
      "majority, exactly the reported incident's shape",
      sum(1 for p in _ci843_p if p < 0.05) * 2 > len(_ci843_p),
      f"-> p_values={_ci843_p}")

_ci843_before = {"sizes": [50000, 100000, 150000],
                 "durations_ms": [min(_ci843_b1), min(_ci843_b2), min(_ci843_b3)],
                 "all_runs_ms": [_ci843_b1, _ci843_b2, _ci843_b3]}
_ci843_after = {"sizes": [50000, 100000, 150000],
                "durations_ms": [min(_ci843_a1), min(_ci843_a2), min(_ci843_a3)],
                "all_runs_ms": [_ci843_a1, _ci843_a2, _ci843_a3]}
_ci843_inf = optimization._infer_speedup(_ci843_before, _ci843_after)
# `_speedup`'s default (`comparable=None`) now sources `_testable_positions`'
# survivors (codecalc #328's second pass), so it can no longer reproduce the
# reported incident's WIDE, unfiltered ratio -- pass the raw
# `_comparable_positions` pool explicitly to keep documenting the pre-fix
# number this control is about (1.02 filtered vs 2.0 wide, measured; the
# reported incident's own 1.21x sits in between, as expected of a
# reconstruction rather than the identical bytes).
_ci843_sp = optimization._speedup(
    _ci843_before, _ci843_after,
    comparable=optimization._comparable_positions(_ci843_before, _ci843_after)[0])
check("control: the reproduction's overall median ratio clears min_speedup, "
      "same as the reported incident's 1.21x",
      _ci843_sp.get("ratio", 0) >= 1.15, f"-> {_ci843_sp.get('ratio')}")
check("the two tied, overlapping-range sizes are excluded to sizes_below_floor "
      "with a reason, never silently counted",
      {e["size"] for e in _ci843_inf["sizes_below_floor"]} == {50000, 100000}
      and all("normal approximation" in e.get("reason", "")
              for e in _ci843_inf["sizes_below_floor"]),
      f"-> {_ci843_inf['sizes_below_floor']}")
_ci843_accepted, _ci843_reason = optimization._accept_decision(_ci843_sp, 1.15, _ci843_inf)
check("THE FIX: the same shape that was reported accepted=True live is now "
      "correctly rejected",
      _ci843_accepted is False, f"-> accepted={_ci843_accepted} {_ci843_reason!r}")


# ═══ a SECOND, independent CI false accept, same guard, different sizes ════
# A second live occurrence (macOS sandbox job, a later PR, main content):
# identical code again `accepted=True`, ratio 1.2x, size 50000 u=4.0/p=0.045
# (tied, normal_approximation — reproduced below almost exactly: u=4.0,
# p=0.0443), size 100000 u=15.5/p=0.77 (NOT rejecting — reproduced exactly:
# u=15.5, p=0.7690), and a third size reported only as "presumably
# significant" (no u/p given) — 2 of 3 reject, the same majority-satisfied
# shape as the first incident, on DIFFERENT raw numbers. Two independent
# live false accepts on the same guard is why this is the PRIMARY
# regression, not a one-off: the realised false-accept rate on that runner
# is well above the nominal 5%. The third size here reuses the first
# incident's own u=2.5/p=0.020 construction (a stand-in for "presumably
# significant" — the live report gave no numbers for it).
_ci290_a1, _ci290_b1 = [21, 21, 21, 44, 46], [42, 44, 46, 48, 50]
_ci290_a2, _ci290_b2 = [43, 43, 44, 46, 48], [40, 42, 44, 45, 47]
_ci290_a3, _ci290_b3 = _ci843_a1, _ci843_b1

_ci290_r1 = stats.mann_whitney_u(_ci290_a1, _ci290_b1, alternative="less")
_ci290_r2 = stats.mann_whitney_u(_ci290_a2, _ci290_b2, alternative="less")
check("control: size 1 reproduces the second incident's reported shape "
      "(tied, normal_approximation, u=4.0, p~0.045)",
      _ci290_r1["method"] == "normal_approximation" and _ci290_r1["u"] == 4.0
      and abs(_ci290_r1["p_value"] - 0.045) < 0.001, f"-> {_ci290_r1}")
check("control: size 2 reproduces the second incident's NON-rejecting size "
      "(u=15.5, p=0.77, exactly)",
      _ci290_r2["method"] == "normal_approximation" and _ci290_r2["u"] == 15.5
      and abs(_ci290_r2["p_value"] - 0.77) < 0.001, f"-> {_ci290_r2}")

_ci290_before = {"sizes": [50000, 100000, 150000],
                 "durations_ms": [min(_ci290_b1), min(_ci290_b2), min(_ci290_b3)],
                 "all_runs_ms": [_ci290_b1, _ci290_b2, _ci290_b3]}
_ci290_after = {"sizes": [50000, 100000, 150000],
                "durations_ms": [min(_ci290_a1), min(_ci290_a2), min(_ci290_a3)],
                "all_runs_ms": [_ci290_a1, _ci290_a2, _ci290_a3]}
_ci290_inf = optimization._infer_speedup(_ci290_before, _ci290_after)
# Same reason as `_ci843_sp` above: all 3 sizes here tie into the normal
# approximation with overlapping ranges (size 3 reuses `_ci843_a1`/`_b1`,
# already excluded above), so `_speedup`'s new filtered default reports
# `measurable: False` for this reproduction -- pass the WIDE pool explicitly
# to keep reporting the incident's own measured ratio (2.0 here; the
# accept/reject verdict below is unaffected either way, since a
# significance-test failure and an unmeasurable ratio both refuse "accepted").
_ci290_sp = optimization._speedup(
    _ci290_before, _ci290_after,
    comparable=optimization._comparable_positions(_ci290_before, _ci290_after)[0])
_ci290_p = [_ci290_r1["p_value"], _ci290_r2["p_value"], _ci843_r1["p_value"]]
check("control: under the OLD bare-majority rule this SECOND reproduction "
      "would ALSO have been accepted — 2 of 3 sizes reject at alpha=0.05",
      sum(1 for p in _ci290_p if p < 0.05) * 2 > len(_ci290_p),
      f"-> p_values={_ci290_p}")
_ci290_accepted, _ci290_reason = optimization._accept_decision(_ci290_sp, 1.15, _ci290_inf)
check("THE FIX: the SECOND live false-accept shape is also correctly rejected",
      _ci290_accepted is False, f"-> accepted={_ci290_accepted} {_ci290_reason!r}")


# ═══ codecalc issue #284: a size below the exact test's own resolution ══════
#     floor counted against the majority it could never contribute a ════════
#     rejection to — measuring ONE FEWER size flipped reject to accept ══════
# The issue's own repro, verbatim: size 4000 kept only 3 of 5 repeats a side
# (two runs lost) — 1/C(6,3) = 1/20 = 0.05 is the best ONE-SIDED p a 3-vs-3
# comparison can ever produce, and 0.05 is not `< 0.05`, so that size could
# NEVER reject no matter how clean the separation, yet the OLD `< 2` guard
# admitted it into `sizes_total` anyway — a guaranteed vote against, not an
# abstention. Size 2000 (5 of 5 repeats, u=0, perfect separation) rejects on
# its own; before this fix, `sizes_rejecting=1, sizes_total=2` was NOT a
# majority (`1*2 <= 2`) and the reported 10x win was rejected as "could be
# noise". `stats.min_testable_n(0.05) == 4`: size 4000's 3 runs a side is
# below it and is now excluded to `sizes_below_floor` instead of counted.
_284_before = {"sizes": [2000, 4000], "durations_ms": [100.0, 200.0],
              "all_runs_ms": [[100., 101., 102., 103., 104.], [200., 201., 202.]]}
_284_after = {"sizes": [2000, 4000], "durations_ms": [10.0, 20.0],
             "all_runs_ms": [[10., 11., 12., 13., 14.], [20., 21., 22.]]}
_284_inf = optimization._infer_speedup(_284_before, _284_after)
check("control: stats.min_testable_n(0.05) == 4, matching the issue's own derivation",
      stats.min_testable_n(0.05) == 4, f"-> {stats.min_testable_n(0.05)}")
check("size 4000 (3 runs a side, structurally unable to reject at alpha=0.05) "
      "is excluded to sizes_below_floor, not counted against the vote",
      _284_inf["sizes_total"] == 1
      and _284_inf["sizes_below_floor"] == [
          {"size": 4000, "before_ms": 200.0, "after_ms": 20.0,
           "reason": _284_inf["sizes_below_floor"][0]["reason"]}]
      and "fewer than 4 runs" in _284_inf["sizes_below_floor"][0]["reason"],
      f"-> {_284_inf}")
check("size 2000's perfect separation is the ONLY counted size and rejects "
      "on its own",
      _284_inf["sizes_total"] == 1 and _284_inf["sizes_rejecting"] == 1,
      f"-> {_284_inf.get('per_size')}")
_284_accepted, _284_reason = optimization._accept_decision(
    {"measurable": True, "ratio": 10.0}, 1.15, _284_inf)
# Unanimity over ONE counted size is a single uncorrected test (see
# `optimization._MIN_COUNTED_SIZES`): the honest verdict for the issue's
# repro is "only one size was testable", stated as such — NOT "could be
# noise" (the old, misleading reason) and NOT an accept on one size's say-so.
check("THE FIX: the two-size repro is refused for the STATED reason that only "
      "one size was testable, not as 'could be noise'",
      _284_accepted is False and "only 1 size was testable" in _284_reason
      and "could be noise" not in _284_reason.split("—")[0],
      f"-> accepted={_284_accepted} {_284_reason!r}")
# The issue's headline complaint — measuring ONE FEWER size flipped the
# verdict — cannot recur: with only the testable size measured, the verdict
# and its stated reason are the same.
_284_one_inf = optimization._infer_speedup(
    {"sizes": [2000], "durations_ms": [100.0], "all_runs_ms": [[100., 101., 102., 103., 104.]]},
    {"sizes": [2000], "durations_ms": [10.0], "all_runs_ms": [[10., 11., 12., 13., 14.]]})
_284_one_accepted, _284_one_reason = optimization._accept_decision(
    {"measurable": True, "ratio": 10.0}, 1.15, _284_one_inf)
check("  ...and measuring one size fewer gives the SAME verdict (no flip either way)",
      _284_one_accepted is _284_accepted
      and "only 1 size was testable" in _284_one_reason,
      f"-> accepted={_284_one_accepted} {_284_one_reason!r}")
# Adversarial review's own single-survivor false-accept shape: identical
# code whose jitter happened to separate the ranges at one size (p=0.0037
# on its own) while the other two sizes were excluded as tied/overlapping.
# One survivor, one uncorrected test — never an accept.
_lone_before = {"sizes": [1000, 2000, 4000], "durations_ms": [45.0, 50.0, 50.0],
                "all_runs_ms": [[45., 45., 45., 45., 46.], [50., 50., 51., 50., 52.],
                                [50., 51., 50., 50., 52.]]}
_lone_after = {"sizes": [1000, 2000, 4000], "durations_ms": [42.0, 50.0, 50.0],
               "all_runs_ms": [[42., 42., 42., 42., 44.], [50., 51., 50., 52., 50.],
                               [50., 50., 52., 51., 50.]]}
_lone_inf = optimization._infer_speedup(_lone_before, _lone_after, min_speedup=1.05)
_lone_accepted, _lone_reason = optimization._accept_decision(
    {"measurable": True, "ratio": 1.07}, 1.05, _lone_inf)
check("control: the review's shape leaves exactly one counted size, and it rejects",
      _lone_inf["sizes_total"] == 1 and _lone_inf["sizes_rejecting"] == 1
      and len(_lone_inf["sizes_below_floor"]) == 2,
      f"-> {_lone_inf}")
check("a lone surviving size that rejects by chance is NEVER an accept",
      _lone_accepted is False and "only 1 size was testable" in _lone_reason,
      f"-> accepted={_lone_accepted} {_lone_reason!r}")


# ═══ codecalc issue #285: _infer_speedup dropped mann_whitney_u's `method`, ═
#     hiding that a tied sample used the normal approximation at n=5 ════════
# A genuine, decisively-separated win (non-overlapping ranges — the OPPOSITE
# of the false-accept shape above) whose raw samples still tie internally
# (integer-ms timings, the issue's own third example): before this fix, a
# caller reading `inference.per_size` could not tell this p-value came from
# the asymptotic approximation rather than the exact distribution. It now
# does, AND — because the ranges do not overlap — this size still correctly
# counts as rejecting: (b)'s exclusion is narrower than "any tie".
_285_after, _285_before = [2, 2, 2, 3, 2], [5, 5, 6, 5, 5]
_285_raw = stats.mann_whitney_u(_285_after, _285_before, alternative="less")
check("control: the issue's own example ties and falls back to the normal approximation",
      _285_raw["method"] == "normal_approximation", f"-> {_285_raw}")
_285_inf = optimization._infer_speedup(
    {"sizes": [1000], "durations_ms": [min(_285_before)], "all_runs_ms": [_285_before]},
    {"sizes": [1000], "durations_ms": [min(_285_after)], "all_runs_ms": [_285_after]})
check("THE FIX: `method` is carried onto the per_size row, previously discarded",
      len(_285_inf["per_size"]) == 1 and _285_inf["per_size"][0]["method"] == "normal_approximation",
      f"-> {_285_inf.get('per_size')}")
check("  ...and a decisive, non-overlapping win still counts as rejecting "
      "despite the tie (not swept into sizes_below_floor with the noise case)",
      _285_inf["sizes_total"] == 1 and _285_inf["sizes_rejecting"] == 1
      and _285_inf["sizes_below_floor"] == [],
      f"-> {_285_inf}")


# ═══ codecalc issue #328: the headline speedup.ratio must come from the ════
#     SAME positions the significance test kept, never a wider pool ════════
# `_speedup(before, after)` (no `comparable=`) originally always used
# `_comparable_positions`'s WIDER pool — `_infer_speedup` narrows it twice
# more (gates (c)/(b), now `_testable_positions`) and neither narrowing fed
# back, so a size excluded as too noisy to test could still set the
# headline median. A first fix passed `_testable_positions`' survivors from
# `verify_optimization`; a second pass flipped `_speedup`'s own DEFAULT to
# the same survivors, so the invariant holds for every call, not just that
# one caller (below, the WIDE, pre-fix pool is reproduced only by passing
# `_comparable_positions(...)[0]` explicitly). The reporter's own repro,
# reproduced here: two clean
# sizes (1000, 2000) genuinely ~1.3x/~1.2x faster with n=5 non-overlapping
# samples, plus two sizes (3000, 4000) whose before/after ranges overlap and
# tie into the normal approximation, each with one lucky min-of-5 `after`
# run (1 out of ~50-60) that inflates the RAW ratio to 50x/60x. Only the
# `_speedup`/`_accept_decision` behaviour is new here; `_infer_speedup`
# already excluded 3000/4000 before this fix (see #285's gate (b) above) —
# what it did NOT do was stop `_speedup` from using them anyway.
_328_b1000, _328_a1000 = [130.0, 131.0, 132.0, 133.0, 134.0], [100.0, 101.0, 102.0, 103.0, 104.0]
_328_b2000, _328_a2000 = [240.0, 241.0, 242.0, 243.0, 244.0], [200.0, 201.0, 202.0, 203.0, 204.0]
_328_b3000, _328_a3000 = [50, 50, 51, 52, 53], [50, 51, 50, 52, 1]     # lucky min=1 -> raw 50x
_328_b4000, _328_a4000 = [60, 61, 62, 63, 64], [63, 62, 1, 64, 60]     # lucky min=1 -> raw 60x
_328_before = {"sizes": [1000, 2000, 3000, 4000],
              "durations_ms": [min(_328_b1000), min(_328_b2000), min(_328_b3000), min(_328_b4000)],
              "all_runs_ms": [_328_b1000, _328_b2000, _328_b3000, _328_b4000]}
_328_after = {"sizes": [1000, 2000, 3000, 4000],
             "durations_ms": [min(_328_a1000), min(_328_a2000), min(_328_a3000), min(_328_a4000)],
             "all_runs_ms": [_328_a1000, _328_a2000, _328_a3000, _328_a4000]}
_328_inf = optimization._infer_speedup(_328_before, _328_after)
check("control: 3000/4000 tie into the normal approximation with overlapping "
      "ranges and are excluded to sizes_below_floor, same as #285's gate (b)",
      {e["size"] for e in _328_inf["sizes_below_floor"]} == {3000, 4000}
      and all("normal approximation" in e.get("reason", "")
              for e in _328_inf["sizes_below_floor"]),
      f"-> {_328_inf['sizes_below_floor']}")
check("control: 1000/2000 survive as the only two counted sizes, both rejecting",
      _328_inf["sizes_total"] == 2 and _328_inf["sizes_rejecting"] == 2,
      f"-> {_328_inf.get('per_size')}")
## `_speedup`'s default (`comparable=None`) now itself sources
## `_testable_positions`' survivors (codecalc #328's second pass, closing the
## gap where the default reproduced the bug for any caller that omitted
## `comparable`), so reproducing the OLD, PRE-FIX wide pool for this control
## requires passing `_comparable_positions`'s own, unfiltered result explicitly.
_328_sp_wide = optimization._speedup(
    _328_before, _328_after,
    comparable=optimization._comparable_positions(_328_before, _328_after)[0])
check("control: the OLD, unfiltered _speedup pool is dominated by the two "
      "excluded sizes' lucky-low-run ratios (~50x/~60x), not 1.2x-1.3x",
      _328_sp_wide["measurable"] and _328_sp_wide["ratio"] > 10,
      f"-> {_328_sp_wide['ratio']}")
_328_survivors, _328_excluded, _328_min_n = optimization._testable_positions(_328_before, _328_after)
_328_sp = optimization._speedup(_328_before, _328_after, comparable=_328_survivors)
check("THE FIX: the headline ratio, built from _testable_positions' survivors, "
      "is the clean ~1.2x-1.3x sizes' median, not the excluded sizes' lucky ratio",
      _328_sp["measurable"] and 1.15 < _328_sp["ratio"] < 1.35,
      f"-> {_328_sp['ratio']}")
check("  ...per_size lists ONLY the two surviving sizes (1000, 2000) — 3000/4000 "
      "stay visible in inference.sizes_below_floor, not duplicated here",
      {row["n"] for row in _328_sp["per_size"]} == {1000, 2000},
      f"-> {_328_sp['per_size']}")
_328_accepted, _328_reason = optimization._accept_decision(_328_sp, 1.15, _328_inf)
check("  ...and the reason string carries THAT number, not the inflated one",
      _328_accepted is True and f"{_328_sp['ratio']}x median" in _328_reason
      and "50" not in _328_reason and "60" not in _328_reason,
      f"-> accepted={_328_accepted} {_328_reason!r}")

# THE FIX (review round 2): `_speedup`'s own DEFAULT -- no `comparable=` at
# all -- must independently land on the exact same tested pool, not just
# the explicitly-filtered call above. This is the whole point of flipping
# the default: a caller that forgets the keyword gets the fix anyway.
_328_sp_default = optimization._speedup(_328_before, _328_after)
check("  ...and _speedup(before, after) with NO comparable= defaults to the "
      "SAME tested pool (1.25x, sizes 1000/2000) -- not the wide, buggy one",
      _328_sp_default["measurable"] and _328_sp_default["ratio"] == 1.25
      and {row["n"] for row in _328_sp_default["per_size"]} == {1000, 2000},
      f"-> {_328_sp_default}")

# Control: an all-clean case (every size testable, none excluded) must be
# UNCHANGED by this fix — the filtered and unfiltered pools are identical
# when nothing was excluded, so the headline ratio does not move.
_328_clean_before = {"sizes": [1000, 2000],
                     "durations_ms": [min(_328_b1000), min(_328_b2000)],
                     "all_runs_ms": [_328_b1000, _328_b2000]}
_328_clean_after = {"sizes": [1000, 2000],
                    "durations_ms": [min(_328_a1000), min(_328_a2000)],
                    "all_runs_ms": [_328_a1000, _328_a2000]}
_328_clean_survivors, _, _ = optimization._testable_positions(_328_clean_before, _328_clean_after)
# Pre-fix, unfiltered pool, explicit (see `_328_sp_wide` above) — the point
# of this control is that it numerically AGREES with the filtered pool when
# nothing was excluded, which only holds if it is genuinely computed via the
# wide, pre-#328 path rather than happening to reuse the same default.
_328_clean_sp_wide = optimization._speedup(
    _328_clean_before, _328_clean_after,
    comparable=optimization._comparable_positions(_328_clean_before, _328_clean_after)[0])
_328_clean_sp_filtered = optimization._speedup(_328_clean_before, _328_clean_after,
                                               comparable=_328_clean_survivors)
check("control: an all-clean case (nothing excluded) is unchanged by the fix — "
      "filtered and unfiltered headline ratios agree",
      _328_clean_sp_wide["ratio"] == _328_clean_sp_filtered["ratio"] == 1.25,
      f"-> wide={_328_clean_sp_wide['ratio']} filtered={_328_clean_sp_filtered['ratio']}")

# Every size excluded -> measurable False, same "no comparable size" shape
# `_speedup` always reported, now also naming the significance-test filters.
_328_all_excluded_survivors, _, _ = optimization._testable_positions(
    {"sizes": [3000, 4000], "durations_ms": [min(_328_b3000), min(_328_b4000)],
     "all_runs_ms": [_328_b3000, _328_b4000]},
    {"sizes": [3000, 4000], "durations_ms": [min(_328_a3000), min(_328_a4000)],
     "all_runs_ms": [_328_a3000, _328_a4000]})
_328_all_excluded_sp = optimization._speedup(
    {"sizes": [3000, 4000], "durations_ms": [min(_328_b3000), min(_328_b4000)],
     "all_runs_ms": [_328_b3000, _328_b4000]},
    {"sizes": [3000, 4000], "durations_ms": [min(_328_a3000), min(_328_a4000)],
     "all_runs_ms": [_328_a3000, _328_a4000]},
    comparable=_328_all_excluded_survivors)
check("a case where EVERY size is excluded by the significance test's own "
      "filters is measurable=False, not silently falling back to the wide pool",
      _328_all_excluded_survivors == [] and _328_all_excluded_sp["measurable"] is False
      and _328_all_excluded_sp["ratio"] is None,
      f"-> {_328_all_excluded_sp}")

# THE FIX (review round 2), driven end to end through `verify_optimization`
# itself, not just the module functions directly: `speedup` and `inference`
# must be built from the SAME pool in the tool's own output, not merely when
# a test calls `_speedup`/`_infer_speedup` by hand. Same reporter shape
# (1000/2000 clean, 3000/4000 tied-and-overlapping), but 3000/4000 reuse
# `_ci843`'s overlapping samples (already proven above to route to the
# normal approximation and get excluded) instead of `_328_b3000`/`_a3000`'s
# deliberately extreme lucky-min=1 runs — those dip below
# `optimization._VISIBILITY_FLOOR_MS` (5ms) and would trigger `_timed`'s own
# rescale ladder here, which is not what this end-to-end wiring check is
# about.
_328e2e_ORIG, _328e2e_CAND = "328 e2e original", "328 e2e candidate"
_328e2e_samples = {
    _328e2e_ORIG: {1000: _328_b1000, 2000: _328_b2000, 3000: _ci843_b1, 4000: _ci843_b2},
    _328e2e_CAND: {1000: _328_a1000, 2000: _328_a2000, 3000: _ci843_a1, 4000: _ci843_a2},
}


def _mock_measure_328e2e(language, code, sizes, timeout, repeats, deadline=None, on_run=None):
    table = _328e2e_samples[code]
    for n in sizes:
        on_run(n, ok(str(n)))
    return [{"n": n, "ok": True, "duration_ms": min(table[n]), "all_runs_ms": table[n]}
            for n in sizes], None


_orig_verify_translation_328e2e = optimization.verify_translation
_orig_measure_328e2e = optimization.tools._measure
# Correctness is not what this check is about — stub it to a pass so the
# tool proceeds straight to the timing phase this test controls.
optimization.verify_translation = lambda *a, **kw: {"passed": True, "matched": 1,
                                                     "mismatched": 0, "inconclusive": 0,
                                                     "total": 1, "results": []}
optimization.tools._measure, optimization._time_in_turns = _mock_measure_328e2e, _same_times
try:
    _328e2e = optimization.verify_optimization(_328e2e_ORIG, _328e2e_CAND, "python3",
                                               sizes=[1000, 2000, 3000, 4000])
finally:
    optimization.verify_translation = _orig_verify_translation_328e2e
    optimization.tools._measure, optimization._time_in_turns = _orig_measure_328e2e, _orig_turns

check("verify_optimization's own output: speedup.ratio is the tested pool's "
      "1.25x, not an excluded size's inflated one",
      _328e2e.get("ok") is True
      and (_328e2e.get("speedup") or {}).get("ratio") == 1.25,
      f"-> {_328e2e.get('speedup')}")
check("  ...and speedup.per_size and inference.per_size name the SAME "
      "surviving sizes -- the tool wires one pool into both fields, not two",
      {row["n"] for row in _328e2e["speedup"]["per_size"]}
      == {row["size"] for row in _328e2e["inference"]["per_size"]}
      == {1000, 2000},
      f"-> speedup={_328e2e['speedup']['per_size']} "
      f"inference={_328e2e['inference']['per_size']}")


# ═══ identical before/after code is never accepted (the false-accept rate) ══
# The strongest form of the guarantee above: original and candidate are the
# SAME program, run through the REAL executor with REAL timing noise, not an
# injected sample. There is no true speedup to find, so `accepted` must be
# False regardless of what a single min-of-repeats measurement happens to
# read. Before the significance test, this was exactly the flaky case
# documented above (2/30 live runs certified). With the majority-of-sizes
# Mann-Whitney gate, a false accept requires a MAJORITY of the per-size tests to
# be wrong at once. That is rare only while the runs do not depend on when they
# were made: a machine that got faster between the original's runs and the
# candidate's made every size wrong together (THE-2219). `_time_in_turns` times
# them again in turns before anything is accepted; "timed in turns" below tests
# that without a real clock.
if executor._rust:
    _IDENTICAL = ("import sys\nn=int(sys.stdin.readline())\ns=0\n"
                  "for i in range(n): s+=i\nprint(s)")
    _ident = optimization.verify_optimization(_IDENTICAL, _IDENTICAL, "python3",
                                              test_inputs=["10", "100"],
                                              sizes=[50000, 100000, 150000])
    check("identical before/after code is never accepted",
          _ident.get("accepted") is False,
          f"-> accepted={_ident.get('accepted')} "
          f"ratio={(_ident.get('speedup') or {}).get('ratio')} "
          f"inference={_ident.get('inference')}")
else:
    print("SKIP identical-code false-accept-rate check (no native executor built)")


# ═══ shared budget-aware calibration for the two live O(k)->O(1) tests ═════
# Both the O(n)->O(1) (python, below) and the O(n^2)->O(1) (c, further down)
# live tests pick their sizes from a unit calibrated AT TEST TIME against
# this host's own spawn overhead — a fixed default was measured, twice, to
# blow the tool's own `_MEASUREMENT_BUDGET_S` on a slow hosted runner (see
# the `_QUAD_SIZES` comment further down for the incident this closes; the
# python test hit the SAME failure mode on a hosted Windows sandbox runner
# on 2026-09-08, PR #301: one of its four FIXED sizes fell below the
# visibility/tie floor there, leaving 3 counted sizes, the unanimity regime,
# and a genuine 12.85x win refused).
#
# The old calibration DOUBLED the unit until it cleared a floor with no idea
# what that would cost: a slow-spawning runner's floor-clearing unit, grown
# 2x at a time, could overshoot by up to 2x (linear payload) or 4x
# (quadratic — cost is the SQUARE of the size ratio), and the four sizes
# built off that oversized unit could then exceed the whole measurement
# budget outright ("baseline measurement failed: measurement deadline
# exceeded"). Fixed by PROJECTING the whole call's cost from each candidate
# unit before growing to it, in narrower 1.5x steps, and refusing to grow
# past a unit whose projection would exceed half the budget — the other
# half stays margin for the sizes actually measuring slower than the
# straight-line projection, real jitter, and the correctness check.
#
# `exponent` is 1 for a linear baseline (cost ~ size/unit) and 2 for a
# quadratic one (cost ~ (size/unit)**2); everything else is shared.
_CALIB_MULTIPLIERS = (1, 1.4, 1.7, 2)
_CALIB_GROWTH = 1.5
_CALIB_MAX_STEPS = 14
_CALIB_PROJECTION_BOUND_S = optimization._MEASUREMENT_BUDGET_S * 0.5


def _calib_project_total_s(unit_ms: float, cand_ms: float, exponent: int) -> float:
    """Project verify_optimization's whole wall time from one calibrated
    unit, before spending it: the baseline's cost at `unit * m` scales as
    `unit_ms * m**exponent`, so the baseline arm across all four
    `_CALIB_MULTIPLIERS` costs `REPEATS * unit_ms * sum(m**exponent)`; the
    O(1) candidate arm costs `REPEATS * 4 * cand_ms` regardless of size
    (constant per run); one extra baseline-sized allowance covers a single
    `_align_sizes`/`_timed` rescale round (the mocked test further below
    shows a real baseline CAN need one). A win is timed twice: once to find it,
    and once in turns to confirm it (`_time_in_turns`).
    """
    sum_mult_pow = sum(m ** exponent for m in _CALIB_MULTIPLIERS)
    baseline_s = optimization.REPEATS * unit_ms * sum_mult_pow / 1000.0
    candidate_s = optimization.REPEATS * len(_CALIB_MULTIPLIERS) * cand_ms / 1000.0
    rescale_allowance_s = baseline_s / len(_CALIB_MULTIPLIERS)
    return 2 * (baseline_s + candidate_s) + rescale_allowance_s


def _calibrate_unit(probe_fn, cand_ms: float, unit0: int, exponent: int) -> dict:
    """Grow `unit0` in `_CALIB_GROWTH`x steps until `probe_fn(unit)` clears
    `max(150ms, 10x candidate)`, projecting the cost of the NEXT step before
    taking it and refusing to grow past `_CALIB_PROJECTION_BOUND_S` (50% of
    `_MEASUREMENT_BUDGET_S`). Returns a dict rather than a tuple so the
    calibration log line and the SKIP diagnostic can both read it by name.
    """
    floor_ms = max(150.0, 10.0 * cand_ms)
    unit = unit0
    unit_ms = probe_fn(unit)
    steps = 0
    while (unit_ms is None or unit_ms < floor_ms) and steps < _CALIB_MAX_STEPS:
        # Extrapolate the NEXT unit's cost from the current measurement
        # rather than probing it first: growing size by `_CALIB_GROWTH`
        # scales a linear cost by the same factor and a quadratic one by
        # its square — `_CALIB_GROWTH ** exponent` covers both — so a step
        # that would already blow the budget is skipped without spending
        # the wall time to confirm it.
        # Where the full step is too much, one that just clears the floor may do.
        to_floor = (1.15 * floor_ms / (unit_ms or 1.0)) ** (1 / exponent)
        growth = next((g for g in (_CALIB_GROWTH, min(_CALIB_GROWTH, to_floor))
                       if _calib_project_total_s((unit_ms or 1.0) * g ** exponent, cand_ms, exponent)
                       <= _CALIB_PROJECTION_BOUND_S), None)
        if growth is None:
            break
        unit = int(unit * growth) + 1
        unit_ms = probe_fn(unit)
        steps += 1
    projection_s = _calib_project_total_s(unit_ms or 0.0, cand_ms, exponent)
    floor_met = unit_ms is not None and unit_ms >= floor_ms
    return {"unit": unit, "unit_ms": unit_ms, "steps": steps, "floor_ms": floor_ms,
           "cand_ms": cand_ms, "projection_s": projection_s, "floor_met": floor_met,
           "sizes": [int(unit * m) for m in _CALIB_MULTIPLIERS]}


_calib = _calibrate_unit(lambda unit: 280 * (unit / 1000) ** 2, 29, 1000, 2)
check("calibration: a smaller step is taken where the full one would cost too much",
      _calib["floor_met"] and _calib["projection_s"] < _CALIB_PROJECTION_BOUND_S, f"-> {_calib}")
_calib = _calibrate_unit(lambda unit: 900 * (unit / 1000) ** 2, 200, 1000, 2)
check("  ...and none where even that would", not _calib["floor_met"] and _calib["steps"] == 0, f"-> {_calib}")


def _print_calib_skip(label: str, calib: dict) -> None:
    print(f"[calibration:{label}] SKIP: could not reach the {calib['floor_ms']:.0f}ms floor "
         f"within {_CALIB_PROJECTION_BOUND_S:.0f}s (50% of the "
         f"{optimization._MEASUREMENT_BUDGET_S:.0f}s measurement budget) -- "
         f"candidate={calib['cand_ms']:.1f}ms best achievable baseline_unit="
         f"{calib['unit_ms']}ms at unit={calib['unit']} (after {calib['steps']} "
         f"growth step(s)) projected_total={calib['projection_s']:.1f}s. This runner's "
         f"spawn overhead is too large to run a decisive measurement inside budget; a "
         f"doomed measurement is not attempted.")


def _print_calib_per_size(label: str, calib: dict, exponent: int, result: dict) -> None:
    """Per-size PROJECTED (from the calibration unit) vs ACTUAL (from the
    call's own reported timings) durations, printed unconditionally so a
    future runner-speed incident is diagnosable from the CI log alone
    without needing to reproduce it."""
    actual_by_n = {row["n"]: row for row in (result.get("speedup") or {}).get("per_size", [])}
    for n, m in zip(calib["sizes"], _CALIB_MULTIPLIERS):
        projected_before_ms = calib["unit_ms"] * (m ** exponent)
        row = actual_by_n.get(n)
        actual = (f"before={row['before_ms']}ms after={row['after_ms']}ms ratio={row['ratio']}"
                 if row else "excluded (see inference.sizes_below_floor)")
        print(f"[calibration:{label}] n={n} projected_before={projected_before_ms:.1f}ms "
             f"projected_after={calib['cand_ms']:.1f}ms actual: {actual}")


# ═══ the gates are callable on their own, with no model anywhere ═══════════
# They used to run only as the second half of a tool that first asked a
# separately configured model to write the candidate. The caller of this server
# IS a language model; making it supply the candidate removes the dependency
# and puts the strongest model in the loop in charge of the creative half.
if executor._rust:
    SRC = "import sys\nn=int(sys.stdin.readline())\nprint(n*2)"
    GOOD = 'const n=+require("fs").readFileSync(0,"utf8").trim();console.log(n*2)'

    r = translation.verify_translation("python3", SRC, "node", GOOD, ["3", "7", "0"])
    check("a correct port passes", r.get("passed") is True, f"-> {r.get('summary')}")
    r = translation.verify_translation("python3", SRC, "node", "console.log(1)", ["3", "7"])
    check("a wrong port fails", r.get("passed") is False)

    # `s+=i` once per element left the two SMALLEST sizes here close enough to
    # the process-startup/scheduling floor that a contended sandbox runner
    # could not tell before from after: observed on a hosted macOS runner
    # (twice — main at 541528b and a later PR, both in ci-python's sandbox
    # job), n=200000 measured p~0.38-0.65 (indistinguishable from noise) and
    # n=400000 measured p~0.058-0.11 (short of alpha=0.05), while the two
    # LARGEST sizes were decisive every time (p<0.03). The measured median
    # ratio (1.9-2.4x) still cleared min_speedup on all of these — this was
    # exactly the "ratio clears the threshold but the significance test
    # correctly refuses to certify it as real" case the majority-of-sizes
    # gate exists to catch, not a bug in the gate (see `_accept_decision`).
    #
    # Fix: give the SAME O(n)->O(1) win ~10x more work per element (an inner
    # loop, unrolled, accumulating the same sum ten times over and dividing
    # the total back down) so even the SMALLEST tested size's baseline
    # duration comfortably clears the noise floor rather than sitting on it —
    # a large effect at EVERY size, not a bigger `min_speedup` or a weaker
    # acceptance rule. Measured locally (nice -n 19, a saturating CPU load on
    # every core): the unmodified pair accepted 2/20 runs; this pair accepted
    # 20/20, every one of them with a majority of sizes significant and most
    # with all four.
    SLOW = ("import sys\nn=int(sys.stdin.readline())\ns=0\n"
            "for i in range(n):\n"
            "    for _ in range(10):\n"
            "        s+=i\n"
            "print(s//10)")
    FAST = "import sys\nn=int(sys.stdin.readline())\nprint(n*(n-1)//2)"

    # SIZES used to be the four FIXED numbers above (200000, 400000, 800000,
    # 1600000). A hosted Windows sandbox runner (PR #301, 2026-09-08, docs-only
    # change — nothing product-side moved) still refused this genuine win:
    # "ratio=12.85 ... 2/3 size(s) reject the null" — one of the four fixed
    # sizes fell below the visibility/tie floor on that runner (heavier
    # spawn/scheduling jitter than this box), leaving 3 counted sizes, the
    # unanimity regime, and a real 12.85x speedup sunk by the one size that
    # stayed noisy. Same root cause as `_QUAD_SIZES` below (a hardware-
    # dependent floor, not a code bug) so it gets the same fix: calibrate
    # the unit against this host's own spawn overhead via `_calibrate_unit`
    # (see the shared comment above) instead of hardcoding it.
    def _lin_probe_ms(code, n, reps=3, timeout=60):
        vals = []
        for _ in range(reps):
            r = executor.execute("python3", code, stdin=f"{n}\n", timeout=timeout)
            d = r.get("duration_ms")
            if d is not None:
                vals.append(d)
        return min(vals) if vals else None

    _lin_cand_ms = _lin_probe_ms(FAST, 2000) or 10.0
    _lin_calib = _calibrate_unit(lambda n: _lin_probe_ms(SLOW, n), _lin_cand_ms,
                                 200000, exponent=1)
    print(f"[calibration:lin] unit={_lin_calib['unit']} "
          f"(after {_lin_calib['steps']} 1.5x growth step(s), cap {_CALIB_MAX_STEPS}) "
          f"baseline@unit={_lin_calib['unit_ms']}ms candidate={_lin_cand_ms}ms "
          f"floor={_lin_calib['floor_ms']}ms "
          f"projected_total={_lin_calib['projection_s']:.1f}s "
          f"bound={_CALIB_PROJECTION_BOUND_S:.1f}s sizes={_lin_calib['sizes']}")

    if not _lin_calib["floor_met"]:
        _print_calib_skip("lin", _lin_calib)
        print("SKIP real O(n)-vs-O(1) wall-time measurement (calibration could not meet "
              "the budget-aware floor on this runner)")
    else:
        SIZES = _lin_calib["sizes"]
        _lin_t0 = time.perf_counter()
        o = optimization.verify_optimization(SLOW, FAST, "python3",
                                             test_inputs=["10", "100", "1000"], sizes=SIZES)
        _lin_wall_s = time.perf_counter() - _lin_t0
        _print_calib_per_size("lin", _lin_calib, 1, o)
        check("a real O(n)->O(1) win is accepted", o.get("accepted") is True,
              f"-> ratio={(o.get('speedup') or {}).get('ratio')} {o.get('reason')!r}")
        check("  ...and equivalence was checked first",
              (o.get("verification") or {}).get("passed") is True)
        # `_fwer_satisfied` on the reported counts, not a hand-rolled "majority
        # of sizes" check — mirrors `_QUAD_SIZES`' assertion further down and
        # for the same reason: assert exactly the rule `_accept_decision`
        # applied, whichever regime (unanimity at <=3 counted, Bonferroni-
        # corrected majority above that) the surviving sizes landed in.
        _lin_inf = o.get("inference") or {}
        check("  ...and the reported inference satisfies the tool's own "
              "family-wise rule for however many sizes survived",
              optimization._fwer_satisfied(_lin_inf.get("sizes_total", 0),
                                           _lin_inf.get("sizes_rejecting", 0),
                                           _lin_inf.get("correction"))
              and _lin_inf.get("sizes_total", 0) >= optimization._MIN_COUNTED_SIZES
              and _lin_inf.get("correction") == (
                  "bonferroni" if _lin_inf.get("sizes_total", 0) > optimization._FWER_UNANIMITY_MAX
                  else "unanimity"),
              f"-> correction={_lin_inf.get('correction')} "
              f"{_lin_inf.get('sizes_rejecting')}/{_lin_inf.get('sizes_total')} "
              f"below_floor={len(_lin_inf.get('sizes_below_floor') or [])}")
        # Wall bound derived from the PROJECTION when it stayed comfortably
        # under budget (see item 4 of the `_QUAD_SIZES` fix below), not a
        # flat budget+overhead bound in every case: a linear payload's
        # projection is far below 50% of budget almost always, so a bound
        # that scales with what was actually projected catches a real
        # regression (the tool running far longer than its own calibration
        # predicted) that a fixed `_MEASUREMENT_BUDGET_S + 30` bound is too
        # loose to ever notice.
        _lin_wall_bound_s = _lin_calib["projection_s"] * 2.0 + 20.0
        check("  ...and the REAL wall time stays within 2x its own projection "
              "plus a fixed overhead allowance",
              _lin_wall_s < _lin_wall_bound_s,
              f"-> wall={_lin_wall_s:.1f}s bound={_lin_wall_bound_s:.1f}s "
              f"projected={_lin_calib['projection_s']:.1f}s")

    # The ORIGINAL, weaker O(n)->O(1) pair (before #272 gave it ~10x more
    # work per element to work around this exact bug in the TEST rather than
    # the product) -- `git show e2067cb2^:tests/test_translation_verify.py`.
    # This is the candidate pair that flaked on hosted macOS CI: `s+=i` once
    # per element left the two SMALLEST of four sizes close enough to
    # process-startup/scheduling noise that the OLD combined auto-scale floor
    # never rescaled them (the largest size alone cleared it), so the
    # significance test saw only 2/4 decisive sizes and correctly called a
    # real 1.9-2.4x speedup "could be noise". The per-size floor fix rescales
    # EVERY size until IT is visible, independent of how big the others are —
    # measured on this box, 20 runs under `nice -n 19` plus a saturating CPU
    # load on every core: 13/20 accepted, up from 2/20 on the unfixed
    # product (see CHANGELOG.md). NOT asserted here as a hard live check,
    # deliberately: this candidate pair sits close enough to the noise floor
    # by construction (that is WHY #272 replaced it for the CI-gated test
    # above) that even the fix does not make EVERY run decisive on a shared,
    # variably-loaded runner — an unconditional `accepted is True` here would
    # reintroduce exactly the flaky live-CI assertion #272 existed to remove,
    # now on a different candidate pair. The heavier SLOW/FAST pair above
    # (which the fix does not need to rescue — it was already comfortably
    # over the old COMBINED floor at every size) stays the CI-gated live
    # evidence that a real win is accepted; the deterministic mocked tests
    # elsewhere in this file are what actually pin the per-size floor
    # mechanism down.

    # The unchanged-candidate rejection is asserted DETERMINISTICALLY above
    # (the "false-accept rate" section), and again LIVE further above with
    # identical code — not here: a live FAST-vs-FAST timing measures noise
    # (identical O(1) code, runtime dominated by process-startup jitter) and
    # its median ratio occasionally exceeds min_speedup on its own, which is
    # exactly the case the significance test (already exercised in the other
    # two spots) is for. The rejections below carry what an optimiser that
    # fabricates wins cannot: WHICH gate failed.
    o = optimization.verify_optimization(SLOW, "print(999)", "python3",
                                         test_inputs=["10", "100"])
    check("a faster-but-wrong candidate is rejected on correctness",
          o.get("accepted") is False and o.get("reason") == "not equivalent",
          f"-> {o.get('reason')!r}")
    check("  ...and its speed was never measured", "speedup" not in o,
          "-> a faster wrong answer is not an optimisation")
    check("  ...and inference was never run either",
          "inference" not in o, "-> a faster wrong answer is not an optimisation")
else:
    print("SKIP live verification gates (no native executor built)")


# ═══ a REAL O(n^2) baseline vs a REAL O(1) candidate, at CALIBRATED sizes ══
# The mocked test above pins the ALIGNMENT INVARIANT down deterministically;
# this measures the thing that invariant protects — REAL wall time — with a
# real payload instead of a duration pinned below the floor. The
# `mcp_middleware.TOOL_TIMEOUTS["verify_optimization"]` comment's "~27s worst
# case" was measured with every reported duration pinned below the floor (so
# the rescale ladder ran its full budget purely on subprocess-spawn cost);
# it does not bound a baseline whose measured time actually GROWS with n —
# exactly the shape this test uses.
#
# `original` is a genuine O(n^2): a `volatile` accumulator defeats the
# compiler's usual strength-reduction of a trivial counting loop into a
# closed form (`gcc -O2` — see codecalc/registry.py — will otherwise fold
# `for i: for j: s+=1` into `s = n*n` and the "baseline" would silently
# become O(1) too). `candidate` keeps a small FIXED (n-independent) busy-loop
# pad: the asymmetric visibility rule (this fix) no longer needs padding to
# avoid a false EXCLUSION, but an unpadded candidate's own duration can still
# occasionally dip below the floor on ONE size purely from subprocess-spawn
# jitter (measured directly: happened during this fix's own development),
# triggering a real rescale that can VALIDATE at a size the real O(n^2)
# baseline then gets grown up to and cannot afford — the padding keeps the
# candidate's duration a stable, comfortable margin above the floor so that
# alignment path is never exercised by accident; the mocked test above pins
# the exhausted-candidate path deterministically instead.
#
# Sizes are CALIBRATED AT TEST TIME, not hardcoded, after this exact test
# failed on a hosted macOS runner: the previous fixed default sizes
# ([2000, 5000, 10000, 20000]) measured a real but weak 1.55x with NO sizes
# excluded, i.e. even the BASELINE's smallest size was too small next to
# that runner's (higher) subprocess-spawn overhead to produce a decisive
# signal — a hardware-dependent flake, not a code bug. Fixed here with the
# simplest calibration that works: probe the baseline at the smallest
# default size (2000), double it until its duration clears 50ms (10x
# `_VISIBILITY_FLOOR_MS`), capped at 8 doublings, then scale the other three
# default-ratio sizes (2.5x/5x/10x) off that same calibrated unit. Printed
# UNCONDITIONALLY (not just on failure) so a CI failure on a
# differently-calibrated runner is diagnosable from the log alone.
#
# WHY FOUR sizes, and why the spacing/floor changed again on 2026-09-08:
# `optimization._fwer_correction` splits on `_FWER_UNANIMITY_MAX` (3) — at
# <= 3 COUNTED sizes, `_accept_decision` demands EVERY one reject
# (unanimity); above that it needs only a Bonferroni-corrected MAJORITY
# (3-of-4 at alpha/4=0.0125). Calibrating four raw sizes is meant to land
# in the second, more forgiving regime — but a hosted Windows sandbox
# runner still false-rejected a genuine 26x win: one of the four sizes (not
# the noisy one) dropped OUT of the counted set — a tie routed to the
# normal approximation with overlapping ranges, gate (b) in
# `_infer_speedup` — under that runner's heavier jitter, leaving only 3
# counted and flipping the regime back to unanimity. The one size that
# stayed counted and measured noisy (n=5 vs 5, exact p=0.0754 — real
# separation, ratio 12.97x, just not decisive at REPEATS=5) was then enough
# on its own to sink a win the majority regime would have tolerated. The
# fix is NOT a looser product rule (a separate decision, deliberately not
# made here) — it is keeping all FOUR calibrated sizes reliably IN the
# counted set, so this live test actually exercises the Bonferroni-majority
# regime the tool's own default call uses, where a single noisy size (like
# the 0.0754 one) is exactly what 3-of-4 is designed to tolerate. Narrower
# multiplier spacing — (1, 1.4, 1.7, 2) rather than the previous (1, 1.5,
# 2, 3) — and a wider calibration margin (see the floor calculation below)
# both cut the chance that the smallest size's margin over the
# visibility/tie floor erodes under jitter and gets excluded. Measured on
# this box under real host contention (`nice -n 19`, shared with other
# concurrent load — see CHANGELOG/PR description for the exact counts): the
# OLD (1, 1.5, 2, 3) / 6x-floor calibration accepted 5/10 (two of the five
# non-accepts were outright measurement timeouts under that contention, not
# this gate); the NEW (1, 1.4, 1.7, 2) / 10x-floor calibration accepted
# 10/10, every run landing on `correction: bonferroni` with all four sizes
# counted.
if executor._rust:
    _QUAD_BASE = (
        "#include <stdio.h>\n"
        "int main(){\n"
        "    long long n; if (scanf(\"%lld\", &n) != 1) return 1;\n"
        "    if (n < 0) n = 0;\n"
        "    volatile long long s = 0;\n"
        "    for (long long i = 0; i < n; i++) {\n"
        "        for (long long j = 0; j < n; j++) {\n"
        "            s += 1;\n"
        "        }\n"
        "    }\n"
        "    printf(\"%lld\\n\", (long long)s);\n"
        "    return 0;\n"
        "}\n")
    _QUAD_CAND = (
        "#include <stdio.h>\n"
        "int main(){\n"
        "    long long n; if (scanf(\"%lld\", &n) != 1) return 1;\n"
        "    if (n < 0) n = 0;\n"
        "    volatile long long pad = 0;\n"
        "    for (long long k = 0; k < 800000; k++) pad += 1;\n"
        "    printf(\"%lld\\n\", n*n);\n"
        "    return 0;\n"
        "}\n")

    def _quad_probe_ms(code, n, reps=3, timeout=20):
        vals = []
        for _ in range(reps):
            r = executor.execute("c", code, stdin=f"{n}\n", timeout=timeout)
            d = r.get("duration_ms")
            if d is not None:
                vals.append(d)
        return min(vals) if vals else None

    # Calibrate against BOTH arms: the unit size must make the baseline
    # cost at least 150ms AND at least 10x what the O(1) candidate costs on
    # this host (spawn overhead plus its fixed pad). A hosted macOS runner
    # probed the baseline at 51ms, then measured it at 34ms against a 14ms
    # candidate at the smallest size: p=0.93 there, so the majority rule
    # still accepted (3/4) but the smallest size was pure spawn jitter. A
    # single absolute threshold cannot know the host's spawn cost; the
    # candidate probe does. Raised from 100ms/6x (this test's margin before
    # 2026-09-08) to 150ms/10x: a thinner margin let the smallest size's
    # tie/overlap exclusion (gate (b) in `_infer_speedup`) trigger under
    # heavier runner jitter, which is what actually shrank the counted set
    # from four to three that day, not the arithmetic ratio (a genuine 26x).
    #
    # The DOUBLING loop that used to grow the unit here had no notion of the
    # measurement budget: it only looked at the floor. A hosted Windows
    # sandbox runner (PR #299) then doubled the unit six times (2000 ->
    # 128000, because its slow candidate probe raised the floor) and the
    # four resulting sizes ([128000, 179200, 217600, 256000]) blew straight
    # through `_MEASUREMENT_BUDGET_S` ("baseline measurement failed:
    # measurement deadline exceeded before n=256000 could run", wall=160s);
    # a hosted macOS runner hit the same failure mode doubling to 64000
    # earlier still. `_calibrate_unit` (shared with the O(n)->O(1) test
    # above) fixes both defects at once: 1.5x steps instead of 2x (a
    # QUADRATIC payload squares the spread, so a doubling could overshoot
    # the floor by up to 4x — a 1.5x step overshoots by at most 2.25x), and
    # a cost PROJECTION checked before every growth step, refusing to grow
    # past whatever unit would blow half of `_MEASUREMENT_BUDGET_S`.
    _quad_cand_ms = _quad_probe_ms(_QUAD_CAND, 2000) or 10.0
    _quad_calib = _calibrate_unit(lambda n: _quad_probe_ms(_QUAD_BASE, n), _quad_cand_ms,
                                  2000, exponent=2)
    # (1, 1.4, 1.7, 2) keeps the largest size at 4x the unit's work —
    # narrower than the (1, 1.5, 2, 3) this test used before 2026-09-08 (9x
    # the unit's work at the largest size), which left the smallest size's
    # margin over the visibility/tie floor thin enough to erode under a
    # noisy runner (see the calibration comment above).
    _QUAD_SIZES = _quad_calib["sizes"]
    print(f"[calibration:quad] unit={_quad_calib['unit']} "
          f"(after {_quad_calib['steps']} 1.5x growth step(s), cap {_CALIB_MAX_STEPS}) "
          f"baseline@unit={_quad_calib['unit_ms']}ms candidate={_quad_cand_ms}ms "
          f"floor={_quad_calib['floor_ms']}ms "
          f"projected_total={_quad_calib['projection_s']:.1f}s "
          f"bound={_CALIB_PROJECTION_BOUND_S:.1f}s sizes={_QUAD_SIZES}")

    if not _quad_calib["floor_met"]:
        _print_calib_skip("quad", _quad_calib)
        print("SKIP real O(n^2)-vs-O(1) wall-time measurement (calibration could not meet "
              "the budget-aware floor on this runner)")
    else:
        _quad_t0 = time.perf_counter()
        _quad_result = optimization.verify_optimization(
            _QUAD_BASE, _QUAD_CAND, "c", test_inputs=["0", "1", "10", "100"],
            sizes=_QUAD_SIZES)
        _quad_wall_s = time.perf_counter() - _quad_t0
        print(f"[calibration:quad] verify_optimization: ok={_quad_result.get('ok')} "
              f"accepted={_quad_result.get('accepted')} "
              f"speedup={_quad_result.get('speedup')} "
              f"inference_totals=({(_quad_result.get('inference') or {}).get('sizes_rejecting')}/"
              f"{(_quad_result.get('inference') or {}).get('sizes_total')}) "
              f"wall={_quad_wall_s:.1f}s")
        _print_calib_per_size("quad", _quad_calib, 2, _quad_result)

        check("a real O(n^2)->O(1) win at CALIBRATED sizes is accepted",
              _quad_result.get("ok") is True and _quad_result.get("accepted") is True,
              f"-> ok={_quad_result.get('ok')} accepted={_quad_result.get('accepted')} "
              f"reason={_quad_result.get('reason')!r} error={_quad_result.get('error')!r} "
              f"code={_quad_result.get('code')!r} sizes={_QUAD_SIZES} wall={_quad_wall_s:.1f}s")
        # This is the one assertion the 2026-09-08 incident actually broke, and
        # the only thing worth asserting about HOW it passed is what the tool
        # itself required — not a stronger claim this test cannot honestly make
        # on every run. The old version asserted `sizes_total == 4` and
        # `sizes_below_floor == []`, which turned a single excluded size (see
        # the calibration comment above) into a hard test FAILURE independent
        # of `accepted`. A first rewrite asserted `correction == "bonferroni"`,
        # which in a four-size test is the SAME condition spelled differently
        # (only four counted sizes reach the Bonferroni regime), as review
        # pointed out with a synthetic two-survivor accept that it still
        # failed. So assert exactly the rule `_accept_decision` applied, under
        # whichever regime the surviving sizes landed in: `_fwer_satisfied` on
        # the reported counts, at least two counted sizes (the tool's own
        # floor), and the reported regime consistent with the count. Which
        # regime that was on a given run is reported in the detail, not
        # asserted.
        _quad_inf = _quad_result.get("inference") or {}
        check("  ...and the reported inference satisfies the tool's own "
              "family-wise rule for however many sizes survived",
              optimization._fwer_satisfied(_quad_inf.get("sizes_total", 0),
                                           _quad_inf.get("sizes_rejecting", 0),
                                           _quad_inf.get("correction"))
              and _quad_inf.get("sizes_total", 0) >= optimization._MIN_COUNTED_SIZES
              and _quad_inf.get("correction") == (
                  "bonferroni" if _quad_inf.get("sizes_total", 0) > optimization._FWER_UNANIMITY_MAX
                  else "unanimity"),
              f"-> correction={_quad_inf.get('correction')} "
              f"{_quad_inf.get('sizes_rejecting')}/{_quad_inf.get('sizes_total')} "
              f"below_floor={len(_quad_inf.get('sizes_below_floor') or [])}")
        check("  ...ratio measured, not asserted",
              isinstance((_quad_result.get("speedup") or {}).get("ratio"), (int, float))
              and _quad_result["speedup"]["ratio"] > 1,
              f"-> {_quad_result.get('speedup')}")
        # mcp_middleware.TOOL_TIMEOUTS["verify_optimization"] = 180 (see that
        # table's comment, corrected alongside this fix). The bound used to be
        # a flat `_MEASUREMENT_BUDGET_S + 30` regardless of how cheap the
        # calibration itself projected the call to be — honest as a ceiling
        # (it is still what a caller with no calibration would need to
        # tolerate) but too loose to catch a REGRESSION on a normal-speed
        # runner, where the projection sits far under the budget and the call
        # ought to land close to it. Since calibration only reaches this
        # branch when its projection is <= 50% of budget (`floor_met`), a
        # bound derived from that projection (2x it, plus a fixed 20s
        # overhead for the correctness check and process spawns) is a
        # tighter, still-honest bound in the common case.
        _quad_wall_bound_s = _quad_calib["projection_s"] * 2.0 + 20.0
        check("  ...and the REAL wall time stays within 2x its own projection "
              "plus a fixed overhead allowance (and so under the 180s tool deadline)",
              _quad_wall_s < _quad_wall_bound_s,
              f"-> wall={_quad_wall_s:.1f}s bound={_quad_wall_bound_s:.1f}s "
              f"projected={_quad_calib['projection_s']:.1f}s "
              f"(180s deadline, margin={180.0 - _quad_wall_s:.0f}s)")
else:
    print("SKIP real O(n^2)-vs-O(1) wall-time measurement (no native executor built)")


# ═══ _timed's OWN rescale rounds share the SAME measurement deadline as ═══
#     _align_sizes — the gap fix 2 in the review closes ══════════════════
# An earlier version of the shared budget covered only `_align_sizes`'s
# re-measurement calls; `_timed`'s own rescale rounds (on EITHER side, no
# alignment involved at all) had no equivalent backstop, so a baseline that
# needed several REAL rescale rounds could still spend `timeout x REPEATS`
# per round with nothing capping the total.
#
# Measured directly on this box (see the calibration probe above): a REAL
# compiled C payload cannot actually be forced through SEVERAL real rescale
# rounds here — subprocess-spawn overhead alone (~10ms, measured via an
# empty program) already exceeds `_VISIBILITY_FLOOR_MS` (5ms) for any n>=~10,
# so `_timed(_QUAD_BASE, "c", [1])` needed exactly ONE round (n=1 -> n=10,
# already visible) in practice, never several — an environmental fact, not
# something this test can override with a different C program. To still
# exercise and TIME several real rescale rounds deterministically, each
# mocked `tools._measure` call below actually `time.sleep`s for a duration
# standing in for genuine O(n^2) per-element cost — REAL wall-clock time is
# spent, just not by spawning an actual subprocess — while reporting "still
# below the floor" for the first three sizes tried and clearing it only on
# the fourth, the exact shape a real, very-cheap-per-element O(n^2) baseline
# at small n would produce.
_rescale_round_calls = []


def _mock_measure_multi_round(language, code, sizes, timeout, repeats, deadline=None, on_run=None):
    _rescale_round_calls.append((tuple(sizes), timeout))
    runs = []
    for n in sizes:
        real_ms = {1000: 2.0, 10000: 3.0, 100000: 4.0}.get(n, 60.0)
        for _ in range(repeats):
            time.sleep(real_ms / 1000.0)
        runs.append({"n": n, "ok": True, "duration_ms": real_ms,
                     "all_runs_ms": [real_ms] * repeats})
    return runs, None


_orig_measure_multi_round = optimization.tools._measure
optimization.tools._measure = _mock_measure_multi_round
_multi_t0 = time.perf_counter()
try:
    _multi_result = optimization._timed(
        "multi-round-baseline", "c", [1000],
        deadline=time.monotonic() + optimization._MEASUREMENT_BUDGET_S)
finally:
    optimization.tools._measure = _orig_measure_multi_round
_multi_wall_s = time.perf_counter() - _multi_t0

check("a baseline needing THREE real rescale rounds clears the floor on the "
      "fourth call (1000 -> 10000 -> 100000 -> 1000000), not silently "
      "truncated or capped at fewer rounds",
      _multi_result.get("ok") is True and _multi_result["sizes"] == [1000000]
      and _multi_result["durations_ms"][0] == 60.0,
      f"-> {_multi_result}")
check("  ...4 tools._measure calls total (initial + 3 rescale rounds) — "
      "the recomputed worst-case shape for a SINGLE size is unchanged: "
      "1 + _MAX_RESCALE_ROUNDS calls, still inside the existing 234-call "
      "ceiling for the whole verify_optimization call",
      len(_rescale_round_calls) == 4,
      f"-> {_rescale_round_calls}")
check("  ...and the REAL wall time (actual time.sleep calls, not a "
      "zero-cost mock) stays comfortably under the shared "
      "_MEASUREMENT_BUDGET_S",
      _multi_wall_s < optimization._MEASUREMENT_BUDGET_S,
      f"-> wall={_multi_wall_s:.3f}s budget={optimization._MEASUREMENT_BUDGET_S}s")


# ═══ the shared measurement-deadline guard bounds a REAL runaway ══════════
#     re-measurement ═══════════════════════════════════════════════════════
# The residual risk `_MEASUREMENT_BUDGET_S` exists for: a re-measurement
# target IS a size the other side validated (it genuinely cleared the floor
# there), but that size is still expensive for the SPECIFIC program being
# asked to run at it — a real O(n^2) baseline can be cheap for a fast
# candidate and ruinous for itself at the same n. Built directly rather than
# hoping live subprocess-spawn jitter reproduces it (it does, but not
# reliably — see the comment on this file's `_ORIG850`/`_CAND850` mock for
# why that path is tested deterministically instead): a REAL baseline
# measurement, then an alignment call against a HAND-BUILT "after" standing
# in for a candidate that validated a huge n (2,000,000 — a size the
# baseline never chose for itself), with the SAME shared deadline
# `verify_optimization` would construct passed explicitly (this call bypasses
# `verify_optimization`, so nothing computes one automatically). Before this
# fix, that could run for `timeout x REPEATS` per position (up to 150s at the
# default timeout=30) with no defence beyond a per-execution timeout that a
# slow-but-COMPLETING run never trips. With the fix, `_remeasure_positions`
# divides what's left of the shared budget (120s) across the executions it
# is about to run, so a single real O(n^2) baseline asked to run at
# 2,000,000 (4 * 10**12 operations) fails FAST with a coded, disclosed
# reason.
if executor._rust:
    # The only arm alignment ever grows is the CANDIDATE (the baseline is
    # never grown -- see _align_sizes). So the runaway this guard bounds is
    # a real-cost program in the candidate role asked to catch up to a
    # baseline n that cleared the floor: the quadratic program plays the
    # candidate, converging at n=20000, against a hand-built baseline that
    # validated n=2,000,000 (a size the quadratic program never chose).
    # Not n=2000: that takes about 1 ms, and was over the floor only while the
    # executor rounded it up to its 10 ms tick.
    _guard_after = optimization._timed(_QUAD_BASE, "c", [20000])
    check("control: the (quadratic) candidate converges immediately at n=20000",
          _guard_after.get("ok") is True and _guard_after["sizes"] == [20000],
          f"-> {_guard_after}")

    _guard_before = {"ok": True, "sizes": [2_000_000], "durations_ms": [60.0],
                     "all_runs_ms": [[58.0, 59.0, 60.0, 61.0, 62.0]]}
    _guard_deadline = time.monotonic() + optimization._MEASUREMENT_BUDGET_S

    _guard_t0 = time.perf_counter()
    _guard_before_aligned, _guard_after_aligned = optimization._align_sizes(
        _guard_before, _guard_after, "unused (baseline side is never "
        "re-measured)", _QUAD_BASE, "c", 30, deadline=_guard_deadline)
    _guard_wall_s = time.perf_counter() - _guard_t0

    check("a real re-measurement request the candidate cannot afford fails, "
          "rather than completing (or hanging) at 4*10**12 operations",
          _guard_after_aligned.get("ok") is False,
          f"-> {_guard_after_aligned}")
    check("  ...with a coded, disclosed reason naming the deadline/timeout, "
          "not a bare crash or silent hang",
          "timed out" in (_guard_after_aligned.get("error") or "")
          or "deadline" in (_guard_after_aligned.get("error") or ""),
          f"-> {_guard_after_aligned.get('error')!r}")
    check("  ...and it fails FAST: bounded by the shared _MEASUREMENT_BUDGET_S, "
          "not by timeout(30) x REPEATS(5) = 150s",
          _guard_wall_s < optimization._MEASUREMENT_BUDGET_S + 5.0,
          f"-> wall={_guard_wall_s:.1f}s (_MEASUREMENT_BUDGET_S="
          f"{optimization._MEASUREMENT_BUDGET_S}s)")
else:
    print("SKIP alignment deadline guard live check (no native executor built)")


# ── the default evidence must include the discriminating inputs ───────────
# The MCP tools defaulted to DEFAULT_EDGE_INPUTS[:4] — '', '0', '1', '-1' —
# discarding '10', '100' and '0.1\n0.2'. Float formatting is one of the most
# common genuine divergences between ports, so the default excluded the input
# most likely to find a real bug.
#
# This is the demonstration, not an argument: the port below agrees on every
# integral sum and differs only in float rendering. Under the old default it
# was CERTIFIED equivalent.
_SRC_F = "import sys\nv=[float(x) for x in sys.stdin.read().split()]\nprint(float(sum(v)))"
_TGT_F = ("const t=require('fs').readFileSync(0,'utf8').trim();\n"
          "const v=t?t.split(/\\s+/).map(Number):[];\n"
          "const s=v.reduce((a,b)=>a+b,0);\n"
          "console.log(s.toFixed(1));")

if executor.probe().get("node"):
    # 60s, not the 15s default. Three hosted Windows runs reported the input ""
    # as a difference, with nothing from Node. "" is the first input, so it is
    # Node's first start on that runner, and those steps took 23 to 40 seconds
    # longer than the usual 8: the start outlasted 15s, and a run that is stopped
    # keeps no output. Inferred from the step times; the logs did not say `ok`.
    _full = translation.verify_translation("python3", _SRC_F, "node", _TGT_F,
                                           translation.DEFAULT_EDGE_INPUTS, timeout=60)
    # The control is the deterministic property the regression concerns: the
    # old four-item slice omitted the discriminating float input. Executing the
    # slice again added no evidence and made this test depend on four extra
    # Windows runtime launches, which intermittently returned unrelated output.
    check("control: the truncated set omits the float-divergence input",
          "0.1\n0.2" not in translation.DEFAULT_EDGE_INPUTS[:4])
    check("the full set catches the float divergence the slice hid",
          _full.get("passed") is False and _full.get("mismatched") >= 1,
          f"-> passed={_full.get('passed')} mismatched={_full.get('mismatched')} "
          f"inconclusive={_full.get('inconclusive')}")
    _bad = [c for c in _full.get("cases", []) if c.get("outcome") == "mismatch"]
    check("  ...and names the input that did it",
          any("0.1" in c.get("input", "") for c in _bad),
          f"-> {[c.get('input') for c in _bad]}" if _bad else "-> no mismatch recorded")
    # The two programs agree on every other input. Kept apart from the check
    # above so that a run Node lost (#42) is seen, with both sides of the case.
    _wrong = [c for c in _bad if "0.1" not in c.get("input", "")]
    check("  ...and no input on which the two agree", not _wrong, f"-> {_wrong}")
else:
    print("SKIP float-divergence probe — node runtime not available")

# ── a lost measurement is not a divergence (#42, the flaky Windows gate) ───
# One side exits 0 with no output while the other prints something. That is the
# same missing measurement classify_case already refuses to score when BOTH
# sides are empty — the one-sided case fell through to "stdout differs" and was
# reported as positive evidence of non-equivalence, which is what made the
# Windows translation gate flaky.
#
# Driven through a stubbed _run so both branches are deterministic and need
# neither node nor the flake itself to reproduce.
_orig_run = translation._run


def _stub_run(target_outputs):
    calls = {"n": 0}

    def _run(lang, code, stdin, timeout):
        if lang == "python3":
            return {"ok": True, "stdout": "0.0", "phase": "run", "stderr": ""}
        i = calls["n"]
        calls["n"] += 1
        return {"ok": True, "stdout": target_outputs[min(i, len(target_outputs) - 1)],
                "phase": "run", "stderr": ""}
    return _run, calls


for _label, _outs, _want, _runs in [
    ("unstable runtime is INCONCLUSIVE, not a mismatch", ["", "0.0"], "inconclusive", 2),
    ("a reproducibly empty port is still a MISMATCH", ["", ""], "mismatch", 2),
    ("agreement costs no extra run", ["0.0"], "match", 1),
]:
    translation._run, _calls = _stub_run(_outs)
    try:
        _res = translation.verify_translation("python3", "s", "node", "t", [""])
    finally:
        translation._run = _orig_run
    _case = _res["cases"][0]
    check(_label, _case["outcome"] == _want and _calls["n"] == _runs,
          f"-> outcome={_case['outcome']} target_runs={_calls['n']}")

# The re-run must never turn a lost measurement into a PASS. Certifying a
# translation because the runtime produced output the second time would be the
# exact failure this repo keeps closing.
translation._run, _ = _stub_run(["", "0.0"])
try:
    _flaky = translation.verify_translation("python3", "s", "node", "t", [""])
finally:
    translation._run = _orig_run
check("an unstable runtime never certifies the translation",
      _flaky.get("passed") is False,
      f"-> passed={_flaky.get('passed')} inconclusive={_flaky.get('inconclusive')}")

# A second run that did not end, or was only partly read, is no second look.
for _label, _again, _say in (("timed out", tle(), "timed out"),
                             ("was only partly read", ok("", ok=False, output_error="read failed"), "partly read"),
                             ("never started", {"ok": False, "stdout": "", "error": "gone"}, "could not be started")):
    for _side in ("target", "source"):
        _seq = {"python3": [ok("0.0")], "node": [ok("0.0")]}
        _lang = "node" if _side == "target" else "python3"
        _seq[_lang] = [ok("0.0"), ok(""), _again]
        translation._run = lambda lang, code, stdin, timeout, _q=_seq: (
            _q[lang].pop(0) if len(_q[lang]) > 1 else _q[lang][0])
        try:
            _res = translation.verify_translation("python3", "s", "node", "t", ["1", "2"])
        finally:
            translation._run = _orig_run
        check(f"a re-run of an empty {_side} that {_label} is INCONCLUSIVE, and nothing passes",
              _res["cases"][1]["outcome"] == "inconclusive" and _say in _res["cases"][1]["reason"]
              and _res["mismatched"] == 0 and _res["matched"] == 1 and _res["passed"] is False,
              f"-> {_res['cases'][1]['outcome']} {_res['cases'][1]['reason']!r} {_res['passed']}")

# Output can be lost when both programs fail, too.
for _label, _again, _want in (("prints on a second run", rte(stdout="error: x"), "inconclusive"),
                              ("is empty again", rte(), "mismatch"), ("times out then", tle(), "inconclusive")):
    for _side in ("node", "python3"):
        _seq = {"python3": [ok("0"), rte(stdout="error: x")], "node": [ok("0"), rte(stdout="error: x")]}
        _seq[_side] = [ok("0"), rte(), _again]
        translation._run = lambda lang, code, stdin, timeout, _q=_seq: _q[lang].pop(0)
        try:
            _res = translation.verify_translation("python3", "s", "node", "t", ["1"], generate_inputs=True, min_inputs=2)
        finally:
            translation._run = _orig_run
        # on a generated input, missing evidence only costs PROVEN; a port that alone hangs fails
        _passes = _want == "inconclusive" and not (_side == "node" and _again.get("timed_out"))
        check(f"both fail and the empty side ({_side}) {_label}: {_want}, passed {_passes}",
              _res["cases"][1]["outcome"] == _want and _res["passed"] is _passes and _res["proof"] != "PROVEN"
              and _res["generated_inputs"]["set_aside"] == 0, f"-> {_res['cases'][1]['reason']!r} {_res['passed']}")

# Detector shape check: only two runs that both succeed, or both fail, qualify. A
# failure on one side only is a genuine divergence and must stay one.
_full_r = {"ok": True, "stdout": "0.0"}
_empty_r = {"ok": True, "stdout": ""}
check("vanished-output detector ignores a genuine failure",
      translation.vanished_output_side(_full_r, {"ok": False, "stdout": ""}) is None)
check("vanished-output detector ignores two empty results",
      translation.vanished_output_side(_empty_r, _empty_r) is None)
check("vanished-output detector names the empty side",
      translation.vanished_output_side(_full_r, _empty_r) == "target"
      and translation.vanished_output_side(_empty_r, _full_r) == "source")


# ═══ codecalc issue #286: _normalize folded SEVEN distinct separator ═══════
#     characters into \n via str.splitlines(), certifying byte-different ═══
#     outputs as equivalent — and the evidence shown was the NORMALIZED ════
#     string, so a reader had nothing to notice the difference with ════════
# `str.splitlines()` (the old implementation) treats VT (0x0B), FF (0x0C),
# FS/GS/RS (0x1C-0x1E), NEL (0x85), U+2028 LINE SEPARATOR and U+2029
# PARAGRAPH SEPARATOR as line boundaries, same as a real `\n` — so a source
# printing one of them and a port printing `\n` compared equal. Each is
# checked individually: a single shared assertion across all seven would not
# show WHICH one a future regression broke.
_EXOTIC_SEPARATORS = [
    ("VT 0x0B", "\x0b"),
    ("FF 0x0C", "\x0c"),
    ("FS 0x1C", "\x1c"),
    ("GS 0x1D", "\x1d"),
    ("RS 0x1E", "\x1e"),
    ("NEL U+0085", "\x85"),
    ("LINE SEPARATOR U+2028", " "),
    ("PARAGRAPH SEPARATOR U+2029", " "),
]
for _sep_label, _sep in _EXOTIC_SEPARATORS:
    check(f"#286 {_sep_label}: _normalize leaves it untouched, not folded to \\n",
          translation._normalize(f"A{_sep}B") == f"A{_sep}B",
          f"-> {translation._normalize(f'A{_sep}B')!r}")
    _outcome, _reason = classify_case(ok(f"A{_sep}B"), ok("A\nB"))
    check(f"#286 {_sep_label}: a program printing it does NOT match one printing a real \\n",
          _outcome == "mismatch", f"-> {_outcome} {_reason!r}")

# The tolerated cases must still match — fixing #286 must not regress the
# actual cross-platform differences _normalize exists to absorb.
for _tol_label, _tol_a, _tol_b in [
    ("CRLF vs LF", "A\r\nB", "A\nB"),
    ("bare CR vs LF", "A\rB", "A\nB"),
    ("trailing spaces/tabs per line", "A \nB\t", "A\nB"),
    ("trailing blank lines", "A\nB\n\n\n", "A\nB"),
]:
    _tol_outcome, _ = classify_case(ok(_tol_a), ok(_tol_b))
    check(f"#286 control: {_tol_label} is STILL tolerated (still a match)",
          _tol_outcome == "match", f"-> {_tol_outcome} ({_tol_a!r} vs {_tol_b!r})")

# What the tolerance does not list is a difference (THE-2136): spaces, tabs and
# blank lines before the first text were dropped too, on neither document's word.
for _lead_label, _lead_a, _lead_b in [
    ("leading spaces", "  A\nB", "A\nB"),
    ("a leading tab", "\tA", "A"),
    ("leading blank lines", "\n\nA\nB", "A\nB"),
    ("a leading line of spaces", "   \nA", "A"),
]:
    check(f"{_lead_label}: a mismatch",
          classify_case(ok(_lead_a), ok(_lead_b))[0] == "mismatch", f"-> {_lead_a!r} vs {_lead_b!r}")
check("output of only spaces and blank lines is still no output",
      classify_case(ok(" \n\t\n"), ok(""))[0] == "inconclusive")

# End to end, the issue's own repro shape, on BOTH execution backends: a
# source printing U+2028 and a port printing a real `\n` must be a MISMATCH,
# never `cross_checked`, and the case's RAW stdout must show what the
# normalized stdout alone would have erased. Node is present on this host;
# skip cleanly rather than failing the whole suite on an unrelated
# environment gap if it is ever absent.
#
# The source writes the U+2028 through `sys.stdout.buffer` (raw bytes, the
# reporter's own `b"A\xe2\x80\xa8B\n"`), NOT `sys.stdout.write("A\u2028B\n")`
# (text mode): a text-mode write encodes through the child's stdout codec,
# which on Windows is the console code page, not UTF-8 — neither backend
# sets PYTHONUTF8/PYTHONIOENCODING — so `sys.stdout.write` raised
# UnicodeEncodeError there and the source side produced nothing at all
# (observed on windows-latest CI, py3.11 and py3.14: source stdout/stdout_raw
# both `''`). Writing the bytes directly bypasses that codec on every
# platform, matching the byte stream the issue itself reports.
if executor.probe().get("node"):
    _SRC_286 = 'import sys\nsys.stdout.buffer.write(b"A\\xe2\\x80\\xa8B\\n")'
    _TGT_286 = 'process.stdout.write("A\\nB\\n")'
    for _backend_name, _force_fallback in (("rust", False), ("python fallback", True)):
        if _force_fallback and not executor._rust:
            continue  # nothing to force away from on a build with no rust binary
        _saved_rust286 = executor._rust
        if _force_fallback:
            executor._rust = None
        try:
            _r286 = translation.verify_translation(
                "python3", _SRC_286, "node", _TGT_286, [""])
        finally:
            executor._rust = _saved_rust286
        check(f"#286 {_backend_name}: source U+2028 vs target real \\n is a "
              "MISMATCH, not certified equivalent",
              _r286.get("passed") is False and _r286.get("mismatched") == 1,
              f"-> passed={_r286.get('passed')} mismatched={_r286.get('mismatched')}")
        _case286 = _r286["cases"][0]
        check(f"  ...{_backend_name}: the normalized stdout ALSO differs "
              "now (the fix itself — U+2028 is no longer folded to \\n)",
              _case286["source"]["stdout"] == "A B"
              and _case286["target"]["stdout"] == "A\nB",
              f"-> source={_case286['source']['stdout']!r} "
              f"target={_case286['target']['stdout']!r}")
        check(f"  ...{_backend_name}: and stdout_raw is exactly what each "
              "side wrote, trailing newline included",
              _case286["source"]["stdout_raw"] == "A B\n"
              and _case286["target"]["stdout_raw"] == "A\nB\n",
              f"-> source={_case286['source']['stdout_raw']!r} "
              f"target={_case286['target']['stdout_raw']!r}")

    # The MCP tool layer (server.verify_translation), the entry point the
    # issue's own repro used against the shipped 0.7.0 server.
    _srv286 = _server.verify_translation(_SRC_286, "python3", _TGT_286, "node",
                                         test_inputs=[""])
    check("#286 the MCP tool result is likewise a mismatch, never cross_checked",
          _srv286.get("passed") is False
          and _srv286.get("grade") != grades.CROSS_CHECKED,
          f"-> passed={_srv286.get('passed')} grade={_srv286.get('grade')!r}")
else:
    print("SKIP #286 end-to-end repro (node runtime not available)")


# ═══ #286's own suggestion: when normalization DOES fold a real difference ═
#     (a tolerated one), stdout_raw is where a reader sees it, since the ════
#     normalized stdout and the match verdict cannot show it by design ═════
# CRLF-vs-LF is exactly the kind of difference NORMALIZE_TOLERANCE exists to
# absorb — outcome is correctly "match", but the two programs did not write
# the same bytes, and stdout_raw is the only place that is still visible.
_a_crlf, _b_lf = ok("line one\r\nline two\r\n"), ok("line one\nline two\n")
_crlf_outcome, _ = classify_case(_a_crlf, _b_lf)
check("control: CRLF vs LF is classified a match (the tolerance working as intended)",
      _crlf_outcome == "match", f"-> {_crlf_outcome}")
# The tolerance is exercised through classify_case directly above (no
# runtime needed for that assertion); this second half drives the real
# per-case dict shape through a stubbed _run, since `stdout_raw` is built in
# `verify_translation`, not in `classify_case`.
_orig_run = translation._run
try:
    translation._run = lambda lang, code, stdin, timeout=15: (
        ok("line one\r\nline two\r\n") if lang == "python3" else ok("line one\nline two\n"))
    _crlf_r = translation.verify_translation("python3", "src", "node", "tgt", [""])
finally:
    translation._run = _orig_run
_crlf_case = _crlf_r["cases"][0]
check("the tolerated fold: outcome is match and normalized stdout is IDENTICAL",
      _crlf_case["outcome"] == "match"
      and _crlf_case["source"]["stdout"] == _crlf_case["target"]["stdout"],
      f"-> outcome={_crlf_case['outcome']} "
      f"source={_crlf_case['source']['stdout']!r} target={_crlf_case['target']['stdout']!r}")
check("  ...but stdout_raw still shows the source used CRLF and the target used LF",
      _crlf_case["source"]["stdout_raw"] == "line one\r\nline two\r\n"
      and _crlf_case["target"]["stdout_raw"] == "line one\nline two\n"
      and _crlf_case["source"]["stdout_raw"] != _crlf_case["target"]["stdout_raw"],
      f"-> source={_crlf_case['source']['stdout_raw']!r} "
      f"target={_crlf_case['target']['stdout_raw']!r}")


# ═══ #286's audit: compare_edge_cases shares _normalize AND its own ════════
#     splitlines()-based order/content comparison — both must not re-fold ══
# `compare_edge_cases` builds its exact/sorted divergence keys from
# `r["stdout"].split("\n")` (fixed alongside `_normalize` itself — it used to
# be `.splitlines()`, which would have re-folded an exotic separator into a
# line break at exactly this second call site even after `_normalize` was
# fixed). Two "languages" that differ ONLY by U+2028-vs-`\n` must diverge.
_orig_run = translation._run
try:
    translation._run = lambda lang, code, stdin, timeout=15: {
        "ok": True, "stdout": code, "verdict": "OK", "stderr": ""}
    r = compare_edge_cases({"a": "A B", "b": "A\nB"}, inputs=["i"])
    check("#286 compare_edge_cases: U+2028 vs a real \\n IS a divergence",
          r["divergence_count"] == 1, f"-> {r['divergence_count']}")
    check("  ...and both stdout_raw values are present and show the difference",
          r["results"][0]["runs"]["a"]["stdout_raw"] == "A B"
          and r["results"][0]["runs"]["b"]["stdout_raw"] == "A\nB",
          f"-> {r['results'][0]['runs']}")
finally:
    translation._run = _orig_run


# The tools must not re-introduce the slice. Checked through the SERVER layer,
# because that is the one a model calls and the one that carried the slice —
# the module function never did.
_srv = _server.verify_translation("print(1)", "python3", "console.log(1)", "node")
check("the MCP tool tests the full default set",
      _srv.get("total") == len(translation.DEFAULT_EDGE_INPUTS),
      f"-> total={_srv.get('total')} of {len(translation.DEFAULT_EDGE_INPUTS)}")

# ── THE-2129: a cut-off output is never a pass ──────────────────────────────
_cut = ok("0\n1\n", output_truncated=True)
check("a cut output is inconclusive", classify_case(_cut, _cut)[0] == "inconclusive")
check("one cut side is enough", classify_case(ok("0\n1\n"), _cut)[0] == "inconclusive")
check("a port that does not compile is still wrong",
      classify_case(_cut, compile_error())[0] == "mismatch")
_r = aggregate([("match", ""), ("inconclusive", "x")], truncated=1)
check("one cut case stops a pass", _r["passed"] is False and _r["output_truncated"] == 1
      and "limit" in (_r["reason"] or ""), f"-> {_r}")
check("inconclusive for another reason still passes",
      aggregate([("match", ""), ("inconclusive", "x")])["passed"])

_A = "for i in range(20000): print(i)"
_B = "for i in range(20000): print(i if i < 15000 else -i)"
_NODE_B = "for (let i = 0; i < 20000; i++) console.log(i < 15000 ? i : -i)"
_r = translation.verify_translation("python3", _A, "python3", _B, [""])
check("20,000 lines that differ from 15,000 do not pass",
      _r["passed"] is False and _r["output_truncated"] == 1, f"-> {_r['reason']}")
_g = grades.grade_verify_translation(_r, "python3", "python3")
check("  ...and is not graded, with the cut named",
      _g["grade"] == grades.UNGRADED and "limit" in _g["grade_basis"], _g["grade_basis"])
_v = optimization.verify_optimization(_A, _B, "python3", test_inputs=[""])
check("verify_optimization does not call a cut output a proven difference",
      _v["accepted"] is False and _v["reason"] == "equivalence not verified"
      and "limit" in _v["detail"], f"-> {_v['reason']}: {_v.get('detail')}")
if executor.probe().get("node"):
    _e = compare_edge_cases({"python3": _A, "node": _NODE_B}, [""])
    check("compare_edge_cases says it was cut",
          _e["output_truncated"] == 1 and _e["inconclusive_inputs"] == [""]
          and all(run["output_truncated"] is True for run in _e["results"][0]["runs"].values()),
          f"-> {_e.get('output_truncated')} {_e.get('inconclusive_inputs')} " + str({
              lang: {k: v for k, v in run.items() if not k.startswith("stdout")}
              for lang, run in _e["results"][0]["runs"].items()}))
    _e = compare_edge_cases({"python3": "print('a' * 500 + 'b')",
                             "node": "console.log('a'.repeat(500) + 'c')"}, [""])
    check("compare_edge_cases compares past the part it shows",
          _e["divergence_count"] == 1 and _e["output_truncated"] == 0 and _e["inconclusive_inputs"] == [],
          f"-> {_e['divergence_count']}")
else:
    print("SKIP compare_edge_cases cut cases (node runtime not available)")


# ── a certain mismatch survives a cut ───────────────────────────────────────
for _mark in ("\n…[truncated]", "\n...[truncated]"):
    check("cut: kept parts that already differ are a mismatch",
          classify_case(ok("1\n2" + _mark, output_truncated=True),
                        ok("1\n3" + _mark, output_truncated=True))[0] == "mismatch")
    check("cut: equal kept prefixes of different lengths are inconclusive",
          classify_case(ok("1\n2\n3" + _mark, output_truncated=True),
                        ok("1\n2" + _mark, output_truncated=True))[0] == "inconclusive")
    check("cut: a printed marker never makes a match",
          classify_case(ok("1" + _mark, output_truncated=True),
                        ok("1" + _mark, output_truncated=True))[0] == "inconclusive")
check("cut: one side failed and the other succeeded is a mismatch",
      classify_case(ok("1", output_truncated=True), rte())[0] == "mismatch"
      and classify_case(rte(output_truncated=True), ok("1"))[0] == "mismatch")
check("cut: two failures after different output are a difference too, however stderr was cut",
      classify_case(rte(stdout="1", output_truncated=True), rte(stdout="2"))[0] == "mismatch")

_FLOOD = "import sys\nsys.stderr.write('x' * 200000)\nprint({})"
_r = translation.verify_translation("python3", _FLOOD.format(1), "python3", _FLOOD.format(2), [""])
check("a stderr flood does not hide 1 against 2",
      _r["mismatched"] == 1 and _r["output_truncated"] == 1 and _r["passed"] is False, f"-> {_r['reason']}")
_r = translation.verify_translation("python3", _FLOOD.format(1), "python3", _FLOOD.format(1), [""])
check("a stderr flood with equal output is inconclusive",
      _r["inconclusive"] == 1 and _r["passed"] is False, f"-> {_r['reason']}")
_v = optimization.verify_optimization(_FLOOD.format(1), _FLOOD.format(1), "python3", test_inputs=[""])
check("nothing mismatched is never worded as not equivalent",
      _v["reason"] == "equivalence not verified", f"-> {_v['reason']}")
_v = optimization.verify_optimization("import sys\nsys.exit(1)", "import sys\nsys.exit(1)",
                                      "python3", test_inputs=[""])
check("  ...including when both programs fail", _v["reason"] == "equivalence not verified", f"-> {_v['reason']}")

if executor.probe().get("node"):
    _e = compare_edge_cases({"python3": "print('a' * 500 + 'b')",
                             "node": "console.log('a'.repeat(500) + 'c')"}, [""])
    _d = _e["divergences"][0]
    check("a divergence past the shown part says where it starts",
          _d.get("differs_at") == 500 and _d.get("excerpts") == {"python3": "b", "node": "c"},
          f"-> {_d.get('differs_at')} {_d.get('excerpts')}")
    _e = compare_edge_cases({"python3": "print('b')", "node": "console.log('c')"}, [""])
    check("a divergence that shows needs no offset", "differs_at" not in _e["divergences"][0])
else:
    print("SKIP late-divergence cases (node runtime not available)")


# ── a stdout with no cut marker is complete ─────────────────────────────────
_M = "\n…[truncated]"
_cutflag = {"output_truncated": True}
check("only stderr cut, on both sides: 1 against 12 is a certain mismatch",
      classify_case(ok("1", **_cutflag), ok("12", **_cutflag))[0] == "mismatch")
check("a whole output shorter than what the cut one kept is a mismatch",
      classify_case(ok("1"), ok("12" + _M, **_cutflag))[0] == "mismatch")
check("a printed marker on an uncut run is text, and a cut run that agrees stays open",
      classify_case(ok("1" + _M), ok("1" + _M, **_cutflag))[0] == "inconclusive")
check("a printed marker cannot make an uncertain pair certain",
      classify_case(ok("1" + _M, **_cutflag), ok("12" + _M, **_cutflag))[0] == "inconclusive"
      and classify_case(ok("1" + _M, **_cutflag), ok("12", **_cutflag))[0] == "inconclusive"
      and classify_case(ok("1\n…[truncated]\n...[truncated]", **_cutflag),
                        ok("1\n…[truncated]x", **_cutflag))[0] == "inconclusive")
_r = translation.verify_translation("python3", "import sys\nsys.stderr.write('x' * 200000)\nprint(1)",
                                    "python3", "import sys\nsys.stderr.write('x' * 200000)\nprint(12)", [""])
check("a stderr flood does not hide 1 against 12", _r["mismatched"] == 1, f"-> {_r['reason']}")


# ── pull request #428 review ────────────────────────────────────────────────
def _stubbed(fn, results):
    """`fn` with `_run` answering from `results[(language, stdin)]`, in turn."""
    saved, queue = translation._run, {k: list(v) for k, v in results.items()}
    translation._run = lambda lang, code, stdin, timeout=15: dict(
        queue[lang, stdin].pop(0) if len(queue[lang, stdin]) > 1 else queue[lang, stdin][0])
    try:
        return fn()
    finally:
        translation._run = saved


def _cut_run(stdout, **kw):
    return ok(stdout + "\n…[truncated]", output_truncated=True, **kw)


_r = _stubbed(lambda: translation.verify_translation("a", "s", "b", "t", ["1", "2"]), {
    ("a", "1"): [ok("x")], ("b", "1"): [ok(""), _cut_run("x")],
    ("a", "2"): [ok("y")], ("b", "2"): [ok("y")]})
check("truncation seen only on the retry counts", _r["output_truncated"] == 1 and _r["passed"] is False,
      f"-> {_r['output_truncated']} {_r['passed']}")
_r = _stubbed(lambda: translation.verify_translation("a", "s", "b", "t", ["1"]), {
    ("a", "1"): [_cut_run("x")], ("b", "1"): [ok(""), _cut_run("x")]})
check("  ...once per input", _r["output_truncated"] == 1, f"-> {_r['output_truncated']}")

# a provider run over the cap: verdict OLE and ok false, though nothing failed
for _code in (0, None):
    _a, _b = (_cut_run(n, ok=False, verdict="OLE", exit_code=_code) for n in "12")
    check(f"two cut provider runs whose kept parts differ are a mismatch (exit {_code})",
          classify_case(_a, _b)[0] == "mismatch", f"-> {classify_case(_a, _b)}")
    check(f"  ...and agreeing ones are inconclusive (exit {_code})",
          classify_case(_a, _a)[0] == "inconclusive")
    check(f"  ...also beside a run the provider did not cut (exit {_code})",
          classify_case(ok("1"), _a)[0] == "inconclusive", f"-> {classify_case(ok('1'), _a)}")
check("a cut run that also exited non-zero did fail",
      classify_case(ok("1"), _cut_run("1", ok=False, verdict="OLE", exit_code=1))[0] == "mismatch")


def _rows(outputs, **kw):
    """compare_edge_cases over made-up runs: language -> result."""
    return _stubbed(lambda: compare_edge_cases(dict.fromkeys(outputs, "c"), ["i"], **kw),
                    {(k, "i"): [v] for k, v in outputs.items()})


_P = "p" * 300
_flooded = ok(_P + "1", output_truncated=True)  # only stderr was cut
_e = _rows({"a": ok(_P + "1"), "b": ok(_P + "2"), "c": _flooded})
check("a stderr flood elsewhere does not hide two complete outputs that differ",
      _e["divergence_count"] == 1 and _e["inconclusive_inputs"] == ["i"], f"-> {_e['divergences']}")
_e = _rows({"a": ok(_P + "1"), "b": ok(_P + "2"), "c": _cut_run(_P)})
check("  ...nor does a cut stdout elsewhere",
      _e["divergence_count"] == 1 and _e["divergences"][0]["differs_at"] == 300, f"-> {_e['divergences']}")
_e = _rows({"a": _cut_run(_P + "abc"), "b": ok(_P + "abx")})
check("a cut stdout differs where its kept part does", _e["divergence_count"] == 1)
_e = _rows({"a": _cut_run(_P + "abc"), "b": ok(_P + "abcdef")})
check("  ...and not where it only ends early", _e["divergence_count"] == 0)

_X, _Y = "x" * 400, "y" * 400
_swapped = {"a": _cut_run(f"{_X}\n{_Y}"), "b": _cut_run(f"{_Y}\n{_X}")}
_e = _rows(_swapped, order_sensitive=False)
check("two cut outputs never show a content difference", _e["divergence_count"] == 0,
      f"-> {[d['kind'] for d in _e['divergences']]}")
_e = _rows(_swapped)
check("  ...only that they differ",
      [d["kind"] for d in _e["divergences"]] == ["undetermined"], f"-> {_e['divergences']}")
_e = _rows({"a": _cut_run("1\nq"), "b": ok("2\n3")}, order_sensitive=False)
check("a kept line the complete output lacks is a content difference",
      [d["kind"] for d in _e["divergences"]] == ["content"], f"-> {_e['divergences']}")
_e = _rows({"a": _cut_run("2\n1"), "b": ok("1\n2\n3")}, order_sensitive=False)
check("  ...and lines it has in another order are not", _e["divergence_count"] == 0)

_first = "f" * 300
_e = _rows({"a": ok(f"{_first}\nm\nn"), "b": ok(f"{_first}\nn\nm"), "c": ok("other")},
           order_sensitive=False)
check("the offset is not taken from a difference the caller ignores",
      "differs_at" not in _e["divergences"][0], f"-> {_e['divergences'][0].get('differs_at')}")

_long = "7" * 80
_e = _stubbed(lambda: compare_edge_cases({"a": "c"}, [_long]), {("a", _long): [_flooded]})
check("an input that was not fully compared is named in full", _e["inconclusive_inputs"] == [_long],
      f"-> {_e['inconclusive_inputs']}")


# a run that did not finish for a reason outside the program is not compared
for _label, _run_result in (
        ("partly read", {**ok("1"), "output_error": "stdout: read failed"}),
        ("timed out", rte(timed_out=True, verdict="TLE")),
        ("with no runtime", {"ok": False, "stdout": "", "stderr": "", "error": "node is not installed"})):
    _e = _rows({"a": _run_result, "b": _run_result})
    check(f"an input {_label} on every side is listed",
          _e["inconclusive_inputs"] == ["i"] and _e["output_truncated"] == 0,
          f"-> {_e['inconclusive_inputs']} {_e['output_truncated']}")
_e = _rows({"a": rte(), "b": rte()})
check("an ordinary failure on both sides stays comparable", _e["inconclusive_inputs"] == [])


# a run that never happened, or was only partly read, is evidence of no difference
for _label, _bad in (
        ("with no runtime", {"ok": False, "stdout": "", "stderr": "", "error": "node is not installed"}),
        ("partly read", {**ok("9"), "output_error": "stdout: read failed"})):
    _e = _rows({"a": ok("1"), "b": _bad})
    check(f"a run {_label} is listed and gives no divergence",
          _e["divergence_count"] == 0 and _e["inconclusive_inputs"] == ["i"], f"-> {_e['divergence_count']}")
    _e = _rows({"a": ok("1"), "b": _bad, "c": ok("2")})
    check(f"  ...while the other runs beside one {_label} are still compared",
          _e["divergence_count"] == 1, f"-> {_e['divergence_count']}")
_e = _rows({"a": ok("1"), "b": rte(timed_out=True, verdict="TLE")})
check("a timeout beside a finished run is still a divergence",
      _e["divergence_count"] == 1 and _e["inconclusive_inputs"] == ["i"])

_e = _rows({"a": _cut_run("p" * 300), "b": rte(stdout="p" * 300 + "x")})
_d = _e["divergences"][0]
check("no differs_at where the cut side only ends early", "differs_at" not in _d and "excerpts" not in _d,
      f"-> {_d.get('differs_at')}")
_e = _rows({"a": ok("p" * 300 + "a"), "b": rte(stdout="p" * 300 + "b")})
check("  ...and it stays where the kept text differs", _e["divergences"][0].get("differs_at") == 300)

_long = "x" * 400
for _marker in ("\n…[truncated]", "\n...[truncated]"):
    _cut = ok(_long + "\n" + _marker, output_truncated=True)
    _e = _rows({"a": _cut, "b": ok(_long + "c")})
    check("a line the cut output finished is compared as finished",
          _e["divergence_count"] == 1 and _e["divergences"][0].get("differs_at") == 400,
          f"-> {_e['divergence_count']}")
    check("  ...by verify_translation too",
          translation.classify_case(_cut, ok(_long + "c"))[0] == "mismatch")
    for _whole in (_long, _long + "\n", _long + "\nmore"):
        _e = _rows({"a": _cut, "b": ok(_whole)})
        check("  ...without inventing a difference",
              _e["divergence_count"] == 0
              and translation.classify_case(_cut, ok(_whole))[0] == "inconclusive",
              f"-> {len(_whole)} {_e['divergence_count']}")
_e = _rows({"a": ok("b\na\n\n…[truncated]", output_truncated=True), "b": ok("a\nb")})
check("finished lines in another order may still be the same set",
      _e["divergences"][0]["kind"] == "undetermined", f"-> {_e['divergences']}")


# ═══ faster code that is wrong only at the timed sizes (THE-2128) ═══════════
# The inputs that decide correctness stop at 100, and the sizes that decide
# speed start in the thousands. A candidate printing 0 from 1000 up was accepted
# as "verified faster: 3.1x median". Both programs are functions here, so every
# time and every output is exact.
def _fake_verify(original, candidate, sizes=(1000, 2000, 3000), **options):
    """verify_optimization over two `f(n, k) -> (ms, stdout or whole result)`,
    `k` counting the runs of that program at that n."""
    seen = {}

    def execute(language, code, stdin="", timeout=15, **kw):
        n = int(stdin.strip()) if stdin.strip().lstrip("-").isdigit() else 0
        k = seen[code, n] = seen.get((code, n), -1) + 1
        ms, out = {"original": original, "candidate": candidate}[code](n, k)
        return {"duration_ms": ms, **(out if isinstance(out, dict) else ok(out))}

    real, executor.execute = executor.execute, execute
    try:
        return optimization.verify_optimization("original", "candidate", "python3",
                                                sizes=list(sizes), **options), seen
    finally:
        executor.execute = real


def _slow(n, k):
    return 100 + k, str(n * 2)


def _fast(n, k):
    return 20 + k, str(n * 2)


_v, _seen = _fake_verify(_slow, _fast)
check("timed sizes: a faster candidate that is right everywhere is accepted",
      _v.get("accepted") is True, f"-> {_v.get('reason')!r}")
check("  ...and verification shows the timed sizes as compared inputs",
      [c["input"] for c in _v["verification"]["cases"][-3:]] == ["1000\n", "2000\n", "3000\n"]
      and _v["verification"]["matched"] == _v["verification"]["total"] == 10,
      f"-> {_v['verification']['matched']}/{_v['verification']['total']}")
check("  ...in rows that do not repeat what was printed",
      all(c["source"]["stdout"] == c["target"]["stdout_raw"] == "" and "not shown" in c["reason"]
          for c in _v["verification"]["cases"][-3:]))
check("  ...and nothing else ran, so nothing is left to disclose",
      _v["reason"].endswith("outputs compared up to size 3000")
      and _v["outputs_compared"]["not_compared_count"] == 0, f"-> {_v['reason']!r}")
check("  ...with five runs per side and size to find the sizes, and five in turns",
      all(_seen[code, n] == 9 for code in ("original", "candidate") for n in (1000, 2000, 3000)),
      f"-> {_seen}")

_v, _ = _fake_verify(_slow, lambda n, k: (20 + k, str(n * 2) if n < 2000 else "0"))
check("timed sizes: a candidate printing 0 from 2000 up is rejected",
      _v.get("ok") is True and _v.get("accepted") is False, f"-> {_v.get('reason')!r}")
check("  ...naming the sizes that differ, and only those",
      _v.get("reason") == "not equivalent: the outputs differ at size 2000, 3000",
      f"-> {_v.get('reason')!r}")
check("  ...in the verification evidence too",
      _v["verification"]["passed"] is False and _v["verification"]["mismatched"] == 2,
      f"-> {_v['verification']['reason']!r}")
check("  ...and it earns no grade",
      grades.grade_verify_optimization(_v, "python3")["grade"] == grades.UNGRADED)

_v, _ = _fake_verify(_slow, lambda n, k: (20 + k, "0" if (n, k) == (3000, 1) else str(n * 2)))
check("timed sizes: one wrong answer among the five runs is enough",
      _v.get("accepted") is False and "differ at size 3000" in _v["reason"], f"-> {_v.get('reason')!r}")

_v, _ = _fake_verify(*[lambda n, k, ms=ms: (ms + k, ok(str(n), output_truncated=n == 3000))
                       for ms in (100, 20)])
check("timed sizes: an output that was cut is not a match",
      _v.get("accepted") is False and _v["reason"] == "equivalence not verified at size 3000"
      and "limit" in _v["detail"] and _v["verification"]["output_truncated"] == 1
      and _v["verification"]["passed"] is False,
      f"-> {_v.get('reason')!r}")

_v, _ = _fake_verify(lambda n, k: (100 + k, ok(str(n * 2), output_truncated=(n, k) == (3000, 2))),
                     _fast)
check("timed sizes: a cut output on one run of the original is not a match either",
      _v.get("accepted") is False and _v["reason"] == "equivalence not verified at size 3000"
      and "limit" in _v["detail"] and _v["verification"]["output_truncated"] == 1,
      f"-> {_v.get('reason')!r}")

_v, _ = _fake_verify(*[lambda n, k, ms=ms: (ms + k, str(n) if n < 3000 else "")
                       for ms in (100, 20)])
check("timed sizes: two empty outputs are not a match",
      _v.get("accepted") is False and _v["reason"] == "equivalence not verified at size 3000",
      f"-> {_v.get('reason')!r}")

_v, _ = _fake_verify(lambda n, k: (100 + k, str(n * 2 + (k if n >= 3000 else 0))), _fast)
check("timed sizes: an original that does not repeat itself proves nothing",
      _v.get("accepted") is False and _v["reason"] == "equivalence not verified at size 3000"
      and "repeat" in _v["detail"], f"-> {_v.get('reason')!r}: {_v.get('detail')}")

_v, _ = _fake_verify(_slow, lambda n, k: (20 + k, "" if (n, k) == (3000, 2) else str(n * 2)))
check("timed sizes: output lost on one run is not called a difference",
      _v.get("accepted") is False and _v["reason"] == "equivalence not verified at size 3000",
      f"-> {_v.get('reason')!r}")

# A candidate too fast to time at 1000 is run at up to 10,000 times that, where
# the original never ran. Its time there may be the time of a wrong answer, so
# the time used is the one from where the outputs were compared.
_v, _seen = _fake_verify(_slow, lambda n, k: (0, str(n * 2) if n <= 3000 else "0"))
check("timed sizes: a candidate too fast to time is still accepted",
      _v.get("accepted") is True, f"-> {_v.get('reason')!r}")
check("  ...on its own runs at the original's sizes, each counted as 1 ms",
      [(r["n"], r["after_ms"], "n_after" in r) for r in _v["speedup"]["per_size"]]
      == [(1000, 1.0, False), (2000, 1.0, False), (3000, 1.0, False)],
      f"-> {(_v.get('speedup') or {}).get('per_size')}")
check("  ...and it says up to which size the outputs were compared",
      "; outputs compared up to size 3000, and the candidate also ran at size 10000, 20000, "
      "30000, 100000, 200000 and 7 more, where they were not compared" in _v["reason"],
      f"-> {_v['reason']!r}")
check("  ...as data, and in the grade basis",
      _v["outputs_compared"] == {"up_to": 3000, "not_compared_count": 12,
                                 "not_compared": [10000, 20000, 30000, 100000, 200000]}
      and "outputs compared up to size 3000, not at 12 other size(s)"
      in grades.grade_verify_optimization(_v, "python3")["grade_basis"],
      f"-> {_v['outputs_compared']}")
check("  ...and the original is never run at the larger sizes",
      ("original", 10000) not in _seen and ("candidate", 10000) in _seen)

_v, _ = _fake_verify(lambda n, k: (n / 1000, str(n * 2)),
                     lambda n, k: (n / 5000 + k / 100, str(n * 2) if n < 10000 else "0"))
check("timed sizes: sizes both programs were scaled up to are compared as well",
      _v.get("accepted") is False and "differ at size 10000" in _v["reason"],
      f"-> {_v.get('reason')!r}")
_v, _ = _fake_verify(_slow, lambda n, k: (20 + k, str(n * 2)) if n < 3000
                     else (20 + k, rte()))
check("timed sizes: a candidate that fails at a timed size is not accepted",
      _v.get("accepted") is not True, f"-> {_v.get('error') or _v.get('reason')!r}")
_v, _ = _fake_verify(lambda n, k: (2 + k / 10 if n == 500 else 100 + k, rte() if n == 5000 else str(n * 2)),
                     lambda n, k: (20 + k, str(n * 2)), sizes=(500, 2000, 3000))
check("timed sizes: a size the original cannot finish is no evidence against the candidate",
      _v.get("accepted") is True, f"-> {_v.get('reason')!r} {_v.get('error')}")
# a small size that both find too fast to time is no evidence of speed
_v, _ = _fake_verify(*[lambda n, k, ms=ms: (2 + k / 10 if n < 1000 * 10**4 and str(n)[0] == "7"
                                            else ms + k, "" if str(n)[0] == "7" else str(n))
                       for ms in (100, 20)], sizes=(7, 1000, 2000))
check("timed sizes: no verdict at a size not used for speed does not block",
      _v.get("accepted") is True and "also ran at size 7, 70, 700" in _v["reason"],
      f"-> {_v.get('reason')!r}")
_v, _ = _fake_verify(*[lambda n, k, ms=ms, out=out: (2 + k / 10 if str(n)[0] == "7" else ms + k,
                                                     out if str(n)[0] == "7" else str(n))
                       for ms, out in ((100, "a"), (20, "b"))], sizes=(7, 1000, 2000))
check("  ...but a difference there does",
      _v.get("accepted") is False
      and _v["reason"] == "not equivalent: the outputs differ at size 7, 70, 700, 7000, 70000",
      f"-> {_v.get('reason')!r}")

# ── timed in turns (THE-2219) ───────────────────────────────────────────────
def _on_a_machine(speed, original=100, candidate=100, **options):
    """verify_optimization where the run number `i` takes `ms * speed(i)`."""
    runs = itertools.count()

    def program(ms):
        return lambda n, k: (ms * speed(next(runs)) + (k * 7) % 5 / 10, str(n))

    return _fake_verify(program(original), program(candidate), **options)[0]


_IN_ALL = 100  # more runs than one call makes
for _name, _speeds in (("gets faster", [lambda i, at=at: 1 if i < at else .5 for at in range(_IN_ALL)]),
                       ("gets slower", [lambda i, at=at: .5 if i < at else 1 for at in range(_IN_ALL)]),
                       ("gets faster bit by bit", [lambda i, by=by: 1 - i * by for by in (.001, .003, .005, .009)]),
                       ("is slow for a while", [lambda i, at=at: 2 if at <= i < at + 25 else 1 for at in range(_IN_ALL)])):
    _wrong = [i for i, speed in enumerate(_speeds) if _on_a_machine(speed)["accepted"]]
    check(f"timed in turns: identical code on a machine that {_name} is never accepted", not _wrong, f"-> {_wrong}")
optimization._time_in_turns = _same_times
try:
    _before = sum(_on_a_machine(lambda i, at=at: 1 if i < at else .5)["accepted"] for at in range(_IN_ALL))
finally:
    optimization._time_in_turns = _orig_turns
check("  ...without the turns it was", _before > 0, f"-> {_before}")
check("  ...a real speedup is still found, also when the machine changes speed",
      all(_on_a_machine(lambda i, at=at: 1 if i < at else .5, candidate=20)["accepted"] for at in range(_IN_ALL)))
_v, _ = _fake_verify(_slow, lambda n, k: (20 + k, str(n * 2)) if k < 5 else (20 + k, "0"))
check("timed in turns: an answer that is wrong only then counts too",
      _v["accepted"] is False and _v["reason"].startswith("not equivalent"), f"-> {_v['reason']!r}")


def _in_turns(then, original=_slow):
    """verify_optimization of a candidate that is right and fast until the turns begin, and then does `then`."""
    return _fake_verify(original, lambda n, k: (20 + k, str(n * 2) if k < 5 else then(n, k)))[0]


_v = _in_turns(lambda n, k: rte(exit_code=1))
check("  ...and so does a crash", _v["accepted"] is False
      and _v["reason"] == "not equivalent: the candidate crashed at size 1000", f"-> {_v['reason']!r}")
_v = _in_turns(lambda n, k: tle())
check("  ...a timeout is not accepted, and the times that it could not confirm are not shown",
      _v["accepted"] is False and "speedup" not in _v and "inference" not in _v and _v["reason"]
      == "not confirmed: the candidate timed out at n=1000 when the two were timed in turns", f"-> {_v['reason']!r}")
_v = _in_turns(lambda n, k: tle(stdout="9"))
check("  ...one that had printed something else by then is a difference",
      _v["reason"] == "not equivalent: the outputs differ at size 1000", f"-> {_v['reason']!r}")
_v = _in_turns(lambda n, k: "9" if k == 5 else tle())
check("  ...as is a wrong answer before it", _v["reason"] == "not equivalent: the outputs differ at size 1000"
      and _v["verification"]["passed"] is False, f"-> {_v['reason']!r}")
_v, _ = _fake_verify(lambda n, k: (100 + k, str(n * 2) if k < 5 else tle(stdout="9")), _fast)
check("  ...an original that prints something else before a timeout does not repeat itself",
      _v["accepted"] is False and _v["verification"]["passed"] is False
      and any(c["reason"].startswith("the original does not repeat its own output") for c in _v["verification"]["cases"]), f"-> {_v['reason']!r}")
_crashes = lambda n, k: (100 + k, str(n * 2) if k < 5 else rte(stdout=str(n * 2)))  # noqa: E731
_v, _ = _fake_verify(_crashes, _fast)
check("  ...one that crashes in turns after the same text is not said to print something else",
      _v["reason"] == "not confirmed: the original failed at n=1000 when the two were timed in turns", f"-> {_v['reason']!r}")
_v, _ = _fake_verify(lambda n, k: (100 + k, str(n * 2) if k < 5 else rte(stdout="9")), _fast)
check("  ...one that crashes after other text does not repeat itself", _v["accepted"] is False and
      any(c["reason"].startswith("the original does not repeat its own output") for c in _v["verification"]["cases"]), f"-> {_v['reason']!r}")
_v, _ = _fake_verify(_crashes, lambda n, k: (20 + k, "0" if n == 1000 else str(n * 2)))
check("  ...and does not hide a difference that was seen before",
      _v["reason"] == "not equivalent: the outputs differ at size 1000", f"-> {_v['reason']!r}")
_v, _ = _fake_verify(lambda n, k: (100 + k if n < 3000 or k < 5 else 2 + k / 10, str(n * 2) if n < 3000 or k % 2 else "x"), _fast)
check("  ...a size that is too fast to count by then is still checked",
      _v["accepted"] is False and _v["reason"] == "equivalence not verified at size 3000", f"-> {_v['reason']!r}")
_v, _seen = _fake_verify(lambda n, k: (n / 100, str(n)), lambda n, k: (n / 1000, str(n)), sizes=(100, 1000, 2000))
check("  ...two positions that met at one size are timed in turns once",
      _v["speedup"]["per_size"][0]["n"] == 1000 and _seen["original", 1000] == 14, f"-> {_seen['original', 1000]}")

_real_time, _now = optimization.time, [0.0]


def _with_clock(left, seconds):
    """verify_optimization with `left` seconds left for the turns, where a run takes `seconds(program)` of them.
    Returns the result and the time limit that each run in turns was given."""
    limits = []

    def turns(before, after, original, candidate, language, timeout, deadline):
        _now[0] = deadline - left
        run = executor.execute

        def execute(language, code, stdin="", timeout=15, **kw):
            limits.append(timeout)
            _now[0] += min(seconds[code], timeout)
            return run(language, code, stdin=stdin) if seconds[code] <= timeout else tle()

        executor.execute = execute
        try:
            return _orig_turns(before, after, original, candidate, language, timeout, deadline)
        finally:
            executor.execute = run

    optimization.time = types.SimpleNamespace(monotonic=lambda: _now[0] or time.monotonic())
    optimization._time_in_turns, _now[0] = turns, 0.0
    try:
        return _fake_verify(_slow, _fast)[0], limits
    finally:
        optimization.time, optimization._time_in_turns = _real_time, _orig_turns


for _name, _left, _seconds, _runs in (("none", 0, 1, 0), ("half a second", .5, 1, 1),
                                      ("all but the last run", 29.5, 1, 30)):
    _v, _limits = _with_clock(_left, {"original": _seconds, "candidate": _seconds})
    check(f"timed in turns: time left: {_name}: not accepted, and the reason says so", _v.get("accepted") is False
          and _v["reason"].startswith("not confirmed: the time ran out") and len(_limits) == _runs, f"-> {_v['reason']!r} {_limits}")
_v, _limits = _with_clock(30.8, {"original": 1, "candidate": 1})
check("  ...nor is a part of a second lost", _v["accepted"] is True and _limits[0] == 30 and _limits[-1] == 2, f"-> {_limits}")
_v, _limits = _with_clock(50, {"original": 3, "candidate": .02})
check("  ...a slow original may use most of what is left", _v["accepted"] is True and min(_limits) >= 3, f"-> {_limits}")

_v, _seen = _fake_verify(_slow, _fast, sizes=(1000, 2000, 1000, 2000, 1000))
check("timed sizes: a repeated size is one size",
      [r["n"] for r in _v["speedup"]["per_size"]] == [1000, 2000] and _seen["candidate", 1000] == 9,
      f"-> {_v['speedup']['per_size']}")
_twice = optimization._candidate_at(
    {"sizes": [200, 200], "durations_ms": [0, 0], "all_runs_ms": [[], []],
     "outputs": {20: [ok(duration_ms=10 + i) for i in range(10)]}}, [(0, 20), (1, 20)])["all_runs_ms"]
check("timed sizes: two positions that meet at one size keep their own runs",
      _twice == [[10.0, 11.0, 12.0, 13.0, 14.0], [15.0, 16.0, 17.0, 18.0, 19.0]], f"-> {_twice}")

_many = tuple(range(1000, 31000, 1000))
for _name, _cand in (("matching", lambda n, k: (0, "y" * 5000)),
                     ("differing", lambda n, k: (0, "y" * 4999 + "n"))):
    _v, _ = _fake_verify(lambda n, k: (100 + k, "y" * 5000),
                         lambda n, k, c=_cand: c(n, k) if n >= 1000 else (0, "y" * 5000), sizes=_many)
    _size = len(json.dumps(_v))
    check(f"timed sizes: 30 {_name} sizes keep the result small",
          _size < 45000 and _v["verification"]["total"] == 37, f"-> {_size} bytes")
    if _name == "differing":
        check("  ...and the sentence short", _v["reason"].endswith("4000, 5000 and 25 more"), _v["reason"])
        check("  ...with full rows for the first five",
              len(_v["verification"]["cases"]) == 12
              and _v["verification"]["cases"][-1]["target"]["stdout"].startswith("yyy"))
_real = optimization._timed
optimization._timed = lambda *a, **k: {key: v for key, v in _real(*a, **k).items() if key != "outputs"}
try:
    _v, _ = _fake_verify(_slow, _fast)
finally:
    optimization._timed = _real
check("timed sizes: a size with no recorded output is not a match",
      _v.get("accepted") is False and _v["reason"].startswith("equivalence not verified at size"),
      f"-> {_v.get('reason')!r}")
if executor._rust:
    _LOOP = "n = int(input())\ns = 0\nfor i in range({}):\n    s += i\nprint({})"
    _v = optimization.verify_optimization(
        _LOOP.format("n * 3", "n"), _LOOP.format("n", "n if n < 1000 else 0"), "python3",
        test_inputs=["0", "1", "10", "100"], sizes=[100000, 200000, 400000])
    check("timed sizes, live: the reported candidate is rejected with its sizes",
          _v.get("accepted") is False
          and "differ at size 100000, 200000, 400000" in _v.get("reason", ""), f"-> {_v.get('reason')!r}")
else:
    print("SKIP live wrong-at-larger-sizes check (no native executor built)")


# ── a cut output ending in blank lines (THE-2187) ───────────────────────────
for _part, _whole, _kind in (("b\na\n\n", "a\nb", "undetermined"),
                             ("b\na\n\n\n", "a\nb", "undetermined"),
                             ("b\n\n", "c\nb", "content"),  # more must follow, so the blank is real
                             ("b\nx\n\n", "a\nb", "content"),
                             ("b\n\n", "\nc\nb", "undetermined")):
    check(f"cut: {_part!r} against {_whole!r} is {_kind}",
          translation._pair_difference((True, _part, True), (True, _whole, False)) == _kind
          and translation._pair_difference((True, _whole, False), (True, _part, True)) == _kind)


# ── a cut output ending in spaces: every short case (THE-2187) ──────────────
# Two kept parts may belong to equal outputs only if some pair of equal outputs
# begins with them. All outputs of up to 6 characters, cut after 1 to 3.
def _cut_part(text):
    return ok(text + translation._CUT_MARKERS[0], output_truncated=True)


_texts = ["".join(t) for n in range(7) for t in itertools.product("ab \n", repeat=n)]
_equal: dict = {}
for _text in _texts:
    _equal.setdefault(translation._normalize(_text), []).append(_text)
_both = {(a[:i], b[:j]) for g in _equal.values() for a, b in itertools.product(
    {t[:4] for t in g if len(t) > 1}, repeat=2) for i in range(1, min(4, len(a))) for j in range(1, min(4, len(b)))}
_one = {(t[:i], whole) for whole, g in _equal.items() if len(whole) < 4 for t in g for i in range(1, min(4, len(t)))}
_parts = [t for t in _texts if 0 < len(t) < 4]
_kept_of = {t: (True, *translation._kept_stdout(_cut_part(t))) for t in _parts}
for _name, _pairs, _others, _side in (
        ("two cut outputs", _both, _parts, _kept_of.get),
        ("a cut and a whole one", _one, [w for w in _equal if len(w) < 4], lambda w: (True, w, False))):
    _seen = {(p, o): translation._pair_difference(_kept_of[p], _side(o)) for p in _parts for o in _others}
    _missed = [k for k, v in _seen.items() if v is None and k not in _pairs]
    _invented = [k for k, v in _seen.items() if v is not None and k in _pairs]
    check(f"cut, {_name}: no difference in the spaces is missed", not _missed, f"-> {len(_missed)}, such as {_missed[:3]}")
    check("  ...and none is invented", not _invented, f"-> {len(_invented)}, such as {_invented[:3]}")
_wrong = [(p, w) for (p, w), v in _seen.items() if v == "content" and any(
    sorted(translation._normalize(t).split("\n")) == sorted(w.split("\n")) for t in _texts if len(t) > len(p) and t.startswith(p))]
check("  ...nor called content where another order explains it", not _wrong, f"-> {len(_wrong)}, such as {_wrong[:3]}")
for _a, _b in ((_cut_part("x   "), ok("x b")), (ok("x b"), _cut_part("x   ")), (_cut_part("x   "), _cut_part("x b "))):
    check("cut: spaces where the other has a letter are a difference", classify_case(_a, _b)[0] == "mismatch",
          f"-> {classify_case(_a, _b)}")
check("  ...spaces that may end the line are not", classify_case(_cut_part("x   "), ok("x\ny"))[0] == "inconclusive")
for _a, _b, _want in ((tle(stdout="x   "), ok("x b"), "mismatch"), (ok("x b"), tle(stdout="x   "), "mismatch"),
                      (tle(stdout="x   "), ok("x"), "inconclusive"), (ok("x"), tle(stdout="x  "), "inconclusive"),
                      (tle(stdout="x   "), ok("x\ny"), "inconclusive"), (tle(stdout="x\n\n"), ok("x"), "inconclusive"),
                      (tle(stdout="x  "), tle(stdout="x b"), "mismatch"), (tle(stdout="x  "), tle(stdout="x\n"), "inconclusive")):
    check(f"  ...the same after a time limit: {_a['stdout']!r} and {_b['stdout']!r}", classify_case(_a, _b)[0] == _want,
          f"-> {classify_case(_a, _b)}")


# ── a timeout on one side is no verdict (THE-1011) ──────────────────────────
_slow_build = compile_error(timed_out=True, verdict="TLE")
for _name, _a, _b in (("the source timed out", tle(), ok("1")), ("the translation timed out", ok("1"), tle()),
                      ("the translation timed out and the source failed", rte(), tle()),
                      ("the translation's compile timed out", ok("1"), _slow_build),
                      ("the source's compile timed out", _slow_build, ok("1"))):
    _o, _why = classify_case(_a, _b)
    check(f"{_name}: inconclusive, and the reason says so",
          _o == "inconclusive" and "timed out" in _why, f"-> {_o} {_why!r}")
check("a real compile error is still wrong, whatever the source did",
      classify_case(tle(), compile_error())[0] == "mismatch")


def _translate(target):
    """verify_translation on inputs "1" and "2", `target` giving each its result."""
    real, executor.execute = executor.execute, lambda language, code, stdin="", **kw: (
        ok(stdin) if code == "source" else target(stdin))
    try:
        return translation.verify_translation("python3", "source", "node", "target", ["1", "2"])
    finally:
        executor.execute = real


_r = _translate(lambda n: ok(n) if n == "1" else tle())
check("a port that hangs on one input does not pass on the other",
      _r["passed"] is False and _r["matched"] == 1 and _r["mismatched"] == 0 and _r["inconclusive"] == 1
      and "timed out" in _r["reason"], f"-> {_r['passed']} {_r['reason']!r}")
_r = _translate(lambda n: ok("9") if n == "1" else tle())
check("  ...and a difference on the other is still what is reported",
      _r["passed"] is False and _r["mismatched"] == 1 and "different behaviour" in _r["reason"])
_v, _ = _fake_verify(lambda n, k: (2 + k / 10 if str(n)[0] == "7" else 100 + k, str(n)),
                     lambda n, k: (2 + k / 10 if str(n)[0] == "7" else 20 + k,
                                   tle() if n == 70 else str(n)), sizes=(7, 1000, 2000))
check("a candidate that hangs at a size the original finishes is not accepted",
      _v.get("accepted") is False and _v["reason"] == "equivalence not verified at size 70",
      f"-> {_v.get('reason')!r}")


# output that was only partly read says no more than output that was cut
_unread = ok("1", ok=False, output_error="stdout: read failed")
for _name, _a, _b in (("the source's", _unread, ok("12")), ("the translation's", ok("12"), _unread),
                      ("both", _unread, _unread), ("the source's, and the port failed,", _unread, rte())):
    _o, _why = classify_case(_a, _b)
    check(f"{_name} output was only partly read: inconclusive, and the reason says so",
          _o == "inconclusive" and "partly" in _why, f"-> {_o} {_why!r}")
check("  ...a compile error is still wrong", classify_case(_unread, compile_error())[0] == "mismatch")
for _name, _b in (("one side", ok), ("neither side", lambda n: dict(_unread))):
    _r = _stubbed(lambda: translation.verify_translation("a", "s", "b", "t", ["1", "2"]), {
        ("a", "1"): [ok("x")], ("b", "1"): [ok("x")], ("a", "2"): [_unread], ("b", "2"): [_b("2")]})
    check(f"  ...and with {_name} read in full the check does not pass on the other input",
          _r["passed"] is False and _r["mismatched"] == 0 and _r["inconclusive"] == 1
          and "partly" in _r["reason"], f"-> {_r['passed']} {_r['reason']!r}")
_v, _ = _fake_verify(lambda n, k: (2 + k / 10 if str(n)[0] == "7" else 100 + k, str(n)),
                     lambda n, k: (2 + k / 10 if str(n)[0] == "7" else 20 + k,
                                   dict(_unread) if n == 70 else str(n)), sizes=(7, 1000, 2000))
check("  ...nor does an optimisation with such a run at a timed size",
      _v.get("accepted") is False and _v["reason"] == "equivalence not verified at size 70"
      and "partly" in _v["detail"], f"-> {_v.get('reason')!r}: {_v.get('detail')!r}")


# ── two sizes that meet after scaling are one ───────────────────────────────
for _how, _cand in (("a slower", lambda n, k: (20 + k, str(n))),
                    ("one that steps back", lambda n, k: (0, str(n)))):
    _v, _ = _fake_verify(lambda n, k: (n / 100 - 6 + k / 10 if n < 10000 else 100 + k, str(n)),
                         _cand, sizes=(1000, 10000))
    _inf = _v.get("inference") or {}
    check(f"sizes 1000, scaled up to 10000, and 10000 count once ({_how} candidate)",
          _v["accepted"] is False and _inf.get("sizes_total") == 1
          and [r["n"] for r in _v["speedup"]["per_size"]] == [10000],
          f"-> {_inf.get('sizes_total')} {_v['reason']!r}")
    check("  ...and the second is listed as left out, with the reason",
          [(e["size"], "already counted" in e.get("reason", ""))
           for e in _inf.get("sizes_below_floor", [])] == [(10000, True)],
          f"-> {_inf.get('sizes_below_floor')}")
    check("  ...and the answer says which sizes to use instead",
          "2000, 5000, 10000" in str(_inf.get("decision_basis")), f"-> {_inf.get('decision_basis')}")


# ── what the comparison of the timed sizes leaves out, it says ──────────────
def _small7(ms, out):
    """Too fast to time at 7 and its multiples by ten, which are scaled away."""
    return lambda n, k: (2 + k / 10 if str(n)[0] == "7" else ms + k, out(n, k))


_v, _ = _fake_verify(_small7(100, lambda n, k: ok(str(n), output_truncated=n == 70)),
                     _small7(20, lambda n, k: str(n)), sizes=(7, 1000, 2000))
check("a cut output at a size that was scaled away keeps the check from passing",
      _v["accepted"] is False and _v["verification"]["passed"] is False
      and _v["verification"]["output_truncated"] == 1
      and _v["reason"] == "equivalence not verified at size 70",
      f"-> {_v['reason']!r} {_v['verification']['output_truncated']}")
_v, _ = _fake_verify(_small7(100, lambda n, k: str(n)),
                     _small7(20, lambda n, k: tle() if n == 70 else str(n)), sizes=(7, 1000, 2000))
check("a candidate that timed out while scaling is no difference",
      _v["accepted"] is False and _v["verification"]["mismatched"] == 0
      and _v["reason"] == "equivalence not verified at size 70" and "timed out" in _v["detail"],
      f"-> {_v['reason']!r}: {_v['detail']!r}")
_v, _ = _fake_verify(_slow, lambda n, k: (
    20 + k, ok("0") if (n, k) == (3000, 1) else ok(str(n * 2), output_truncated=(n, k) == (3000, 3))))
check("a cut output counts on whichever repeat it was",
      _v["verification"]["output_truncated"] == 1 and _v["verification"]["mismatched"] == 1,
      f"-> {_v['verification']['output_truncated']}")
check("a rejection after timing says how far outputs were compared",
      _v.get("outputs_compared") == {"up_to": 2000, "not_compared": [], "not_compared_count": 0},
      f"-> {_v.get('outputs_compared')}")
_real = optimization._timed
optimization._timed = lambda *a, **k: {key: v for key, v in _real(*a, **k).items() if key != "outputs"}
try:
    _v, _ = _fake_verify(_slow, _fast)
finally:
    optimization._timed = _real
check("a size with no recorded pair is counted",
      _v["verification"]["inconclusive"] == 3 and _v["verification"]["total"] == 10,
      f"-> {_v['verification']['inconclusive']} of {_v['verification']['total']}")


# ── a candidate that crashes at a timed size is said to crash ───────────────
def _with_runs(at, runs, original=_slow, candidate=_fast, who="candidate", **options):
    """verify_optimization, the recorded runs of `who` at size `at` replaced by `runs`."""
    real = optimization._timed

    def timed(code, *args, **kw):
        found = real(code, *args, **kw)
        return {**found, "outputs": {**found["outputs"], at: runs}} if code == who else found

    optimization._timed, optimization._time_in_turns = timed, _same_times
    try:
        return _fake_verify(original, candidate, **options)[0]
    finally:
        optimization._timed, optimization._time_in_turns = real, _orig_turns


_v = _with_runs(3000, [rte(error="killed", exit_code=-9)])
check("a candidate that crashed at a timed size: the result says so",
      _v["accepted"] is False and _v["detail"] == "size 3000: the candidate crashed there (exit code -9)",
      f"-> {_v['reason']!r}: {_v['detail']!r}")
_v = _with_runs(3000, [{"ok": False, "stdout": "", "error": "gone", "exit_code": None}])
check("  ...and one that could not be started", _v["accepted"] is False
      and _v["detail"] == "size 3000: the candidate could not be started there", f"-> {_v['detail']!r}")
_v = _with_runs(3000, [ok("6000"), rte(exit_code=1)])
check("  ...a crash on one of the runs is not called an output that differs",
      _v["accepted"] is False and _v["reason"] == "not equivalent: the candidate crashed at size 3000",
      f"-> {_v['reason']!r}")
_v = _with_runs(3000, [rte(exit_code=1)], candidate=lambda n, k: (20 + k, "0" if n == 2000 else str(n * 2)))
check("  ...and both are named where both happen",
      _v["reason"] == "not equivalent: the outputs differ at size 2000, and the candidate crashed at size 3000",
      f"-> {_v['reason']!r}")
_v, _ = _fake_verify(_slow, lambda n, k: (2 + k / 10, rte() if n >= 10000 else str(n * 2)))
check("  ...also at a size where the original never ran", _v["accepted"] is True
      and _v["reason"].endswith("the candidate also ran at size 10000, where they were not compared"
                                 " (it crashed at size 10000)"), f"-> {_v['reason']!r}")


# ── a program that never ran is no difference (THE-2136) ────────────────────
_gone = {"ok": False, "stdout": "", "stderr": "", "exit_code": None}
_no_runtime = {**_gone, "phase": "run", "error": "runtime unavailable for the run phase of 'lua'"}
_no_compiler = {**_gone, "phase": "compile", "error": "runtime unavailable for the compile phase of 'go'"}
_no_gleam = {**_gone, "phase": "run", "language": "gleam", "exit_code": 127, "verdict": "RTE"}
for _name, _a, _b in (("the port's runtime", ok("1"), _no_runtime), ("the port's compiler", ok("1"), _no_compiler),
                      ("the source's runtime", _no_runtime, ok("1")),
                      ("the source's compiler", _no_compiler, ok("1")),
                      ("a runtime behind a shell", ok("1"), _no_gleam)):
    _o, _why = classify_case(_a, _b)
    check(f"{_name} is missing: inconclusive, and the reason says so",
          _o == "inconclusive" and "could not be started" in _why, f"-> {_o} {_why!r}")
check("a program that exits with 127 itself still failed",
      classify_case(ok("1"), rte(exit_code=127, language="python3"))[0] == "mismatch")
_r = _translate(lambda n: ok(n) if n == "1" else dict(_no_runtime))
check("a port that could not be started on one input does not pass on the other",
      _r["passed"] is False and _r["mismatched"] == 0 and _r["matched"] == 1, f"-> {_r['reason']!r}")


# ── the comparison is checked too (THE-1428) ────────────────────────────────
_r = translation.verify_translation("python3", "print(input())", "python3", "print(input())", ["12", "ab"])
check("self-check: a strict comparison notices a changed character",
      _r["passed"] is True and _r["self_check"]["passed"] is True, f"-> {_r['self_check']}")
_r = translation.verify_translation("python3", "print(1)", "python3", "print(2)", [""])
check("self-check: nothing matched, nothing to check",
      _r["self_check"]["passed"] is None and _r["mismatched"] == 1, f"-> {_r['self_check']}")
_r = aggregate([("match", ""), ("match", "")], matches=[("7", False), ("8", True)])
check("self-check: a match that any output would have given is no pass",
      _r["passed"] is False and _r["self_check"]["passed"] is False and "'7'" in _r["reason"],
      f"-> {_r['reason']!r}")
check("  ...and is not graded",
      grades.grade_verify_translation(_r, "python3", "go")["grade"] == grades.UNGRADED)
_real = comparison.normalize
comparison.normalize = lambda text: "gone"  # a comparison that has gone blind
try:
    check("self-check: a comparison that drops everything is caught",
          {"same": True, "noticed": False}.items() <= comparison.compare("abc", "gone").items())
finally:
    comparison.normalize = _real
for _text in ("0", "x", "\u00e9", "a b", "1\n2", "\ud83d", "9" * 5000):
    check(f"self-check: a change in {_text[:8]!a} is noticed",
          comparison.compare(_text, _text)["noticed"])
for _name, _text, _blind in (
        ("only the first line", "ab\ncd\nef", lambda t: t.split("\n")[0]),
        ("only the last line", "ab\ncd\nef", lambda t: t.split("\n")[-1]),
        ("no line but the first after it", "a" * 90 + "\nb\n" + "c" * 90,
         lambda t: "\n".join([t.split("\n")[0], *t.split("\n")[2:]])),
        ("no last character", "ab\ncd\nef", lambda t: t[:7]),
        ("nothing that follows", "ab\ncd", lambda t: t[:5]),
        ("no digits", "total 7 of 9", lambda t: re.sub("[0-9]", "", t))):
    comparison.normalize = _blind
    try:
        _got = comparison.compare(_text, _blind(_text))
    finally:
        comparison.normalize = _real
    check(f"self-check: a comparison that sees {_name} is caught", _got["same"] and not _got["noticed"], f"-> {_got}")
_real_float = comparison._FLOAT
comparison._FLOAT = re.compile(r"[-+]?[0-9.]+")
try:
    check("self-check: a tolerance that takes in whole numbers is caught",
          not comparison.compare("Total: 10000", "Total: 10000", [], "0.01")["noticed"])
finally:
    comparison._FLOAT = _real_float
_real_within = comparison._within
comparison._within = lambda *args: True
try:
    check("self-check: a tolerance without a bound is caught",
          not comparison.compare("1.5 x", "1.5 x", [], "0.01")["noticed"])
finally:
    comparison._within = _real_within
for _text, _masks in (("0.30000000000000004", []), ("1e-9 0.0 -0.0", []), ("1.0000001\n2.123456789e-7\nend", []),
                      ("t=1.23456789012 v1.2.3", ["t="]), ("a1.23456789012", ["a"]), ("7.5e99 -7.5e99", []),
                      ("at 12:30 total 7", [r"\d+:\d+"]), ("id 1234\nx", [r"\d+"]), ("a 1", ["1"]), ("7 x", [r"total.*", "7"]),
                      ("x total 7", [r"(?s)total.*"])):
    check(f"self-check: masks {_masks} and a tolerance leave {_text!r} checked",
          comparison.compare(_text, _text, _masks, "0.01", "0.000001")["noticed"])
_v, _ = _fake_verify(_slow, _fast)
check("self-check: covers the timed sizes", "all 10 matched" in _v["verification"]["self_check"]["detail"],
      f"-> {_v['verification']['self_check']}")

_real = translation.compare
translation.compare = lambda *args: {**_real(*args), "noticed": False}
try:
    _r = translation.verify_translation("python3", "print(1)", "python3", "print(1)", [""])
finally:
    translation.compare = _real
check("  ...and verify_translation acts on it", _r["matched"] == 1 and _r["passed"] is False,
      f"-> {_r['reason']!r}")


# ── masks and a float tolerance, asked for and disclosed (THE-1427) ─────────
_STAMP = r"\d{4}-\d\d-\d\dT[\d:.]+"
_TWO = ("print('at 2026-01-02T03:04:05 total 7')", "print('at 2027-11-12T13:14:15.5 total 7')")
_r = translation.verify_translation("python3", _TWO[0], "python3", _TWO[1], [""])
check("mask: without one, a timestamp is a mismatch", _r["mismatched"] == 1
      and _r["masks_applied"] == [] and _r["tolerance_applied"] is None, f"-> {_r['reason']}")
_r = translation.verify_translation("python3", _TWO[0], "python3", _TWO[1], [""], mask=[_STAMP])
check("mask: with one it matches, and the result says so",
      _r["passed"] is True and _r["masks_applied"] == [_STAMP] and _r["self_check"]["passed"] is True,
      f"-> {_r['reason']} {_r['self_check']}")
check("  ...the compared text is shown, beside the raw one",
      _r["cases"][0]["source"]["stdout"] == "at <masked> total 7"
      and "2026-01-02" in _r["cases"][0]["source"]["stdout_raw"], f"-> {_r['cases'][0]['source']}")
_g = grades.grade_verify_translation(_r, "python3", "python3")
check("  ...and the grade basis names the mask",
      _g["grade"] == grades.CROSS_CHECKED and _STAMP in _g["grade_basis"], f"-> {_g['grade_basis']}")
_r = translation.verify_translation("python3", "print('x 1')", "python3", "print('x 2')", [""], mask=["x"])
check("mask: what it does not cover still counts", _r["mismatched"] == 1)
for _wide in (".*", r"(?s).+", r"\S", "[a-z0-9 ]+"):
    _r = translation.verify_translation("python3", "print('abc 1')", "python3", "print('abc 1')", [""], mask=[_wide])
    check(f"mask: {_wide!r} covers everything, so a match proves nothing",
          _r["passed"] is False and _r["self_check"]["passed"] is False, f"-> {_r['passed']} {_r['self_check']}")
_r = translation.verify_translation("python3", "print('<masked> 7')", "python3", "print('123 7')", [""],
                                    mask=[r"\d{3}"])
check("mask: printing the marker is not being masked", _r["mismatched"] == 1, f"-> {_r['cases'][0]['target']}")
_t0 = time.monotonic()
_r = translation.verify_translation("python3", "print('a' * 5000)", "python3", "print('a' * 5000)", ["", "1"],
                                    mask=["(a+)+b"])
check("mask: one that never finishes is stopped and refused",
      _r["ok"] is False and _r["code"] == errors.TIMEOUT and time.monotonic() - _t0 < 30, f"-> {_r}")
# the time is for the whole call, not for each comparison
_real, _limit = guarded.run_guarded, translation._MASK_SECONDS
_walls = []


def _slow_mask(fn, *args, **kw):
    """Each comparison's masks take 0.4 of the time that a call has."""
    _walls.append(kw["wall_seconds"])
    outcome = _real(fn, *args, **kw)
    outcome["value"]["seconds"] = 0.4 * _limit
    return outcome


guarded.run_guarded = _slow_mask
try:
    _r = translation.verify_translation("python3", "print(input())", "python3", "print(input())",
                                        ["1", "2", "3", "4", "5"], mask=["zzz"])
    check("mask: the time limit is a total for the call",
          _r["ok"] is False and _r["code"] == errors.TIMEOUT and len(_walls) == 3
          and _walls == sorted(_walls, reverse=True) and _walls[0] == _limit, f"-> {len(_walls)} {str(_r)[:90]}")
    check("  ...which the refusal says", "in all" in str(_r.get("error")), f"-> {_r.get('error')}")
    _walls.clear()
    _r, _ = _fake_verify(_slow, _fast, mask=["zzz"], test_inputs=["1", "2"])
    check("  ...and verify_optimization's timed sizes share it",
          _r["ok"] is False and _r["code"] == errors.TIMEOUT and len(_walls) == 3, f"-> {len(_walls)} {str(_r)[:90]}")
finally:
    guarded.run_guarded = _real
for _bad in (["("], [""] * 1, ["a"] * 21, ["a" * 501], "abc", [3]):
    _r = translation.verify_translation("python3", "print(1)", "python3", "print(1)", [""], mask=_bad)
    check(f"mask: {str(_bad)[:20]} is refused before anything runs",
          _r["ok"] is False and _r["code"] == errors.VALIDATION, f"-> {str(_r)[:90]}")

_FLOATS = ("print(0.1 + 0.2)", "print('0.3')")
_TOL = {"rel": 1e-9, "why": "the port prints fewer digits"}
_r = translation.verify_translation("python3", _FLOATS[0], "python3", _FLOATS[1], [""])
check("tolerance: off by default", _r["mismatched"] == 1)
_r = translation.verify_translation("python3", _FLOATS[0], "python3", _FLOATS[1], [""], float_tolerance=_TOL)
check("tolerance: 0.30000000000000004 and 0.3 match, and the result says why",
      _r["passed"] is True and _r["tolerance_applied"] == {"rel": 1e-9, "abs": 0, "why": _TOL["why"]}
      and _r["self_check"]["passed"] is True, f"-> {_r['reason']} {_r['tolerance_applied']}")
check("  ...and so does the grade basis",
      _TOL["why"] in grades.grade_verify_translation(_r, "python3", "python3")["grade_basis"])


def _near(a, b, rel="0", abs_="0"):
    return comparison.compare(a, b, [], rel, abs_)["same"]


for _name, _got, _want in (
        ("at the bound", _near("1.01 x", "1.0 x", abs_="0.01"), True),
        ("past it by one digit in thirty", _near("1.0100000000000000000000000000001", "1.0", abs_="0.01"), False),
        ("whole numbers stay exact", _near("1000000", "1000001", rel="0.01"), False),
        ("text around them too", _near("a 1.0", "b 1.0", rel="0.01"), False),
        ("a number more", _near("1.0 2.0", "1.0", rel="0.01"), False),
        ("a sign", _near("-1.0", "1.0", rel="0.01"), False),
        ("nan is text", _near("nan", "nan", rel="0.01"), True),
        ("huge exponents", _near("1e999999999", "1.5", rel="0.01"), False),
        ("an exponent no number has", _near("1e" + "9" * 40, "1e" + "9" * 39, rel="0.01"), False),
        ("1.0 and 1", _near("1.0", "1", rel="0.01"), False),
        ("a sentence that ends on a whole number", _near("Total: 1000.", "Total: 1001.", rel="0.01"), False),
        ("a whole number and a float", _near("1000000", "1000001.0", rel="0.01"), False),
        ("an address", _near("192.0.2.1", "192.0.2.10", rel="0.01"), False),
        ("the parts of an address", _near("192.0.2.100", "192.0.2.101", rel="0.01"), False),
        ("a version", _near("v1.2.3", "v1.2.30", rel="0.01"), False),
        ("a version of two parts", _near("v1.200", "v1.201", rel="0.01"), False),
        ("an identifier", _near("a1234567e5", "a1234568e5", rel="0.01"), False),
        ("a number with a unit glued on", _near("100.0ms", "100.1ms", rel="0.01"), False),
        ("minus zero", _near("-0.0", "0.0", rel="0.01", abs_="0.000001"), False),
        ("minus zero with an exponent", _near("0e5", "-0e5", rel="0.01"), False),
        ("two minus zeros", _near("-0.0 1.0", "-0.00 1.001", rel="0.01"), True),
        ("a tiny number of the other sign", _near("-1.0e-17", "0.0", abs_="0.000001"), True),
        ("floats in brackets", _near("[1.0,-2.5e3](x=.5)", "[1.001,-2.501e3](x=.501)", rel="0.01"), True),
        ("a version after a hyphen", _near("python-3.10", "python-3.11", rel="0.01"), False),
        ("one after two hyphens", _near("python--3.10", "python--3.11", rel="0.01"), False),
        ("one before a hyphen and a word", _near("3.10-rc1", "3.11-rc1", rel="0.01"), False),
        ("one before a plus and a word", _near("3.10+b1", "3.11+b1", rel="0.01"), False),
        ("a range", _near("1.00-2.00", "1.00-2.01", rel="0.01"), False),
        ("a commit that looks like an exponent", _near("commit 123456e7", "commit 123457e7", rel="0.01"), False),
        ("a negative float after a space", _near("x -3.10 - 2.5", "x -3.11 - 2.51", rel="0.01"), True),
        ("an exponent without a point on one side", _near("1e5", "1.001e5", rel="0.01"), False),
        ("one with a point", _near("1.0e5", "1.001e5", rel="0.01"), True)):
    check(f"tolerance: {_name}", _got is _want, f"-> {_got}")
for _bad in ({"rel": 0.02, "why": "x"}, {"abs": 1e-5, "why": "x"}, {"rel": 1e-9}, {"rel": 1e-9, "why": " "},
             {"why": "x"}, {"rel": -1e-9, "why": "x"}, {"rel": float("nan"), "why": "x"},
             {"rel": True, "why": "x"}, {"rel": "1", "why": "x"}, {"rel": 1e-9, "why": "x", "ulps": 1}, 3):
    _r = translation.verify_translation("python3", "print(1)", "python3", "print(1)", [""], float_tolerance=_bad)
    check(f"tolerance: {_bad} is refused", _r["ok"] is False and _r["code"] == errors.VALIDATION, f"-> {str(_r)[:90]}")

_cutrun = {"python3": ok("2026 1\n…[truncated]", output_truncated=True)}
check("a cut output under a mask is never a certain difference",
      translation.judge(_cutrun["python3"], ok("2027 1"), translation.rules_from([r"\d{4}"], None))[0]
      == "inconclusive")
_rules = translation.rules_from([r"\d{4}"], None)
check("a mask also covers what two failing programs print",
      translation.judge(rte(stdout="2026 x"), rte(stdout="2027 x"), _rules)[0] == "inconclusive"
      and translation.judge(rte(stdout="2026 x"), rte(stdout="2027 y"), _rules)[0] == "mismatch")
_v, _ = _fake_verify(lambda n, k: (100 + k, f"id {100 + k} total {n}"), lambda n, k: (20 + k, f"id {500 + k} total {n}"),
                     mask=[r"id \d+"])
check("verify_optimization uses the mask on test inputs and timed sizes",
      _v["accepted"] is True and _v["verification"]["masks_applied"] == [r"id \d+"]
      and r"id \d+" in grades.grade_verify_optimization(_v, "python3")["grade_basis"], f"-> {_v['reason']!r}")
_v, _ = _fake_verify(lambda n, k: (100 + k, f"id {n}"), lambda n, k: (20 + k, "id 7" if n >= 1000 else f"id {n}"),
                     mask=[r"\d{4,}"])
check("  ...where one that covers a timed output does not help it", _v["accepted"] is False, f"-> {_v['reason']!r}")

# a host without fork runs the masks in a worker process
_real = guarded.CAN_FORK
guarded.CAN_FORK = False
try:
    check("mask: the comparison may run in the worker process", guarded._is_spawnable(comparison.timed_compare))
    _r = guarded.run_guarded(comparison.timed_compare, "at 12 x", "at 34 x", [r"\d+"], "0", "0")
    check("  ...and gives the same answer there",
          _r["ok"] and _r["value"]["found"] == comparison.compare("at 12 x", "at 34 x", [r"\d+"]), f"-> {_r}")
finally:
    guarded.CAN_FORK = _real
    guarded._shutdown_spawn_worker()


# ── how much a result proves (THE-1429) ─────────────────────────────────────
_ECHO = "print(input())"
_TEN = [str(n) for n in range(10)]


def _proof(target, inputs, source=_ECHO, **options):
    r = translation.verify_translation("python3", source, "python3", target, inputs, **options)
    return r["proof"], " ".join(r["proof_reasons"]), r["passed"]


check("proof: ten strict matches are PROVEN", _proof(_ECHO, _TEN)[::2] == ("PROVEN", True), f"-> {_proof(_ECHO, _TEN)}")
for _name, _args, _options, _want, _say, _passed in (
        ("nine matches", (_ECHO, _TEN[:9]), {}, "PARTLY", "9", True),
        ("an input on which both fail", (_ECHO, [*_TEN, ""]), {}, "PARTLY", "inconclusive", True),
        ("a mask", (_ECHO, _TEN), {"mask": ["zzz"]}, "PARTLY", "mask", True),
        ("a tolerance", (_ECHO, _TEN), {"float_tolerance": {"rel": 1e-9, "why": "w"}}, "PARTLY", "tolerance", True),
        ("one difference among eleven", ("print(int(input()) % 10)", [*_TEN, "10"]), {}, "NOT", "different", False),
        ("nothing that ran", ("x", ["1"]), {"source": "x"}, "NOT", "nothing", False),
        ("one input ten times", (_ECHO, ["1"] * 10), {}, "PARTLY", "1 different input(s) matched", True),
        ("nine and one again", (_ECHO, [*_TEN[:9], "0"]), {}, "PARTLY", "9 different", True),
        ("nine and one again with a line break", (_ECHO, [*_TEN[:9], "0\n"]), {}, "PARTLY", "9 different", True),
        ("one input with more and more blanks", (_ECHO.replace("input()", "input().strip()"),
                                                 ["5" + " " * n for n in range(10)]),
         {"source": "print(input().strip())"}, "PARTLY", "1 different", True),
        ("nine and one again with a blank and a line break", (_ECHO, [*_TEN[:9], "0 \t\n"]), {}, "PARTLY", "9 different", True),
        ("ten and one again", (_ECHO, [*_TEN, "0"]), {}, "PROVEN", "10 different", True),
        ("ten long ones that begin alike", (_ECHO, ["y" * 80 + n for n in _TEN]), {}, "PROVEN", "10 different", True),
        ("a blind comparison", (_ECHO, _TEN), {"mask": [".*"]}, "NOT", "unnoticed", False)):
    _got = _proof(*_args, **_options)
    check(f"proof: {_name}: {_want}", _got[0] == _want and _say in _got[1] and _got[2] is _passed, f"-> {_got}")
_r = translation.verify_translation("python3", _ECHO, "python3", _ECHO, ["1"])
check("proof: a PARTLY that passes keeps its grade",
      grades.grade_verify_translation(_r, "python3", "python3")["grade"] == grades.CROSS_CHECKED)
_v, _ = _fake_verify(_slow, _fast)
check("proof: verify_optimization without the caller's inputs is PARTLY", _v["accepted"] is True
      and _v["verification"]["proof"] == "PARTLY"
      and "no input of the caller's matched" in " ".join(_v["verification"]["proof_reasons"]),
      f"-> {_v['verification']['proof_reasons']}")
_v, _ = _fake_verify(_slow, _fast, test_inputs=_TEN[:7])
check("proof: verify_optimization counts the timed sizes too", _v["verification"]["proof"] == "PROVEN",
      f"-> {_v['verification']['proof_reasons']}")
_v, _ = _fake_verify(_slow, lambda n, k: (20 + k, str(n * 2) if n < 3000 else "0"))
check("  ...and a difference there", _v["verification"]["proof"] == "NOT")
_v, _ = _fake_verify(_slow, _fast, test_inputs=["1"] * 9)
check("  ...and a repeated test input once", _v["accepted"] is True and _v["verification"]["matched"] == 12
      and _v["verification"]["proof"] == "PARTLY", f"-> {_v['verification']['proof_reasons']}")
_v, _ = _fake_verify(_slow, _fast, test_inputs=[*_TEN[:7], "1000", "2000\n"])
check("  ...also one that is a timed size", _v["verification"]["matched"] == 12
      and _v["verification"]["proof"] == "PROVEN"
      and "10 different" in " ".join(_v["verification"]["proof_reasons"]), f"-> {_v['verification']['proof_reasons']}")
_v, _ = _fake_verify(_slow, _fast, test_inputs=["x" * 80 + n for n in _TEN[:7]])
check("  ...but not two long ones that begin alike", _v["verification"]["proof"] == "PROVEN",
      f"-> {_v['verification']['proof_reasons']}")


# ── generated inputs and a canary (THE-1430) ────────────────────────────────
_g1, _g2 = (input_gen.generated(["1", "b\na\nc"], 50) for _ in range(2))
check("generated inputs repeat, are new, and make up the number asked for",
      _g1 == _g2 and len(_g1) == 48 and len({*_g1, "1", "b\na\nc"}) == 50, f"-> {len(_g1)}")
check("  ...every kind is among the first 13", all(x in input_gen.generated([], 13) for x in (
    "2147483647", "42", "2.5", "\n", "9" * 400, "2\n1\n3\n")), f"-> {[x[:20] for x in input_gen.generated([], 13)]}")
check("  ...the caller's own lines are reordered", "c\na\nb" in _g1)
check("  ...none are asked for, none given", input_gen.generated(["1", "2"], 2) == [])

_SUM = "import sys\nprint(sum(int(t) for t in sys.stdin.read().split()))"
_WRAP = "import sys\nv = sum(int(t) for t in sys.stdin.read().split())\nprint((v + 2**31) % 2**32 - 2**31)"
_r = translation.verify_translation("python3", _SUM, "python3", _WRAP, ["1 2", "7"])
check("control: a port that wraps at 32 bits passes on small inputs", _r["passed"] is True
      and _r["generated_inputs"] is None and _r["canary"] is None)
_r = translation.verify_translation("python3", _SUM, "python3", _WRAP, ["1 2", "7"], generate_inputs=True)
check("generated inputs find it", _r["passed"] is False and _r["mismatched"] > 0, f"-> {_r['reason']}")
_LINES = "import sys\nv = sum(int(t) for t in sys.stdin.read().split())\n"
for _name, _print in (("32 bits", "(v + 2**31) % 2**32 - 2**31"), ("64 bits", "(v + 2**63) % 2**64 - 2**63"),
                      ("a double's precision", "int(float(v))")):
    _r = translation.verify_translation("python3", _LINES + "print(v)", "python3", _LINES + f"print({_print})",
                                        _TEN, generate_inputs=True)
    check(f"  ...also beside ten inputs of the caller's, a port that only has {_name}",
          _r["passed"] is False and _r["proof"] == "NOT", f"-> {_r['proof']} {_r['proof_reasons']}")
_r = translation.verify_translation("python3", _SUM, "python3", _SUM, ["1 2", "7"], generate_inputs=True)
_gi = _r["generated_inputs"]
check("a right port still passes, on 20 inputs", _r["passed"] is True and _r["total"] == 20
      and len(_gi["inputs"]) == 18 and _gi["not_run"] == 0, f"-> {_r['reason']} {_gi}")
check("  ...inputs that no version takes are set aside, and it is PROVEN",
      _gi["set_aside"] == _r["inconclusive"] > 0 and _r["proof"] == "PROVEN"
      and "set aside" in " ".join(_r["proof_reasons"]), f"-> {_r['proof_reasons']}")
_r = translation.verify_translation("python3", _SUM, "python3", _SUM, [*_TEN, "abc"], generate_inputs=True)
check("  ...but not one that the caller chose", _r["proof"] == "PARTLY", f"-> {_r['proof_reasons']}")
_r = translation.verify_translation("python3", _SUM, "python3", _SUM, None, generate_inputs=True, min_inputs=9)
check("min_inputs sets the number, defaults first", _r["total"] == 9
      and [c["input"] for c in _r["cases"]][:7] == translation.DEFAULT_EDGE_INPUTS, f"-> {_r['total']}")
for _bad in ({"min_inputs": 5}, {"generate_inputs": True, "min_inputs": 51}, {"generate_inputs": True, "min_inputs": 0}):
    _r = translation.verify_translation("python3", _SUM, "python3", _SUM, ["1"], **_bad)
    check(f"{_bad} is refused", _r["ok"] is False and _r["code"] == errors.VALIDATION, f"-> {str(_r)[:80]}")


def _generate_with(source, target, language="python3"):
    real, executor.execute = executor.execute, lambda language, code, stdin="", **kw: (
        source if code == "source" else target)(stdin)
    try:
        return translation.verify_translation(language, "source", "node", "target", ["1"], generate_inputs=True)
    finally:
        executor.execute = real


def _on_one(source, target, language="python3"):
    """Both programs echo, but on one generated input they end as given here."""
    r = _generate_with(*(lambda t, end=end: dict(end) if t == "2147483647" else ok(t.strip() or "-") for end in (source, target)), language)
    return r, r["generated_inputs"]["set_aside"], " ".join(r["proof_reasons"])


for _name, _a, _b in (("both fail and print nothing", rte("ValueError"), rte("ValueError")),
                      ("only the error output differs", rte("ValueError"), rte("IndexError")),
                      ("both choose the same code", rte("usage", exit_code=2), rte("bad", exit_code=2)),
                      ("both fail after the same output", rte(stdout="x\n"), rte(stdout="x"))):
    _r, _aside, _why = _on_one(_a, _b)
    check(f"generated: {_name}: set aside, and the proof says how many",
          _r["passed"] is True and _aside == 1 and _r["proof"] == "PROVEN" and "1 generated input(s)" in _why
          and "set aside" in _why, f"-> {_aside} {_r['proof']} {_why}")
for _name, _a, _b, _say in (
        ("the exit codes differ", rte("bad", exit_code=2), rte("bad", exit_code=1),
         "exit code 2 for the source program, 1 for the translation"),
        ("the source did not crash for certain", rte("ValueError"), rte("panic", exit_code=101),
         "exit code 1 for the source program, 101 for the translation"),
        ("only the port is killed by a signal", rte(), rte(exit_code=-11),
         "exit code 1 for the source program, -11 for the translation")):
    _r, _aside, _why = _on_one(_a, _b)
    check(f"generated: both fail, but {_name}: set aside, PARTLY, and the proof names it",
          _r["passed"] is True and _aside == 1 and _r["proof"] == "PARTLY" and _say in _why
          and "'2147483647'" in _why and "in the same way were" not in _why, f"-> {_aside} {_r['proof']} {_why}")
    check("  ...and so does failed_differently", _r["failed_differently"]
          == [{"difference": _say, "count": 1, "first_input": "2147483647"}], f"-> {_r['failed_differently']}")
_TB = 'Traceback (most recent call last):\n  File "main.py", line 1, in <module>\n    int("")\nValueError: bad: \'\'\n'
_JAVA = 'Exception in thread "main" java.lang.Error: x\n\tat Main.main(main.java:1)\n'
_GO = "panic: x\n\ngoroutine 1 [running]:\nmain.main()\n\t/x/main.go:2 +0x9\nexit status 2\n"
_RUST = "\nthread 'main' (32) panicked at main.rs:1:32:\nx\nnote: run with `RUST_BACKTRACE=1`\n"
_NODE = "main.js:1\nthrow 1\n^\n\nError: x\n    at main.js:1:7\n\nNode.js v22.23.3\n"
_DENO = "\x1b[0m\x1b[1m\x1b[31merror\x1b[0m: Uncaught (in promise) Error: x\n    at \x1b[36mmain.ts\x1b[0m:1:7\n"
for _lang, _run in (("python3", rte(_TB)), ("py", rte("a warning\n" + _TB)), ("c", rte("", exit_code=-6)),
                    ("java", rte(_JAVA)), ("kotlin", rte(_JAVA)), ("go", rte(_GO)), ("go", rte("signal: segmentation fault\n")),
                    ("rust", rte(_RUST, exit_code=101)), ("node", rte(_NODE)), ("typescript", rte(_DENO))):
    _r, _aside, _why = _on_one(_run, rte("bad", exit_code=77), _lang)
    check(f"generated: a {_lang} source that crashed, and a port that failed with another code: PROVEN",
          _r["passed"] is True and _aside == 1 and _r["proof"] == "PROVEN" and _r["failed_differently"] == []
          and _r["generated_inputs"]["other_exit_code"] == 1
          and "1 generated input(s) on which both programs fail were set aside" in _why
          and "on 1 of them the source program appears to have crashed and the exit codes differ" in _why, f"-> {_r['proof']} {_why}")
for _name, _lang, _run in (
        ("prints a traceback and goes on", "python3", rte(_TB + "giving up\n")),
        ("prints a traceback and chooses 2", "python3", rte(_TB, exit_code=2)),
        ("only names one", "python3", rte("Traceback (most recent call last):\n")),
        ("shows one from a thread", "python3", rte("Exception in thread Thread-1 (f):\n" + _TB)),
        ("exits with a message", "python3", rte("bad input\n")),
        ("prints a Java trace from Python", "python3", rte(_JAVA)),
        ("exits with 101", "rust", rte("bad\n", exit_code=101)),
        ("says panicked and exits with 1", "rust", rte(_RUST)),
        ("exits with 2 from Go", "go", rte("panic: said so\nexit status 2\n")),
        ("prints a stack and goes on", "java", rte(_JAVA + "giving up\n")),
        ("logs an error", "node", rte("Error: x\n    at main.js:1:7\n"))):
    _r, _aside, _why = _on_one(_run, rte("bad", exit_code=77), _lang)
    check(f"generated: a source that {_name} is not known to have crashed: PARTLY",
          _r["proof"] == "PARTLY" and _aside == 1 and "77 for the translation" in _why, f"-> {_r['proof']} {_why}")
for _codes, _a, _b, _want in (("3 and 3", rte("exit status 3\n"), rte("", exit_code=3), "PROVEN"),
                              ("3 and 1", rte("exit status 3\n"), rte(""), "PARTLY")):
    _r, _aside, _why = _on_one(_a, _b, "go")
    check(f"generated: `go run` hides the program's own exit code behind 1, {_codes}: {_want}",
          _r["proof"] == _want and _aside == 1, f"-> {_r['proof']} {_why}")
_r, _aside, _why = _on_one(rte(_TB, stdout="a"), rte("bad", stdout="b"))
check("generated: a crash after different output is still a mismatch", _r["passed"] is False and _r["proof"] == "NOT")
_r = translation.verify_translation("python3", "int('')", "python3", "raise SystemExit(3)", ["1"])
check("the caller's own input: a crash beside another exit code is still named",
      "exit code 1 for the source program, 3 for the translation" in " ".join(_r["proof_reasons"]), f"-> {_r['proof_reasons']}")
_PLAIN = "print(int(input()))"
_REFUSE = "try:\n    n = int(input())\nexcept Exception:\n    raise SystemExit(2)\nprint(n)"
for _name, _source, _want in (("a crash", _PLAIN, "PROVEN"), ("sys.exit(2)", _REFUSE, "PARTLY")):
    _r = translation.verify_translation("python3", _source, "python3", _REFUSE.replace("(2)", "(7)"), _TEN, generate_inputs=True)
    check(f"live: {_name} in the source against a port that exits with 7 is {_want}",
          _r["passed"] is True and _r["proof"] == _want, f"-> {_r['proof']} {_r['proof_reasons']}")
_r = translation.verify_translation("python3", _REFUSE, "python3", _PLAIN, _TEN, generate_inputs=True)
check("live: sys.exit(2) in the source against a port that crashes is PARTLY", _r["proof"] == "PARTLY", f"-> {_r['proof_reasons']}")
_BIG = {
    "node": "const s=require('fs').readFileSync(0,'utf8').split('\\n')[0].trim();\n"
            "if(!/^[+-]?[0-9]+$/.test(s)) throw new Error('bad');\nconsole.log(String(BigInt(s)));",
    "go": 'package main\nimport ("bufio";"fmt";"math/big";"os";"strings")\nfunc main(){\n'
          'l,_ := bufio.NewReader(os.Stdin).ReadString(10)\nn,ok := new(big.Int).SetString(strings.TrimSpace(l),10)\n'
          'if !ok {panic("bad")}\nfmt.Println(n)}',
    "rust": 'fn main(){let mut l=String::new();std::io::stdin().read_line(&mut l).unwrap();let t=l.trim();\n'
            'let d=t.strip_prefix(\'-\').unwrap_or(t);\n'
            'if d.is_empty()||!d.bytes().all(|b|b.is_ascii_digit()){panic!("bad")}\n'
            'let z=d.trim_start_matches(\'0\');println!("{}{}",if t.len()>d.len()&&!z.is_empty(){"-"}else{""},if z.is_empty(){"0"}else{z});}',
    "c": '#include <stdio.h>\n#include <string.h>\n#include <ctype.h>\nint main(){static char b[70000];\n'
         'if(!fgets(b,sizeof b,stdin))return 3;char*s=b;while(isspace(*s))s++;char*e=s+strlen(s);\n'
         'while(e>s&&isspace(e[-1]))*--e=0;int g=*s==\'-\';if(g)s++;if(!*s)return 3;\n'
         'for(char*p=s;*p;p++)if(!isdigit(*p))return 3;while(*s==\'0\'&&s[1])s++;\n'
         'printf("%s%s\\n",g&&*s!=\'0\'?"-":"",s);return 0;}'}
for _lang, _code in _BIG.items():
    if sys.platform == "win32" or not executor.probe().get(_lang):  # 20 slow starts each on a Windows runner
        print(f"SKIP live crash against a {_lang} port (Windows, or no runtime)")
        continue
    # Not measured: the first start of a compiler on a busy runner can take longer than the limit below.
    executor.execute(_lang, _code, stdin="1\n", timeout=120)
    _r = translation.verify_translation("python3", _PLAIN, _lang, _code, _TEN, 30, generate_inputs=True)
    check(f"live: int('') raising in Python against a {_lang} port that fails is PROVEN",
          _r["passed"] is True and _r["proof"] == "PROVEN" and _r["generated_inputs"]["set_aside"] > 0,
          f"-> {_r['proof']} {_r['proof_reasons']} {[c for c in _r['cases'] if c['outcome'] == 'mismatch'][:1]}")
for _name, _a, _b, _passes in (
        ("the port hangs where the source fails", rte(exit_code=1), tle(), False),
        ("the port hangs where the source answers", ok("1"), tle(), False),
        ("the source hangs where the port fails", tle(), rte(exit_code=1), True),
        ("the source hangs where the port answers", tle(), ok("2147483647"), True),
        ("the source hangs after printing too much", tle(output_truncated=True), ok("1"), True),
        ("one runs out of memory", rte(verdict="RTE", exit_code=-9), rte(verdict="MLE", exit_code=-9), True),
        ("neither could be started", {"ok": False, "stdout": "", "error": "gone"},
         {"ok": False, "stdout": "", "error": "gone"}, True),
        ("the output was cut", rte(stdout="x\n…[truncated]", output_truncated=True),
         rte(stdout="x\n…[truncated]", output_truncated=True), True)):
    _r, _aside, _why = _on_one(_a, _b)
    check(f"generated: {_name}: counted, so not PROVEN",
          _aside == 0 and _r["proof"] == "PARTLY" and "1 input(s) were inconclusive" in _why
          and _r["passed"] is _passes, f"-> {_aside} {_r['proof']} {_r['passed']} {_why}")
_r, _aside, _why = _on_one(rte(stdout="error: too big"), rte(stdout="value is 7"))
check("generated: the two print something else before they fail: a mismatch",
      _r["passed"] is False and _aside == 0 and _r["mismatched"] == 1 and _r["proof"] == "NOT", f"-> {_why}")
_r = translation.verify_translation("python3", "raise SystemExit(2)", "python3", "raise SystemExit(1)", ["1"])
check("the caller's own input: the proof names two exit codes too",
      "exit code 2 for the source program, 1 for the translation" in " ".join(_r["proof_reasons"]),
      f"-> {_r['proof_reasons']}")
_v, _ = _fake_verify(lambda n, k: (100 + k, rte(exit_code=2) if n == 0 else str(n)),
                     lambda n, k: (20 + k, rte() if n == 0 else str(n)), test_inputs=["0", *_TEN[1:]])
check("  ...also in verify_optimization", _v["accepted"] is True and _v["verification"]["proof"] == "PARTLY"
      and "exit code 2" in " ".join(_v["verification"]["proof_reasons"])
      and _v["verification"]["failed_differently"][0]["count"] == 1, f"-> {_v['reason']}")
for _name, _source, _target, _mismatched in (("prints something else before both fail", rte(stdout="a"), rte(stdout="b"), 1),
                                             ("answers where the source hangs", tle(), ok("2"), 0)):
    _r = _stubbed(lambda: translation.verify_translation("a", "s", "b", "t", ["1", "2"]), {
        ("a", "1"): [ok("x")], ("b", "1"): [ok("x")], ("a", "2"): [_source], ("b", "2"): [_target]})
    check(f"the caller's own input: a port that {_name} does not pass",
          _r["passed"] is False and _r["mismatched"] == _mismatched, f"-> {_r['reason']!r}")
_r = _generate_with(lambda t: rte() if t == "2147483647" else ok("1"), lambda t: rte() if t == "2147483647" else ok("2"))
check("generated: a NOT also says how many were set aside", _r["proof"] == "NOT"
      and "1 generated input(s)" in " ".join(_r["proof_reasons"]), f"-> {_r['proof_reasons']}")
_r = _generate_with(lambda t: ok("1"), lambda t: tle() if t == "2147483647" else ok("1"))
check("  ...one on which only the port hangs does", _r["passed"] is False and "timed out" in _r["reason"])
_real = translation._GENERATED_SECONDS
translation._GENERATED_SECONDS = 0
try:
    _r = _generate_with(lambda t: ok("1"), lambda t: ok("1"))
finally:
    translation._GENERATED_SECONDS = _real
check("generated inputs stop when their time is up, and the result says so",
      _r["total"] == 1 and _r["generated_inputs"]["not_run"] == 19, f"-> {_r['generated_inputs']}")
check("  ...in the proof too", "19 generated input(s) were not run" in " ".join(_r["proof_reasons"]),
      f"-> {_r['proof_reasons']}")
_r = {**aggregate([("match", "")] * 10, matches=[(n, True) for n in _TEN]), **translation.STRICT.disclosed(),
      "canary": None, "generated_inputs": {"inputs": ["a"], "set_aside": 0, "not_run": 1}}
check("  ...which is then not PROVEN", translation.proof(_r, translation.Evidence([(n, n) for n in _TEN]))["proof"] == "PARTLY")

_BROKEN = _SUM.replace("sum(", "1 + sum(")
_r = translation.verify_translation("python3", _SUM, "python3", _SUM, _TEN, canary_code=_BROKEN)
check("canary: a broken port is caught, on the first input that shows it",
      _r["passed"] is True and _r["proof"] == "PROVEN" and _r["canary"]["caught"] is True
      and _r["canary"]["input"] == "0", f"-> {_r['canary']}")
_r = translation.verify_translation("python3", _SUM, "python3", _SUM, _TEN, canary_code=_WRAP)
check("canary: one that no input tells apart means that the inputs are too weak",
      _r["passed"] is True and _r["proof"] == "PARTLY" and _r["canary"]["caught"] is False
      and "too weak" in _r["canary"]["detail"] and "canary" in " ".join(_r["proof_reasons"]), f"-> {_r['canary']}")
_g = grades.grade_verify_translation(_r, "python3", "python3")
check("  ...which the grade basis says", _g["grade"] == grades.CROSS_CHECKED and "canary" in _g["grade_basis"])
_real = executor.execute
executor.execute = lambda language, code, stdin="", **kw: compile_error() if code == "c" else ok(stdin)
try:
    _r = translation.verify_translation("python3", "a", "go", "b", _TEN, canary_code="c")
finally:
    executor.execute = _real
check("canary: one that does not compile shows nothing",
      _r["canary"]["caught"] is None and _r["proof"] == "PARTLY"
      and "invalid canary" in _r["canary"]["detail"], f"-> {_r['canary']}")
for _name, _code, _say in (("a syntax error", _SUM + "\n)", "failed"), ("a crash", "import sys\nsys.exit(3)", "failed"),
                           ("a crash after another answer", "print('no')\nraise SystemExit(1)", "failed"),
                           ("no output", "pass", "printed nothing")):
    _r = translation.verify_translation("python3", _SUM, "python3", _SUM, _TEN, canary_code=_code)
    check(f"canary: {_name} is an invalid canary, not a caught one",
          _r["canary"]["caught"] is None and _r["proof"] == "PARTLY" and _r["passed"] is True
          and "invalid canary" in _r["canary"]["detail"] and _say in _r["canary"]["detail"]
          and "invalid canary" in " ".join(_r["proof_reasons"]), f"-> {_r['canary']} {_r['proof']}")


def _canary(*runs):
    """The `canary` of two right ports, given its result on input 0, 1 and so on."""
    real, executor.execute = executor.execute, lambda language, code, stdin="", **kw: (
        dict(runs[int(stdin)]) if code == "canary" else ok(stdin))
    try:
        r = translation.verify_translation("python3", "s", "node", "t", [str(n) for n in range(len(runs))],
                                           canary_code="canary")
        return r["canary"]
    finally:
        executor.execute = real


for _name, _runs, _caught, _say in (
        ("that hangs once and is wrong later", [tle(), ok("9")], True, "tells it from"),
        ("that always hangs", [tle(), tle()], None, "invalid canary: it timed out"),
        ("without a runtime", [{"ok": False, "stdout": "", "error": "gone"}] * 2, None, "could not be started"),
        ("that crashes once and is wrong later", [rte(), ok("9")], True, "tells it from"),
        ("that crashes once and is right elsewhere", [ok("0"), rte(), ok("2")], None, "invalid canary: it failed"),
        ("that is right everywhere", [ok("0"), ok("1")], False, "too weak")):
    _got = _canary(*_runs)
    check(f"canary: one {_name}", _got["caught"] is _caught and _say in _got["detail"], f"-> {_got}")
for _empty in ("", " \n"):
    for _r in (translation.verify_translation("python3", "print(1)", "python3", "print(1)", [""], canary_code=_empty),
               optimization.verify_optimization("print(1)", "print(1)", "python3", canary_code=_empty)):
        check(f"canary: {_empty!r} is refused, not ignored",
              _r.get("ok") is False and _r.get("code") == errors.VALIDATION, f"-> {str(_r)[:90]}")

_v, _ = _fake_verify(_slow, _fast, generate_inputs=True)
check("verify_optimization takes generated inputs", _v["accepted"] is True
      and len(_v["verification"]["generated_inputs"]["inputs"]) == 20, f"-> {_v['reason']}")
_v = optimization.verify_optimization(_SUM, _SUM, "python3", test_inputs=["1"], canary_code=_WRAP, sizes=[10, 20])
check("  ...and a canary", _v["verification"]["canary"]["caught"] is False
      and _v["verification"]["proof"] == "PARTLY", f"-> {_v['verification']['canary']}")


# ── what PROVEN may not be said about (final review of r2/c) ────────────────
_IN = "import sys\nt = sys.stdin.read()\n"
_READ = _IN + "try:\n    n = int(t)\nexcept Exception:\n    {}\nprint(n * 2)"
_CLI = (_IN + "p = t.split()\nif len(p) != 3 or p[0] not in ('add', 'mul'):\n    print('usage: add|mul A B')\n"
        "else:\n    a, b = int(p[1]), int(p[2])\n    print(a + b if p[0] == 'add' else a * b)")


def _gen(source, target, inputs=None, **options):
    r = translation.verify_translation("python3", source, "python3", target, inputs, generate_inputs=True, **options)
    return r, " | ".join(r["proof_reasons"])


for _name, _source, _target in (
        ("a usage line", _CLI, "print('usage: add|mul A B')"),
        ("one word for all that is not JSON", _IN + "import json\ntry:\n    print(sum(json.loads(t)['items']))\n"
         "except Exception:\n    print('invalid')", "print('invalid')"),
        ("a program that reads nothing", "print(7)", "print(7)")):
    _r, _why = _gen(_source, _target)
    check(f"proof: {_name} on every input is one path: PARTLY",
          _r["proof"] == "PARTLY" and _r["passed"] is True and "one path" in _why and "test_inputs" in _why
          and "1 different output" in _why, f"-> {_r['proof']} {_why}")
_r, _why = _gen(_CLI, _CLI, ["add 1 2", "mul 3 4"])
check("  ...with inputs in the program's own format it is PROVEN, and the number of outputs is given",
      _r["proof"] == "PROVEN" and "3 different outputs" in _why, f"-> {_r['proof']} {_why}")
_v, _ = _fake_verify(lambda n, k: (100 + k, "same"), lambda n, k: (20 + k, "same"))
check("  ...verify_optimization counts the outputs at the timed sizes too",
      _v["verification"]["proof"] == "PARTLY" and "one path" in " ".join(_v["verification"]["proof_reasons"]),
      f"-> {_v['verification']['proof_reasons']}")
_ECHOED = (_IN + "w = t.split()\nif len(w) == 3 and w[0] == 'add': print(int(w[1]) + int(w[2]))\n"
           "else: print('unknown command:', t.strip()[:20])", _IN + "print('unknown command:', t.strip()[:20])")
_OWN = "no input of the caller's matched: codecalc cannot know the program's input format, so pass test_inputs in it"
for _name, _source, _target, _inputs in (("a right port", _SUM, _SUM, None), ("an error text that repeats the input", *_ECHOED, None),
                                         ("a right port, an empty list", _SUM, _SUM, []),
                                         ("a caller's input on which both fail", _SUM, _SUM, ["abc"]),
                                         ("a caller's input on which both print nothing", _IN + "print(t.strip())", _IN + "print(t.strip())", [" "])):
    _r, _why = _gen(_source, _target, _inputs)
    check(f"proof: without a match on the caller's own input it is PARTLY: {_name}",
          _r["proof"] == "PARTLY" and _r["passed"] is True and _OWN in _r["proof_reasons"], f"-> {_r['proof']} {_why}")
check("  ...with one in the program's format, the port that only repeats is caught",
      _gen(*_ECHOED, ["add 1 2"])[0]["proof"] == "NOT")
for _r in (_server.verify_translation(source_language="python3", source_code=_SUM, target_language="python3",
                                      target_code=_SUM, generate_inputs=True),
           _server.verify_optimization("print(input())", "print(input())", "python3", generate_inputs=True)["verification"],
           _server.verify_translation(source_language="python3", source_code=_SUM, target_language="python3", target_code=_SUM)):
    check("  ...through the tools as well", _r["proof"] == "PARTLY" and _OWN in _r["proof_reasons"], f"-> {_r['proof_reasons']}")
_r, _why = _gen(_SUM, _SUM, ["5"])
check("proof: PROVEN says what was compared",
      _r["proof"] == "PROVEN" and "same standard output" in _why and "files, stderr and later runs were not" in _why
      and "exactly" not in _why and "pass test_inputs" not in _why, f"-> {_why}")
for _whole in ("int(t)", "float(t)"):
    _r, _why = _gen(_IN + f"print({_whole} * 2)", _IN + f"n = {_whole}\nprint(n + n)", ["5"])
    check(f"  ...a program that takes one number only, {_whole}, can be PROVEN with one of the caller's inputs",
          _r["proof"] == "PROVEN", f"-> {_r['proof']} {_why}")

_r, _aside, _why = _on_one(tle(), tle())
check("generated: both time out: not a failure of both, so PARTLY",
      _r["passed"] is True and _aside == 0 and _r["proof"] == "PARTLY"
      and "both were stopped at the time limit" in _why and "'2147483647'" in _why, f"-> {_r['proof']} {_why}")
_SLOW = _IN + "w = t.split()\nif len(w) > 1000:\n    {}\nprint(len(w))"
_r, _why = _gen(_SLOW.format("import time; time.sleep(9)"), _SLOW.format("while True: pass"), timeout=2)
check("  ...live, where the port never ends", _r["proof"] == "PARTLY" and "time limit" in _why, f"-> {_why}")
for _name, _run in (("the memory limit", rte(verdict="MLE", exit_code=-9)), ("a kill", rte(exit_code=-9)),
                    ("MemoryError", rte(_TB.replace("ValueError: bad: \'\'", "MemoryError"))),
                    ("a heap that is full", rte("FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory\n", exit_code=-6))):
    _r, _aside, _why = _on_one(_run, dict(_run))
    check(f"generated: both end at {_name}: the limit's doing, not set aside",
          _aside == 0 and _r["proof"] == "PARTLY" and "limit" in _why, f"-> {_aside} {_r['proof']} {_why}")

_RAW = _IN + "sys.stdout.buffer.write({} + b' ' + t.encode() + b'\\n')"
for _name, _a, _b in (("two different bytes", "b'x\\xe9'", "b'x\\xe8'"),
                      ("a byte and a real U+FFFD", "b'x\\xe9'", "'x\\ufffd'.encode()"),
                      ("two encodings of the euro sign", "'price €'.encode('cp1252')", "b'price \\xac'")):
    for _inputs in (None, ["5", "6"]):
        _r, _why = _gen(_RAW.format(_a), _RAW.format(_b), _inputs)
        check(f"bytes that are not UTF-8, {_name}, {_inputs}: nothing is shown",
              _r["proof"] != "PROVEN" and _r["matched"] == 0 and _r["passed"] is False and "not UTF-8" in _why,
              f"-> {_r['proof']} {_r['matched']} {_why}")
check("  ...a difference elsewhere is a mismatch", classify_case(ok("x\ufffd 1"), ok("x\ufffd 2"))[0] == "mismatch"
      and classify_case(ok("x\ufffd"), ok("xe"))[0] == "mismatch")
_r, _aside, _why = _on_one(rte(stdout="\ufffd"), rte(stdout="\ufffd"))
check("  ...also before both fail", _aside == 0 and _r["proof"] == "PARTLY" and "not UTF-8" in _why, f"-> {_why}")
_rules = translation.rules_from(["name: .*"], None)
check("  ...a mask that covers the bytes is a way out",
      translation.judge(ok("name: \ufffd\n5"), ok("name: \ufffd\n5"), _rules)[0] == "match"
      and translation.judge(ok("n: \ufffd\n5"), ok("n: \ufffd\n5"), _rules)[0] == "inconclusive")
_v, _ = _fake_verify(lambda n, k: (100 + k, f"{n} \ufffd" if n >= 1000 else str(n)),
                     lambda n, k: (20 + k, f"{n} \ufffd" if n >= 1000 else str(n)))
check("  ...and verify_optimization does not accept them", _v["accepted"] is False and "not UTF-8" in _v["detail"],
      f"-> {_v['reason']}")

for _name, _end in (("print_exc and exit(1)", "import traceback; traceback.print_exc(); sys.exit(1)"),
                    ("logging.exception and exit(1)", "import logging; logging.exception('bad'); sys.exit(1)"),
                    ("text like a traceback", ("print('Traceback (most recent call last):\\n  File \"x\", line 1\\n"
                                                "ValueError: no', file=sys.stderr); sys.exit(1)"))):
    _r, _why = _gen(_READ.format(_end), _READ.format("sys.exit(7)"), [str(n) for n in range(2, 9)])
    check(f"crash: {_name} is a choice, not a crash: PARTLY",
          _r["proof"] == "PARTLY" and "exit code 1 for the source program, 7" in _why and "crashed" not in _why,
          f"-> {_r['proof']} {_why}")
for _lang, _run, _codes in (
        ("python3", rte(_TB), ("exit(1)", "os._exit(1)", "raise SystemExit(1)", "import traceback", "import logging",
                               "sys.excepthook = f", "quit(1)", "# exit")),
        ("go", rte(_GO), ("os.Exit(2)", "debug.Stack()", "syscall.Exit(2)", "runtime.Stack(b, true)")),
        ("rust", rte(_RUST, exit_code=101), ("std::process::exit(101)", "ExitCode::from(101)")),
        ("node", rte(_NODE), ("process.exit(1)", "process.exitCode = 1")),
        ("typescript", rte(_DENO), ("Deno.exit(1)", "Deno.exitCode = 1")),
        ("java", rte(_JAVA), ("System.exit(1);", "Runtime.getRuntime().halt(1);")),
        ("kotlin", rte(_JAVA), ("exitProcess(1)",))):
    check(f"crash: {_lang} source that never names an exit is recognised", translation._crashed(_run, _lang, "exits = 1"))
    for _code in _codes:
        check(f"  ...{_code!r} in it is a veto", not translation._crashed(_run, _lang, _code))
check("  ...but not for a signal", translation._crashed(rte(exit_code=-11), "c", "exit(1);")
      and translation._crashed(rte("signal: segmentation fault\n"), "go", "os.Exit(1)"))

_FILTERS = {
    "reverse the lines": (_IN + "print('\\n'.join(t.splitlines()[::-1]))",
                          "import sys\nfor x in reversed([x.rstrip('\\n') for x in sys.stdin]):\n    print(x)"),
    "uniq": (_IN + "o = []\nfor x in t.splitlines():\n    if not o or o[-1] != x: o.append(x)\nprint('\\n'.join(o))",
             _IN + "import itertools\nfor k, _ in itertools.groupby(t.splitlines()): print(k)"),
    "upper case": (_IN + "sys.stdout.write(t.upper())", "import sys\nfor x in sys.stdin: print(x.upper(), end='')")}
for _name, (_source, _target) in _FILTERS.items():
    _r, _why = _gen(_source, _target, ["b\nb\na\n"])
    check(f"a right port of a filter can be PROVEN: {_name}",
          _r["proof"] == "PROVEN" and _r["generated_inputs"]["no_output"] > 0
          and "both programs printed nothing" in _why, f"-> {_r['proof']} {_why}")
_r, _why = _gen(_FILTERS["upper case"][0], _FILTERS["upper case"][1], [""])
check("  ...but the caller's own blank input still counts, and the reason says which and why",
      _r["proof"] == "PARTLY" and "1 input(s) were inconclusive: on 1, " in _why and "produced no output" in _why
      and "first input ''" in _why, f"-> {_why}")
_r, _why = _gen(_IN, _IN)
check("  ...and nothing is certified by empty output alone", _r["proof"] == "NOT" and _r["passed"] is False)
_r, _aside, _why = _on_one(tle(), ok("1"))
check("an inconclusive input is never only counted", "on 1, the source program timed out" in _why
      and "first input '2147483647'" in _why, f"-> {_why}")

# small mistakes that people make, which the first 20 inputs have to find
for _name, _source, _target, _inputs in (
        ("counts the line end at the end as a line", _IN + "print(len(t.splitlines()), 'lines')",
         _IN + "print(len(t.split('\\n')) if t else 0, 'lines')", None),
        ("puts the last line end first", _FILTERS["reverse the lines"][0], _IN + "print('\\n'.join(t.split('\\n')[::-1]))", _TEN),
        ("counts bytes, not characters", _IN + "print(len(t))", _IN + "print(len(t.encode()))", None),
        ("counts UTF-16 units", _IN + "print(len(t))", _IN + "print(len(t.encode('utf-16-le')) // 2)", _TEN),
        ("rounds halves up", "print(round(float(input())))", "import math\nprint(math.floor(float(input()) + .5))", None),
        ("only knows ASCII capitals", _IN + "print(t.lower())",
         _IN + "print(''.join(chr(ord(c) + 32) if 'A' <= c <= 'Z' else c for c in t))", _TEN),
        ("puts the rest of a word in the wrong case", _IN + "print(t.title())", _IN + "print(t.capitalize())", _TEN),
        ("does not split at tabs", _IN + "print(t.split())",
         _IN + "import re\nprint([x for x in re.split('[ \\n]+', t) if x])", _TEN),
        ("replaces the first comma only", _IN + "print(t.strip().replace(',', ''))",
         _IN + "print(t.strip().replace(',', '', 1))", _TEN),
        ("never reads the CSV", _IN + "v = [r.split(',') for r in t.splitlines()]\nprint(len(v), sum(int(r[1]) for r in v[1:] if len(r) > 1))",
         _IN + "print(len(t.splitlines()), 0)", None),
        ("never reads the JSON", _IN + "import json\ntry:\n    print(json.dumps(json.loads(t), sort_keys=True))\nexcept Exception:\n    print('bad')",
         _IN + "try:\n    print(int(t))\nexcept Exception:\n    print('bad')", None),
        ("has one wrong ordinary number", _IN + "n = int(t.split()[0])\nprint(n % 7)",
         _IN + "n = int(t.split()[0])\nprint(n % 7 if n != 42 else 1)", _TEN)):
    _r, _why = _gen(_source, _target, _inputs)
    check(f"generated inputs find a port that {_name}", _r["proof"] == "NOT" and _r["passed"] is False, f"-> {_r['proof']} {_why}")

_r, _why = _gen(_SUM, _SUM.replace("in sys.stdin.read().split()", "in sys.stdin.read().split()[:1000]"))
_bad = [c for c in _r["cases"] if c["outcome"] == "mismatch"]
check("an input that is shown cut says so, with its length", len(_bad) == 1 and "characters)" in _bad[0]["input"]
      and any("characters)" in x for x in _r["generated_inputs"]["inputs"]), f"-> {_bad[0]['input'] if _bad else _why}")

_SETS = _IN + "print({w + str(i) for i, w in enumerate('abcdefghij')})"
_r = translation.verify_translation("python3", _SETS, "python3", _SETS, ["1", "2", "3"])
_why = " | ".join(_r["proof_reasons"])
check("a source with an order of its own is no difference, and no pass",
      _r["mismatched"] == 0 and _r["passed"] is False and "does not repeat its own output" in _why, f"-> {_r['reason']} {_why}")
_calls = []
_real, executor.execute = executor.execute, lambda language, code, stdin="", **kw: (
    _calls.append(code) or ok("1" if code == "source" else "2"))
try:
    _r = translation.verify_translation("python3", "source", "node", "target", ["1", "2", "3"])
finally:
    executor.execute = _real
check("  ...one that does repeat it still differs",
      _r["mismatched"] == 3 and _calls.count("source") == 6, f"-> {_r['mismatched']} {_calls.count('source')}")


# ── missing evidence, known differences and `passed` (re-review of r2/c) ────
def _pair_on(own, source, target, language="python3", **options):
    """Two programs that echo 0 to 9, all the caller's, and on one more input, the
    caller's (`own`) or a generated one, end as given: (result, that case, reasons)."""
    at = "77" if own else "9223372036854775809"
    real, executor.execute = executor.execute, lambda language, code, stdin="", **kw: (
        dict(source if code == "source" else target) if stdin == at else ok(stdin.strip() or "-"))
    try:
        r = translation.verify_translation(language, "source", "node", "target", [*_TEN, *([at] if own else [])],
                                           generate_inputs=True, **options)
    finally:
        executor.execute = real
    return r, next(c for c in r["cases"] if c["input"] == at), " | ".join(r["proof_reasons"])


_OOM = rte('Traceback (most recent call last):\n  File "main.py", line 2, in <module>\n    x = [0] * n\nMemoryError\n')
_KEPT = "the outputs already differed before the"
for _name, _a, _b, _limit in (
        ("both are stopped after other text", tle(stdout="total 1\n"), tle(stdout="total 2\n"), "time limit"),
        ("the source is stopped after text that the port does not print", tle(stdout="total 1\n"), ok("WRONG"), "time limit"),
        ("the port is stopped after other text", ok("total 1\nend"), tle(stdout="total 2\n"), "time limit"),
        ("the source is stopped after more than the port prints in all", tle(stdout="1\n2\n3\n"), ok("1\n2"), "time limit"),
        ("the source runs out of memory after other text", {**_OOM, "stdout": "total 1"}, ok("total 2"), "memory"),
        ("both run out of memory after other text", {**_OOM, "stdout": "a"}, {**_OOM, "stdout": "b"}, "memory")):
    for _own in (True, False):
        _r, _c, _why = _pair_on(_own, _a, _b)
        check(f"a known difference fails, own input {_own}: {_name}",
              _c["outcome"] == "mismatch" and _KEPT in _c["reason"] and _limit in _c["reason"]
              and _r["passed"] is False and _r["proof"] == "NOT", f"-> {_c['outcome']} {_c['reason']!r} {_r['passed']}")
for _name, _a, _b in (("empty", tle(), tle(stdout="total 2")), ("shorter", tle(stdout="tot"), tle(stdout="total 2\n")),
                      ("cut in a character", tle(stdout="x\ufffd"), ok("xé")),
                      ("cut in a line that goes on", tle(stdout="a "), ok("a  b"))):
    _r, _c, _why = _pair_on(False, _a, _b)
    check(f"  ...what a stopped source kept is {_name}: inconclusive", _c["outcome"] == "inconclusive" and _r["passed"] is True,
          f"-> {_c['reason']!r}")
_stopped = (tle(stdout="at 12 x"), tle(stdout="at 34 x"))
check("  ...under a mask, which can reach over the cut, nothing is certain",
      _pair_on(True, *_stopped, mask=[r"\d+"])[1]["outcome"] == "inconclusive"
      and _pair_on(True, *_stopped)[1]["outcome"] == "mismatch")
check("  ...a compiler that was stopped printed nothing of the program's",
      classify_case(tle(stdout="x", phase="compile"), ok("y"))[0] == "inconclusive")
_v, _ = _fake_verify(_small7(100, lambda n, k: str(n)),
                     _small7(20, lambda n, k: tle(stdout="wrong") if n == 70 else str(n)), sizes=(7, 1000, 2000))
check("  ...verify_optimization names it as a difference", _v["reason"] == "not equivalent: the outputs differ at size 70",
      f"-> {_v['reason']!r}")

for _name, _a, _b in (
        ("both time out", tle(), tle()), ("only the source times out", tle(), ok("1")),
        ("only the source runs out of memory", _OOM, ok("973")),
        ("only the source is killed for its memory", rte(verdict="MLE", exit_code=-9), ok("973")),
        ("both run out of memory, and one loses its buffer", {**_OOM, "stdout": "table"}, rte("terminate called after throwing an instance of 'std::bad_alloc'\n", exit_code=-6)),
        ("bytes that are not UTF-8", ok("x\ufffd"), ok("x\ufffd")),
        ("both outputs are cut", ok("1\n…[truncated]", output_truncated=True), ok("1\n…[truncated]", output_truncated=True)),
        ("an output is only partly read", ok("1", ok=False, output_error="x"), ok("1"))):
    _r, _c, _why = _pair_on(True, _a, _b)
    check(f"missing evidence on the caller's input: not passed: {_name}",
          _c["outcome"] == "inconclusive" and _r["passed"] is False and _r["reason"].startswith("could not verify")
          and _r["mismatched"] == 0 and _r["proof"] == "PARTLY", f"-> {_c['outcome']} {_r['passed']} {_r['reason']!r}")
    _r, _c, _why = _pair_on(False, _a, _b)
    check(f"  ...on a generated one it only costs PROVEN: {_name}",
          _c["outcome"] == "inconclusive" and _r["passed"] is True and _r["proof"] == "PARTLY" and _c["reason"] in _why,
          f"-> {_c['outcome']} {_r['passed']} {_r['proof']} {_r['reason']!r}")
check("a port that runs out of memory where the source fails too: missing evidence",
      [_pair_on(_own, rte("ValueError"), _OOM)[0]["passed"] for _own in (True, False)] == [False, True])
for _name, _a, _b in (("runs out of memory", ok("973"), _OOM),
                      ("times out", ok("1"), tle()), ("times out where the source fails", rte(), tle())):
    for _own in (True, False):
        _r, _c, _why = _pair_on(_own, _a, _b)
        check(f"a port that alone {_name} does not pass, own input {_own}", _r["passed"] is False, f"-> {_r['reason']!r}")
for _name, _a, _b in (("both fail", rte(), rte()), ("both fail with other codes", rte(exit_code=2), rte()), ("both print nothing", ok(""), ok(""))):
    check(f"  ...{_name} on the caller's input: both ended by themselves, so `passed` does not depend on it",
          _pair_on(True, _a, _b)[0]["passed"] is True)
# petabytes for the large numbers, which no host tries to give, and little for the others
_TABLE = "n = int(input())\ndp = [0] * (n * n // 1000 + 1)\na, b = 0, 1\nfor i in range(n % 1000): a, b = b, (a + b) % 9973\nprint(a)"
for _name, _inputs, _passes in (("generated", _TEN[:3], True), ("the caller's", [*_TEN[:3], "2147483648"], False)):
    _r = translation.verify_translation("python3", _TABLE, "python3", _TABLE.replace("dp = [0] * (n * n // 1000 + 1)\n", "if n > 10**15: raise ValueError(n)\n"),
                                        _inputs, generate_inputs=True, min_inputs=20)
    check(f"live: a source that needs memory for a table, and a port that does not: {_name}",
          _r["mismatched"] == 0 and _r["passed"] is _passes, f"-> {_r['passed']} {_r['reason']} {_r['proof_reasons']}")


def _repeats(*later, inputs=5):
    """A source that prints 1, but on its further runs as `later` says, and a port that prints 2:
    the result and how often the source ran."""
    seen, more = {}, list(later)

    def execute(language, code, stdin="", **kw):
        if code == "target":
            return ok("2")
        seen[stdin] = seen.get(stdin, 0) + 1
        return dict(more.pop(0)) if seen[stdin] > 1 and more else ok("1")

    real, executor.execute = executor.execute, execute
    try:
        return translation.verify_translation("python3", "source", "node", "target", [str(n) for n in range(inputs)]), sum(seen.values())
    finally:
        executor.execute = real


check("a source is repeated on three differences", _repeats()[0]["mismatched"] == 5 and _repeats()[1] == 8, f"-> {_repeats()[1]}")
for _name, _first in (("agrees", ok("1")), ("fails", rte()), ("times out", tle())):
    _r, _runs = _repeats(_first, ok("3"), ok("3"), ok("3"), ok("3"))
    check(f"  ...a first repeat that {_name} does not end that: later ones show that it varies",
          _r["mismatched"] == 1 and _r["inconclusive"] == 4 and _runs == 10 and _r["passed"] is False,
          f"-> {_r['mismatched']} {_r['inconclusive']} {_runs}")


# ── review of pull request #453 ─────────────────────────────────────────────
_z = "0" * 60
for _name, _a, _b, _rel, _abs, _want in (
        ("past abs by the 67th digit", "1.000001" + _z + "1", "1.0", "0", "1e-06", False),
        ("exactly abs apart", "1.000001" + _z, "1.0", "0", "1e-06", True),
        ("under abs by the 67th digit", "1.000001", "1.0" + "0" * 5 + _z + "1", "0", "1e-06", True),
        ("past abs from zero", "0.0", "0.0000010000000000000000000000000000000001", "0", "1e-06", False),
        ("exactly rel apart", "1.0", "0.99", "0.01", "0", True),
        ("past rel by the 60th digit", "1.0", "0.989" + "9" * 60, "0.01", "0", False),
        ("abs, and a tiny one of the other sign", "0.000001", "-1.0e-900000", "0", "1e-06", False),
        ("abs, and a tiny one of the same sign", "0.000001", "1.0e-900000", "0", "1e-06", True),
        ("abs, and a tiny one past any precision", "0.000001", "-1.0e-900000000000", "0", "1e-06", False),
        ("a huge one and a tiny one", "1.0e900000000000", "1.0e-900000000000", "0.01", "1e-06", False),
        ("two huge ones, exactly rel apart", "1.0e900000000000", "0.99e900000000000", "0.01", "0", True),
        ("two huge ones, past it", "1.0e900000000000", "0.98" + "9" * 60 + "e900000000000", "0.01", "0", False)):
    for _x, _y in ((_a, _b), (_b, _a)):
        _t0 = time.monotonic()
        _got = _near(_x, _y, _rel, _abs)
        check(f"tolerance, exact: {_name}", _got is _want and time.monotonic() - _t0 < 1, f"-> {_got}")
_rng = random.Random(5)  # noqa: S311 -- repeatable test data
_off = []
for _ in range(3000):
    _p, _q = (f"{_rng.choice(['', '-'])}{_rng.choice([0, 0, 1])}.{_rng.randint(0, 10 ** _rng.randint(1, 9)):0{_rng.randint(1, 9)}d}"
              f"e{_rng.randint(-9, 2)}" for _ in range(2))
    _rel, _abs = _rng.choice(["0", "0.01", "1e-09"]), _rng.choice(["0", "1e-06", "3e-08"])
    _u, _w = fractions.Fraction(_p), fractions.Fraction(_q)
    if (_u or _w) and (_rel, _abs) != ("0", "0"):
        _true = abs(_u - _w) <= max(fractions.Fraction(_abs), fractions.Fraction(_rel) * max(abs(_u), abs(_w)))
        if comparison._within(_p, _q, _rel, _abs) is not _true:
            _off.append((_p, _q, _rel, _abs))
check("tolerance, exact: 3000 pairs agree with fractions", not _off, f"-> {len(_off)}, such as {_off[:2]}")

for _space in ("\u00a0", "\u2028", "\u3000", "\x0b", "\x0c", "\x85"):
    check(f"self-check: output of {_space!a} alone can be checked", comparison.compare(_space, _space)["noticed"]
          and _pair_on(True, ok(_space), ok(_space))[0]["passed"] is True)

_long_err = {"output_truncated": True, "stderr": "x\n…[truncated]"}
for _options in ({}, {"mask": ["zzz"]}, {"float_tolerance": _TOL}):
    _r, _c, _why = _pair_on(False, ok("1", **_long_err), ok("2"), **_options)
    check(f"a cut stderr does not hide a difference in stdout, {list(_options)}",
          _c["outcome"] == "mismatch" and _r["passed"] is False, f"-> {_c['outcome']} {_c['reason']!r}")
check("  ...nor where both fail", classify_case(rte(stdout="1", **_long_err), rte(stdout="2"))[0] == "mismatch")
check("  ...a stdout that was cut stays undecided under a mask",
      _pair_on(False, ok("1\n…[truncated]", output_truncated=True), ok("2"), mask=["zzz"])[1]["outcome"] == "inconclusive")


def _flooded(stdout, **kw):
    """A failed run whose stderr was over the cap, with the sizes both executors report."""
    return rte(**{"stdout": stdout, "verdict": "OLE", "stdout_bytes": len(stdout.encode()),
                  "stderr_bytes": 70000, **_long_err, **kw})


for _name, _a, _b, _want in (
        ("the source failed by itself after x, the port was stopped after xyz", rte(stdout="x"), tle(stdout="xyz"), "mismatch"),
        ("the port failed by itself after x, the source was stopped after xyz", tle(stdout="xyz"), rte(stdout="x"), "mismatch"),
        ("the source failed by itself after xyz, the port was stopped after x", rte(stdout="xyz"), tle(stdout="x"), "inconclusive"),
        ("the source ran out of memory after x, the port failed by itself after xyz with a cut stderr",
         rte(stdout="x", verdict="MLE", exit_code=-9), rte(stdout="xyz", **_long_err), "inconclusive"),
        ("the same after x and a space", rte(stdout="x ", verdict="MLE", exit_code=-9, **_long_err), rte(stdout="xy"), "mismatch"),
        ("the same after x and a space, which can end the line", rte(stdout="x ", verdict="MLE", exit_code=-9, **_long_err), rte(stdout="x\ny"), "inconclusive"),
        ("the same with other text", rte(stdout="a", verdict="MLE", exit_code=-9), rte(stdout="xyz", **_long_err), "mismatch"),
        ("the source left with its own exit code after x and U+FFFD and a flood of stderr",
         _flooded("x\ufffd"), rte(stdout="xy"), "mismatch"),
        ("...the same beside a port that was stopped after xyz", _flooded("x\ufffd"), tle(stdout="xyz"), "mismatch"),
        ("...a port that prints more", _flooded("x", exit_code=2), rte(stdout="xy", exit_code=2), "mismatch"),
        ("...a source that prints more", rte(stdout="xy", exit_code=2), _flooded("x", exit_code=2), "mismatch"),
        ("...a port that prints the same and succeeds", _flooded("x", exit_code=2), ok("x"), "mismatch"),
        ("...with exit code 1, which can be a MemoryError whose traceback was cut", _flooded("x"), ok("x"), "inconclusive"),
        ("...with exit code 1 and a stderr that was kept, so it is none",
         _flooded("x", stderr="no", stdout_bytes=70000, stderr_bytes=2), ok("x"), "mismatch"),
        ("...with Go's exit code for the same", _flooded("x", exit_code=2, language="go"), ok("x"), "inconclusive"),
        ("...a port that prints the same and fails", _flooded("x"), rte(stdout="x"), "inconclusive"),
        ("the file-size limit ended the source",
         _flooded("x", exit_code=2, stderr_bytes=executor.FSIZE_LIMIT_BYTES), ok("x"), "inconclusive"),
        ("...or can have, where the size is not known", _flooded("x", exit_code=2, stderr_bytes=None), ok("x"), "inconclusive"),
        ("...or can have, where the host allows less",
         _flooded("x", exit_code=2, unenforced=["file_size_limit_clamped_to_hard_rlimit"]), ok("x"), "inconclusive"),
        ("the source aborted after a flood of stderr, which can hide the reason",
         _flooded("x", exit_code=-6), ok("x"), "inconclusive"),
        ("...and can have lost the rest of stdout", _flooded("x", exit_code=-6), rte(stdout="xy"), "inconclusive"),
        ("...or stopped inside a character", _flooded("x\ufffd", exit_code=-6), rte(stdout="xy"), "inconclusive"),
        ("...as a shell reports it", _flooded("x\ufffd", exit_code=134), rte(stdout="xy"), "inconclusive"),
        ("...as Windows reports it",
         _flooded("x\ufffd", exit_code=3, platform="windows"), rte(stdout="xy"), "inconclusive"),
        ("a crash after x and a space, and a flood of stderr", tle(stdout="xy"), _flooded("x ", exit_code=-11), "mismatch"),
        ("a source stopped inside a character", tle(stdout="x\ufffd"), rte(stdout="xy"), "inconclusive"),
        ("the source was killed by a signal after x, which can lose the rest", rte(stdout="x", exit_code=-11), tle(stdout="xyz"), "inconclusive")):
    check(f"limit: {_name}: {_want}", classify_case(_a, _b)[0] == _want, f"-> {classify_case(_a, _b)}")

_TB2 = 'Traceback (most recent call last):\n  File "m.py", line 3, in <module>\n    {}\n{}\n'
for _name, _run, _want in (
        ("a real MemoryError", rte(_TB2.format("x = [0] * n", "MemoryError")), True),
        ("one from numpy", rte(_TB2.format("x = np.zeros(n)", "numpy._core._exceptions._ArrayMemoryError: Unable to allocate 7 TiB")), True),
        ("one of the program's own", rte(_TB2.format("raise MemoryError('invalid record')", "MemoryError: invalid record")), False),
        ("one raised bare", rte(_TB2.format("raise MemoryError", "MemoryError")), False),
        ("text on stderr", rte("MemoryError: invalid record\n"), False),
        ("text and another exit code", rte(_TB2.format("x = [0] * n", "MemoryError"), exit_code=2), False),
        ("a word in a message", rte("job failed: out of memory slots\n"), False),
        ("bad_alloc in a log", rte("retrying after std::bad_alloc\n"), False),
        ("Node's heap", rte("\n<--- Last few GCs --->\n\nFATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory\n", exit_code=-6), True),
        ("C++", rte("terminate called after throwing an instance of 'std::bad_alloc'\n  what():  std::bad_alloc\n", exit_code=-6), True),
        ("Rust", rte("memory allocation of 8589934592 bytes failed\n", exit_code=-6), True),
        ("Rust on Windows", rte("memory allocation of 8589934592 bytes failed\n", exit_code=0xC0000409), True),
        ("C++ on Windows", rte("terminate called after throwing an instance of 'std::bad_alloc'\n", exit_code=3, platform="win32"), True),
        ("Node on Windows", rte("FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory\n", exit_code=134, platform="windows"), True),
        ("the same text with exit code 3 on Linux", rte("memory allocation of 4096 bytes failed\n", exit_code=3, platform="linux"), False),
        ("the same text with 134 on Linux", rte("memory allocation of 4096 bytes failed\n", exit_code=134, platform="linux"), False),
        ("Rust's text and an ordinary exit", rte("memory allocation of 8589934592 bytes failed\n"), False),
        ("Go", rte("fatal error: runtime: out of memory\n\ngoroutine 1 [running]:\nmain.main()\nexit status 2\n"), True),
        ("Java", rte('Exception in thread "main" java.lang.OutOfMemoryError: Java heap space\n\tat Main.main(Main.java:3)\n'), True),
        ("the executor's own verdict", rte(verdict="MLE", exit_code=-11), True)):
    check(f"limit: {_name}: {_want}", translation._limited(_run) is _want, f"-> {translation._limited(_run)}")
check("  ...so a source that refuses with such a text beside a port that succeeds is a difference",
      _pair_on(False, rte("MemoryError: invalid record\n"), ok("1"))[0]["passed"] is False)

_v, _ = _fake_verify(lambda n, k: (100 + k, "a \nb"), lambda n, k: (20 + k, "a \nb"), test_inputs=_TEN)
check("timed sizes: a blank at the end of a line makes no second output",
      _v["verification"]["proof"] == "PARTLY" and "1 different output(s)" in " ".join(_v["verification"]["proof_reasons"]),
      f"-> {_v['verification']['proof']} {_v['verification']['proof_reasons']}")

_clock = iter(range(0, 10 ** 6, 20))
check("canary: a timeout on one input does not end the search", _canary(tle(), ok("9"))["caught"] is True)
_real, translation.time = translation.time, types.SimpleNamespace(monotonic=lambda: next(_clock))
try:
    _calls = []
    _run_real, executor.execute = executor.execute, lambda language, code, stdin="", **kw: (
        (_calls.append(stdin) or tle()) if code == "canary" else ok(stdin))
    _r = translation.verify_translation("python3", "s", "node", "t", _TEN, canary_code="canary")
finally:
    translation.time, executor.execute = _real, _run_real
check("  ...but the time budget does", 0 < len(_calls) < 10 and _r["passed"] is True, f"-> {len(_calls)}")
for _step, _caught, _say in ((20, None, "no time to try it on the others"), (0, False, "too weak")):
    _clock = iter(range(0, 10 ** 6, _step)) if _step else itertools.repeat(0)
    _real, translation.time = translation.time, types.SimpleNamespace(monotonic=_clock.__next__)
    try:
        _got = _canary(*[ok(str(n)) for n in range(10)])
    finally:
        translation.time = _real
    check(f"canary: right on every input it was tried on, {_say!r}",
          _got["caught"] is _caught and _say in _got["detail"], f"-> {_got}")
_seen: dict = {}


def _clocked(language, code, stdin="", **kw):
    """A source whose first two runs of an input agree and whose third does not; the canary is the same program."""
    _seen[stdin] = _seen.get(stdin, 0) + 1
    return ok("1" if _seen[stdin] < 3 else str(_seen[stdin]))


_real, executor.execute = executor.execute, _clocked
try:
    _r = translation.verify_translation("python3", "s", "python3", "s", ["1", "2"], canary_code="s")
finally:
    executor.execute = _real
check("canary: one that differs only because the source does is not caught",
      _r["canary"]["caught"] is None and "does not repeat" in _r["canary"]["detail"], f"-> {_r['canary']}")

_side = translation._side({"ok": False, "error": "stdin is not valid Unicode", "code": errors.VALIDATION, "remedy": "fix it"}, "source")
check("a side keeps the executor's own code and remedy", (_side["code"], _side["remedy"]) == (errors.VALIDATION, "fix it"), f"-> {_side}")
_r = translation.verify_translation("python3", "print(1)", "python3", "print(1)", ["\ud800"])
check("  ...live, for an input that is not Unicode", _r["cases"][0]["source"].get("code") == errors.VALIDATION, f"-> {_r['cases'][0]['source']}")
for _bad in ({"rel": 10 ** 400, "why": "x"}, {"abs": -10 ** 400, "why": "x"}, {"rel": float("inf"), "why": "x"}):
    _r = translation.verify_translation("python3", "print(1)", "python3", "print(1)", [""], float_tolerance=_bad)
    check("tolerance: a number out of any range is refused", _r["ok"] is False and _r["code"] == errors.VALIDATION, f"-> {str(_r)[:80]}")

_g = input_gen.generated(["b\na\n"], 50, ["b\na\n"])
check("generated inputs keep the line end at the end when they reorder", "a\nb\n" in _g and "\na\nb" not in _g, f"-> {_g[:8]}")
_g = input_gen.generated([*_TEN, *(x for x in translation.DEFAULT_EDGE_INPUTS if x not in _TEN)], 20, _TEN)
check("  ...with ten inputs of the caller's there is one of each core kind", len(_g) == 5 and all(
    x in _g for x in ("9223372036854775809", "2\n1\n3\n", input_gen._TEXT[0], "42")) and any(len(x) > 5000 for x in _g), f"-> {[x[:20] for x in _g]}")
_r = translation.verify_translation("python3", _ECHO, "python3", _ECHO, ["1"] * 20, generate_inputs=True)
check("  ...an input given twenty times leaves room for them", len(_r["generated_inputs"]["inputs"]) == 19 and _r["total"] == 39,
      f"-> {len(_r['generated_inputs']['inputs'])} {_r['total']}")


# ── an original that varies: the case shows how (THE-2222) ──────────────────
for _name, _later, _shown_ok in (("prints 9 later", ok("9"), True), ("crashes later, after 9", rte(stdout="9", exit_code=3), False),
                                 ("is stopped later, after 9", tle(stdout="9"), False)):
    _v = _with_runs(2000, [ok("2000"), ok("2000"), _later], who="original")
    _case = next(c for c in _v["verification"]["cases"] if c["reason"].startswith("the original does not repeat"))
    check(f"timed sizes: an original that {_name} shows that run beside its first",
          _case["outcome"] == "inconclusive" and _case["source"]["stdout"] == "2000" and _case["source"]["ok"] is True
          and _case["target"]["stdout"] == "9" and _case["target"]["ok"] is _shown_ok
          and "both sides show the original" in _case["reason"], f"-> {_case}")
    check("  ...the verdict is as it was", _v["accepted"] is False and _v["reason"] == "equivalence not verified at size 2000"
          and _v["detail"] == "size 2000: the original does not repeat its own output"
          and _v["verification"]["mismatched"] == 0, f"-> {_v['reason']!r} {_v['detail']!r}")
check("  ...and a run that was stopped is said to be the original's", "source program timed out" in _case["target"].get("error", ""),
      f"-> {_case['target']}")


def _varying(first, later, **options):
    """The case of an original that printed `first`, and `later` in another run."""
    first, later = (run if isinstance(run, dict) else ok(run) for run in (first, later))
    v = _with_runs(2000, [first, first, later], who="original", **options)
    return next(c for c in v["verification"]["cases"] if c["reason"].startswith("the original does not repeat"))


# Each side shows 400 characters, so the difference has to be among them.
_long = "".join(f"{i:05}\n" for i in range(1000))       # 6 characters a line; line 500 starts at 3000
_other = _long.replace("00500", "0050x")
_case = _varying(_long, _other)
check("a run that differs far into the output: both sides show that place, and as much as ever",
      "00500\n00501" in _case["source"]["stdout"] and "0050x\n00501" in _case["target"]["stdout"]
      and all(len(_case[side][key]) == 400 for side in ("source", "target") for key in ("stdout", "stdout_raw")), f"-> {_case}")
check("  ...and the reason says where it is, and where what is shown begins",
      "from character 3005 on" in _case["reason"] and "begins at character 2805" in _case["reason"], f"-> {_case['reason']!r}")
_case = _varying(_long.replace("\n", "  \r\n"), _other.replace("\n", " \r\n"))
check("  ...what the program wrote is shown from the same place, also where line ends and spaces do not count",
      "00500  \r\n" in _case["source"]["stdout_raw"] and "0050x \r\n" in _case["target"]["stdout_raw"]
      and "from character 3005 on" in _case["reason"], f"-> {_case}")
_case = _varying("2000", "9")
check("  ...near the start nothing is left out", _case["source"]["stdout"] == "2000" and "from character 1 on" in _case["reason"]
      and "begins at" not in _case["reason"], f"-> {_case['reason']!r}")
_case = _varying(_long, rte(stdout=_other[:4000]))
check("  ...the same for a run that crashed", "0050x\n00501" in _case["target"]["stdout"]
      and "from character 3005 on" in _case["reason"], f"-> {_case}")
_case = _varying(_long, _long + "more")
check("  ...and for one that only printed more", _case["target"]["stdout"].endswith("00999\nmore")
      and _case["source"]["stdout"].endswith("00999") and "from character 6000 on" in _case["reason"], f"-> {_case}")
_stamped = [f"at {when}\n" + text for when, text in (("7" * 900, _long), ("8" * 1200, _other))]
_case = _varying(*_stamped, mask=[r"at \d+"])
check("under a mask it is the place in the text that was compared, not the first masked one",
      "00500\n00501" in _case["source"]["stdout"] and "0050x\n00501" in _case["target"]["stdout"]
      and f"from character {3005 + len('<masked>') + 1} on" in _case["reason"], f"-> {_case}")
check("  ...and what the program wrote is shown from there too",
      "00500\n00501" in _case["source"]["stdout_raw"] and "0050x\n00501" in _case["target"]["stdout_raw"], f"-> {_case}")
_case = _varying("0.10000001\n" + _long + "1.5\n", "0.1\n" + _long + "2.5\n",
                 float_tolerance={"rel": 1e-6, "why": "rounding"})
check("under a tolerance, a number that is close enough is not the place",
      _case["source"]["stdout"].endswith("00999\n1.5") and _case["target"]["stdout"].endswith("00999\n2.5")
      and "from character 6012 on (6005 in the second)" in _case["reason"]
      and "begins at character 5812 (5805 in the second)" in _case["reason"], f"-> {_case}")
_cut = translation._CUT_MARKERS[0]
_case = _varying(ok("a" + " " * 900 + _cut, output_truncated=True), "a" + " " * 600 + "X" + " " * 299)
check("in an output that was cut, spaces before the cut count, and the marker is not the place",
      "X" in _case["target"]["stdout"] and _cut.strip() not in _case["source"]["stdout"]
      and "from character 602 on" in _case["reason"], f"-> {_case}")
for _run, _said in ((rte(stdout="9", exit_code=3), "exited with code 3"), (rte(stdout="9", exit_code=-11), "was killed by signal 11"),
                    (tle(stdout="9"), "was stopped at the time limit"), (rte(stdout="9", exit_code=None), "did not finish"),
                    ({**rte(stdout="9", exit_code=1, stderr="exit status 3\n"), "language": "go"}, "exited with code 3"),
                    ({**rte(stdout="9", exit_code=1, stderr="signal: killed\n"), "language": "go"}, "was killed by a signal"),
                    ({**rte(stdout="9", exit_code=1, stderr="exit status " + "9" * 5000), "language": "go"}, "exited with code 1"),
                    (ok("9"), None)):
    _case = _varying("2000", _run)
    _ends = [text for text in ("exited with", "was killed", "was stopped", "did not finish") if text in _case["reason"]]
    check(f"the reason says how the run that differed ended: {_said}",
          _said in _case["reason"] and len(_ends) == 1 if _said else not _ends, f"-> {_case['reason']!r}")


_endless = {**rte(exit_code=1, stderr="exit status " + "9" * 5000), "language": "go"}
check("a Go program that prints a number too long for an exit code gets a verdict, not an error",
      translation._exit_code(_endless, "go") == 1 and not translation._crashed(_endless, "go", "os.Exit(1)"))


print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else
      "\n=== ALL TRANSLATION-VERIFICATION TESTS PASS ===")
sys.exit(1 if FAILS else 0)
