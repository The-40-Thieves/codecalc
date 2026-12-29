"""Optimisation verification and function extraction. No LLM in this module.

verify_optimization: given an original and a candidate the caller already has,
prove the candidate is a genuine improvement — same outputs, and measurably
AND SIGNIFICANTLY faster at the same sizes (a one-sided Mann-Whitney U test,
not just a ratio clearing a threshold — see `_infer_speedup`). Both gates are
measured; neither is an opinion.

extract_function: pull a named function plus its dependency closure into a
standalone program. python3 is read from its syntax tree and run beside the
original, which it must agree with to pass; other languages are cut out
best-effort and not run.

This module used to generate the candidate by calling a separately configured
model. The generation was never the differentiated part — the measurement was —
and requiring a second model made the measurement unreachable without one.
"""

from __future__ import annotations

import ast
import builtins
import collections
import json
import math
import re
import secrets
import symtable
import time

from . import errors, executor, stats, tools
from .comparison import normalize
from .translation import (
    DEFAULT_EDGE_INPUTS,
    STRICT,
    Evidence,
    MaskError,
    Rules,
    _side,
    aggregate,
    around_difference,
    case_row,
    how_it_ended,
    judge,
    left_unchecked,
    noticed,
    proof,
    rules_from,
    vanished_output_side,
    verify_translation,
)

#: Runs per size. Raised from 3: with 3-vs-3 timings the smallest one-sided
#: Mann-Whitney p a single size can ever produce is 1/C(6,3) = 1/20, so no
#: size could reach the conventional alpha=0.05 no matter how clean the
#: separation was — the inference in `_infer_speedup` below had no floor to
#: stand on. At 5-vs-5 the floor is 1/C(10,5) = 1/252, comfortably past 0.05.
REPEATS = 5

#: Per-size auto-scale floor (ms). `_timed` used to break out of its rescale
#: loop as soon as `max(measured) >= 20.0 or min(measured) >= 5.0` ACROSS ALL
#: SIZES COMBINED, so once the LARGEST tested size cleared the floor, the
#: loop stopped rescaling even though the SMALLEST sizes could still be
#: sitting in timer noise. Real evidence (main@541528bb's `ci-python` sandbox
#: job, and PR #270's, both on a hosted macOS runner): a genuine 1.9-2.4x
#: O(n)->O(1) speedup measured n=200000 at p=0.65 and n=400000 at p=0.058
#: (indistinguishable from noise) while n=800000 and n=1600000 were always
#: decisive (p<0.03) — the two largest sizes clearing the combined floor
#: silently left the two smallest never rescaled, and the majority-of-sizes
#: rule (`_accept_decision`) correctly called that "could be noise" and
#: rejected a real win.
#:
#: Fix: apply the floor PER SIZE (`_timed`, below) instead of combined across
#: sizes. With one duration to test rather than several, the old combined
#: check `d >= 20.0 or d >= 5.0` reduces to `d >= 5.0` — the `20.0` branch
#: only ever did anything when comparing the LARGEST of several sizes against
#: the SMALLEST, which is exactly the failure mode this constant now closes.
_VISIBILITY_FLOOR_MS = 5.0

#: Auto-scale rounds, per size. Unchanged from the old combined loop's "up to
#: 4x": each round multiplies a still-invisible size by 10, so the worst case
#: (a size that never clears the floor) still bottoms out at the same 10**4
#: ceiling.
_MAX_RESCALE_ROUNDS = 4

#: Wall-clock ceiling for the WHOLE measurement phase of ONE
#: `verify_optimization` call — both `_timed` calls (original AND candidate,
#: including every auto-scale round each makes) AND `_align_sizes`'s
#: re-measurement — independent of the per-execution `timeout` argument.
#:
#: A single shared budget, not one per phase: `_align_sizes` (below) already
#: avoids asking either side to run at a size the OTHER side has not itself
#: validated as a real, floor-clearing measurement — see its docstring — so
#: this is a backstop against the residual case, not the primary defence: a
#: re-measurement (or, just as easily, an ordinary `_timed` rescale round on
#: a program that is simply slow) can target a size that IS legitimate but
#: is still expensive for the SPECIFIC program running it (a real O(n) or
#: worse baseline can be cheap for a fast candidate and ruinous for itself at
#: the same n, and `_timed`'s own auto-scale ladder can walk a genuinely slow
#: baseline through several such rounds on its own, no alignment involved).
#: An earlier version of this budget covered only `_align_sizes`'s calls;
#: `_timed`'s own rescale rounds had no equivalent backstop, so a baseline
#: that needed several real rescale rounds (see the live test using one)
#: could still spend `timeout x REPEATS` per round with nothing capping the
#: total. `_bounded_timeout` (below) is threaded into every `tools._measure`
#: call this module makes — both `_timed` invocations and `_align_sizes` — so
#: the whole measurement phase shares one clock: exhausting it fails fast
#: with a coded, disclosed reason instead of running toward the whole tool's
#: 180s deadline (mcp_middleware.py's `TOOL_TIMEOUTS["verify_optimization"]`).
_MEASUREMENT_BUDGET_S = 120.0


#: Why a candidate that was faster in the first measurement is not accepted.
_NO_TIME_FOR_TURNS = ("the time ran out before the two could be timed in turns, which rules out "
                      "that only the machine got faster; try smaller sizes")


def _bounded_timeout(timeout: int, deadline: float | None,
                     repeats: int) -> tuple[int | None, str | None]:
    """Cap a per-execution timeout to whatever remains of `deadline`
    (`time.monotonic()`-based, see `_MEASUREMENT_BUDGET_S`), or refuse
    outright once it is exhausted. Two layers, not one:

      - THIS function bounds one SIZE's `repeats` executions (all of which
        have the same expected cost, so dividing the remaining budget by
        `repeats` — not also by how many DIFFERENT sizes are in the same
        batch — is a fair split for that dimension: it stops one
        pathologically slow execution among the `repeats` from starving its
        own siblings, without artificially shrinking every size's budget by
        however many OTHER, possibly much cheaper, sizes happen to share
        the call). A batch with an ascending size list (the common case —
        `_timed`'s sizes only ever grow) can have wildly different costs
        per size; dividing by the total execution count across ALL of them
        starved the largest, legitimately-slower size even when the shared
        budget had plenty of room (measured: a real O(n^2) baseline's
        largest calibrated size needed ~6.3s but an even
        `repeats x len(sizes)` split left it only ~5.7s, timing out a call
        that was well within the actual remaining budget).
      - `tools._measure`'s own `deadline` parameter is the SECOND layer: it
        checks BEFORE STARTING each size's block (not each individual
        execution) and refuses outright once the shared clock is already
        exhausted, so a batch never even ATTEMPTS a size it cannot possibly
        afford, however many sizes came before it.

    `deadline=None` (a caller with no shared budget) returns `timeout`
    unchanged: this function is a pass-through, not a new requirement.
    """
    if deadline is None:
        return timeout, None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, "measurement deadline exceeded before this batch could run"
    return max(1, int(min(timeout, remaining / max(1, repeats)))), None


def _timed(code: str, language: str, sizes: list[int], timeout: int = 30,
          deadline: float | None = None) -> dict:
    """Measure min-of-repeats per size, auto-scaling each size INDEPENDENTLY
    until ITS OWN measurement clears the visibility floor.

    Keeps `all_runs_ms` per size (not just the min) alongside `durations_ms`:
    `_infer_speedup` needs the individual runs to test before-vs-after, not
    just the headline minimum `_speedup` uses for the ratio.

    Only the sizes still below `_VISIBILITY_FLOOR_MS` are re-measured each
    round (not the whole list, as the old combined check did) — a size that
    already cleared the floor costs nothing further, and a size that never
    clears it within `_MAX_RESCALE_ROUNDS` is left as measured; `_infer_speedup`
    reports it in `sizes_below_floor` rather than silently dropping it or
    letting a still-noisy sample drag the significance test down for sizes
    that DID clear the floor (see `_VISIBILITY_FLOOR_MS`'s comment for why the
    old combined check missed exactly this case).

    `deadline` (see `_MEASUREMENT_BUDGET_S`) bounds every `tools._measure`
    call this makes — the initial batch AND every rescale round — through
    `_bounded_timeout`. Exhausting it fails the WHOLE call with a coded,
    disclosed reason rather than silently truncating the rescale ladder: a
    genuinely slow baseline can spend real, n-dependent time on several
    rescale rounds with no alignment involved, so this backstop belongs here
    too, not only in `_align_sizes`.

    `outputs` keeps every execution's whole result by size, including sizes
    that were later rescaled away: `_compare_outputs` needs what was printed,
    and `_align_sizes` the timings.
    """
    outputs: dict[int, list[dict]] = {}

    def keep(n: int, result: dict) -> None:
        outputs.setdefault(n, []).append(result)

    call_timeout, err_msg = _bounded_timeout(timeout, deadline, REPEATS)
    if err_msg:
        return {"ok": False, "error": err_msg}
    runs, err = tools._measure(language, code, sizes, call_timeout, repeats=REPEATS,
                               deadline=deadline, on_run=keep)
    if err:
        return {"ok": False, "error": err["error"]}
    for _ in range(_MAX_RESCALE_ROUNDS):
        pending = [i for i, r in enumerate(runs)
                  if r.get("duration_ms") is None or r["duration_ms"] < _VISIBILITY_FLOOR_MS]
        if not pending:
            break
        rescaled = [runs[i]["n"] * 10 for i in pending]
        call_timeout, err_msg = _bounded_timeout(timeout, deadline, REPEATS)
        if err_msg:
            return {"ok": False, "error": err_msg}
        sub_runs, err = tools._measure(language, code, rescaled, call_timeout, repeats=REPEATS,
                                       deadline=deadline, on_run=keep)
        if err:
            break
        for i, r in zip(pending, sub_runs):
            runs[i] = r
    return {
        "ok": True,
        "sizes": [r["n"] for r in runs],
        "durations_ms": [r["duration_ms"] for r in runs],
        "all_runs_ms": [r["all_runs_ms"] for r in runs],
        "outputs": outputs,
    }


def _remeasure_positions(data: dict, code: str, language: str, timeout: int,
                         fixes: list[tuple[int, int]],
                         deadline: float | None = None) -> dict:
    """Re-measure just the given `(index, new_n)` positions of `data`.

    One `_measure` call across every position that needs fixing (not one call
    per position), no auto-scale ladder: `_align_sizes` only calls this once
    it already knows the target n is a size the side being grown TOWARD has
    already run to completion and found floor-clearing — there is nothing
    left to discover, only to confirm.

    `deadline` (see `_MEASUREMENT_BUDGET_S`) is the SAME shared budget
    `_timed` uses, threaded through `_bounded_timeout` exactly the same way.
    """
    new_sizes = [n for _i, n in fixes]
    outputs = {n: list(kept) for n, kept in data.get("outputs", {}).items()}
    call_timeout, err_msg = _bounded_timeout(timeout, deadline, REPEATS)
    if err_msg:
        return {"ok": False, "error": err_msg}
    runs, err = tools._measure(
        language, code, new_sizes, call_timeout, repeats=REPEATS, deadline=deadline,
        on_run=lambda n, result: outputs.setdefault(n, []).append(result))
    if err:
        return {"ok": False, "error": err["error"]}
    sizes = list(data["sizes"])
    durations = list(data["durations_ms"])
    all_runs = list(data["all_runs_ms"])
    for (i, _n), r in zip(fixes, runs):
        sizes[i] = r["n"]
        durations[i] = r["duration_ms"]
        all_runs[i] = r["all_runs_ms"]
    return {"ok": True, "sizes": sizes, "durations_ms": durations, "all_runs_ms": all_runs,
            "outputs": outputs}


def _candidate_at(after: dict, fixes: list[tuple[int, int]]) -> dict:
    """Put the candidate's own earlier runs at the baseline's n back in place
    at the given `(index, n)` positions, where it has them.

    It rescaled past those sizes for being too fast to time well there, not for
    lack of a result, and only there did both programs run, so only there can
    their output be compared: a time taken where the baseline never ran may be
    the time of a wrong answer. A run is counted as at least 1 ms, the clock's
    step, which can only make the candidate look slower.
    """
    after = {**after, **{key: list(after[key])
                         for key in ("sizes", "durations_ms", "all_runs_ms")}}
    taken = collections.Counter()
    for i, n in fixes:
        # Two positions can meet at one n (2000 scaled up, and 20000): each has
        # run there itself, so each takes its own runs.
        start, taken[n] = taken[n], taken[n] + REPEATS
        timed = [max(float(r["duration_ms"]), 1.0)
                 for r in after.get("outputs", {}).get(n, [])[start:start + REPEATS]
                 if r.get("ok") and r.get("duration_ms") is not None]
        if timed:
            after["sizes"][i] = n
            after["durations_ms"][i] = min(timed)
            after["all_runs_ms"][i] = timed
    return after


def _align_sizes(before: dict, after: dict, original: str, candidate: str,
                 language: str, timeout: int,
                 deadline: float | None = None) -> tuple[dict, dict]:
    """Grow the CANDIDATE side up to the baseline's n at each position where
    the two sides disagree and the baseline cleared the floor there; never
    grow the baseline. Where the candidate scaled further than the baseline,
    the candidate's earlier runs at the baseline's n are used instead; see
    below for why growing the baseline there is unsafe and unnecessary.

    `_timed(original, ...)` and `_timed(candidate, ...)` each auto-scale every
    size INDEPENDENTLY (see `_timed`'s docstring) — so the two sides can now
    disagree at SOME positions and agree at others, not just "same length,
    every value different" the way a single combined rescale ladder produced.

    For a position where the two sides disagree, re-measure whichever side
    has the SMALLER n, at the OTHER side's n — one `_measure` call per side,
    batched across every position that needs fixing on that side — but ONLY
    when the LARGER side's own duration at its own n already cleared
    `_VISIBILITY_FLOOR_MS`: that n is then a real, informative, floor-
    clearing size, not just an arithmetic ceiling, and it is SAFE to ask the
    smaller side to run there too (unchanged from this function's original
    version — the whole other side of this decision is the fix below).

    It is NOT safe, and it turns out not to be NECESSARY either, when the
    larger side never cleared the floor there — i.e. it exhausted
    `_MAX_RESCALE_ROUNDS` in `_timed` without becoming visible (a genuine
    O(1) candidate at n up to `10**_MAX_RESCALE_ROUNDS` times the default, or
    symmetrically an unusually fast baseline). That n was never validated as
    useful (the side that reached it is still invisible there) or as safe
    for the other side (only the side that reached it has ever run at that
    n). An earlier version of this function reacted by forcing the OTHER
    side up to it anyway (unsafe: a real O(n) or O(n^2) baseline forced to
    10**4x its converged n) or, once that was fixed, by shrinking the
    exhausted side back down and marking the position excluded — which
    turned out to be WRONG whenever the smaller side is the baseline: a
    baseline that clears the floor at its own n, paired against a candidate
    too fast to register even after exhausting its entire rescale budget, is
    not a measurement failure. It is the single most decisive result this
    tool can produce, and excluding it drove `sizes_total` to 0 for the
    exact genuine-O(1)-win case this whole auto-scale system exists to
    certify (reviewer repro: per-size ratios 20x-2400x, `accepted=False`,
    "no size had enough comparable runs").

    So, per mismatched position:

      - candidate n < baseline n, and the baseline's own duration at its n
        cleared the floor: grow the candidate up to match it (a real,
        floor-clearing size the baseline already ran; the candidate is the
        arm expected to be cheaper there, and the shared budget bounds the
        case where it is not).
      - candidate n > baseline n (the candidate rescaled further, typically
        because it is too fast to register): go back to the candidate's
        own runs at the baseline's n (`_candidate_at`), which are the only
        ones whose output can be compared. No new run. Never grow
        the baseline to meet it — measured live, a real O(n^2) baseline
        asked to run at a padded O(1) candidate's rescaled n timed out and
        turned a genuine win into "baseline re-measurement failed". Only
        where those runs were not kept is the position left mismatched, and
        then `verify_optimization` does not accept it. `_speedup` and
        `_infer_speedup` (below) apply an ASYMMETRIC rule downstream: a
        position is usable whenever the BASELINE side is itself valid and
        floor-clearing, regardless of whether the candidate is — pairing
        baseline@bn against candidate@an directly (an >= bn is guaranteed
        whenever the candidate is the exhausted side, and a comparison at a
        LARGER candidate n than the baseline's is conservative by
        monotonicity: if candidate is still faster while doing MORE work,
        it is faster, full stop) — and BOTH `size` and `size_after` are
        recorded so the mismatched pairing is disclosed, never silently
        presented as same-n. A position is excluded (`sizes_below_floor`)
        only when the BASELINE side is the one that is invalid or never
        cleared the floor: shrinking it further (it already tried its own
        SMALLER starting sizes and failed) could not help, so no
        re-measurement is useful there either.

    Every re-measurement this function still makes goes through
    `_bounded_timeout`'s SHARED `deadline` (see `_MEASUREMENT_BUDGET_S`) —
    the residual risk of a re-measurement target that IS validated but is
    still expensive for the specific program catching up to it (a real
    O(n) or worse baseline can be cheap for a fast candidate and ruinous for
    itself at the same n) is bounded there, not here.
    """
    b_sizes, a_sizes = before.get("sizes"), after.get("sizes")
    if not b_sizes or not a_sizes or b_sizes == a_sizes:
        return before, after
    b_durs = before.get("durations_ms") or []
    fix_after: list[tuple[int, int]] = []
    step_back: list[tuple[int, int]] = []
    for i, (bn, an) in enumerate(zip(b_sizes, a_sizes)):
        if bn == an:
            continue
        bd = b_durs[i] if i < len(b_durs) else None
        if bn < an:
            # `after` scaled more. NEVER grow the baseline to meet it: the
            # baseline is floor-clearing at bn (or `_timed` would have
            # rescaled it itself), and the candidate ran at bn on its way
            # to an, so those runs are the ones to use. Growing the SLOW arm
            # to the FAST arm's n is exactly the runaway this fix exists to
            # stop — measured live: a real O(n^2) baseline asked to run at
            # a padded O(1) candidate's 5x-rescaled n timed out at 21s and
            # turned a genuine 37x win into "baseline re-measurement
            # failed".
            if bn in (after.get("outputs") or {}):
                step_back.append((i, bn))
        else:
            # Symmetric: `before` scaled more. Grow `after` up to `bn` only
            # if `before` actually cleared the floor at its own bn.
            # Otherwise the BASELINE is the exhausted side — leave both as
            # they are; the asymmetric downstream rule excludes on a
            # baseline that never cleared the floor regardless of the
            # candidate, and shrinking it further cannot change that.
            if bd is not None and bd >= _VISIBILITY_FLOOR_MS:
                fix_after.append((i, bn))
    if step_back:
        after = _candidate_at(after, step_back)
    if fix_after:
        after = _remeasure_positions(after, candidate, language, timeout, fix_after, deadline)
        if not after.get("ok"):
            return before, after
    return before, after


def _time_in_turns(before: dict, after: dict, original: str, candidate: str, language: str,
                   timeout: int, deadline: float | None = None) -> tuple[dict, dict, str | None]:
    """Time both programs again at the sizes that count, taking turns: A B, B A, ...

    `_timed` runs all of one program and then all of the other. A machine that
    gets faster in between makes the second look faster at every size at once,
    and the significance test cannot see it, because it assumes runs that do not
    depend on when they were made. In turns, both get the same share of it.

    The new times take the place of the old ones, which had only to find the
    sizes. The third value says why that could not be finished, if a program
    failed or the time ran out: then the times are of no use, but what was
    printed until then still is.
    """
    before, after = ({**side, **{key: list(side[key]) for key in ("durations_ms", "all_runs_ms")}}
                     for side in (before, after))
    for side in (before, after):
        if side.get("outputs") is not None:
            side["outputs"] = {n: list(kept) for n, kept in side["outputs"].items()}
    known: dict[tuple[int, int], tuple[list[float], list[float]]] = {}
    for i, baseline_ms in enumerate(before["durations_ms"]):
        if (baseline_ms is None or baseline_ms < _VISIBILITY_FLOOR_MS
                or i >= len(after["durations_ms"]) or after["durations_ms"][i] is None):
            continue  # `_comparable_positions` leaves these out
        pair = before["sizes"][i], after["sizes"][i]
        if pair not in known:  # two positions can meet at one size
            times = known[pair] = [], []
            arms = [("the original", original, before, 0), ("the candidate", candidate, after, 1)]
            for turn in range(REPEATS):
                for who, code, side, arm in arms if turn % 2 == 0 else reversed(arms):
                    n = pair[arm]
                    # Not a share of what is left, as one of the two can take most of
                    # it. In whole seconds, rounded up: a late end is seen below.
                    left = timeout if deadline is None else deadline - time.monotonic()
                    if left <= 0:
                        return before, after, _NO_TIME_FOR_TURNS
                    limit = min(timeout, math.ceil(left))
                    result = executor.execute(language, code, stdin=f"{n}\n", timeout=limit)
                    if side.get("outputs") is not None:
                        side["outputs"].setdefault(n, []).append(result)
                    if (deadline is not None and time.monotonic() > deadline) or (
                            result.get("timed_out") and limit < timeout):
                        return before, after, _NO_TIME_FOR_TURNS
                    if result.get("timed_out"):
                        return before, after, f"{who} timed out at n={n} when the two were timed in turns"
                    if not result.get("ok") or result.get("duration_ms") is None:
                        return before, after, f"{who} failed at n={n} when the two were timed in turns"
                    # at least the clock's step, as in `_candidate_at`
                    times[arm].append(max(float(result["duration_ms"]), 1.0))
        for side, runs in zip((before, after), known[pair], strict=True):
            side["durations_ms"][i], side["all_runs_ms"][i] = min(runs), list(runs)
    return before, after, None


def _comparable_positions(before: dict, after: dict) -> tuple[list[dict], list[dict]]:
    """Pair `before`/`after` per position under the ASYMMETRIC visibility
    rule `_speedup` and `_infer_speedup` both need — computed ONCE so the
    headline `speedup.ratio` and the significance test can never disagree
    about which positions counted (an earlier version let `_speedup` apply
    its own, looser floor than `_infer_speedup`'s, so the ratio could be
    built from durations the significance test had already excluded).

    A position is COMPARABLE whenever the BASELINE side is measurable and
    cleared `_VISIBILITY_FLOOR_MS` — regardless of whether the candidate
    did. A baseline that is genuinely slower tells you something real the
    moment it is visible; a candidate too fast to register even at a size
    the baseline needed real rescaling to reach is not a measurement
    failure, it is the most decisive evidence this tool can produce (see
    `_align_sizes`'s docstring — the mismatched `size`/`size_after` pair
    at such a position is intentional, never re-measured away). A position
    is EXCLUDED only when the baseline itself is unmeasurable, never
    cleared the floor, has no recorded measurement, or either side lacks
    the >=2 raw runs a significance test needs — this is the single set of
    reasons; `_speedup` and `_infer_speedup` differ only in what they DO
    with a comparable position; `sizes_total (_infer_speedup) + ratio's
    triple count (_speedup)` are identical.

    Returns `(comparable, excluded)`. Each `comparable` entry carries
    `size` (the baseline's n), `before_ms`, `after_ms`, `b_sample`,
    `a_sample`, and `size_after` ONLY when the candidate's n differs from
    `size` (the common, aligned case stays a single number — see
    `_align_sizes`). Each `excluded` entry is `sizes_below_floor`-shaped:
    `size`, `before_ms`, `after_ms` (either `None` when never recorded).
    `len(sizes) == len(comparable) + len(excluded)` always holds, counting
    `sizes` as `max(len(before["sizes"]), len(after["sizes"]))` positions.
    """
    b_sizes = before.get("sizes") or []
    a_sizes = after.get("sizes") or []
    b = before.get("durations_ms") or []
    a = after.get("durations_ms") or []
    b_runs = before.get("all_runs_ms") or []
    a_runs = after.get("all_runs_ms") or []
    total = max(len(b_sizes), len(a_sizes))

    comparable: list[dict] = []
    excluded: list[dict] = []
    for i in range(total):
        if i >= len(b_sizes) or i >= len(b) or i >= len(a):
            # No recorded baseline measurement at all for this position (a
            # before/after length mismatch) — still named, never silently
            # skipped.
            size = b_sizes[i] if i < len(b_sizes) else (a_sizes[i] if i < len(a_sizes) else i)
            excluded.append({"size": size, "before_ms": None, "after_ms": None})
            continue
        bn = b_sizes[i]
        an = a_sizes[i] if i < len(a_sizes) else bn
        bb, aa = b[i], a[i]
        b_sample = b_runs[i] if i < len(b_runs) else []
        a_sample = a_runs[i] if i < len(a_runs) else []
        # The asymmetric rule: only the BASELINE side's floor/measurability
        # excludes a position. `aa`'s own visibility floor is deliberately
        # NOT checked here — that was the bug (reviewer repro: a genuine
        # O(1) candidate drove `sizes_total` to 0 because the OLD, symmetric
        # rule excluded on EITHER side being below the floor). `aa > 0.0`
        # only, same as `_speedup` always required: a 0ms optimized run is
        # reachable and would raise `ZeroDivisionError` on the ratio.
        if (bb is None or bb <= 1.0 or bb < _VISIBILITY_FLOOR_MS
                or aa is None or aa <= 0.0):
            excluded.append({"size": bn, "before_ms": bb, "after_ms": aa})
            continue
        # Raw-run sufficiency (>= 2 runs a side for a significance test) is
        # NOT a comparability reason: the headline ratio needs only the
        # medians (`_speedup` is called on duration-only dicts by callers
        # and tests alike). `_infer_speedup` checks the samples itself and
        # files a comparable-but-untestable position under
        # `sizes_below_floor`, so its invariant still holds.
        entry = {"size": bn, "before_ms": bb, "after_ms": aa,
                 "b_sample": b_sample, "a_sample": a_sample}
        if an != bn:
            entry["size_after"] = an
        comparable.append(entry)
    return comparable, excluded


def _speedup(before: dict, after: dict, comparable: list[dict] | None = None) -> dict:
    """Ratio after/before per size (median used as the headline).

    `comparable=None` (the default): built from `_testable_positions`'
    SURVIVORS — the same testability floor and normal-approximation-
    reliability gate `_infer_speedup` applies — so the headline ratio and
    `per_size` can only ever be built from a size the significance test also
    kept. A size `_infer_speedup` excludes as too noisy to test (fewer than
    `stats.min_testable_n` runs a side, or a tie routed to the normal
    approximation with overlapping ranges below `_NORMAL_APPROX_MIN_N`) can
    no longer set the median ratio while `inference.sizes_below_floor` says
    it was excluded — true of EVERY call, not just `verify_optimization`'s
    (codecalc issue #328 — an earlier version of this fix only reconciled
    `_speedup` with `_comparable_positions`'s OWN floor, leaving
    `_infer_speedup`'s two further, narrower filters unfed-back; a second
    pass closed the remaining gap: the default itself used to reproduce the
    bug for any caller that omitted `comparable`, with only
    `verify_optimization` passing survivors explicitly).

    Pass `comparable` explicitly for two reasons: `verify_optimization`
    does it to reuse the ONE `_testable_positions` call it also makes for
    `inference`, rather than have this function repeat it; a caller that
    genuinely wants the WIDER, unfiltered `_comparable_positions` pool
    (no significance filtering at all — the pre-#328-fix behaviour) passes
    `_comparable_positions(before, after)[0]` — this module's own tests do,
    to document what the raw measurement looked like before
    `_infer_speedup`'s filters run (see the codecalc issue #328 CI
    reproductions in tests/test_translation_verify.py). `comparable` also
    accepts raw duration-only entries with no `b_sample`/`a_sample` (as
    `_comparable_positions` returns when `before`/`after` carry no
    `all_runs_ms`) — the default does NOT: with no raw runs,
    `_testable_positions`' own testability floor excludes every position,
    so a caller measuring bare `durations_ms` (no significance test
    possible at all) must pass `_comparable_positions(...)[0]` explicitly.
    """
    if comparable is None:
        comparable, _excluded, _min_n = _testable_positions(before, after)
    if not comparable:
        return {"ratio": None, "measurable": False, "per_size": [],
                "reason": "no size survived both the visibility floor and "
                          "the significance test's own filters (baseline "
                          "below the visibility floor, the optimized run "
                          "measured 0ms, too few runs a side, or a tied "
                          "comparison the normal approximation doesn't "
                          "trust at that n) — see inference.sizes_below_floor"}
    ratios = [e["before_ms"] / e["after_ms"] for e in comparable]
    import statistics
    median = statistics.median(ratios)
    per_size = []
    for e in comparable:
        row = {"n": e["size"], "before_ms": e["before_ms"], "after_ms": e["after_ms"],
              "ratio": round(e["before_ms"] / e["after_ms"], 2)}
        if "size_after" in e:
            # The candidate's n differs from the baseline's — an
            # intentionally unaligned, disclosed pairing (see
            # `_align_sizes`'s docstring), not a mislabelled row.
            row["n_after"] = e["size_after"]
        per_size.append(row)
    return {
        "ratio": round(median, 2),
        "measurable": True,
        "per_size": per_size,
    }


#: Two-tailed significance level for the per-size Mann-Whitney test. The test
#: itself is one-sided (`alternative="less"`: after < before), but 0.05 is the
#: conventional name for "this could plausibly be noise" regardless of
#: sidedness, and callers reading `inference.alpha` expect the familiar number.
ALPHA = 0.05

#: `verify_optimization`'s own default, promoted to a module constant so
#: `_infer_speedup` can share it (see (e) below) rather than the two
#: functions carrying independently-chosen literals that could silently
#: drift apart.
DEFAULT_MIN_SPEEDUP = 1.15

#: Below this many observations A SIDE, a `normal_approximation`-method
#: p-value (see `stats.mann_whitney_u`) is not treated as informative enough
#: to count toward a rejection WHEN the two samples' ranges overlap (see
#: `_ranges_overlap`) — even when it clears alpha. `REPEATS` (5) is BELOW
#: this floor on purpose: the approximation is asymptotic, and `stats.py`'s
#: own module docstring says so explicitly — "at n=m=5 (10 observations) it
#: is a rough guide, not a number worth calling alpha=0.05 against" — yet
#: ties (coarse wall-clock resolution, or two genuinely-equal runs) route
#: straight to it regardless of n, and wall-clock timings tie constantly at
#: REPEATS=5. This is what closed a REAL false accept: CI measured
#: IDENTICAL before/after code as accepted=True at ratio 1.21, sizes_rejecting
#: 2/3, both "rejecting" sizes tied and normal_approximation at n=5 a side
#: (p=0.023, p=0.047) — an approximation the module that computed it does not
#: trust at that sample size, deciding the vote. The overlap qualifier
#: (`_ranges_overlap`) matters in practice, not just in theory: gating on the
#: method+n alone (no overlap check) measured LIVE as nearly BLINDING the
#: tool — a real ~16x algorithmic win accepted only 1/10 runs, because this
#: tool's own integer-millisecond timings tie constantly even for a
#: genuinely, unambiguously fast candidate (every one of its runs can land on
#: the same rounded ms with zero overlap against the baseline). A size
#: excluded here is disclosed in `sizes_below_floor` with a `reason`, not
#: silently dropped (see codecalc issue #285, which is about the missing
#: `method` field this constant now acts on, not just surfaces).
_NORMAL_APPROX_MIN_N = 8

#: At or below this many COUNTED sizes, `_accept_decision` requires EVERY one
#: to reject rather than a bare majority. With few, independent per-size
#: tests, "a majority" (e.g. 2 of 3) still lets ONE false-positive size carry
#: the accept vote — exactly the CI incident this whole layered fix closes
#: (2/3 sizes "rejecting" on IDENTICAL code, majority satisfied, accepted).
#: Requiring unanimity at small k needs no per-test alpha correction to
#: control the family-wise error: three independent tests that must ALL
#: reject at alpha=0.05 have a chance false-accept probability far below
#: 0.05 on their own (assuming independence, ~0.05^3). See `_fwer_correction`.
_FWER_UNANIMITY_MAX = 3

#: Fewer COUNTED sizes than this can never yield accepted=True. Unanimity
#: over ONE size is no correction at all: it is a single uncorrected test at
#: the nominal alpha — exactly the shape the layered fix above exists to
#: refuse, reached by a different road (the other planned sizes excluded as
#: tied/overlapping/under-populated, the one survivor rejecting by chance).
#: Measured by adversarial review with a 500,000-trial Monte Carlo of
#: IDENTICAL code (Gaussian jitter, integer ms, REPEATS=5, 3 sizes): a
#: 0.357% false-accept rate, 97.6% of it through a lone surviving size. A
#: single testable size is a data-poverty condition, and the honest verdict
#: for it is "not enough was measurable to certify", stated as such in
#: `decision_basis`, not "verified faster". A caller who hits it can add
#: sizes (`REPEATS` is a module constant, not a tool parameter); the
#: `sizes_below_floor` reasons say which sizes fell out and why.
_MIN_COUNTED_SIZES = 2


def _fwer_correction(k: int, alpha: float) -> tuple[float, str]:
    """Family-wise error control for the "how many of `k` counted sizes must
    reject" decision `_accept_decision` makes — (d) in the false-accept fix.

    Two regimes, chosen by `k` (the number of sizes that survived every
    other exclusion in `_infer_speedup` — visibility floor, testability,
    normal-approximation reliability):

      k <= `_FWER_UNANIMITY_MAX`   No per-test correction; every counted
                                   size must reject (unanimity). Cheap
                                   sizes make unanimity itself the control —
                                   see `_FWER_UNANIMITY_MAX`'s docstring.

      k >  `_FWER_UNANIMITY_MAX`   `alpha / k` per size (Bonferroni), and
                                   still only a MAJORITY of those harder-to-
                                   clear tests is required. Unanimity across
                                   many sizes would be brittle against
                                   ordinary per-size timing noise (a single
                                   size out of, say, 8 landing on a bad
                                   sample would veto an otherwise-decisive
                                   win); Bonferroni-correcting each test's
                                   own alpha keeps the chance of ANY single
                                   size falsely rejecting at ~`alpha` total
                                   across all `k` of them, so requiring only
                                   a majority of those corrected tests still
                                   keeps a chance false accept much rarer
                                   than the uncorrected majority rule this
                                   whole fix replaces.

    Returns `(effective_alpha, correction_name)`. `k <= 0` returns
    `(alpha, "n/a")` — `_fwer_satisfied` always returns False for
    `sizes_total == 0` regardless of what this returns, so the value here is
    never actually consulted, but IS documented.
    """
    if k <= 0:
        return alpha, "n/a"
    if k <= _FWER_UNANIMITY_MAX:
        return alpha, "unanimity"
    return alpha / k, "bonferroni"


def _ranges_overlap(a_sample: list[float], b_sample: list[float]) -> bool:
    """Do two raw-run samples' VALUE RANGES overlap at all — used to decide
    whether (b)'s normal-approximation reliability gate actually applies.

    A tie ANYWHERE in the combined sample routes `stats.mann_whitney_u` to
    the normal approximation (see `stats.py`), and this tool's own wall-clock
    timings (integer milliseconds) tie constantly — measured directly: a
    genuine ~6x O(1) win's candidate arm alone produced `[42, 42, 45, 53,
    42]`, three ties, from ordinary process-spawn jitter clustering on the
    same rounded millisecond, with NO overlap at all against the baseline's
    `[243..266]` range. Excluding EVERY tied result below
    `_NORMAL_APPROX_MIN_N` (the first version of this fix) is not just
    conservative, it is nearly BLIND: measured live on this box, that
    version accepted a real 16x algorithmic win only 1 time in 10 runs,
    because REPEATS=5 at integer-ms resolution ties on almost every size
    regardless of whether the two arms are genuinely different.

    What actually makes the normal approximation's tie correction untrustworthy
    at n=5 is not "a tie happened somewhere" — it is a comparison the timer
    could not have ordered even in principle: two runs, one from EACH side,
    landing on the same rounded millisecond (or the two sides' ranges
    crossing at all). That is the literal, operational meaning of "below the
    timer's resolution" — a tie confined to duplicate readings WITHIN one
    side (the fast-candidate case above) does not create that ambiguity: the
    two arms are still cleanly, unambiguously ordered.

    Returns True when the two samples' `[min, max]` ranges intersect
    (inclusive — landing on the SAME boundary value counts as ambiguous,
    not narrowly avoided).
    """
    return not (max(a_sample) < min(b_sample) or max(b_sample) < min(a_sample))


def _fwer_satisfied(sizes_total: int, sizes_rejecting: int, correction: str | None) -> bool:
    """Does `sizes_rejecting` clear the bar `correction` (see
    `_fwer_correction`) demands out of `sizes_total`? Shared by
    `_infer_speedup` (to state the rule in `decision_basis`) and
    `_accept_decision` (to actually gate `accepted`) so the two can never
    disagree about what "enough" means.

    `correction=None` (an older or hand-built `inference` dict that predates
    this fix — see tests/test_grades.py's fixtures) falls back to the
    ORIGINAL bare-majority rule rather than raising: a caller that never
    knew about unanimity/Bonferroni gets the same answer it always did.
    """
    if sizes_total == 0:
        return False
    if correction is not None and sizes_total < _MIN_COUNTED_SIZES:
        # A lone counted size is a single uncorrected test — see
        # `_MIN_COUNTED_SIZES`. Only the legacy (correction=None) path keeps
        # its original answer, for the same reason it keeps the majority rule.
        return False
    if correction == "unanimity":
        return sizes_rejecting == sizes_total
    return sizes_rejecting * 2 > sizes_total


def _testable_positions(before: dict, after: dict,
                        alpha: float = ALPHA) -> tuple[list[dict], list[dict], int]:
    """Narrow `_comparable_positions`'s pool to exactly the sizes
    `_infer_speedup`'s significance test can actually use — factored out so
    `_infer_speedup` (to build `per_size`) and `verify_optimization` (to
    build the headline `speedup.ratio` from the SAME survivors) can never
    disagree about which positions counted (codecalc issue #328: an earlier
    fix reconciled `_speedup` with `_comparable_positions`'s own floor but
    left these two further, narrower filters unfed-back, so a size excluded
    here could still set the headline median).

    A size that two positions ended on is kept once. Then this
    applies exactly gates (c) and (b) from `_infer_speedup`'s docstring, in
    the same order, so `excluded`'s shape and content are unchanged from
    what `_infer_speedup` computed inline before this was extracted:

      (c) fewer than `stats.min_testable_n(alpha)` runs a side is
          structurally unable to reject the null no matter how clean the
          separation (#284).
      (b) a tie routed the comparison to `stats.mann_whitney_u`'s normal
          approximation at fewer than `_NORMAL_APPROX_MIN_N` runs a side,
          AND the two samples' raw-run ranges overlap (`_ranges_overlap`) —
          below the timer's resolution (#285).

    Gate (e) — a surviving size's OWN ratio must also clear the caller's
    `min_speedup` to count as REJECTING — is deliberately NOT applied here:
    it decides whether a size counts toward the significance VOTE, not
    whether the size's measurement is trustworthy enough to report at all,
    so it stays in `_infer_speedup` (`sizes_rejecting`) and never removes a
    position from this function's survivors or from `_speedup`'s pool.

    Each survivor carries everything `_comparable_positions` gives it
    (`size`, `before_ms`, `after_ms`, `b_sample`, `a_sample`, optional
    `size_after`) plus the `stats.mann_whitney_u` result already computed
    for it (`mwu`), so `_infer_speedup` never runs the same test twice.

    Returns `(survivors, excluded, min_n)`. `excluded` extends
    `_comparable_positions`'s own excluded list with (c)/(b)'s reasons —
    identical in shape to `_infer_speedup`'s `sizes_below_floor`.
    """
    comparable, excluded = _comparable_positions(before, after)
    # (c): a size below the smallest n whose exact p COULD be < alpha is not
    # merely untested, it is structurally incapable of rejecting — counting
    # it against the vote it can never contribute a rejection to is exactly
    # backwards (codecalc #284: dropping one such size flipped a genuine 10x
    # win from rejected to accepted). Replaces the old flat `< 2` guard,
    # computed from `alpha` rather than hard-coded so the two never drift.
    min_n = stats.min_testable_n(alpha)
    testable = []
    counted = set()
    for e in comparable:
        if e["size"] in counted:
            # 1000 scaled up to 10000 beside a 10000 of its own: one size
            # measured twice, which must not pass for two that agree
            excluded.append({
                "size": e["size"], "before_ms": e["before_ms"], "after_ms": e["after_ms"],
                "reason": "a smaller size was scaled up to this one, which is already counted",
            })
        elif len(e["b_sample"]) < min_n or len(e["a_sample"]) < min_n:
            excluded.append({
                "size": e["size"], "before_ms": e["before_ms"], "after_ms": e["after_ms"],
                "reason": (f"fewer than {min_n} runs per side ({len(e['b_sample'])} "
                          f"before / {len(e['a_sample'])} after) — the smallest n "
                          f"whose exact one-sided p can be < alpha={alpha} at all "
                          f"is {min_n} (1/C(2n,n)); a smaller sample cannot reject "
                          f"the null no matter how clean the separation"),
            })
        else:
            counted.add(e["size"])
            testable.append(e)

    survivors = []
    for e in testable:
        mwu = stats.mann_whitney_u(e["a_sample"], e["b_sample"], alternative="less")
        n_before, n_after = len(e["b_sample"]), len(e["a_sample"])
        # (b): a tie routed this size to the normal approximation, and that
        # approximation is asymptotic — `stats.py`'s own docstring: not "a
        # number worth calling alpha against" at n=5. Below
        # `_NORMAL_APPROX_MIN_N` a side, distrust it — but ONLY when the two
        # samples' ranges actually overlap (`_ranges_overlap`): a tie
        # confined to duplicate readings WITHIN one side (this tool's own
        # measurements do this constantly at integer-ms resolution — see
        # that function's docstring) does not make the comparison ambiguous,
        # and excluding it anyway measured as nearly BLINDING the tool to
        # genuine wins, not just conservative.
        if (mwu["method"] == "normal_approximation"
                and (n_before < _NORMAL_APPROX_MIN_N or n_after < _NORMAL_APPROX_MIN_N)
                and _ranges_overlap(e["a_sample"], e["b_sample"])):
            excluded.append({
                "size": e["size"], "before_ms": e["before_ms"], "after_ms": e["after_ms"],
                "reason": (f"a tie routed this size to the normal approximation "
                          f"(stats.mann_whitney_u's method) AND the two samples' "
                          f"ranges overlap — below {_NORMAL_APPROX_MIN_N} runs per "
                          f"side ({n_before} before / {n_after} after here) that is "
                          f"below the timer's resolution: the timer cannot always "
                          f"say which side a given pair of runs favoured — see "
                          f"stats.py's own module docstring on why n=5 is 'not a "
                          f"number worth calling alpha against'"),
            })
            continue
        survivors.append({**e, "mwu": mwu})
    return survivors, excluded, min_n


def _infer_speedup(before: dict, after: dict, alpha: float = ALPHA,
                   min_speedup: float = DEFAULT_MIN_SPEEDUP,
                   positions: tuple[list[dict], list[dict], int] | None = None) -> dict:
    """Test, per size, whether `after` is stochastically faster than `before`.

    `_speedup`'s median ratio says HOW MUCH faster the measured runs were; it
    says nothing about whether that gap could be noise. With `REPEATS` runs
    per size this runs a one-sided Mann-Whitney U test — H1: after's runtimes
    are stochastically LESS than before's — at each size independently, using
    the raw `all_runs_ms` samples `_timed` now keeps rather than only the
    per-size minimum.

    Per-size, not pooled across sizes: the sizes are different workloads (an
    O(n) algorithm at n=2000 and n=20000 are not exchangeable observations of
    "the same thing"), so pooling their raw ratios into one test would treat
    a real complexity-class difference as within-test noise. The per-size
    verdicts are combined into ONE decision by `_fwer_satisfied`: every
    counted size must reject when there are `_FWER_UNANIMITY_MAX` or fewer,
    a majority at a Bonferroni-corrected alpha above that, and never fewer
    than `_MIN_COUNTED_SIZES` counted sizes at all. (The original rule here
    was a bare "majority of sizes reject"; the CI incident described below is
    what that rule let through.)

    Comparability is `_comparable_positions`'s ASYMMETRIC rule: a position
    counts whenever the BASELINE is itself measurable and floor-clearing,
    regardless of the candidate — see that function's docstring for why the
    OLD, symmetric "either side below the floor excludes" rule was a bug,
    not a safety margin (it drove `sizes_total` to 0 for a genuine O(1) win).
    A comparable position where the candidate's n differs from the
    baseline's (the candidate exhausted its own rescale budget without
    clearing the floor — see `_align_sizes`) is tested directly: the
    baseline's sample at its own n against the candidate's sample at ITS OWN
    (larger) n, which is CONSERVATIVE by monotonicity — if the candidate is
    still faster while doing at least as much work, it is faster — and
    `size_after` in that entry discloses the mismatch rather than silently
    presenting it as same-n. Every excluded position is named in
    `sizes_below_floor` (with whatever `before_ms`/`after_ms` it has; `None`
    where a duration was never available), never silently dropped.
    `len(sizes) == len(inference["per_size"]) +
    len(inference["sizes_below_floor"])` holds for every result this
    function returns: a size is read as a pass, a fail, or an explicit
    "excluded, and here is why" — never as nothing at all.

    Three further gates, all part of the same false-accept fix (a live CI
    run certified IDENTICAL before/after code as `accepted=True`). (b) and
    (c) are applied by the shared `_testable_positions` (see its own
    docstring) rather than inline here, so `verify_optimization` can pass
    the exact same survivors into `_speedup` — the headline ratio used to
    come from the wider `_comparable_positions` pool regardless of what
    these two gates excluded (codecalc #328):

      (b) a size whose test used `stats.mann_whitney_u`'s `normal_approximation`
          method (routed there by a tie — see `stats.py`'s module docstring)
          with fewer than `_NORMAL_APPROX_MIN_N` observations a side does not
          count toward `sizes_rejecting`, however small its p-value: the
          approximation itself is not trustworthy there, per `stats.py`'s own
          reasoning. Excluded to `sizes_below_floor` with a `reason` (#285).
      (c) a size below `stats.min_testable_n(alpha)` observations a side is
          STRUCTURALLY unable to reject at `alpha`, so it cannot be allowed to
          count against a majority/unanimity vote it could never contribute a
          rejection to (replaces the old flat `< 2` guard). Also excluded to
          `sizes_below_floor` with a `reason` (#284).
      (e) a size counts as "rejecting" only when ITS OWN ratio (`before_ms /
          after_ms`, the same computation `_speedup` uses for the headline)
          also clears `min_speedup` — a size can be "significant" (the
          samples don't overlap much) while the actual difference is tiny;
          `p_value < alpha` alone is not "this size is a speedup of the size
          the caller asked for".

    `method` and `ratio` are carried on every surviving `per_size` row
    (method: (a), #285 — a caller can now tell an exact p from an
    asymptotic one; ratio: needed to disclose (e)'s own gate, and a strict
    superset of what `_speedup`'s `per_size` already reports per position).

    (d), the family-wise correction on how many surviving sizes must
    reject, is `_fwer_correction`/`_fwer_satisfied` — see those docstrings.
    `correction` and `effective_alpha` are always present here alongside the
    original `alpha` (which stays the NOMINAL, uncorrected level throughout
    — `effective_alpha` is what a size's OWN p-value is actually compared to
    for `sizes_rejecting`).

    `positions` (optional): the exact `(survivors, excluded, min_n)` tuple
    `_testable_positions(before, after, alpha)` would itself compute —
    pass it to skip that computation (and every `stats.mann_whitney_u` call
    it makes, one per surviving size) when the caller already has it.
    `verify_optimization` does this: it calls `_testable_positions` ONCE and
    passes the SAME tuple here and as `_speedup`'s `comparable`, so a
    Mann-Whitney test is never run twice for one position and `inference`
    can never see a different filtered pool than `speedup` does. A caller
    that omits it (every direct call in this module's own tests) gets the
    exact same result computed fresh — `positions` is a reuse mechanism,
    not a second code path with different semantics. The caller is
    responsible for having computed `positions` with this SAME `alpha`;
    `_infer_speedup` does not re-check that (it would have to recompute to
    verify it, defeating the point).
    """
    if positions is None:
        # (c) and (b) both live in `_testable_positions` now — shared with
        # `verify_optimization`, which passes its survivors straight into
        # `_speedup` so the headline ratio can never include a size excluded
        # here (codecalc #328).
        positions = _testable_positions(before, after, alpha)
    survivors, excluded, min_n = positions

    per_size = []
    for e in survivors:
        mwu = e["mwu"]
        n_before, n_after = len(e["b_sample"]), len(e["a_sample"])
        rb = stats.rank_biserial_correlation(mwu["u"], mwu["n1"], mwu["n2"])
        row = {
            "size": e["size"],
            "n_before": n_before,
            "n_after": n_after,
            "u": mwu["u"],
            "p_value": mwu["p_value"],
            "rank_biserial": round(rb, 4),
            "method": mwu["method"],
            "ratio": round(e["before_ms"] / e["after_ms"], 2),
        }
        if "size_after" in e:
            row["size_after"] = e["size_after"]
        per_size.append(row)

    sizes_total = len(per_size)
    effective_alpha, correction = _fwer_correction(sizes_total, alpha)
    # (e): a size only counts as rejecting when its OWN ratio also clears
    # min_speedup — "the samples barely overlap" is not "this size sped up
    # by the amount the caller asked for".
    sizes_rejecting = sum(1 for r in per_size
                          if r["p_value"] < effective_alpha and r["ratio"] >= min_speedup)
    if sizes_total == 0:
        decision_basis = "no size had enough comparable runs for a significance test"
    elif sizes_total < _MIN_COUNTED_SIZES:
        decision_basis = (f"only {sizes_total} size was testable (it "
                          f"{'rejects' if sizes_rejecting else 'does not reject'} "
                          f"the null at alpha={alpha}), and a single counted size "
                          f"is one uncorrected test, not a verified speedup: at "
                          f"least {_MIN_COUNTED_SIZES} counted sizes are required "
                          f"— add sizes so more of them clear "
                          f"the floor")
        if any("already counted" in e.get("reason", "") for e in excluded):
            decision_basis += ("; sizes 10x apart can be scaled up to the same size, "
                               "so use steps such as 2000, 5000, 10000")
    elif correction == "unanimity":
        decision_basis = (f"{sizes_rejecting}/{sizes_total} size(s) reject the null "
                          f"(after not faster, at its own ratio >= {min_speedup}x) at "
                          f"alpha={alpha}; {sizes_total} counted size(s) (<= "
                          f"{_FWER_UNANIMITY_MAX}) requires EVERY one to reject, not "
                          f"a bare majority — with this few independent tests a "
                          f"majority still lets one false-positive size carry the "
                          f"vote")
    else:
        decision_basis = (f"{sizes_rejecting}/{sizes_total} size(s) reject the null "
                          f"(after not faster, at its own ratio >= {min_speedup}x) at "
                          f"the Bonferroni-corrected alpha={effective_alpha:.4g} "
                          f"(alpha={alpha} / {sizes_total} sizes); a majority of "
                          f"those corrected tests is required")
    if excluded:
        decision_basis += (f"; {len(excluded)} size(s) excluded — the baseline "
                           f"was unmeasurable, never cleared the "
                           f"{_VISIBILITY_FLOOR_MS}ms visibility floor within "
                           f"the rescale budget, had fewer than {min_n} runs per "
                           f"side, used the normal approximation on fewer than "
                           f"{_NORMAL_APPROX_MIN_N} runs per side, or met another "
                           f"size after scaling — see "
                           f"sizes_below_floor")
    return {
        "test": "mann_whitney_u",
        "alternative": "after_faster",
        "alpha": alpha,
        "effective_alpha": effective_alpha,
        "correction": correction,
        "per_size": per_size,
        "sizes_rejecting": sizes_rejecting,
        "sizes_total": sizes_total,
        "sizes_below_floor": excluded,
        "decision_basis": decision_basis,
    }


def _accept_decision(sp: dict, min_speedup: float, inference: dict) -> tuple[bool, str]:
    """Decide accept/reject from a MEASURED speedup, the caller's threshold,
    AND a significance test — not the threshold comparison alone.

    Accepted requires ALL of:

      - the ratio was actually measured (measurable, numeric)
      - the threshold itself demands a speedup: min_speedup > 1
      - the measured ratio is an actual speedup AND clears it: ratio > 1
        and ratio >= min_speedup
      - `_fwer_satisfied` on `_infer_speedup`'s per-size Mann-Whitney test:
        EVERY counted size rejects "after not faster" (<= 3 counted sizes),
        or a MAJORITY do at the Bonferroni-corrected alpha (> 3) — see
        `_fwer_correction`'s docstring for why the cutover and why each
        regime is enough on its own.

    The last bullet is the fix this function exists for, TWICE now.
    `ratio >= min_speedup` used to be the whole decision, but with REPEATS
    runs per size the smallest one-sided p a single size can ever produce is
    1/C(2*REPEATS, REPEATS) — no size could clear alpha=0.05 by construction
    at REPEATS=3, so "the median ratio cleared 1.15x" was an arithmetic fact
    about noisy timings, not evidence the difference was real (see
    tests/test_translation_verify.py's false-accept-rate assertion on
    IDENTICAL before/after code). A bare MAJORITY of sizes rejecting was the
    first fix, and it was not enough on its own: a live CI run on a hosted
    macOS sandbox measured IDENTICAL before/after code as accepted=True at
    ratio 1.21 with 2 of 3 sizes "rejecting" — both of them a tie routed to
    the normal approximation at REPEATS=5, a sample size `stats.py`'s own
    docstring says is not trustworthy there. `_infer_speedup` now excludes
    that kind of vote entirely (see its docstring, gates (b)/(c)/(e)); this
    function's OWN fix is (d) — replacing "a bare majority, always" with the
    unanimity-or-Bonferroni split `_fwer_satisfied` applies, so a small
    battery of sizes cannot be swung by one noisy vote the way 2-of-3 was.

    A ratio <= 1, a min_speedup <= 1, or an FWER-unsatisfied test result can
    NEVER yield accepted=True; the grade side
    (grades.grade_verify_optimization) already refuses to certify a ratio <=
    1, and this makes the tool agree at the source. `bool` is an `int`, but a
    measured ratio is never a bool.
    """
    ratio = sp.get("ratio")
    if not sp.get("measurable") or not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
        return False, "equivalent but not measurably faster"
    if min_speedup <= 1:
        return False, (f"min_speedup={min_speedup} does not demand a speedup "
                       f"(it must be > 1) — refusing to certify a non-improvement")
    if ratio <= 1:
        return False, (f"measured ratio {ratio}x is not a speedup (> 1x); "
                       f"equivalent but not faster")
    if ratio < min_speedup:
        return False, f"measured {ratio}x is below the required {min_speedup}x"
    sizes_total = inference.get("sizes_total", 0)
    sizes_rejecting = inference.get("sizes_rejecting", 0)
    if not _fwer_satisfied(sizes_total, sizes_rejecting, inference.get("correction")):
        return False, (f"measured {ratio}x clears {min_speedup}x, but the "
                       f"one-sided significance test does not: "
                       f"{inference.get('decision_basis')} — could be noise")
    return True, (f"verified faster: {ratio}x median, {sizes_rejecting}/"
                  f"{sizes_total} size(s) significant at "
                  f"alpha={inference.get('effective_alpha', inference.get('alpha'))}")


def _compare_outputs(before: dict, after: dict, rules: Rules = STRICT) -> list[tuple[int, str, str, dict, dict]]:
    """Compare what the two programs printed at every size both ran at.

    One `(n, outcome, reason, baseline run, candidate run)` per size, by
    `classify_case`'s rules, except that a candidate run that timed out is no
    difference, unless it had printed something else by then: late in the budget it
    had less time than the baseline. A size
    where the baseline did not finish, or where either program never started, is
    left out: nothing was timed there. Where the baseline does not repeat its own
    output, the candidate run has the baseline's other run as `original_varies`.
    """
    rows = []
    b_outputs, a_outputs = before.get("outputs") or {}, after.get("outputs") or {}
    for n in sorted(b_outputs.keys() & a_outputs.keys()):
        b_runs = [r for r in b_outputs[n] if r.get("ok")]
        a_runs = [r for r in a_outputs[n] if r.get("timed_out") or not r.get("error")]
        if not b_runs or not a_runs:
            continue
        first = b_runs[0]
        # A run that did not finish counts if it had printed something else by then.
        # Its stdout is taken as a start only: a crash can lose the rest.
        varies = None
        for r in b_outputs[n]:
            if r is first or r.get("error"):
                continue
            outcome, _, shown, seen = judge(first, r if r.get("ok") else {**r, "timed_out": True}, rules)
            if outcome == "mismatch":
                # Shown with its own status, and with what was compared under a mask.
                varies = {**seen, "timed_out": bool(r.get("timed_out"))}
                break
        if varies is not None:
            # The candidate's run stays in the row: whether it finished still counts.
            rows.append((n, "inconclusive", "the original does not repeat its own output",
                         shown, {**a_runs[0], "original_varies": varies}))
            continue
        judged = []
        for r in a_runs:
            outcome, why, shown, r = judge(first, r, rules)
            judged.append(("inconclusive", "the candidate timed out", shown, r)
                          if r.get("timed_out") and outcome != "mismatch" else (outcome, why, shown, r))
        # As in verify_translation: output missing from only some runs was lost.
        if any(outcome == "match" for outcome, *_ in judged):
            judged = [("inconclusive", "the candidate printed nothing on some runs only", shown, r)
                      if vanished_output_side(first, r) == "target" else (outcome, reason, shown, r)
                      for outcome, reason, shown, r in judged]
        worst = min(judged, key=lambda j: ("mismatch", "inconclusive", "match").index(j[0]))
        # `first` stood for all of the original's runs, and one of them was cut.
        cut = next((r for r in b_runs if r.get("output_truncated")), None)
        if worst[0] == "match" and cut is not None:
            why = "output hit the output limit on one of the original's runs"
            worst = ("inconclusive", why, cut, worst[3])
        rows.append((n, *worst))
    return rows


def _why_unpaired(before: dict, after: dict, n: int) -> str:
    """Why there is no pair of finished runs to compare at size `n`."""
    for who, side in (("original", before), ("candidate", after)):
        run = next((r for r in (side.get("outputs") or {}).get(n, []) if not r.get("ok")), None)
        if run is None:
            continue
        if run.get("timed_out"):
            return f"the {who} timed out there"
        if run.get("exit_code") is None:
            return f"the {who} could not be started there"
        return f"the {who} crashed there (exit code {run['exit_code']})"
    return "the two programs were not both run there"


def _crashed(run: dict) -> bool:
    """Did the program start and then fail by itself?"""
    return not (run.get("ok") or run.get("timed_out") or run.get("output_error")
                or run.get("exit_code") in (0, None))


#: How many sizes a sentence or a list in the result names.
_LISTED = 5

#: How many timed sizes get a row in `verification.cases`, by whether their
#: outputs matched. The counts beside it cover them all.
_MATCH_ROWS, _OTHER_ROWS = 20, 5


def _listed(sizes: list[int]) -> str:
    more = len(sizes) - _LISTED
    return ", ".join(map(str, sizes[:_LISTED])) + (f" and {more} more" if more > 0 else "")


def _size_cases(rows: list[tuple]) -> list[dict]:
    """The `verification.cases` rows for the timed sizes: what was printed only
    where it did not match, since every size and rescaling adds one."""
    nothing = {"stdout": "", "stdout_raw": "", "stderr": ""}
    same = [case_row(f"{n}\n", outcome,
                     f"timed at size {n}: the outputs match and are not shown",
                     {**b, **nothing}, {**a, **nothing})
            for n, outcome, _, b, a in rows if outcome == "match"]
    other = []
    for n, outcome, reason, b, a in rows:
        if outcome == "match":
            continue
        varies = a.get("original_varies")
        if varies is None:
            other.append(case_row(f"{n}\n", outcome, reason, b, a))
            continue
        # Its first run and the candidate's can look the same, and then nothing shows the difference.
        first, later, where = around_difference(b, varies)
        ended = how_it_ended(varies)
        said = [f"{reason}: both sides show the original, its first run and one that differed" + (f" and {ended}" if ended else "")]
        case = case_row(f"{n}\n", outcome, "; ".join([*said, where] if where else said), first, later)
        other.append(case | {"target": _side(later, "source")})
    # a proven difference is not the row to leave out
    other.sort(key=lambda c: c["outcome"] != "mismatch")
    return same[:_MATCH_ROWS] + other[:_OTHER_ROWS]


#: The four phases `verify_optimization` reports progress for, in order —
#: named here once so the tool docstring, this function and any test
#: asserting the sequence all read the same four strings.
PROGRESS_PHASES = ("correctness", "baseline sizes", "candidate sizes", "alignment")


def verify_optimization(original: str, candidate: str, language: str,
                        test_inputs: list[str] | None = None,
                        sizes: list[int] | None = None,
                        min_speedup: float = DEFAULT_MIN_SPEEDUP,
                        timeout: int = 30,
                        on_progress: tools.ProgressFn | None = None, *,
                        mask: list[str] | None = None,
                        float_tolerance: dict | None = None,
                        generate_inputs: bool = False,
                        canary_code: str | None = None) -> dict:
    """Decide whether `candidate` is a genuine optimisation of `original`.

    Two gates, both measured, neither of them an opinion:

      correctness  both programs run on the same inputs and must agree,
                   and again on what they print at every size they are timed
                   at (`_compare_outputs`; no extra runs)
      speed        both are timed at the same sizes (`REPEATS` runs each);
                   the median ratio must clear `min_speedup`, EACH counted
                   size's OWN ratio must also clear it, AND a one-sided
                   Mann-Whitney U test must reject "candidate is not
                   faster" at every counted size (<= 3 of them) or a
                   majority at a Bonferroni-corrected alpha (> 3) — see
                   `_infer_speedup`, `_fwer_correction` and
                   `_accept_decision`.

    The significance test exists because the ratio check alone has no
    statistical footing at the sample sizes this tool can afford: with
    `REPEATS` runs per side, the smallest one-sided p a single size can ever
    produce is `1/C(2*REPEATS, REPEATS)`, so a ratio that merely clears
    `min_speedup` can still be pure noise (see `_accept_decision`'s
    docstring, and the false-accept-rate tests in
    tests/test_translation_verify.py). The result's `inference` field carries
    the full per-size evidence — U statistic, p-value, and rank-biserial
    effect size — so a caller can see WHY a candidate that looks 1.3x faster
    was still rejected, not just that it was.

    Each size's own timing is auto-scaled independently until it clears a
    visibility floor (`_timed`) before the test ever sees it — a size whose
    work stays too fast to measure through the whole rescale budget is
    excluded from the majority vote and named in `inference.sizes_below_floor`
    rather than tested on a noisy sample or silently dropped (see
    `_VISIBILITY_FLOOR_MS`'s docstring for the bug this closes).

    An accepted result means the executor watched it happen and the
    difference cleared a stated significance test. A rejected one says which
    gate failed and by how much — "correct, 1.3x median, but only 1/4 sizes
    significant" is a useful answer, and it is the one an optimiser that
    fabricates wins cannot give.

    The caller supplies both versions. This module used to generate the
    candidate by calling a second, separately configured model, which put the
    weakest link in the loop in charge of the creative half and left the
    measurement half unreachable on its own.

    `on_progress(done, total, message)`, if given, fires once after each of
    the four phases in `PROGRESS_PHASES` COMPLETES (`total` = 4, `done` =
    1..4, monotone) — correctness, baseline sizes, candidate sizes,
    alignment. A phase that fails returns early without firing for that
    phase, so a failure in phase N reports N-1 events, not N; a phase never
    reached (because an earlier one failed) never reports at all.
    """
    def _progress(done: int) -> None:
        if on_progress is not None:
            on_progress(done, len(PROGRESS_PHASES), PROGRESS_PHASES[done - 1])

    language = executor.registry.canonical(language) or language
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
    inputs = test_inputs or None  # None: the defaults, which are not the caller's
    # a size given twice would count the same runs as two sizes
    size_list = list(dict.fromkeys(sizes or [2000, 5000, 10000, 20000]))

    try:
        rules = rules_from(mask, float_tolerance)
    except ValueError as exc:
        return errors.error_result(errors.VALIDATION, str(exc))
    evidence = Evidence()
    ver = verify_translation(language, original, language, candidate, inputs,
                             timeout=timeout, rules=rules, evidence=evidence,
                             generate_inputs=generate_inputs, canary_code=canary_code)
    if ver.get("ok") is False:  # refused: nothing was compared
        return ver
    if not ver.get("passed"):
        reason = "not equivalent"
        detail = ("the candidate does not reproduce the original's output; "
                  "speed was not measured, because a faster wrong answer is "
                  "not an optimisation")
        # Nothing was seen to differ, so do not say that it does.
        if not ver.get("mismatched"):
            reason = "equivalence not verified"
            detail = f"{ver['reason']}; speed was not measured"
        return {"ok": True, "accepted": False, "reason": reason,
                "verification": ver, "detail": detail}
    _progress(1)  # "correctness"

    # One shared wall-clock budget for the ENTIRE measurement phase — both
    # `_timed` calls (including every auto-scale round each makes) and
    # `_align_sizes` — not a fresh one per phase. See
    # `_MEASUREMENT_BUDGET_S`'s docstring for why a per-phase budget left a
    # gap: `_timed`'s own rescale rounds, on a genuinely slow baseline, can
    # spend real n-dependent time with no alignment involved at all.
    deadline = time.monotonic() + _MEASUREMENT_BUDGET_S

    before = _timed(original, language, size_list, timeout=timeout, deadline=deadline)
    if not before.get("ok"):
        return {"ok": False, "error": f"baseline measurement failed: {before.get('error')}"}
    _progress(2)  # "baseline sizes"
    after = _timed(candidate, language, size_list, timeout=timeout, deadline=deadline)
    if not after.get("ok"):
        return {"ok": False, "error": f"candidate measurement failed: {after.get('error')}"}
    _progress(3)  # "candidate sizes"

    # Each side's own auto-scale in `_timed` runs independently, so they can
    # converge on different sizes (see `_align_sizes`'s docstring). Bring the
    # two into agreement where it is safe and useful to do so BEFORE either
    # `_speedup` or `_infer_speedup` sees these dicts — a position left
    # deliberately mismatched (see `_align_sizes`) is handled explicitly by
    # both, via `_comparable_positions`'s `size_after` disclosure, never
    # silently mislabelled.
    before, after = _align_sizes(before, after, original, candidate, language,
                                 timeout, deadline=deadline)
    if not before.get("ok"):
        return {"ok": False, "error": f"baseline re-measurement failed: {before.get('error')}"}
    if not after.get("ok"):
        return {"ok": False, "error": f"candidate re-measurement failed: {after.get('error')}"}

    # Only a result that would be accepted needs the second measurement: it can
    # take an acceptance back, not grant one.
    unconfirmed = None
    first = _testable_positions(before, after)
    if _accept_decision(_speedup(before, after, comparable=first[0]), min_speedup,
                        _infer_speedup(before, after, min_speedup=min_speedup, positions=first))[0]:
        before, after, unconfirmed = _time_in_turns(before, after, original, candidate, language,
                                                    timeout, deadline)
    _progress(4)  # "alignment"

    # `speedup.ratio`/`per_size` are built from `_testable_positions`'s
    # survivors, NOT the wider `_comparable_positions` pool `_speedup`
    # defaults to when handed no precomputed positions — otherwise a size
    # `_infer_speedup` excludes as too noisy to test (below
    # `stats.min_testable_n`, or a tied normal-approximation comparison with
    # overlapping ranges) could still set the headline median while
    # `inference.sizes_below_floor` says it was thrown out (codecalc #328).
    # Computed ONCE — the same tuple, `stats.mann_whitney_u` calls and all,
    # is passed to BOTH `_speedup` (as `comparable`) and `_infer_speedup`
    # (as `positions`), so a size's significance test never runs twice and
    # `speedup`/`inference` can never see a different filtered pool.
    positions = _testable_positions(before, after)

    # The small inputs above agreed. A candidate can still be wrong only at the
    # larger sizes, and its time there is then the time of a wrong answer. A
    # difference counts at any size, and so do a cut or partly read output and a
    # candidate that did not finish; another missing verdict only where the time is used.
    cut = {n for side in (before, after) for n, runs in (side.get("outputs") or {}).items()
           if any(r.get("output_truncated") for r in runs)}
    # A size that looked faster at first stays checked, also if its new time is too short to count.
    used = {n for e in (*first[0], *positions[0]) for n in (e["size"], e.get("size_after", e["size"]))}
    try:
        compared_rows = _compare_outputs(before, after, rules)
        seen = {row[0]: noticed(row[3], row[4], rules) for row in compared_rows if row[1] == "match"}
    except MaskError as exc:
        return exc.result
    rows = [row for row in compared_rows
            if row[1] != "inconclusive" or row[0] in used | cut or left_unchecked(row[3], row[4])]
    matched = {n for n, outcome, *_ in rows if outcome == "match"}
    differ = [n for n, outcome, *_ in rows if outcome == "mismatch"]
    unsure = {n: why for n, outcome, why, *_ in rows if outcome == "inconclusive"}
    unpaired = used - matched - set(differ) - unsure.keys()
    unsure.update({n: _why_unpaired(before, after, n) for n in unpaired})
    cases = ver.get("cases", [])
    ver = {**aggregate([*((c["outcome"], c["reason"]) for c in cases),
                        *((outcome, why) for _, outcome, why, *_ in rows),
                        *(("inconclusive", unsure[n]) for n in unpaired)],
                       truncated=len(cut.intersection(n for n, *_ in rows)),
                       unfinished=sum(left_unchecked(b, a) for *_, b, a in rows),
                       # the test inputs passed, so their matches were checked
                       matches=[*((c["input"], True) for c in cases if c["match"]),
                                *((f"size {n}", ok) for n, ok in seen.items())]),
           **rules.disclosed(), "canary": ver.get("canary"),
           "failed_differently": ver.get("failed_differently", []),
           "generated_inputs": ver.get("generated_inputs")}
    evidence.matched += [(f"{n}\n", b.get("compared", normalize(b.get("stdout", ""))))
                         for n, outcome, _, b, _ in rows if outcome == "match"]
    evidence.unsure += [(f"{n}\n", why) for n, why in unsure.items()]
    ver = {**ver, **proof(ver, evidence),
           "cases": [*cases, *_size_cases(rows)]}
    not_compared = sorted((after.get("outputs") or {}).keys() - matched - set(differ))
    compared = {"up_to": max(matched, default=None), "not_compared": not_compared[:_LISTED],
                "not_compared_count": len(not_compared)}
    if differ or unsure or unconfirmed or ver["self_check"]["passed"] is False:
        if differ:
            crashed = [n for n, outcome, _, _, a in rows if outcome == "mismatch" and _crashed(a)]
            printed = [n for n in differ if n not in crashed]
            said = [f"the outputs differ at size {_listed(printed)}"] if printed else []
            said += [f"the candidate crashed at size {_listed(crashed)}"] if crashed else []
            reason = f"not equivalent: {', and '.join(said)}"
            detail = ("the candidate does not reproduce the original's output at every "
                      "size it was timed at, and a faster wrong answer is not an "
                      "optimisation; see the last cases of verification")
        elif unconfirmed:  # the first times are not shown: they are what could not be confirmed
            reason, detail = f"not confirmed: {unconfirmed}", ("the candidate was faster while each version "
                                                               "was timed on its own, which is not enough")
            if unsure:
                ver.update(passed=False, reason=ver["reason"] or f"could not verify at size {_listed(sorted(unsure))}")
        elif not unsure:
            reason, detail = "equivalence not verified", ver["reason"]
        else:
            sizes = sorted(unsure)
            reason = f"equivalence not verified at size {_listed(sizes)}"
            detail = "; ".join(f"size {n}: {unsure[n]}" for n in sizes[:_LISTED])
            if len(sizes) > _LISTED:
                detail += f"; and {len(sizes) - _LISTED} more"
            ver.update(passed=False, reason=ver["reason"] or f"could not verify: {detail}")
        return {"ok": True, "accepted": False, "reason": reason,
                "outputs_compared": compared,
                "verification": ver, "detail": detail, "language": language}

    sp = _speedup(before, after, comparable=positions[0])
    inference = _infer_speedup(before, after, min_speedup=min_speedup, positions=positions)
    accepted, reason = _accept_decision(sp, min_speedup, inference)
    if accepted:
        reason += f"; outputs compared up to size {max(matched)}"
        if not_compared:
            reason += (f", and the candidate also ran at size {_listed(not_compared)}, "
                       "where they were not compared")
            crashed = [n for n in not_compared if any(_crashed(r) for r in after["outputs"][n])]
            if crashed:
                reason += f" (it crashed at size {_listed(crashed)})"
    return {
        "ok": True,
        "accepted": accepted,
        "reason": reason,
        "speedup": sp,
        "inference": inference,
        "min_speedup": min_speedup,
        "outputs_compared": compared,
        "verification": ver,
        "language": language,
    }


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

#: Statements kept for MENTIONING a needed name, not only for binding one: any
#: of them can change it in a way no assignment shows (`L.append(5)`, `init(L)`,
#: a loop that does either).
_MENTIONING = tuple(getattr(ast, n) for n in (
    "Expr", "Assert", "Raise", "If", "For", "AsyncFor", "While", "With",
    "AsyncWith", "Try", "TryStar", "Match") if hasattr(ast, n))


def _root_name(node: ast.AST) -> str | None:
    """`T` for `T`, `T[0]`, `T.a.b` and `T.a[0]`."""
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Starred)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _same_scope(node: ast.AST):
    """`node` and what is inside it, without entering a def, class or lambda."""
    todo = [node]
    while todo:  # not recursive: a long expression is a deep tree
        node = todo.pop()
        yield node
        todo.extend(c for c in ast.iter_child_nodes(node)
                    if not isinstance(c, (*_DEFS, ast.Lambda)))


def _names_used(stmt: ast.stmt) -> set[str]:
    """The GLOBAL names a top-level statement reads, updates in place, deletes
    or declares `global`. A function's parameters and locals are not among them.
    """
    used: set[str | None] = set(_global_names(ast.unparse(stmt))[0])
    for n in ast.walk(stmt):
        if isinstance(n, ast.Global):
            used.update(n.names)
        elif isinstance(n, ast.ClassDef):
            # a class body reads a global before it binds the same name
            body = [m for s in n.body if not isinstance(s, _DEFS) for m in _same_scope(s)]
            used.update(m.id for m in body
                        if isinstance(m, ast.Name) and isinstance(m.ctx, ast.Load))
            used.update(m.target.id for m in body
                        if isinstance(m, ast.AugAssign) and isinstance(m.target, ast.Name))
            # defaults and decorators in the body run there too; symtable calls
            # a name the class also binds local, though the module's is read first
            used.update(m.id for s in n.body if isinstance(s, _DEFS)
                        for part in _header(s) for m in ast.walk(part)
                        if isinstance(m, ast.Name) and isinstance(m.ctx, ast.Load))
    if not isinstance(stmt, _DEFS):
        for n in _same_scope(stmt):
            if isinstance(n, ast.AugAssign):
                used.add(_root_name(n.target))
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Del):
                used.add(n.id)
    return used - {None}


def _header(stmt: ast.stmt) -> list[ast.AST]:
    """The parts of a def or class statement that run where it stands."""
    if isinstance(stmt, ast.ClassDef):
        return [*stmt.decorator_list, *stmt.bases, *stmt.keywords]
    return [*stmt.decorator_list, stmt.args, *([stmt.returns] if stmt.returns else [])]


def _names_changed(stmt: ast.stmt) -> set[str]:
    """Names a top-level statement binds or visibly changes."""
    if isinstance(stmt, _DEFS):
        # a function's body does not run here; its header does, walrus and all
        changed = {stmt.name} | {n.target.id for part in _header(stmt) for n in ast.walk(part)
                                 if isinstance(n, ast.NamedExpr)}
        if isinstance(stmt, ast.ClassDef):  # and so does a class body
            declared = {name for n in ast.walk(stmt) if isinstance(n, ast.ClassDef)
                        for s in n.body if not isinstance(s, _DEFS)
                        for m in _same_scope(s) if isinstance(m, ast.Global)
                        for name in m.names}
            for s in stmt.body:
                found = _names_changed(s)
                if isinstance(s, ast.ClassDef):
                    changed |= found
                elif not isinstance(s, _DEFS):
                    # plain assignments there bind class attributes
                    local = {m.id for m in _same_scope(s) if isinstance(m, ast.Name)
                             and isinstance(m.ctx, ast.Store)}
                    changed |= (found - local) | (found & declared)
        return changed
    changed: set[str | None] = set()
    for n in ast.walk(stmt):
        if isinstance(n, _DEFS):
            changed.add(n.name)
        elif isinstance(n, ast.alias):
            changed.add(n.asname or n.name.split(".")[0])
        elif isinstance(n, ast.ExceptHandler) or type(n).__name__ in ("MatchAs", "MatchStar"):
            changed.add(n.name)
        elif type(n).__name__ == "MatchMapping":
            changed.add(n.rest)
        elif isinstance(n, (ast.Name, ast.Attribute, ast.Subscript)) \
                and isinstance(n.ctx, (ast.Store, ast.Del)):
            changed.add(_root_name(n))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            changed.add(_root_name(n.func))
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            changed.add("__annotations__")
    return changed - {None}


def _is_main_guard(stmt: ast.stmt) -> bool:
    if not (isinstance(stmt, ast.If) and not stmt.orelse
            and isinstance(stmt.test, ast.Compare)
            and len(stmt.test.ops) == 1 and isinstance(stmt.test.ops[0], ast.Eq)):
        return False
    sides = [stmt.test.left, stmt.test.comparators[0]]
    return (any(isinstance(x, ast.Name) and x.id == "__name__" for x in sides)
            and any(isinstance(x, ast.Constant) and x.value == "__main__" for x in sides))


def _chance_setters(tree: ast.Module) -> set[str]:
    """How `tree` spells `random.seed` and `random.setstate`."""
    found: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            found.update(f"{a.asname or a.name}.{setter}" for a in stmt.names
                         if a.name == "random" for setter in ("seed", "setstate"))
        elif isinstance(stmt, ast.ImportFrom) and stmt.module == "random" and not stmt.level:
            found.update(a.asname or a.name for a in stmt.names
                         if a.name in ("seed", "setstate"))
    return found


def _sets_process_state(stmt: ast.stmt, setters: set[str]) -> bool:
    """A `setrecursionlimit` call or one of `random`'s `setters`: kept, since a
    deep function needs the one and a seeded result the other."""
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    func = stmt.value.func
    called = (getattr(func, "attr", None), getattr(func, "id", None))
    if "setrecursionlimit" in called:
        return True
    return isinstance(func, (ast.Name, ast.Attribute)) and ast.unparse(func) in setters


def _global_names(source: str, mode: str = "exec") -> tuple[set[str], set[str]]:
    """(global names `source` reads, global names it binds)."""
    reads: set[str] = set()
    binds: set[str] = set()

    def visit(table: symtable.SymbolTable, top: bool) -> None:
        for sym in table.get_symbols():
            name = sym.get_name()
            bound = sym.is_assigned() or sym.is_imported() or sym.is_namespace()
            if (top or sym.is_global()) and bound:
                binds.add(name)
            if sym.is_referenced() and (top or sym.is_global()):
                reads.add(name)
        for child in table.get_children():
            visit(child, False)

    visit(symtable.symtable(source, "<extracted>", mode), True)
    return reads, binds


def _py_extract(code: str, name: str, call: str | None = None) -> dict | None:
    """ast-based extraction for python: the LAST top-level definition of
    `name`, every import, and every top-level statement that binds or changes a
    name they need, in source order, repeated until nothing new is needed.

    This reads the source and cannot follow what running it does, so nothing
    here says the result behaves like the original: `_compare_runs` does.
    """
    try:
        tree = ast.parse(code)
        # also rejects what parses but cannot compile, such as use before `global`
        compile(code, "<extracted>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as exc:
        return {"ok": False, "error": f"parse error: {exc}"}

    target = next((n for n in reversed(tree.body)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and n.name == name), None)
    if target is None:
        return {"ok": False, "error": f"function '{name}' not found"}

    call = call.strip() if call else None
    call_reads: set[str] = set()
    if call:
        try:
            call_reads = _global_names(call, "eval")[0]
        except SyntaxError as exc:
            return {"ok": False, "error": f"parse error in call: {exc}"}

    setters = _chance_setters(tree)
    keep = {i for i, stmt in enumerate(tree.body)
            if stmt is target or isinstance(stmt, (ast.Import, ast.ImportFrom))
            or _sets_process_state(stmt, setters)}

    def names_used(stmt: ast.stmt) -> set[str]:
        try:
            return _names_used(stmt)
        except RecursionError:  # too deeply nested to analyse
            # every name it spells: keeping too much is the safe mistake
            return {n.id for n in ast.walk(stmt) if isinstance(n, ast.Name)}

    # once per statement: the loop below looks at each many times
    uses = [names_used(stmt) for stmt in tree.body]
    changes = [_names_changed(stmt) for stmt in tree.body]
    ambient = set(dir(builtins))
    needed = {name} | call_reads
    for i in keep:
        if not isinstance(tree.body[i], (ast.Import, ast.ImportFrom)):
            needed |= uses[i]
    # until nothing new is found: what is kept can need more
    while True:
        found = set()
        for i, stmt in enumerate(tree.body):
            if i in keep or _is_main_guard(stmt):
                continue
            mentioned = uses[i] - ambient
            if changes[i] & needed or (
                    isinstance(stmt, _MENTIONING) and mentioned & needed):
                found.add(i)
        if not found:
            break
        keep |= found
        for i in found:
            needed |= uses[i]

    closure = ast.unparse(ast.Module(body=[tree.body[i] for i in sorted(keep)],
                                     type_ignores=[]))
    return {"ok": True, "closure": closure, "call": call, "call_reads": call_reads,
            "program": _standalone(code, closure, name, call, call_reads),
            "signature": ast.unparse(target.args)}


def _standalone(code: str, closure: str, name: str, call: str | None,
                call_reads: set[str]) -> str:
    """`closure` followed by a runner, as a program a caller can copy. The
    runner's names are ones the source never spells, and it takes `int`,
    `print` and so on from `builtins`, whatever the source calls its globals."""
    cc, n = "__cc_", 0
    while cc in code or (call and cc in call):
        n += 1
        cc = f"__cc{n}_"
    bound = _global_names(closure)[1]
    lines = [f"import builtins as {cc}builtins"]
    # stdin preamble: whitespace-separated tokens become arguments, for the
    # default call and for one that asks for them
    named = "__cc_args" in call_reads
    if not call or named:
        lines += [
            f"import sys as {cc}sys",
            f"{cc}line = {cc}sys.stdin.read().strip()",
            f"{cc}tokens = {cc}line.split() if {cc}line else []",
            f"def {cc}conv(t):",
            f"    try: return {cc}builtins.int(t)",
            f"    except {cc}builtins.ValueError: pass",
            f"    try: return {cc}builtins.float(t)",
            f"    except {cc}builtins.ValueError: return t",
            f"{cc}args = [{cc}conv(t) for t in {cc}tokens]",
        ]
    if named:
        # The module's own, if it has one once it has run, as in the harness.
        # Reading the source cannot tell: `if False: __cc_args = ...` binds none.
        lines = [lines[0], f"if '__cc_args' not in {cc}builtins.globals():",
                 *(f"    {line}" for line in lines[1:]), f"    __cc_args = {cc}args"]
    if "sys" in call_reads - bound:
        lines.append("import sys")  # `call` may use it unimported
    lines += [f"{cc}result = {call or f'{name}(*{cc}args)'}",
              f"{cc}builtins.print({cc}result)"]
    runner = ast.unparse(ast.parse("\n".join(lines)))
    return f"{closure}\n{runner}"


#: Runs one source as an imported module, in the sandbox only: `__name__` is not
#: "__main__", and the harness's own names are not the module's. It marks its
#: output with a per-call token, so the program's printing cannot pass for it,
#: and watches for the requested function's own code to start during the call.
_HARNESS = '''\
def harness(source, name, line, call, call_reads, token):
    import builtins, json, os, random, sys, threading, types
    # str hashing is random per process, which would reorder sets between runs
    if os.environ.get("PYTHONHASHSEED") != "0":
        os.environ["PYTHONHASHSEED"] = "0"
        command = [sys.executable, *sys.argv]
        if os.name == "posix":
            os.execv(sys.executable, command)
        # elsewhere exec would not keep the process: wait for a child that has
        # this one's streams, inside the same job, and leave with its code
        import subprocess
        sys.exit(subprocess.call(command, stdin=0, stdout=1, stderr=2))
    path = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "__cc_module__.py")
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(source)
    write, stream = os.write, sys.stdout
    repr_, str_, int_, float_, bad = repr, str, int, float, ValueError
    ascii_ = ascii
    type_, anything, failed = type, BaseException, Exception
    seed, setstate, seeded = random.seed, random.setstate, []
    # not a value a program is likely to seed with itself
    chance = 0x636F646563616C63

    def noting(real):
        def noted(*args, **kwargs):
            seeded.append(True)
            return real(*args, **kwargs)
        return noted
    dumps = json.dumps

    def emit(text):
        for out in (sys.stdout, stream):
            try:
                out.flush()
            except failed:  # detached or closed by the program
                pass
        data = text.encode("utf-8", "backslashreplace")
        while data:
            data = data[write(1, data):]

    def paired(text):
        # JSON reads two surrogates as the one character they stand for
        try:
            text.encode("utf-8")
            return False
        except failed:
            return True

    def convert(token_):
        for kind in (int_, float_):
            try:
                return kind(token_)
            except bad:
                pass
        return token_

    module = types.ModuleType("__cc_module__")
    module.__file__ = path
    sys.argv = [path]
    # also `__main__`, so what the program looks up there is found. Its
    # `__name__` stays "__cc_module__": an `if __name__` block does not run.
    sys.modules["__cc_module__"] = sys.modules["__main__"] = module
    space = module.__dict__
    ran = []

    def watch(frame, event, arg):
        found = frame.f_code
        if (event == "call" and found.co_firstlineno == line
                and found.co_name == name and found.co_filename == path):
            ran.append(True)
            threading.setprofile(None)
            sys.setprofile(None)  # seen once is enough: no further overhead

    try:
        seed(chance)  # the same chance in every run
        random.seed, random.setstate = noting(seed), noting(setstate)
        exec(compile(source, path, "exec", dont_inherit=True), space)
        if "sys" in call_reads:
            space.setdefault("sys", sys)
        args = None
        if call is None or ("__cc_args" in call_reads and "__cc_args" not in space):
            args = [convert(t) for t in sys.stdin.read().split()]
            if call is not None:
                space["__cc_args"] = args
        code = None if call is None else compile(call, "<call>", "eval", dont_inherit=True)
        emit("<<" + token + ":begin>>")
        random.seed, random.setstate = seed, setstate
        if not seeded:  # a program's own seeding stands, so that losing it shows
            seed(chance)
        threading.setprofile(watch)
        sys.setprofile(watch)
        result = space[name](*args) if code is None else eval(code, space)
        sys.setprofile(None)
        threading.setprofile(None)
    except anything as error:
        sys.setprofile(None)
        threading.setprofile(None)
        try:
            message = str_(error)
        except anything:
            message = "<unprintable>"
        # each run has a directory of its own
        home = os.path.dirname(path)
        message = message.replace(home, "<dir>")
        escaped = "escaped" if paired(message) else ""
        if escaped:
            message = ascii_(message)
        kind = type_(error)
        emit("<<" + token + ":raised>>"
             + dumps([kind.__module__ + "." + kind.__qualname__, message, home, escaped])
             + "<<" + token + ":done>>")
        raise
    # a text is its own repr and str: sent once, to spare the output budget
    shown = (["str", result] if type_(result) is str
             else ["other", repr_(result), str_(result)])
    if paired("".join(shown)):
        shown.insert(0, ascii_(shown))
    emit("<<" + token + ":end>>" + dumps([bool(ran), *shown], ensure_ascii=False)
         + "<<" + token + ":done>>")

'''


def _run_source(source: str, name: str, ex: dict, stdin: str, timeout: int) -> dict:
    """Run `source` under the harness. `done` says the call was reached and
    came back; `ran` that the function's own body started during it; `raised`
    is what the call printed and the type and message of the exception that
    ended the run instead."""
    target = [n for n in ast.parse(source).body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name][-1]
    line = min([target.lineno, *(d.lineno for d in target.decorator_list)])
    token = secrets.token_hex(16)
    program = (_HARNESS + f"harness({source!r}, {name!r}, {line}, {ex['call']!r}, "
                          f"{sorted(ex['call_reads'])!r}, {token!r})\n")
    r = executor.execute("python3", program, stdin=stdin, timeout=timeout)
    before, begun, rest = (r.get("stdout") or "").partition(f"<<{token}:begin>>")
    during, ended, rest = rest.partition(f"<<{token}:end>>")
    record, finished, _ = rest.partition(f"<<{token}:done>>")
    run = {"ok": r.get("ok"), "stderr": r.get("stderr") or "", "verdict": r.get("verdict"),
           "cut": bool(r.get("output_truncated")), "ran": False, "value": None,
           "done": False, "stdout": before + during, "raised": None}
    failure, finished_failing, _ = (r.get("stdout") or "").partition(
        f"<<{token}:raised>>")[2].partition(f"<<{token}:done>>")
    if finished_failing:
        printing = during.partition(f"<<{token}:raised>>")[0]
        kind, message, home, escaped = json.loads(failure)
        run.update(raised=(printing.replace(home, _HOME), kind, message, escaped),
                   stdout=run["stdout"].partition(f"<<{token}:raised>>")[0])
    if r.get("ok") and begun and ended and finished:
        ran, *shown = json.loads(record)
        run.update(done=True, ran=ran, value=(during, *shown),
                   stdout=before + during + shown[-1] + "\n")
    return run


#: Stands for a run's own directory in what it printed. Not text that a program
#: is likely to print itself, which must not pass for a path.
_HOME = "\0dir\0"

#: The address in an object's default repr, `<... at 0x...>`: where it happens
#: to be, not what it holds.
_ADDRESS = re.compile(r'(?<= at )0x[0-9a-fA-F]+(?=>|, file ")')


#: Where in the program's own file something is, in what it printed: a frame of a
#: traceback, with the source lines and the marks under it, or a line number after
#: the path. Extracting rewrites the source, so these differ in a right extraction.
_FRAME = re.compile(rf'^([ |]*)File "{re.escape(_HOME)}[^"\n]*", line \d+(.*)\n(?:\1  .*\n)*', re.M)
_PLACE = re.compile(rf"""({re.escape(_HOME)}[^\s"',:>\0]*(?:["']?, line |:))\d+""")


def _without_places(text: str) -> str:
    return _ADDRESS.sub("0x?", _PLACE.sub(r"\1", _FRAME.sub(r"\1File\2\n", text)))


def _comparable(run: dict) -> tuple | None:
    """How a run ended, to compare: its result, or else its exception."""
    ended = run["value"] if run["done"] else run["raised"]
    if ended is None:
        return None
    return (run["done"], *(_ADDRESS.sub("0x?", part) for part in ended))


def _printed_apart(a: dict, b: dict) -> str:
    """Why two runs that raised the same cannot be told apart or called equal
    by what they printed first, or "" where they can."""
    if not (a["raised"] and b["raised"]) or a["raised"][0] == b["raised"][0]:
        return ""
    if _comparable(a) == _comparable(b):  # it can be the program's own text
        return "what looks like an object's address"
    if a["raised"][1:] == b["raised"][1:] and len({_without_places(x["raised"][0]) for x in (a, b)}) == 1:
        return "text that names the program's own file"
    return ""


def _raised(run: dict) -> str:
    _, kind, message, _ = run["raised"]
    return f"{kind.removeprefix('builtins.')}({_ADDRESS.sub('0x?', message)[:80]!r})"


def _judge(original: dict, extracted: dict) -> tuple[bool | None, str]:
    """(verdict, why) for one input, from one run of each."""
    if original["cut"] or extracted["cut"]:
        return None, "output was cut, so it was not all compared"
    if not original["done"]:
        if extracted["done"]:
            return None, "the extracted program completes a call the original does not"
        apart = _printed_apart(original, extracted)
        if apart:
            return None, f"both fail the same way, but what they print first differs in {apart}"
        if (original["raised"] and extracted["raised"]
                and _comparable(original) != _comparable(extracted)):
            return False, ("the two fail differently: the original raises "
                           f"{_raised(original)}, the extracted program {_raised(extracted)}"
                           + ("" if _raised(original) != _raised(extracted)
                              else ", after printing something else"))
        return None, "the original does not complete this call, so there is nothing to compare"
    if not extracted["done"]:
        return False, "the extracted program fails where the original works"
    if _comparable(original) != _comparable(extracted):
        return False, "the extracted program gives a different result from the original"
    if not (original["ran"] and extracted["ran"]):
        return None, "the requested function's own body did not run during the call"
    if any(_ADDRESS.search(part) for part in original["value"]):
        return None, "the result shows an object's address, which says nothing about its contents"
    return True, ""


def _compare_runs(code: str, name: str, ex: dict, inputs: list[str], timeout: int,
                  set_aside_failures: bool) -> tuple[list[dict], bool | None, str]:
    """Run the extracted closure and the original on every input.

    With `set_aside_failures` (the inputs are the default ones, not the
    caller's), an input on which neither completes the call is left out of the
    verdict unless they fail differently, and the reason returned with a pass
    says how many were.

    A difference is only held against the extraction when four further runs of
    the original both repeat the first. Where everything agrees, the original is
    also run twice on the first input compared, so one that varies (time) is
    noticed.
    """
    runs, judged, aside = [], [], []
    unrepeatable, repeated, confirmed = None, False, False
    for index, stdin in enumerate(inputs):
        original = _run_source(code, name, ex, stdin, timeout)
        extracted = _run_source(ex["closure"], name, ex, stdin, timeout)
        runs.append({"input": stdin[:60], "ok": extracted["ok"],
                     "stdout": extracted["stdout"][:400],
                     "stderr": extracted["stderr"][-200:],
                     "verdict": extracted["verdict"]})
        label = f"input {index + 1} ({stdin[:60]!r})"
        verdict, why = _judge(original, extracted)
        if set_aside_failures and verdict is None and not any(
                run["cut"] or run["done"] for run in (original, extracted)
        ) and not _printed_apart(original, extracted):
            aside.append(label)
            continue
        further = 0
        if verdict is False and not confirmed:
            further = 4
        elif verdict is True and not repeated:
            further = 1
        while further and unrepeatable is None:
            further -= 1
            repeated = True
            again = _run_source(code, name, ex, stdin, timeout)
            if again["cut"] or _comparable(again) != _comparable(original):
                unrepeatable = f"{label}: the original does not repeat its own result"
        confirmed = confirmed or (verdict is False and unrepeatable is None)
        judged.append((verdict, f"{label}: {why}"))
    if unrepeatable:
        return runs, None, unrepeatable
    for wanted in (False, None):
        for verdict, why in judged:
            if verdict is wanted:
                return runs, verdict, why
    if not judged:
        return runs, None, (f"no input could be compared: neither the original nor the "
                            f"extraction completes the call on any of the {len(aside)} "
                            "default inputs")
    note = (f"{len(aside)} of {len(inputs)} default inputs were set aside, since neither "
            "the original nor the extraction completes the call on them: "
            + ", ".join(aside)) if aside else ""
    return runs, True, note


def _generic_extract(code: str, name: str, language: str) -> dict | None:
    """Best-effort extraction for non-python: keep imports + target function
    block by brace/paren matching. No dependency closure — helpers must be
    inlined by the caller or the function must be self-contained."""
    lines = code.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.search(rf"\b(def|func|function|fun|fn|public\s+\w+\s+{re.escape(name)}\s*\(|\b{re.escape(name)}\s*\()", line):
            start = i
            break
    if start is None:
        return {"ok": False, "error": f"function '{name}' not found"}
    # find closing brace at depth 0 (or end of line for single-line funcs)
    depth = 0
    end = start
    for j in range(start, len(lines)):
        depth += lines[j].count("{") - lines[j].count("}")
        end = j
        if depth <= 0 and j > start:
            break
    block = "\n".join(lines[start:end + 1])

    # keep import lines only (top of file)
    imports = [l for l in lines[:start]
               if re.match(r"^\s*(import|use|from|require|using|#include)\b", l)]
    return {"ok": True, "program": "\n".join(imports + [block]),
            "signature": lines[start][:120]}


def extract_function(code: str, language: str, function_name: str,
                     call: str | None = None,
                     test_inputs: list[str] | None = None,
                     timeout: int = 15) -> dict:
    """Extract `function_name` from `code` with what it needs.

    python3 is extracted from its syntax tree (see `_py_extract`), then both it
    and the original are run in the sandbox on each of `test_inputs`, as
    imported modules (an `if __name__ == "__main__":` block stays off). The
    function gets arguments parsed from stdin; pass `call` to override (e.g.
    'fib(int(sys.stdin.readline()))').

    `passed` is true only if, for every input, both runs finish the call, the
    function's own body starts during it in both, and they print and return the
    same. It is false, with a `reason`, when the extracted program fails or
    differs where the original works, or both fail with a different exception
    type or message or after the call printed something else. It is null, with a `warning`, when there is nothing sound
    to compare: both fail the same way, the original alone fails or does not
    repeat itself, output was cut, the function never ran, the result shows
    only an address, or both raise the same after printing different addresses
    or a traceback.

    `random` is seeded alike in every run before the import, and again before
    the call unless the program called `random.seed` or `random.setstate`
    during the import. That second seeding can hide a change the import made to
    `random`'s state. A pass speaks for the inputs tried and no others. Chance
    from outside `random`'s own state (your own `Random()` instances, numpy,
    `secrets`, the time) can agree by chance, and can also give a false. Line
    numbers in exception messages are compared as they are. Not compared: stderr, anything written after the call returns
    (atexit, threads still running), what a custom `repr` or `str` leaves out,
    and what the call changes without printing or returning it.

    Both were run as imported modules. `extracted_program` run as a script has
    `__name__ == "__main__"`, which is not what was verified.

    Without `test_inputs`, the default inputs are used, and one on which neither
    the original nor the extraction completes the call is set aside (unless they
    fail differently): `passed`
    can then be true if at least one input was compared and all compared ones
    match, with a `warning` saying which were set aside. Inputs the caller gives
    are all required.

    Other languages get best-effort block extraction (imports + function body)
    and are NOT run, with or without `call`: `executed` is false, `passed` is
    null and there are no `runs`, because nothing was tested.
    """
    language = executor.registry.canonical(language) or language
    if language == "python3":
        try:
            ex = _py_extract(code, function_name, call)
        except (RecursionError, MemoryError):
            return {"ok": False, "error": "parse error: code is nested too deeply to analyse"}
        if ex is None or not ex.get("ok"):
            return ex or {"ok": False, "error": "extraction failed"}
    else:
        ex = _generic_extract(code, function_name, language)
        if not ex.get("ok"):
            return ex
        return {"ok": True, "language": language,
                "function": function_name,
                "extracted_program": ex["program"],
                "signature": ex.get("signature"),
                "executed": False,
                "passed": None,
                "warning": "extracted only, nothing was run. Check that every "
                           "helper, constant and type the function uses is in "
                           "extracted_program (only import lines and the "
                           "function's own block are kept), then add your call "
                           "and run it with execute_code"}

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
    inputs = test_inputs if test_inputs else DEFAULT_EDGE_INPUTS
    runs, passed, why = _compare_runs(code, function_name, ex, inputs, timeout,
                                      set_aside_failures=not test_inputs)
    result = {
        "ok": True, "language": language, "function": function_name,
        "extracted_program": ex["program"],
        "signature": ex.get("signature"),
        "executed": True,
        "runs": runs,
        "passed": passed,
    }
    if passed is False:
        result["reason"] = why
    elif passed is None:
        result["warning"] = f"no verdict. {why}"
    elif why:  # a pass that did not use every input
        result["warning"] = why
    return result
