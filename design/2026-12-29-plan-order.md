---
title: "Design: planorder"
---
**Status:** built, 2026-12-29 (THE-1100). The idea, the name and the limits come from
pull request #344. This is a new implementation, with another way to find the fewest waves.

## What it answers

Given steps, what each depends on, which must not run together and how many may run at
once: a valid order, the fewest parallel waves, or the exact cycle that rules an order
out. With a cost on every step, also the critical path and each step's slack. Costs are
added without rounding, but each is read, and each result given, as a JSON number of
about 16 digits.

The answer is exact for the input. It cannot tell whether a dependency is missing.

## Why a tool, when `z3_check` exists

A model could write this as SMT-LIB2. `z3_check` takes no optimization, so it would
have to ask once for each number of waves, read a schedule out of a model, and find
the cycle some other way. In the middle of planning, it does not; it guesses.

## One schedule

Several schedules can have the fewest waves. The tool returns the one that puts the first
step of the input as early as any of them does, then the second, and so on. `order`
is its waves one after the other. A definition, rather than "whatever the
solver found", is what makes the answer stable and lets a test compare it with trying
every schedule.

## How it is found

1. **Dependencies only.** Each wave is every step whose dependencies are done.
2. **With exclusions or a capacity**, first without a solver. Three counts say how many
   waves are needed at least: the longest chain; the steps that lie beyond the first or
   last *d* waves, divided by the capacity; and a group of steps of which no two can
   share a wave. If placing the steps in input order, each as early as possible, fits in
   that many waves, that is the schedule defined above, and it is proven minimal.
3. **Otherwise z3**, in the solver process with its time and memory limits (THE-2167),
   never in the server. It is asked for a schedule in that many waves, then one more, and
   so on. Every smaller count has then been refuted. Further checks move each step in turn
   as early as it can go.

#344 used z3's optimizer for every constrained plan. Asking about one count at a time
needs no trust in the optimizer's bounds: a count is minimal because z3 answered
`unsat` for the one below.

If any check is undecided when the time is up, the outcome is `unknown`, without a
schedule. The same goes for a solver process that is stopped at its deadline. A solver
process that runs out of memory or fails is an error with a code, as for `z3_check`.

## What the result says about proof

`wave_count_proven_minimal`, and `proven_by`: `graph` or `solver`. There is no `grade`.
`solver_proven` means that z3 answered `unsat` to the caller's formula, and most
plans never reach z3; `ungraded` on a proven result would mislead the other way.
`infeasible` is not an outcome: one step per wave always satisfies every exclusion and
capacity.

## Costs

Costs are added as the decimals that were written, so 0.1 + 0.2 ties with 0.3 and a
critical step has a slack of exactly 0. The critical path runs from a step without
dependencies to one that nothing depends on, steps that cost nothing included. It
ignores exclusions and capacity, which can make the plan take longer.

## Refusals

An unknown field in a step is refused. Ignored, a misspelt `depends_on` would give a
wrong order that claims to be proven. So are duplicate or unknown ids, a step that
depends on or excludes itself, and a cost that is negative, not finite or over 10^12
(which keeps every sum exact in a JSON reader).

## Limits, measured

1,000 steps, or 100 with `exclusive_with` or `max_parallel`. Linux x86_64, 4 cores,
Python 3.13.5, `time.perf_counter()` around the call, solver process included:

| Plan | Median | Range |
|---|---:|---:|
| 100 steps in a chain | 0.5 ms | 0.5 to 0.9 |
| 1,000 steps in a chain | 5.3 ms | 5.1 to 5.4 |
| 1,000 steps, each after all before it (499,500 dependencies), without costs | 702 ms | 679 to 716 |
| 100 independent steps, 2 at a time | 4.1 ms | 4.0 to 4.2 |
| 5 steps in a ring of exclusions (smallest that needs z3) | 82 ms | 72 to 440 |

Five calls each. Random plans, one call for each of five seeds, `timeout` 30:

| Steps | Dependency on an earlier step | Exclusion | Capacity | Median | Range |
|---:|---:|---:|---:|---:|---:|
| 50 | 3% | 5% | none | 1.4 ms | 1.3 to 101 ms |
| 50 | 5% | 20% | 5 | 262 ms | 228 to 305 ms |
| 50 | none | 30% | none | 968 ms | 0.5 to 13.1 s |
| 100 | 5% | none | 4 | 6.5 ms | 6.5 ms to 9.7 s |
| 100 | 3% | 5% | none | 243 ms | 236 to 449 ms |
| 100 | 5% | 20% | 5 | 1.8 s | 7 ms to 2.9 s |
| 100 | none | 10% | none | 525 ms | 490 to 657 ms |
| 100 | none | 30% | none | `unknown` after 30 s | all five |

The last row is graph colouring, which is hard at that size for any method. So 100 is a
limit on what is tried, not a promise of an answer.
