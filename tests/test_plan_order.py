"""`plan_order` against answers found by trying everything.

The random plans are small enough to enumerate: every way to put the steps in
waves, every path through the dependencies. What the tool returns has to be the
first of the shortest schedules, step by step in input order, whichever way the
tool found it. The solver's search is also called directly for every constrained
plan, because the tool only needs it for some of them.

Standalone script, not pytest -- see tests/conftest.py.
"""

from __future__ import annotations

import functools
import itertools
import math
import pathlib
import random
import sys
from fractions import Fraction

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import contract, errors, plan_order, solver_process

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail if not cond else ''}", flush=True)
    if not cond:
        FAILS.append(name)


run = plan_order.plan_order


def chain(n: int) -> list[dict]:
    return [{"id": f"s{i}", "depends_on": [f"s{i - 1}"] if i else []} for i in range(n)]


# ── plans worked by hand ────────────────────────────────────────────────────
r = run([{"id": "test", "depends_on": ["build"]}, {"id": "docs"}, {"id": "build"},
         {"id": "ship", "depends_on": ["test", "docs"]}])
check("a plan is put in order", r["outcome"] == "ordered"
      and r["order"] == ["docs", "build", "test", "ship"], f"-> {r}")
check("...its waves are the fewest, and the graph shows it",
      r["waves"] == [["docs", "build"], ["test"], ["ship"]] and r["wave_count"] == 3
      and r["wave_count_proven_minimal"] is True and r["proven_by"] == "graph", f"-> {r}")
check("...without costs there is no critical path, and the keys say so",
      r["critical_path"] is None and r["slack"] is None and r["cycle"] is None and r["reason"] is None)
check("...and it carries no grade and no run verdict", not {"grade", "verdict", "code"} & r.keys())
check("ties keep the input order", run([{"id": i} for i in "cab"])["waves"] == [["c", "a", "b"]])
check("null optional fields mean absent",
      run([{"id": "a", "depends_on": None, "exclusive_with": None, "cost": None}])["order"] == ["a"])

r = run([{"id": i} for i in "abcde"], max_parallel=2)
check("capacity fills waves in input order", r["waves"] == [["a", "b"], ["c", "d"], ["e"]]
      and r["proven_by"] == "graph", f"-> {r}")
r = run([{"id": "a", "exclusive_with": ["b"]}, {"id": "b"}, {"id": "c"}])
check("exclusive_with counts in both directions", r["waves"] == [["a", "c"], ["b"]], f"-> {r}")

# Five steps in a ring, each apart from the next: no three are all apart from each
# other, so only a search shows that two waves are not enough.
ring = [{"id": str(i), "exclusive_with": [str((i + 1) % 5)]} for i in range(5)]
r = run(ring)
check("a count that only the solver can prove says so",
      r["waves"] == [["0", "2"], ["1", "3"], ["4"]] and r["proven_by"] == "solver"
      and r["wave_count_proven_minimal"] is True, f"-> {r}")

# ── cycles ──────────────────────────────────────────────────────────────────
r = run([{"id": "z", "depends_on": ["c"]}, {"id": "a", "depends_on": ["c"]},
         {"id": "b", "depends_on": ["a"]}, {"id": "c", "depends_on": ["b"]}, {"id": "free"}])
check("a cycle is named, each step before the next", r["outcome"] == "cyclic"
      and r["cycle"] == ["a", "b", "c", "a"], f"-> {r}")
check("...and there is no schedule, no count and no claim",
      all(r[k] is None for k in ("order", "waves", "wave_count", "proven_by", "critical_path", "slack"))
      and r["wave_count_proven_minimal"] is False, f"-> {r}")
r = run([{"id": f"s{i}", "depends_on": [f"s{(i - 1) % 1000}"]} for i in range(1000)])
check("a cycle through 1,000 steps is named", r["cycle"] == [f"s{i % 1000}" for i in range(1001)])

# ── critical path ───────────────────────────────────────────────────────────
r = run([{"id": "a", "cost": 3}, {"id": "b", "depends_on": ["a"], "cost": 2},
         {"id": "c", "depends_on": ["a"], "cost": 4}, {"id": "d", "depends_on": ["b", "c"], "cost": 0}])
check("critical path and slack, down to a last step that costs nothing",
      r["critical_path"] == {"steps": ["a", "c", "d"], "total_cost": 7}
      and r["slack"] == {"a": 0, "b": 2, "c": 0, "d": 0}, f"-> {r}")
r = run([{"id": "a", "cost": 0.1}, {"id": "b", "depends_on": ["a"], "cost": 0.2},
         {"id": "c", "cost": 0.3}])
check("costs are added exactly: 0.1 + 0.2 ties with 0.3",
      r["critical_path"] == {"steps": ["a", "b"], "total_cost": 0.3}
      and r["slack"] == {"a": 0, "b": 0, "c": 0}, f"-> {r}")
check("one missing cost: no critical path",
      run([{"id": "a", "cost": 1}, {"id": "b"}])["critical_path"] is None)

# ── refusals ────────────────────────────────────────────────────────────────
for name, steps, limit, words in (
    ("no steps", [], None, "at least one"),
    ("steps that are not a list", {"id": "a"}, None, "list"),
    ("a step that is not an object", ["a"], None, "steps[0]"),
    ("a step without an id", [{"cost": 1}], None, "id"),
    ("an empty id", [{"id": ""}], None, "id"),
    ("an id that is a number", [{"id": 1}], None, "id"),
    ("an id that is too long", [{"id": "x" * 201}], None, "200"),
    ("an id used twice", [{"id": "a"}, {"id": "a"}], None, "'a'"),
    ("a misspelt field", [{"id": "a", "dependsOn": []}], None, "dependsOn"),
    ("depends_on that is a string", [{"id": "a"}, {"id": "b", "depends_on": "a"}], None, "depends_on"),
    ("an id in a list that is not a string", [{"id": "a", "depends_on": [["a"]]}], None, "depends_on"),
    ("an unknown dependency", [{"id": "a", "depends_on": ["nope"]}], None, "'nope'"),
    ("an unknown exclusion", [{"id": "a", "exclusive_with": ["nope"]}], None, "'nope'"),
    ("a step that depends on itself", [{"id": "a", "depends_on": ["a"]}], None, "itself"),
    ("a step apart from itself", [{"id": "a", "exclusive_with": ["a"]}], None, "itself"),
    ("a negative cost", [{"id": "a", "cost": -1}], None, "cost"),
    ("an infinite cost", [{"id": "a", "cost": math.inf}], None, "cost"),
    ("a cost that is not a number", [{"id": "a", "cost": math.nan}], None, "cost"),
    ("a cost over the limit", [{"id": "a", "cost": 10**12 + 1}], None, "cost"),
    ("a boolean cost", [{"id": "a", "cost": True}], None, "cost"),
    ("a text cost", [{"id": "a", "cost": "3"}], None, "cost"),
    ("no room in a wave", [{"id": "a"}], 0, "max_parallel"),
    ("a boolean max_parallel", [{"id": "a"}], True, "max_parallel"),
):
    r = run(steps, max_parallel=limit)
    check(f"refused: {name}", r["ok"] is False and r["code"] == errors.VALIDATION
          and words in r["error"] and r.get("contract_version") == contract.CONTRACT_VERSION, f"-> {r}")

# ── limits ──────────────────────────────────────────────────────────────────
r = run(chain(1000))
check("1,000 steps in a row are answered", r["wave_count"] == 1000 and r["proven_by"] == "graph")
r = run(chain(1001))
check("1,001 are refused", r["ok"] is False and r["code"] == errors.RESOURCE_EXHAUSTED
      and "1000" in r["error"], f"-> {r}")
independent = [{"id": f"s{i}"} for i in range(101)]
r = run(independent[:100], max_parallel=3)
check("100 steps with a capacity are answered", r.get("wave_count") == 34, f"-> {str(r)[:300]}")
for name, steps, limit in (("max_parallel", independent, 3),
                           ("exclusive_with", [{**independent[0], "exclusive_with": ["s1"]},
                                               *independent[1:]], None)):
    r = run(steps, max_parallel=limit)
    check(f"101 with {name} are refused", r["ok"] is False
          and r["code"] == errors.RESOURCE_EXHAUSTED and "100" in r["error"], f"-> {r}")

# ── when the solver gives no answer ─────────────────────────────────────────
costed = [{**s, "cost": 1} for s in ring]
kept = solver_process.run
asked: list[float] = []


def answers(result):
    def stand_in(operation, arguments, *, solving_seconds):
        asked.append(solving_seconds)
        return result
    return stand_in


try:
    for name, reply in (
        ("does not decide in time", {"ok": True, "waves": None}),
        ("is stopped at its deadline", errors.error_result(errors.TIMEOUT, "stopped")),
    ):
        solver_process.run = answers(reply)
        r = run(costed)
        check(f"a solver that {name}: unknown, no schedule, nothing called minimal",
              r["ok"] is True and r["outcome"] == "unknown" and r["reason"]
              and all(r[k] is None for k in ("order", "waves", "wave_count", "proven_by", "cycle"))
              and r["wave_count_proven_minimal"] is False, f"-> {r}")
        check("...the critical path does not depend on it", r["critical_path"]["total_cost"] == 1)
    solver_process.run = answers(errors.error_result(errors.WORKER_FAILURE, "gone"))
    r = run(ring)
    check("a solver that fails: its coded error", r["ok"] is False
          and r["code"] == errors.WORKER_FAILURE and "contract_version" in r, f"-> {r}")
    asked.clear()
    for seconds in (-5, 7, 10_000):
        run(ring, timeout=seconds)
    check("timeout is kept within 1 to 120", asked == [1, 7, 120], f"-> {asked}")
finally:
    solver_process.run = kept
check("this process has not loaded z3 so far", "z3" not in sys.modules)

search = functools.partial(plan_order._search, [[] for _ in range(5)],
                           [[(i + 1) % 5, (i - 1) % 5] for i in range(5)], None, 2)
r = search(0)
check("no time at all: the search itself gives no schedule", r == {"ok": True, "waves": None}, f"-> {r}")
# Two waves are refuted by the first check. Undecided there, three waves would still
# be found, and must not be called the fewest. Undecided later, a schedule is known
# but not whether it is the first one.
real_check = plan_order._Attempt.check
calls = 0


def undecided_at(turn):
    def stand_in(self, *also):
        global calls
        calls += 1
        return None if calls == turn else real_check(self, *also)
    return stand_in


total = 0
try:
    plan_order._Attempt.check = undecided_at(0)
    check("the search finds three waves", len(search(60)["waves"]) == 3)
    total = calls
    for turn in range(1, total + 1):
        calls = 0
        plan_order._Attempt.check = undecided_at(turn)
        r = search(60)
        check(f"check {turn} of {total} undecided: no schedule", r["waves"] is None, f"-> {r}")
finally:
    plan_order._Attempt.check = real_check
check("...and there were several checks to leave undecided", total >= 3, f"-> {total}")


# ── everything tried, on small random plans ─────────────────────────────────
def first_schedule(before, apart, limit):
    """The waves of the first of the shortest schedules, by trying them all."""
    n = len(before)
    for count in range(1, n + 1):
        for at in itertools.product(range(count), repeat=n):
            if (all(at[p] < at[i] for i in range(n) for p in before[i])
                    and all(at[i] != at[j] for i in range(n) for j in apart[i])
                    and (limit is None or max(at.count(w) for w in range(count)) <= limit)):
                return [[i for i in range(n) if at[i] == w] for w in range(count)]
    return None


def paths(before, after):
    """Every path from a step without dependencies to one nothing depends on."""
    todo = [[i] for i in range(len(before)) if not before[i]]
    while todo:
        path = todo.pop()
        todo += [[*path, j] for j in after[path[-1]]]
        if not after[path[-1]]:
            yield path


rng = random.Random(1100)  # noqa: S311 -- the same plans every time
wrong: list[str] = []
seen = {"graph": 0, "solver": 0, "cyclic": 0, "constrained": 0}
for case in range(400):
    n = rng.randint(1, 6)
    rank = rng.sample(range(n), n)  # so that the input order is often not a valid one
    density = rng.choice((0.15, 0.3, 0.5))
    before = [[p for p in range(n) if (rank[p] < rank[i] or (case % 10 == 0 and p != i))
               and rng.random() < density] for i in range(n)]
    after = [[j for j in range(n) if i in before[j]] for i in range(n)]
    pairs = [(i, j) for i in range(n) for j in range(i) if case % 4 and rng.random() < 0.35]
    apart = [sorted({j for p in pairs for j in p if i in p and j != i}) for i in range(n)]
    limit = rng.choice((None, 1, 2, 2, 3)) if case % 4 else None
    costs = [rng.choice((0, 1, 2, 5, 0.1, 0.2, 0.3)) for _ in range(n)]
    steps = [{"id": f"s{i}", "depends_on": [f"s{p}" for p in before[i]], "cost": costs[i],
              "exclusive_with": [f"s{j}" for a, j in pairs if a == i]} for i in range(n)]
    got = run(steps, max_parallel=limit)
    expected = first_schedule(before, apart, limit)
    if expected is None:
        seen["cyclic"] += 1
        loop = [int(s[1:]) for s in got["cycle"] or []]
        if not (got["outcome"] == "cyclic" and len(loop) > 1 and loop[0] == loop[-1]
                and len(set(loop)) == len(loop) - 1
                and all(a in before[b] for a, b in itertools.pairwise(loop))):
            wrong.append(f"cycle {steps} -> {got}")
        continue
    waves = [[f"s{i}" for i in w] for w in expected]
    if (got["waves"], got["order"], got["wave_count"], got["wave_count_proven_minimal"]) != (
            waves, [s for w in waves for s in w], len(waves), True):
        wrong.append(f"waves {steps} max_parallel={limit} -> {got}, expected {waves}")
    seen[got["proven_by"]] += 1
    if limit or pairs:
        seen["constrained"] += 1
        searched = plan_order._search(before, apart, limit, 1, 60)
        if searched != {"ok": True, "waves": expected}:
            wrong.append(f"search {steps} max_parallel={limit} -> {searched}, expected {expected}")
    exact = [Fraction(str(c)) for c in costs]
    lengths = {tuple(p): sum(exact[i] for i in p) for p in paths(before, after)}
    total = max(lengths.values())
    path = got["critical_path"]
    if (lengths.get(tuple(int(s[1:]) for s in path["steps"])) != total
            or Fraction(str(path["total_cost"])) != total):
        wrong.append(f"critical path {steps} -> {path}, expected {total}")
    slack = {f"s{i}": total - max(v for p, v in lengths.items() if i in p) for i in range(n)}
    if {k: Fraction(str(v)) for k, v in got["slack"].items()} != slack:
        wrong.append(f"slack {steps} -> {got['slack']}, expected {slack}")
check("400 random plans: order, waves, cycle, critical path and slack are what trying everything gives",
      not wrong, f"-> {len(wrong)} wrong, first: {wrong[:1]}")
check("...and they reached every way of answering", all(v >= 5 for v in seen.values()), f"-> {seen}")
print("    ", seen)

print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL PLAN_ORDER TESTS PASS ===")
for name in FAILS:
    print(f"  {name}")
sys.exit(1 if FAILS else 0)
