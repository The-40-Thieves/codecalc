"""An order, the fewest parallel waves and the critical path for a list of steps
that depend on each other (MCP tool `plan_order` in `codecalc/server.py`).

WHAT IS PROVEN. The answer is exact for the dependencies, exclusions and
capacity that were given. Whether those are the right ones is not checked.

ONE SCHEDULE. Many schedules can have the fewest waves. The one returned puts
the first step of the input as early as any of them does, then the second, and
so on; `order` is its waves one after the other. So the same input never gives
two different schedules, however they were found. Close to the time limit one
call may find it and another give `unknown`.

THREE WAYS TO FIND IT, cheapest first.

1. Dependencies only: each wave is every step whose dependencies are done. A
   step cannot come earlier than the longest chain before it, so this is both
   the fewest waves and the one schedule above.
2. With `exclusive_with` or `max_parallel`: `_at_least` counts waves that no
   schedule can do without, and `_in_input_order` places the steps in turn, each
   in the first wave still open to it. Every placement is the earliest that any
   schedule with the same start allows, so if all steps fit in that many waves,
   this is again the one schedule, and the count is proven.
3. Otherwise z3 looks for a schedule with that many waves, then one more, and so
   on. Each count it refutes is ruled out for good, so the first that works is
   the fewest. `_search` runs in the solver process (see `solver_process`); the
   server never loads z3. If z3 does not finish, there is no schedule and
   nothing is called minimal.
"""

from __future__ import annotations

import functools
import math
import time
from fractions import Fraction
from typing import Any

from . import contract, errors, optional, solver_process
from .z3_isolated import IsolatedZ3

#: Measured in docs/design/2026-12-29-plan-order.md.
MAX_STEPS = 1000
MAX_CONSTRAINED_STEPS = 100

_MAX_TIMEOUT_S = 120
_MAX_ID_LENGTH = 200
#: Keeps the sum of 1,000 costs below 2**53, where a JSON reader's numbers stop
#: being exact.
_MAX_COST = 10**12

_FIELDS = ("id", "depends_on", "exclusive_with", "cost")
_REMEDY = "fix the named step and call again"

#: For each step, the numbers of some other steps. Steps are numbered by input order.
Links = list[list[int]]


class _Refused(Exception):
    pass


# ── reading the request ─────────────────────────────────────────────────────
def _read_id(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_ID_LENGTH:
        raise _Refused(f"{where}: `id` must be a text of 1 to {_MAX_ID_LENGTH} characters")
    return value


def _read_links(step: dict, field: str, number: dict[str, int], own: int) -> list[int]:
    ids = step.get(field)
    if ids is None:
        return []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise _Refused(f"step {step['id']!r}: `{field}` must be a list of step ids")
    for i in ids:
        if i not in number:
            raise _Refused(f"step {step['id']!r}: `{field}` names {i[:_MAX_ID_LENGTH]!r}, "
                           "which is not the id of a step")
        if number[i] == own:
            raise _Refused(f"step {step['id']!r}: `{field}` names the step itself")
    return list(dict.fromkeys(number[i] for i in ids))


def _read_cost(step: dict) -> Fraction | None:
    cost = step.get("cost")
    if cost is None:
        return None
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not 0 <= cost <= _MAX_COST:
        raise _Refused(f"step {step['id']!r}: `cost` must be a number from 0 to {_MAX_COST}")
    # The decimal that was written, as far as a float keeps it (about 16 digits),
    # not the nearest binary fraction: with those,
    # 0.1 + 0.2 and 0.3 differ, and a critical step gets a tiny slack.
    return Fraction(str(cost))


def _read(steps: Any) -> tuple[list[str], Links, list[set[int]], list[Fraction | None]]:
    number: dict[str, int] = {}
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            raise _Refused(f"steps[{i}] must be an object with an `id`")
        own = _read_id(step.get("id"), f"steps[{i}]")
        if own in number:
            raise _Refused(f"steps[{i}]: the id {own!r} is already used by steps[{number[own]}]")
        # Left unread, a misspelt `depends_on` would give a wrong order that
        # claims to be proven.
        unknown = [str(k)[:_MAX_ID_LENGTH] for k in step if k not in _FIELDS]
        if unknown:
            raise _Refused(f"step {own!r}: unknown field {unknown[0]!r}; a step has {', '.join(_FIELDS)}")
        number[own] = i
    before = [_read_links(s, "depends_on", number, i) for i, s in enumerate(steps)]
    apart: list[set[int]] = [set() for _ in steps]
    for i, step in enumerate(steps):
        for j in _read_links(step, "exclusive_with", number, i):
            apart[i].add(j)
            apart[j].add(i)
    return list(number), before, apart, [_read_cost(s) for s in steps]


# ── the graph ───────────────────────────────────────────────────────────────
def _reversed(before: Links) -> Links:
    after: Links = [[] for _ in before]
    for i, earlier in enumerate(before):
        for p in earlier:
            after[p].append(i)
    return after


def _layers(before: Links, after: Links) -> list[list[int]]:
    """Each step in the first wave its dependencies allow. Steps on a cycle, and
    those that need one, are in none."""
    missing = [len(earlier) for earlier in before]
    ready = [i for i, count in enumerate(missing) if not count]
    waves = []
    while ready:
        waves.append(ready)
        following = []
        for i in ready:
            for j in after[i]:
                missing[j] -= 1
                if not missing[j]:
                    following.append(j)
        ready = sorted(following)
    return waves


def _cycle(before: Links, stuck: set[int]) -> list[int]:
    """One cycle among `stuck`, each step before the next, the first one repeated
    at the end. Every stuck step depends on a stuck step, so following those comes
    back to a step already passed."""
    path: dict[int, None] = {}
    i = min(stuck)
    while i not in path:
        path[i] = None
        i = next(p for p in before[i] if p in stuck)
    walked = list(path)
    loop = walked[walked.index(i):][::-1]
    start = loop.index(min(loop))
    return [*loop[start:], *loop[:start], loop[start]]


def _number(value: Fraction) -> int | float:
    return int(value) if value.denominator == 1 else float(value)


def _critical_path(before: Links, after: Links, sequence: list[int],
                   exact_costs: list[Fraction]) -> tuple[list[int], Fraction, list[Fraction]]:
    """The longest path, its cost, and how much later each step could start without
    making it longer. `sequence` is any valid order."""
    # Whole multiples of one unit: adding fractions took most of the time.
    unit = math.lcm(*(c.denominator for c in exact_costs))
    costs = [c.numerator * (unit // c.denominator) for c in exact_costs]
    start = [0] * len(before)
    for i in sequence:
        start[i] = max((start[p] + costs[p] for p in before[i]), default=0)
    total = max(start[i] + costs[i] for i in sequence)
    latest = [0] * len(before)
    for i in reversed(sequence):
        latest[i] = min((latest[j] for j in after[i]), default=total) - costs[i]
    slack = [late - early for late, early in zip(latest, start, strict=True)]
    # A step without slack always has a follower without slack that starts when it
    # ends, unless nothing follows it, so this walks one longest path to its end.
    i = next(i for i, earlier in enumerate(before) if not earlier and not slack[i])
    path = [i]
    while after[i]:
        i = min(j for j in after[i] if not slack[j] and start[j] == start[i] + costs[i])
        path.append(i)
    return path, Fraction(total, unit), [Fraction(s, unit) for s in slack]


# ── exclusions and capacity ─────────────────────────────────────────────────
def _narrow(before: Links, after: Links, sequence: list[int], first: list[int], last: list[int]) -> bool:
    """Carry each step's first and last possible wave over to its neighbours.
    False if a step has none left."""
    for i in sequence:
        first[i] = max([first[i], *(first[p] + 1 for p in before[i])])
    for i in reversed(sequence):
        last[i] = min([last[i], *(last[j] - 1 for j in after[i])])
    return all(a <= b for a, b in zip(first, last, strict=True))


def _at_least(before: Links, after: Links, sequence: list[int], apart: list[set[int]],
              max_parallel: int | None) -> int:
    """A number of waves that no schedule can do without."""
    n = len(before)
    above = [0] * n  # how many waves have to come before the step's own
    below = [0] * n  # ... and after it
    related = [set(others) for others in apart]  # steps that cannot share its wave
    for i in sequence:
        for p in before[i]:
            above[i] = max(above[i], above[p] + 1)
    earlier: list[set[int]] = [set() for _ in before]
    for i in sequence:
        for p in before[i]:
            earlier[i] |= earlier[p] | {p}
        for p in earlier[i]:
            related[i].add(p)
            related[p].add(i)
    for i in reversed(sequence):
        for j in after[i]:
            below[i] = max(below[i], below[j] + 1)
    least = max(above) + 1
    if max_parallel is not None:
        for depth in (above, below):
            for d in range(max(depth) + 1):
                # These steps all lie beyond the first (or last) d waves.
                least = max(least, d + math.ceil(sum(v >= d for v in depth) / max_parallel))
    # Steps of which no two can share a wave need one each.
    by_relations = sorted(range(n), key=lambda i: -len(related[i]))
    for i in range(n):
        group = {i}
        for j in by_relations:
            if group <= related[j]:
                group.add(j)
        least = max(least, len(group))
    return least


def _in_input_order(before: Links, after: Links, sequence: list[int], apart: list[set[int]],
                    max_parallel: int | None, count: int) -> list[list[int]] | None:
    """The steps in turn, each in the first wave still open to it, or None if they
    do not fit in `count` waves that way."""
    n = len(before)
    first, last = [0] * n, [count - 1] * n
    waves: list[list[int]] = [[] for _ in range(count)]
    fits = _narrow(before, after, sequence, first, last)
    for i in range(n):
        if not fits:
            return None
        wave = next((w for w in range(first[i], last[i] + 1)
                     if (max_parallel is None or len(waves[w]) < max_parallel)
                     and apart[i].isdisjoint(waves[w])), None)
        if wave is None:
            return None
        waves[wave].append(i)
        first[i] = last[i] = wave
        fits = _narrow(before, after, sequence, first, last)
    return waves if fits else None


def _search(before: Links, apart: Links, max_parallel: int | None, least: int,
            timeout: float) -> dict[str, Any]:
    """The schedule, or `waves: None` if z3 did not finish. Runs in the solver
    process."""
    z3 = IsolatedZ3(optional.require("z3"))
    until = time.monotonic() + timeout
    after = _reversed(before)
    sequence = [i for wave in _layers(before, after) for i in wave]
    # One wave per step always works, so the loop finds a count unless time runs out.
    for count in range(least, len(before) + 1):
        first, last = [0] * len(before), [count - 1] * len(before)
        if not _narrow(before, after, sequence, first, last):
            continue
        attempt = _Attempt(z3, before, apart, max_parallel, first, last, until)
        possible = attempt.check()
        if possible:
            return {"ok": True, "waves": attempt.earliest(count)}
        if possible is None:
            break
    return {"ok": True, "waves": None}


class _Attempt:
    """Whether the steps fit in a given number of waves, as a z3 problem.

    `by(i, w)` says that step i is in wave w or an earlier one. Outside the
    step's possible waves it is a plain True or False.
    """

    def __init__(self, z3: IsolatedZ3, before: Links, apart: Links, max_parallel: int | None,
                 first: list[int], last: list[int], until: float) -> None:
        self.z3, self.first, self.last, self.until = z3, first, last, until
        self.solver = z3.Solver()
        self.by = functools.cache(self._by)
        for i in range(len(before)):
            for w in range(first[i], last[i]):
                self._either(self._no(self.by(i, w)), self.by(i, w + 1))
            for p in before[i]:
                for w in range(first[i], last[i] + 1):
                    self._either(self._no(self.by(i, w)), self.by(p, w - 1))
        for w in range(max(last) + 1):
            here = {i: z3.Bool(f"in {i} {w}") for i in range(len(before)) if first[i] <= w <= last[i]}
            for i, inside in here.items():
                self._either(self._no(self.by(i, w)), self.by(i, w - 1), inside)
                for j in apart[i]:
                    if j < i and j in here:
                        self._either(z3.Not(inside), z3.Not(here[j]))
            if max_parallel is not None and len(here) > max_parallel:
                self.solver.add(z3.AtMost(*here.values(), max_parallel))

    def _by(self, i: int, w: int) -> Any:
        if w < self.first[i] or w >= self.last[i]:
            return w >= self.last[i]
        return self.z3.Bool(f"by {i} {w}")

    def _no(self, term: Any) -> Any:
        return not term if isinstance(term, bool) else self.z3.Not(term)

    def _either(self, *terms: Any) -> None:
        if not any(t is True for t in terms):
            self.solver.add(self.z3.Or([self.z3.BoolVal(False), *(t for t in terms if t is not False)]))

    def check(self, *also: Any) -> bool | None:
        """Whether there is a schedule, or None if z3 did not decide in time."""
        left = self.until - time.monotonic()
        if left <= 0:
            return None
        self.solver.set("timeout", math.ceil(left * 1000))
        verdict = self.solver.check(*also)
        if verdict == self.z3.sat:
            return True
        return False if verdict == self.z3.unsat else None

    def _found(self) -> list[int]:
        """The wave of each step in the schedule that the last check found."""
        model = self.solver.model()
        return [next(w for w in range(a, b + 1)
                     if w == b or self.z3.is_true(model.evaluate(self.by(i, w), model_completion=True)))
                for i, (a, b) in enumerate(zip(self.first, self.last, strict=True))]

    def earliest(self, count: int) -> list[list[int]] | None:
        """The one schedule the module docstring describes, from any other."""
        at = self._found()
        for i in range(len(at)):
            while at[i] > self.first[i]:
                possible = self.check(self.by(i, at[i] - 1))
                if possible is None:
                    return None
                if not possible:
                    break
                at = self._found()
            if at[i] < self.last[i]:
                self.solver.add(self.by(i, at[i]))
        return [[i for i, wave in enumerate(at) if wave == w] for w in range(count)]


# ── the tool ────────────────────────────────────────────────────────────────
def plan_order(steps: list[dict[str, Any]], max_parallel: int | None = None,
               timeout: int = 30) -> dict[str, Any]:
    """Entry point `server.plan_order` calls. See the module docstring."""
    try:
        if not isinstance(steps, list) or not steps:
            raise _Refused("`steps` must be a list of at least one step")
        if max_parallel is not None and (
                isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or max_parallel < 1):
            raise _Refused("`max_parallel` must be a whole number from 1, or null for no limit")
        if len(steps) > MAX_STEPS:
            return _too_many(len(steps), MAX_STEPS, "a plan")
        ids, before, apart, costs = _read(steps)
    except _Refused as exc:
        return contract.stamp(errors.error_result(errors.VALIDATION, str(exc), remedy=_REMEDY))
    constrained = max_parallel is not None or any(apart)
    if constrained and len(ids) > MAX_CONSTRAINED_STEPS:
        return _too_many(len(ids), MAX_CONSTRAINED_STEPS, "a plan with `max_parallel` or `exclusive_with`")

    after = _reversed(before)
    waves: list[list[int]] | None = _layers(before, after)
    sequence = [i for wave in waves or [] for i in wave]
    if len(sequence) < len(ids):
        cycle = _cycle(before, set(range(len(ids))) - set(sequence))
        return _result("cyclic", cycle=[ids[i] for i in cycle])

    timing: dict[str, Any] = {}
    known = [c for c in costs if c is not None]
    if len(known) == len(ids):
        path, total, slack = _critical_path(before, after, sequence, known)
        timing = {"critical_path": {"steps": [ids[i] for i in path], "total_cost": _number(total)},
                  "slack": {ids[i]: _number(s) for i, s in enumerate(slack)}}

    proven_by = "graph"
    if constrained:
        least = _at_least(before, after, sequence, apart, max_parallel)
        waves = _in_input_order(before, after, sequence, apart, max_parallel, least)
        if waves is None:
            timeout = max(1, min(int(timeout), _MAX_TIMEOUT_S))
            found = solver_process.run(
                "plan_order",
                {"before": before, "apart": [sorted(others) for others in apart],
                 "max_parallel": max_parallel, "least": least, "timeout": timeout},
                solving_seconds=timeout)
            if not found["ok"] and found.get("code") != errors.TIMEOUT:
                return contract.stamp(found)
            waves = found.get("waves")
            if waves is None:
                return _result("unknown", **timing, reason=(
                    f"the solver did not finish within {timeout}s and its memory limit, so no schedule is given; "
                    "raise `timeout` (at most 120), or plan fewer steps or exclusions at a time"))
            if len(waves) > least:
                proven_by = "solver"
    assert waves is not None  # noqa: S101 -- for the type checker
    return _result("ordered", **timing, order=[ids[i] for wave in waves for i in wave],
                   waves=[[ids[i] for i in wave] for wave in waves], wave_count=len(waves),
                   wave_count_proven_minimal=True, proven_by=proven_by)


def _too_many(count: int, limit: int, what: str) -> dict[str, Any]:
    return contract.stamp(errors.error_result(
        errors.RESOURCE_EXHAUSTED, f"{count} steps: {what} can have at most {limit}",
        remedy="split the plan, or group steps that belong together into one"))


def _result(outcome: str, **known: Any) -> dict[str, Any]:
    """Every key in every result, null where it does not apply."""
    return contract.stamp({
        "ok": True, "outcome": outcome, "order": None, "waves": None, "wave_count": None,
        "wave_count_proven_minimal": False, "proven_by": None, "cycle": None,
        "critical_path": None, "slack": None, "reason": None, **known})
