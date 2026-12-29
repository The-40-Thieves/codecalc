"""The published result contract: one version number, one schema.

Slices 1 and 2 built the contract. Slice 1 (#120) made the two backends agree
on a key set and gated it. Slice 2 (#121) replaced 121 free-form error strings
with eight stable codes. Neither of them published anything: a caller could
observe the shape by running the thing, and had no document to program against
and no way to tell which shape a given server speaks.

This module is that document, kept next to the code that produces the shape so
the two cannot drift silently — `scripts/check_contract.py` regenerates
`docs/contract/result-v1.schema.json` from here and fails on a diff.

WHAT IS MEASURED, NOT ASSUMED
Every vocabulary below was read out of the two backends rather than designed:

  * `VERDICTS` is the union of `verdict()` in executor/src/main.rs:840 and
    `_fallback_verdict()` in executor.py:617. They are NOT the same set. The
    fallback cannot emit MLE, and says so in its own docstring: the Rust path
    infers MLE from a signal plus an RSS reading near the cap, and the fallback
    has neither, so an OOM there lands in RTE. That asymmetry is part of the
    contract and is written down rather than smoothed over.
  * `PHASES` is `compile` and `run`, the only two values either backend emits.
  * The envelope's required keys are the 19 that `check_parity` proves both
    backends return, measured by running both.

TWO SHAPES, BECAUSE THERE ARE TWO SHAPES
A request that reaches a runtime comes back as the full envelope. A request
rejected BEFORE execution — an unknown language, for instance — comes back from
the Rust binary as `{"ok": false, "error": ...}` and nothing else. Measured:

    executor.execute("nosuchlang", "x")  ->  keys ['backend', 'error', 'ok']

Writing a schema that requires all 19 keys everywhere would have been a
document that the product fails, and the honest fix is to say there are two
shapes and when each applies — not to pad the short one with nulls so a
validator stops complaining. A caller distinguishes them the same way the
schema does: `verdict` is present exactly when the code ran.

WHY THE VERSION IS EMITTED AND NOT JUST DOCUMENTED
A version nobody can read is not a version. `stamp()` puts `contract_version`
on every result at the single point both backends pass through, so a client can
branch on the contract it is actually being served rather than on the contract
it hoped was deployed.
"""

from __future__ import annotations

from . import errors, grades

#: The contract's own version, semver. See docs/contract/README.md for what
#: each component is allowed to change — the short form is that MAJOR is the
#: only one that may break a reader, and it carries a twelve-month deprecation
#: window before anything is removed.
CONTRACT_VERSION = "1.28.0"

# THE `$schema` AND `$id` URIs ARE NOT HERE ON PURPOSE.
#
# `tests/test_offline.py` bans every public URL literal from this package. That
# ban is why codecalc has no LLM client and no docs fetch, and the two URIs a
# published JSON Schema wants — the 2020-12 dialect and the document's own `$id`
# — would be the first exceptions to it.
#
# They are identifiers, not endpoints: nothing here fetches either one, and MCP
# 2026-07-28 tells implementations they MUST NOT auto-dereference external `$ref`
# URIs. But "it is only an identifier" is exactly how a fetch arrives a year
# later, and the gate is worth more than the convenience of holding two strings
# in the package that ships.
#
# So `scripts/check_contract.py` owns them and injects them when it generates
# the document. The wheel contains no URL at all; the published file is
# complete. Omitting `$schema` from the in-package dict is also correct rather
# than merely tolerable: MCP defaults `outputSchema` to 2020-12 when no
# `$schema` is present, so this dict remains a valid output schema as-is.

#: Run classification. The union of both backends; see the module docstring.
VERDICTS = ("OK", "TLE", "OLE", "MLE", "RTE")

#: Verdicts only the native executor can produce. Not a defect and not a gap to
#: close: the fallback declines to guess MLE rather than reporting a ceiling it
#: did not measure, which is the same rule `unenforced` exists to serve.
NATIVE_ONLY_VERDICTS = ("MLE",)

#: Which step produced the result.
PHASES = ("compile", "run")

#: Which executor answered a full-envelope result.
BACKENDS = ("rust", "python")

#: Sessions are a THIRD backend and were missed by the first version of this
#: module, which asserted `executor.execute` was the one place every execution
#: result passes through. It is not: `execute_code(session_id=...)` routes to a
#: warm worker in sessions.py, never touches `executor.execute`, and returns ten
#: keys with `backend="session-worker"` — a value the first published enum did
#: not contain, so every session result would have failed validation against the
#: document that claimed to describe it. Found by cross-vendor review.
SESSION_BACKEND = "session-worker"

#: The keys `check_parity.py` proves both backends return. Adding one is a MINOR
#: change; removing one is MAJOR.
ENVELOPE_KEYS = (
    "ok", "language", "phase", "backend", "platform",
    "stdout", "stderr", "exit_code", "timed_out",
    "verdict", "output_truncated", "output_error",
    "duration_ms", "compile_ms", "total_ms", "cpu_ms", "peak_memory_kb",
    "unenforced", "workdir",
    "stdout_bytes", "stderr_bytes",
)


def _error_properties() -> dict:
    """The error half. `code`'s enum is generated from errors.ALL_CODES.

    Generated rather than transcribed: a hand-copied enum is a second place the
    taxonomy lives, and the two would agree right up until someone added a
    ninth code. `scripts/check_contract.py` re-derives this and diffs it, so a
    new code that never reached the schema is a failing gate rather than a
    published document that quietly lies.
    """
    return {
        "ok": {"const": False},
        "code": {
            "type": "string",
            "enum": sorted(errors.ALL_CODES),
            "description": (
                "Stable machine-readable failure category. A caller MAY branch "
                "on this. An unrecognised value MUST be treated as 'internal' "
                "rather than as a protocol violation — that is what makes "
                "adding a code a MINOR change."
            ),
        },
        "error": {
            "type": "string",
            "description": (
                "Human-facing explanation. NOT stable and NOT a branch target: "
                "the whole point of `code` is that this text is free to improve."
            ),
        },
        "remedy": {
            "type": "string",
            "description": "What the caller can do about it, one line.",
        },
        "code_inferred": {
            "type": "boolean",
            "description": (
                "True when the code was derived from the message text rather "
                "than chosen where the failure was raised. A weaker claim, "
                "marked as such. Absent means the code came from the raise site."
            ),
        },
    }


def _dependencies_property() -> dict:
    """The optional `dependencies` field: 1.4.0's MINOR addition.

    Present only when the run declared dependencies (a PEP 723 block or the
    `dependencies` tool argument) — absent otherwise, so every existing
    result is byte-for-byte unchanged. One entry per dependency ATTEMPTED,
    in order; installation stops at the first failure, so a shorter-than-
    requested list on a failing run means "these are as far as it got",
    not "these are all that were declared".
    """
    return {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["spec", "language", "ok", "installer", "elapsed_ms"],
            "properties": {
                "spec": {"type": "string", "description": "The dependency as declared, verbatim."},
                "language": {"type": "string"},
                "ok": {"type": "boolean"},
                "installer": {
                    "type": "string",
                    "description": "The package manager invoked (uv, npm, ...).",
                },
                "elapsed_ms": {
                    "type": "integer", "minimum": 0,
                    "description": (
                        "Wall-clock time this ONE install took, milliseconds. "
                        "Not the run's own `timeout`: a separate, fixed "
                        "aggregate budget governs installs (see README/"
                        "SECURITY.md); exceeding it fails the run before this "
                        "array gains a further entry."
                    ),
                },
                "unenforced": {
                    "type": "array", "items": {"type": "string"},
                    "description": (
                        "This install's own confinement disclosure — "
                        "packages.install's `unenforced`, carried per-entry "
                        "rather than merged into the run's own."
                    ),
                },
            },
        },
        "description": (
            "Present only when the run declared dependencies. Installed "
            "BEFORE the sandboxed step, through the confined install_package "
            "path — never inside the sandbox."
        ),
    }


def _warnings_property() -> dict:
    """The optional `warnings` field: 1.21.0's MINOR addition.

    Surfaces caller-visible warnings when a side-effecting opt-in ran
    (for instance, an implicit PEP 723 dependency install enabled via
    `allow_implicit_dependencies=True`). Absent when there is nothing to warn
    about.
    """
    return {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Present when an opted-in side effect warrants an explicit warning "
            "(such as an implicit PEP 723 install before execution)."
        ),
    }


def _comparison_row_properties() -> dict:
    """A `compare_execution` result's per-language `results[]` row.

    Read out of `tools.compare_execution`'s own row-construction, not out of
    the full executor result each row derives from — most envelope fields
    (`platform`, `backend`, `verdict`, `unenforced`, the byte/timing
    breakdown) never survive into the row; only what a caller comparing
    languages side by side needs to. `error`/`code`/`remedy`/`code_inferred`
    (from `_error_properties()`, `ok` excluded — a row's `ok` is not fixed to
    `False` the way a dedicated error shape's is) are new in 1.10.0 and only
    present on a row that failed for a REQUEST-level reason — see
    `errors.stamp_row`'s docstring for the exact rule, including why an
    ordinary program failure (a real RTE/OLE `exit_code`) carries none of
    them.
    """
    return {
        "language": {"type": "string"},
        "ok": {"type": ["boolean", "null"]},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "exit_code": {"type": ["integer", "null"]},
        "duration_ms": {"type": ["number", "null"]},
        "timed_out": {"type": "boolean"},
        "output_truncated": {
            "type": "boolean",
            "description": "This run's output went over the cap, so only its first part exists.",
        },
        "cold_retry": {
            "type": "boolean",
            "description": (
                "True when this language timed out once and was retried "
                "exactly one warm time — a cold-start casualty (a globally "
                "slow runner, not a defect in this language's snippet) gets "
                "one chance to prove it before being reported as a failure."
            ),
        },
        "cold_retry_recovered": {
            "type": "boolean",
            "description": "Present only when cold_retry is true: did the warm retry succeed.",
        },
        "first_attempt_ms": {
            "type": ["number", "null"],
            "description": "Present only when cold_retry is true: the FIRST (timed-out) attempt's duration.",
        },
        "dependencies": {
            "type": "object",
            "description": (
                "Present only on a python3 row whose snippet carries an "
                "unparsed PEP 723 '# /// script' block — compare_execution "
                "never installs dependencies, so this discloses the block "
                "rather than silently ignoring it."
            ),
            "required": ["status", "reason"],
            "properties": {
                "status": {"const": "unsupported"},
                "reason": {"type": "string"},
            },
        },
        **{k: v for k, v in _error_properties().items() if k != "ok"},
    }


def _edge_case_run_properties() -> dict:
    """One language's run inside a `compare_edge_cases` result's per-input
    `runs` map (`results[i].runs[lang]`, and the restricted copy under a
    `divergences[i].runs`).

    `error`/`code`/`remedy`/`code_inferred` (`ok` excluded from
    `_error_properties()`, same reasoning as `_comparison_row_properties`)
    are new in 1.10.0 and present only on a run that failed for a
    REQUEST-level reason — see `errors.stamp_row`.

    `stdout_raw` (new in 1.12.0) is exactly what the program wrote, before
    `translation.NORMALIZE_TOLERANCE` is applied to build `stdout` — see
    `_translation_side_properties`'s docstring for why (codecalc #286).
    """
    return {
        "type": "object",
        "required": ["ok", "stdout", "stdout_raw", "verdict", "stderr", "output_truncated"],
        "properties": {
            "ok": {"type": ["boolean", "null"]},
            "stdout": {"type": "string"},
            "stdout_raw": {"type": "string"},
            "verdict": {
                "type": ["string", "null"],
                "description": "null when nothing ran (e.g. an unknown language).",
            },
            "stderr": {"type": "string"},
            "output_truncated": {
                "type": "boolean",
                "description": "This run's output went over the cap, so only its first part exists.",
            },
            **{k: v for k, v in _error_properties().items() if k != "ok"},
        },
    }


def _optimization_evidence_properties() -> dict:
    """`_translation_evidence_properties`, as `verify_optimization` embeds it:
    the timed sizes are compared as inputs too (1.23.0)."""
    properties = _translation_evidence_properties()
    for key, text in {
        "matched": "Test inputs, and timed sizes, on which the two agreed.",
        "total": (
            "Test inputs plus the timed sizes that were compared. Can be more "
            "than the length of `cases`."
        ),
        "cases": (
            "The test inputs, then the timed sizes, whose `input` is the size "
            "and a newline. A size that matched has empty `stdout`, "
            "`stdout_raw` and `stderr` and a `reason` saying that the outputs "
            "are not shown. At most 20 matching and 5 other sizes are listed."
        ),
        "output_truncated": (
            "How many test inputs or timed sizes had output over the cap on "
            "either side. Any at all means passed is false."
        ),
    }.items():
        properties[key] = {**properties[key], "description": text}
    return properties


def _benchmark_score() -> dict:
    """One candidate curve of a `benchmark` result (`tools._fit_class`)."""
    return {
        "type": "object",
        "required": ["class", "relative_error", "c", "coefficient", "intercept"],
        "properties": {
            "class": {"type": "string"},
            "relative_error": {"type": "number"},
            "c": {"type": "number", "description": "The same number as `coefficient`."},
            "coefficient": {"type": "number"},
            "intercept": {"type": "number", "description": "Fitted startup time in ms."},
        },
    }


def _translation_side_properties() -> dict:
    """One side (`source` or `target`) of a `verify_translation` case.

    Read out of `translation.verify_translation`'s per-case dict — see the
    `cases.append({...})` block in codecalc/translation.py — not out of the
    full executor result each side derives from. `phase` is null whenever
    nothing ran (an unknown language never reaches a runtime, so it never
    sets `phase`), which is the same discriminator the five execution
    shapes already use.

    `stdout_raw` (new in 1.12.0) is exactly what this side wrote, before
    `translation.NORMALIZE_TOLERANCE` (`\\r\\n`/`\\r` folded to `\\n`,
    trailing per-line spaces/tabs, trailing blank lines) is applied to build
    `stdout`. Before this, `stdout` — the normalized string — was the ONLY
    evidence a caller could read: a match built on a normalization that
    erased a genuine difference (codecalc #286 — `str.splitlines()`, the old
    implementation, treated seven distinct separator characters as `\\n`)
    had nothing in the result a reader could use to notice. Both fields are
    always present, not only when they differ, so nobody has to guess
    whether normalization changed anything.

    `error`/`code`/`remedy`/`code_inferred` (`ok` excluded, as in
    `_comparison_row_properties`) are new in 1.26.0 and present only on a side
    that failed for a REQUEST-level reason: no runtime, an unknown language, a
    timeout. A program that ran and failed carries none of them, and nor does a
    missing runtime behind a shell script (`registry.SHELL_WRAPPED`), which only
    shows as the shell's exit code 127.
    """
    return {
        "type": "object",
        "required": ["ok", "phase", "stdout", "stdout_raw", "stderr"],
        "properties": {
            "ok": {"type": "boolean"},
            "phase": {
                "type": ["string", "null"],
                "description": (
                    "compile/run when this side actually reached a runtime; "
                    "null when nothing ran."
                ),
            },
            "stdout": {"type": "string"},
            "stdout_raw": {"type": "string"},
            "stderr": {"type": "string"},
            **{k: v for k, v in _error_properties().items() if k != "ok"},
        },
    }


#: The keys every `verify_translation` result carries, whether it is the
#: top-level tool result or the BARE dict `verify_optimization` embeds under
#: `verification` — see `_translation_evidence_properties` below for why the
#: two are not the same schema.
TRANSLATION_EVIDENCE_KEYS = (
    "ok", "passed", "reason", "matched", "mismatched", "inconclusive", "total", "cases",
    "output_truncated", "self_check", "masks_applied", "tolerance_applied",
    "proof", "proof_reasons", "generated_inputs", "canary", "failed_differently",
)


def _translation_evidence_properties() -> dict:
    """The evidence `translation.aggregate` + `translation.verify_translation`
    produce: pass/fail plus the full per-case trail. Shared by TWO shapes in
    this schema:

      * the top-level `verify_translation` TOOL result (`translation_verification`
        below), which also carries `grade`/`grade_basis`/`grade_rules_version`
        because the MCP tool boundary always grades it (server.py always calls
        `grades.grade_verify_translation`);
      * the `verification` field `verify_optimization` embeds — `optimization.py`
        calls `translation.verify_translation()` directly, the BARE function,
        never the graded/stamped tool wrapper, so that nested value carries
        none of the three grade keys and no `contract_version`. Measured:
        `server.verify_optimization(...)["verification"]` has exactly the
        keys in `TRANSLATION_EVIDENCE_KEYS`, never more.

    `ok` here means "the tool completed and produced a real answer", never
    the verdict — `aggregate` sets it True on a mismatch exactly the same as
    on a pass, matching `verify_optimization`'s own `{"ok": True, "accepted":
    False, ...}` early return. This one key is required on BOTH shapes,
    which is why it lives in this shared dict rather than being added only
    where the two diverge.

    One shape, two required-key sets — see `translation_verification` and
    `optimization_verification`'s own `required` lists below for where they
    diverge.
    """
    case = {
        "type": "object",
        "required": ["input", "outcome", "reason", "match", "source", "target"],
        "properties": {
            "input": {"type": "string"},
            "outcome": {
                "type": "string",
                "enum": ["match", "mismatch", "inconclusive"],
                "description": (
                    "See translation.classify_case. 'inconclusive' is NOT a "
                    "pass — it means neither side gave usable evidence."
                ),
            },
            "reason": {"type": "string"},
            "match": {
                "type": "boolean",
                "description": (
                    "True only when outcome == 'match'. Kept for callers that "
                    "predate the three-way outcome."
                ),
            },
            "source": _translation_side_properties(),
            "target": _translation_side_properties(),
        },
    }
    return {
        "ok": {
            "type": "boolean",
            "description": (
                "True whenever the tool completed and produced a real "
                "answer — set unconditionally by `aggregate`, including on "
                "a mismatch. NOT the verdict: read `passed` for that."
            ),
        },
        "passed": {
            "type": "boolean",
            "description": (
                "True only when there is REAL evidence for equivalence: no "
                "mismatch, and at least one case where both programs actually "
                "ran and agreed. An all-inconclusive run is false. So is one "
                "with evidence missing (a time or memory limit, output that was "
                "cut or is not UTF-8) on an input that `generate_inputs` did not add. "
                "Two programs that both fail after the same stdout do not make it "
                "false, even with different exit codes: see `failed_differently`."
            ),
        },
        "reason": {
            "type": ["string", "null"],
            "description": "null only when passed is true; a non-pass always names why.",
        },
        "matched": {"type": "integer", "minimum": 0},
        "mismatched": {"type": "integer", "minimum": 0},
        "inconclusive": {"type": "integer", "minimum": 0},
        "total": {"type": "integer", "minimum": 0},
        "cases": {"type": "array", "items": case},
        "output_truncated": {
            "type": "integer", "minimum": 0,
            "description": (
                "How many test inputs had output over the cap on either side. "
                "Any at all means passed is false. An input that `generate_inputs` "
                "added is not counted."
            ),
        },
        "self_check": {
            "type": "object",
            "description": (
                "New in 1.26.0. A check on the comparison itself: on every "
                "matched input, the source's output was changed in several places, "
                "one at a time and none that a mask covers, and the comparison had "
                "to notice every one. `passed` is null when no "
                "input matched. When it is false, the result's own `passed` is "
                "false too: a comparison that misses a change proves nothing."
            ),
            "required": ["passed", "detail"],
            "properties": {
                "passed": {"type": ["boolean", "null"]},
                "detail": {"type": "string"},
            },
        },
        "proof": {
            "type": "string", "enum": ["PROVEN", "PARTLY", "NOT"],
            "description": (
                "New in 1.26.0. How much was shown about standard output on the "
                "inputs that were run, which `cases` lists. Not about other inputs, "
                "files, stderr or later runs. PROVEN: at least 10 different inputs "
                "matched, with at least 2 different outputs among them and at least "
                "one input from the caller's `test_inputs`, none was "
                "inconclusive (but for generated ones that were set aside) and the self-check "
                "passed. PARTLY: nothing differed, but less was shown than that, "
                "a mask or a tolerance was used, or the canary was not caught. NOT: something differed, or "
                "nothing matched. Not a grade: `passed` and `grade` are as they "
                "were, and a PARTLY can be either."
            ),
        },
        "proof_reasons": {
            "type": "array", "items": {"type": "string"}, "minItems": 1,
            "description": "New in 1.26.0. Why `proof` says so, one sentence each. For people, not a branch target.",
        },
        "generated_inputs": {
            "description": (
                "New in 1.26.0. The inputs that `generate_inputs` added, null "
                "when it was not asked for. `set_aside` counts those on "
                "which both programs fail after the same stdout, or both succeed "
                "and print nothing (`no_output` counts these): they are inconclusive cases, but do not weigh on `passed`, "
                "nor on `proof` unless `failed_differently` lists them. "
                "`not_run` counts those there "
                "was no time for; with any, `proof` is not PROVEN. "
                "`other_exit_code` counts the inputs set aside on which the "
                "source program appears to have crashed and the port failed with another exit code."
            ),
            "anyOf": [{"type": "null"}, {
                "type": "object",
                "required": ["inputs", "set_aside", "not_run", "other_exit_code", "no_output"],
                "properties": {
                    "inputs": {"type": "array", "items": {"type": "string"}},
                    "set_aside": {"type": "integer", "minimum": 0},
                    "not_run": {"type": "integer", "minimum": 0},
                    "other_exit_code": {"type": "integer", "minimum": 0},
                    "no_output": {"type": "integer", "minimum": 0},
                },
            }],
        },
        "failed_differently": {
            "type": "array",
            "description": (
                "New in 1.26.0. How the two programs' exit codes (on an input the "
                "caller chose, also stderr) differ where both fail after the same "
                "stdout, one entry per difference. With any, `proof` is not PROVEN, "
                "but `passed` does not depend on it. A "
                "generated input on which the source program appears to have crashed is not listed."
            ),
            "items": {
                "type": "object",
                "required": ["difference", "count", "first_input"],
                "properties": {
                    "difference": {"type": "string"},
                    "count": {"type": "integer", "minimum": 1},
                    "first_input": {"type": "string"},
                },
            },
        },
        "canary": {
            "description": (
                "New in 1.26.0. Whether an input told `canary_code`, a port "
                "broken on purpose, from the source; null when none was given. "
                "`caught` is true only when the canary ran, finished and gave "
                "another answer, and null when it could not be compared or was "
                "invalid: `detail` then says how it failed."
            ),
            "anyOf": [{"type": "null"}, {
                "type": "object",
                "required": ["caught", "input", "detail"],
                "properties": {
                    "caught": {"type": ["boolean", "null"]},
                    "input": {"type": ["string", "null"]},
                    "detail": {"type": "string"},
                },
            }],
        },
        "masks_applied": {
            "type": "array", "items": {"type": "string"},
            "description": (
                "New in 1.26.0. The caller's regular expressions whose matches "
                "were not compared; empty for a strict comparison. `stdout` in a "
                "case then shows the text that was compared."
            ),
        },
        "tolerance_applied": {
            "description": (
                "New in 1.26.0. How far apart two floats were allowed to be, and "
                "the caller's reason; null for an exact comparison. A float is a "
                "number with a decimal point on both sides that "
                "stands alone: whole numbers, versions and addresses, and zero "
                "against minus zero, are compared exactly."
            ),
            "anyOf": [{"type": "null"}, {
                "type": "object",
                "required": ["rel", "abs", "why"],
                "properties": {"rel": {"type": "number"}, "abs": {"type": "number"},
                               "why": {"type": "string"}},
            }],
        },
    }


def _speedup_properties() -> dict:
    """`optimization._speedup`'s return: a measured ratio, or an honest
    refusal to report one. `per_size` and `reason` are mutually exclusive in
    practice (one or the other, never both — see `_speedup`'s two `return`
    statements) but neither is declared `required`, since a schema that
    demanded both would reject every real result.

    `n_after` (added in `1.7.0`): present only when the candidate's own n at
    this position differs from the baseline's `n` — `_align_sizes` leaves a
    position deliberately unaligned when the candidate exhausted its rescale
    budget without ever clearing the visibility floor there, rather than
    forcing the baseline to re-measure at an unvalidated size (see
    `optimization._align_sizes`'s docstring). Its absence means the two
    sides ran at the same n, which is still the common case.
    """
    return {
        "type": "object",
        "required": ["ratio", "measurable"],
        "properties": {
            "ratio": {
                "type": ["number", "null"],
                "description": "Median before/after ratio at sizes where both ran. null when not measurable.",
            },
            "measurable": {"type": "boolean"},
            "reason": {
                "type": "string",
                "description": "Present only when measurable is false.",
            },
            "per_size": {
                "type": "array",
                "description": "Present only when measurable is true.",
                "items": {
                    "type": "object",
                    "required": ["n", "before_ms", "after_ms", "ratio"],
                    "properties": {
                        "n": {"type": "integer", "minimum": 0},
                        "before_ms": {"type": "number"},
                        "after_ms": {"type": "number"},
                        "ratio": {"type": "number"},
                        "n_after": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "Present only when the candidate ran at a "
                                "different n than the baseline's n above — "
                                "an intentionally unaligned, disclosed "
                                "pairing, not a mislabelled row."
                            ),
                        },
                    },
                },
            },
        },
    }


def _inference_properties() -> dict:
    """`optimization._infer_speedup`'s return: the per-size one-sided
    Mann-Whitney U test `_accept_decision` requires EVERY counted size (<= 3
    of them) or a MAJORITY at a Bonferroni-corrected alpha (> 3) to reject
    before `accepted` can ever be true — see `optimization._fwer_correction`.
    Every key here is read straight off `_infer_speedup`'s own `return` and
    each `per_size` entry's `dict` literal —
    `size`/`n_before`/`n_after`/`u`/`p_value`/`rank_biserial`/`method`/`ratio`.

    `sizes_below_floor` (added in `1.6.0`): every size excluded from
    `per_size`/`sizes_total`/`sizes_rejecting` for ANY reason — never
    cleared `optimization._VISIBILITY_FLOOR_MS` within `_timed`'s per-size
    rescale budget, an unmeasurable baseline/candidate (the same floor
    `_speedup` already applies), too few comparable runs, or (as of the
    version documented alongside this comment) fewer runs a side than
    `stats.min_testable_n(alpha)` can ever reject with or a
    `normal_approximation`-method test on fewer than
    `optimization._NORMAL_APPROX_MIN_N` runs a side — rather than tested on a
    still-noisy sample or silently dropped. `before_ms`/`after_ms` are `null`
    when no duration was ever available for that size. `len(sizes) ==
    len(per_size) + len(sizes_below_floor)` always holds. Always present (an
    empty list when every size cleared every bar, which is the common case),
    same as `sizes_rejecting`/`sizes_total` always are.

    The exclusion rule itself is ASYMMETRIC as of `1.7.0`: a position is
    excluded only when the BASELINE side is unmeasurable or never clears the
    floor, regardless of the candidate — a floor-clearing baseline paired
    against a candidate too fast to register even after exhausting its own
    rescale budget is the most decisive result this tool can produce, not a
    measurement gap (an earlier, symmetric rule drove `sizes_total` to 0 for
    exactly that case; see `optimization._comparable_positions`'s
    docstring). `size_after` (`1.7.0`, per-entry, only in `per_size` — see
    below) discloses when such a position pairs the baseline's sample
    against the candidate's own, larger n rather than the same n on both
    sides.

    Closing a false accept CI reproduced live (identical before/after code
    measured `accepted=True`) added four things, all documented on
    `optimization.py`'s own constants/functions rather than repeated here:

      - `method` on every `per_size` row — `stats.mann_whitney_u`'s own
        `"exact"` / `"normal_approximation"`, previously computed and
        discarded.
      - `ratio` on every `per_size` row — that size's OWN before/after
        ratio; `sizes_rejecting` now also requires it to clear the caller's
        `min_speedup`, not just the p-value.
      - `effective_alpha` and `correction` (`"unanimity"` / `"bonferroni"` /
        `"n/a"` when `sizes_total` is 0) — the family-wise-error-controlled
        bar `sizes_rejecting` is actually compared against; `alpha` above
        stays the nominal, uncorrected level throughout.
      - a `reason` string on a `sizes_below_floor` entry excluded for one of
        the two NEW reasons above (too few runs to ever reject at `alpha`;
        a `normal_approximation` result below the reliable-observation
        floor) — absent on an entry excluded for an OLDER reason (the
        visibility floor, an unmeasurable side), so a `1.10.0` client
        comparing `sizes_below_floor` entries by their existing three keys
        still matches exactly the entries it always did.
    """
    return {
        "type": "object",
        "required": ["test", "alternative", "alpha", "effective_alpha",
                     "correction", "per_size", "sizes_rejecting",
                     "sizes_total", "sizes_below_floor", "decision_basis"],
        "properties": {
            "test": {"type": "string"},
            "alternative": {"type": "string"},
            "alpha": {"type": "number"},
            "effective_alpha": {
                "type": "number",
                "description": (
                    "The family-wise-error-controlled alpha a size's own "
                    "p_value is actually compared against for "
                    "sizes_rejecting — equal to `alpha` when `correction` "
                    "is 'unanimity' or 'n/a', and `alpha / sizes_total` "
                    "when it is 'bonferroni'. See "
                    "optimization._fwer_correction."
                ),
            },
            "correction": {
                "type": "string",
                "enum": ["unanimity", "bonferroni", "n/a"],
                "description": (
                    "Which family-wise-error rule sizes_rejecting was "
                    "computed under: 'unanimity' (sizes_total <= 3 — every "
                    "counted size must reject), 'bonferroni' (> 3 — a "
                    "majority must reject at effective_alpha = alpha / "
                    "sizes_total), or 'n/a' (sizes_total == 0, "
                    "accepted can never be true regardless)."
                ),
            },
            "per_size": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["size", "n_before", "n_after", "u",
                                 "p_value", "rank_biserial", "method", "ratio"],
                    "properties": {
                        "size": {"type": "integer", "minimum": 0},
                        "n_before": {"type": "integer", "minimum": 0},
                        "n_after": {"type": "integer", "minimum": 0},
                        "u": {"type": "number"},
                        "p_value": {"type": "number", "minimum": 0, "maximum": 1},
                        "rank_biserial": {"type": "number"},
                        "method": {
                            "type": "string",
                            "enum": ["exact", "normal_approximation"],
                            "description": (
                                "stats.mann_whitney_u's own method for this "
                                "size's test — previously computed and "
                                "discarded. 'normal_approximation' means a "
                                "tie was present somewhere in the combined "
                                "sample (see stats.py's module docstring); a "
                                "row with this method and fewer than "
                                "optimization._NORMAL_APPROX_MIN_N runs a "
                                "side is still here (not sizes_below_floor) "
                                "when the two samples' raw-run ranges do "
                                "NOT overlap — see "
                                "optimization._ranges_overlap — a decisive, "
                                "unambiguous comparison the tie does not "
                                "actually make untrustworthy."
                            ),
                        },
                        "ratio": {
                            "type": "number",
                            "description": (
                                "This size's OWN before_ms/after_ms ratio — "
                                "the same computation _speedup's per_size "
                                "uses. sizes_rejecting requires this to "
                                "clear the caller's min_speedup as well as "
                                "p_value < effective_alpha; a size can be "
                                "statistically significant on a trivial "
                                "difference, and that alone is not "
                                "'this size is the speedup the caller "
                                "asked for'."
                            ),
                        },
                        "size_after": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "Present only when the candidate's own n at "
                                "this position differs from the baseline's "
                                "`size` above — an intentionally unaligned, "
                                "disclosed pairing (see "
                                "optimization._align_sizes), not a "
                                "mislabelled row. NOT a sample count — "
                                "`n_before`/`n_after` above already mean "
                                "that."
                            ),
                        },
                    },
                },
            },
            "sizes_rejecting": {"type": "integer", "minimum": 0},
            "sizes_total": {"type": "integer", "minimum": 0},
            "sizes_below_floor": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["size", "before_ms", "after_ms"],
                    "properties": {
                        "size": {"type": "integer", "minimum": 0},
                        "reason": {
                            "type": "string",
                            "description": (
                                "Why this size was excluded — present only "
                                "for the two NEWEST exclusion reasons (too "
                                "few runs a side to ever reject at alpha; a "
                                "normal_approximation result below the "
                                "reliable-observation floor). Absent on an "
                                "entry excluded for an older reason (the "
                                "visibility floor, an unmeasurable side) — "
                                "additive, never required, so an entry a "
                                "prior client already matched by its three "
                                "original keys still matches."
                            ),
                        },
                        # `null` when no duration was ever recorded for this
                        # size (a before/after length mismatch) — every
                        # exclusion reason lands here, not just a visibility
                        # miss with real numbers on both sides.
                        "before_ms": {"type": ["number", "null"]},
                        "after_ms": {"type": ["number", "null"]},
                    },
                },
            },
            "decision_basis": {"type": "string"},
        },
    }


def _execution_envelope_properties() -> dict:
    """The property set `execution_envelope` and `execution_trace` (1.14.0)
    both carry — trace_execution stamps the SAME envelope `execute_code`
    does, plus its own trace fields, so the two defs share this rather than
    each hand-copying it and drifting the way `check_contract.py`'s own
    module docstring warns a hand-copied enum drifts.
    """
    return {
        "ok": {"type": "boolean"},
        "language": {"type": "string"},
        "phase": {"type": "string", "enum": list(PHASES)},
        "backend": {
            "type": "string", "enum": list(BACKENDS),
            "description": (
                "Which executor answered. 'python' is the pure-"
                "Python fallback and enforces strictly less; read "
                "`unenforced` for what it could not apply."
            ),
        },
        "platform": {"type": "string"},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "exit_code": {
            "type": ["integer", "null"],
            "description": (
                "null when the process never produced a real exit "
                "status at all — a timeout kill, or a runtime/"
                "compiler that never spawned. A real, non-null "
                "value when it spawned and was then killed "
                "ABNORMALLY, in whatever convention the OS "
                "itself uses — never this contract's own "
                "invention: on POSIX (Linux, macOS), NEGATIVE, "
                "the signal number (e.g. -11 for SIGSEGV on "
                "Linux glibc, but -5 for SIGTRAP on macOS/Apple "
                "silicon for the identical null-deref — the "
                "number is platform-specific, the SIGN is not), "
                "the same convention Python's own "
                "subprocess.Popen.returncode uses and the "
                "pure-Python fallback already returned; on "
                "Windows, POSITIVE, the raw NTSTATUS itself "
                "(e.g. 3221225477 / 0xC0000005 for "
                "STATUS_ACCESS_VIOLATION) — Windows has no "
                "signals, so an abnormal exit is just a large "
                "exit code. The native backend used to report "
                "null for a POSIX signal death, indistinguishable "
                "from a process that never ran at all; it now "
                "matches the fallback's own convention on each OS."
            ),
        },
        "timed_out": {"type": "boolean"},
        "verdict": {
            "type": "string", "enum": list(VERDICTS),
            "description": (
                "OK ran and exited 0 · TLE wall-clock kill · OLE "
                "output over cap · MLE memory ceiling · RTE nonzero "
                "exit or signal. MLE is native-only: the fallback "
                "cannot measure it and reports RTE instead of "
                "guessing."
            ),
        },
        "output_truncated": {
            "type": "boolean",
            "description": (
                "True when stdout and stderr TOGETHER exceeded the cap "
                "(`max_output_kb`, or the 64 KiB default when 0). The cap "
                "is combined, not per stream: each stream keeps up to half "
                "of it, and what one stream leaves unused goes to the other. "
                "A cut stream ends in a marker outside the cap: "
                "\"\\n…[truncated]\" from the Python backends, \"\\n...[truncated]\" "
                "from the Rust executor. Slice 1 "
                "(#120) exists because the Rust backend computed "
                "this, raised the OLE verdict from it, and did not "
                "emit it, while the fallback did."
            ),
        },
        "output_error": {
            "type": ["string", "null"],
            "description": (
                "Why output could not be read, when it could not. "
                "null is 'no problem'; a string here means the "
                "output is unreliable even if stdout looks fine."
            ),
        },
        "stdout_bytes": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": (
                "Bytes of stdout OBSERVED before the response cap "
                "was applied. When `output_truncated` is false this "
                "is exact and both backends agree. When it is true "
                "this is a LOWER BOUND on what the program would "
                "have produced, and the two backends can differ: "
                "the native executor lets it run on under a separate "
                "file-size ceiling, while the fallback runs it to exit or "
                "timeout. "
                "Measured on one 200 KiB writer at a 1 KiB cap: "
                "native 204800, fallback 204800 on this build. "
                "Useful for sizing a "
                "retry — raise `max_output_kb` above this — but not "
                "a promise about total output. null means not "
                "measured, never zero; a program that printed "
                "nothing reports 0."
            ),
        },
        "stderr_bytes": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": "As stdout_bytes, for stderr.",
        },
        "duration_ms": {"type": "integer", "minimum": 0},
        "compile_ms": {"type": "integer", "minimum": 0},
        "total_ms": {"type": "integer", "minimum": 0},
        "cpu_ms": {"type": "integer", "minimum": 0},
        "peak_memory_kb": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": (
                "Peak resident memory, or null when this host could "
                "not attribute it to this run. The pure-Python "
                "fallback always returns null and names the reason "
                "in `unenforced`: ru_maxrss is a high-water mark "
                "for the whole process. null is 'not measured', "
                "never 'measured as zero'."
            ),
        },
        "unenforced": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Bounds this host could not apply, named. An empty "
                "array is a claim that everything requested was "
                "enforced; a non-empty one is the sandbox telling "
                "you what it did not do."
            ),
        },
        "workdir": {"type": "string"},
        "dependencies": _dependencies_property(),
        "warnings": _warnings_property(),
        # `code`/`error`/`remedy`/`code_inferred` on an envelope
        # that DID reach a runtime, not just on the short
        # `rejected` shape below: a spawn failure (a missing
        # runtime/compiler) still carries `verdict` — the code
        # ran as far as it could — but a caller needs the same
        # `code`/`error` pair every OTHER failure gets. 1.9.0
        # is the first version either backend actually SETS
        # `error` here (see docs/contract/README.md); this
        # `properties` entry already declared it beforehand
        # because `_error_properties()` is shared with the
        # dead-worker session shape, so no schema property
        # changed shape at this bump — only what a real result
        # populates.
        **{k: v for k, v in _error_properties().items() if k != "ok"},
    }


def _execution_trace_only_properties() -> dict:
    """The properties `execution_trace` (1.14.0) adds ON TOP of the shared
    envelope set above — see `trace_execution`'s docstring (codecalc/
    server.py) for what each one means to a caller.
    """
    return {
        "events": {
            "type": "array",
            "description": (
                "Ordered trace events for USER-CODE frames only (library/"
                "stdlib frames are excluded by filename). Each item is "
                "`{step, line, event, func, locals}`; `event` is one of "
                "line/call/return/exception. `locals` carries only the "
                "names that CHANGED since the previous event in that same "
                "frame, each value a repr capped at ~200 chars. A `return` "
                "event also carries `return_value`; an `exception` event "
                "carries `exception_type`/`exception_message`. (1.18.0) An "
                "event whose own detail (most often `locals`) was too big "
                "to admit is still present as a bounded STUB — the real "
                "`step`/`line`/`event`/`func`, `locals: {}`, and "
                "`detail_dropped: true` — so it still counts toward "
                "`lines_executed`/`branches`; see `truncated_reason: "
                "\"event_detail_over_cap\"` below."
            ),
            "items": {
                "type": "object",
                "required": ["step", "line", "event", "func", "locals"],
                "properties": {
                    "step": {"type": "integer", "minimum": 1},
                    "line": {"type": "integer"},
                    "event": {"type": "string",
                              "enum": ["line", "call", "return", "exception"]},
                    "func": {"type": "string"},
                    "locals": {"type": "object"},
                    "return_value": {"type": "string"},
                    "exception_type": {"type": "string"},
                    "exception_message": {"type": "string"},
                    "detail_dropped": {
                        "type": "boolean",
                        "const": True,
                        "description": (
                            "(1.18.0) Present, and ALWAYS true, only on a "
                            "stub event — see `events`'s own description "
                            "above and `truncated_reason: \"event_detail_"
                            "over_cap\"`. Absent (never `false`) on every "
                            "ordinary event, the same convention "
                            "`truncated_reason` itself already follows. "
                            "`const: true` is deliberate, not a hedge: a "
                            "round-two cross-vendor review found the "
                            "earlier `{\"type\": \"boolean\"}` form let "
                            "`detail_dropped: false` validate even though "
                            "the parser never emits it — a strict client "
                            "reading `if \"detail_dropped\" in event` would "
                            "have silently mistreated a `false` the same as "
                            "a `true`. `const` closes that: only the "
                            "literal `true` (or omitting the key entirely) "
                            "is a conforming result."
                        ),
                    },
                },
                # An event carrying `detail_dropped` at all (the property's
                # own `const: true` already forbids `false`) must have an
                # EMPTY `locals` — the whole point of the marker is that the
                # detail was NOT admitted, so a client can never receive
                # both a dropped-detail flag and detail to read alongside
                # it. Expressed here, not only in prose, because a
                # round-two cross-vendor review asked for whatever
                # invariant this schema COULD express; `if`/`then` (2020-12)
                # says it exactly.
                "if": {"required": ["detail_dropped"]},
                "then": {"properties": {"locals": {"maxProperties": 0}}},
            },
        },
        "event_count": {
            "type": "integer", "minimum": 0,
            "description": "Total events actually recorded — `len(events)`.",
        },
        "steps_before_truncation": {
            "type": "integer", "minimum": 0,
            "description": (
                "Equal to `event_count` by construction: nothing is "
                "recorded after tracing stops. Named separately because a "
                "caller reasoning about a truncated trace wants the count "
                "of what stopped it, not a second lookup of `event_count`."
            ),
        },
        "truncated": {
            "type": "boolean",
            "description": (
                "True when `max_events` or the internal trace-size ceiling "
                "stopped RECORDING, or (1.18.0) when at least one event's "
                "own detail was over a per-event size cap and had to be "
                "admitted as a bounded stub instead — see `truncated_"
                "reason`. The program itself always ran to completion "
                "regardless of which of these fired; `stdout`/`exit_code`/"
                "`verdict` above are the real, complete ones either way. A "
                "hard kill (TLE/OLE/MLE) before any of them fires reports "
                "this false — see `verdict`/`timed_out`/`output_truncated` "
                "for that story instead; this field is scoped to this "
                "tool's own recording caps and no others."
            ),
        },
        "truncated_reason": {
            "type": "string",
            "enum": ["max_events", "max_trace_bytes", "trace_file_exceeded",
                     "event_detail_over_cap"],
            "description": (
                "Present only when `truncated` is true. `trace_file_"
                "exceeded` means the trace file on disk was bigger than the "
                "harness could legitimately have written — a possible sign "
                "the SANDBOXED program itself appended to it; see this "
                "shape's own trust-boundary note on `events_consistent`. "
                "(1.18.0) `event_detail_over_cap` means at least one "
                "otherwise-legitimate event's own detail (most often "
                "`locals`, on a function call with more than 200 changed "
                "locals) exceeded a per-event size cap; that event is still "
                "present in `events` as a bounded stub (`detail_dropped: "
                "true`), so `lines_executed`/`branches` still see the line "
                "it fired on — only its own detail, never the rest of the "
                "trace, was dropped."
            ),
        },
        "discarded_events": {
            "type": "integer", "minimum": 0,
            "description": (
                "Lines in the trace file this (unsandboxed) parser read but "
                "rejected outright — malformed JSON, an unrecognised or "
                "malformed shape, or a `step` that did not continue the "
                "expected monotonic sequence. (1.18.0) An event whose `step` "
                "continued the sequence but whose own detail was over a "
                "size cap is NOT counted here — it is accepted as a bounded "
                "stub instead (see `events`'s `detail_dropped` and "
                "`truncated_reason: \"event_detail_over_cap\"`), because "
                "the step sequence itself was never in doubt. Always 0 for "
                "a trace nothing has tampered with — including one that hit "
                "the over-cap case above — so a nonzero value here always "
                "means either outright junk in the sink or a displaced, "
                "genuine event (see `events_consistent`)."
            ),
        },
        "events_consistent": {
            "type": "boolean",
            "description": (
                "True only when the harness's own trailing `end` marker was "
                "found, its `emitted`/`step` counts match the number of "
                "`events` this parser accepted, nothing followed it in the "
                "file, AND (1.18.0) `discarded_events` is 0. The last "
                "condition closes a gap the first three cannot: a "
                "sandboxed program can pre-write a forged, step-matching "
                "event for a step the harness has not emitted yet, which "
                "this parser accepts; the harness's own later, GENUINE "
                "event for that same step number is then rejected as stale "
                "(a step mismatch), while the totals still balance because "
                "one accepted event swapped in for one discarded one. An "
                "honest harness never produces a discarded event on its "
                "own, so `discarded_events == 0` is what actually catches "
                "that displacement. The trace is produced BY the traced "
                "process, at the SAME privilege it runs with — this is a "
                "best-effort tamper/corruption signal, never a "
                "cryptographic guarantee; a run killed by TLE/OLE/MLE "
                "before the harness could write its own `end` line also "
                "reports this false, honestly, since nothing vouches for a "
                "partial trace's completeness either."
            ),
        },
        "branches": {
            "type": "object",
            "description": (
                "Source line number (as a string key) -> how many times "
                "that if/elif/while/for/try line executed. Derived from a "
                "static AST parse of the submitted `code`, so a source that "
                "failed to compile reports an empty object here — nothing "
                "ran, so nothing to count."
            ),
            "additionalProperties": {"type": "integer", "minimum": 0},
        },
        "lines_executed": {
            "type": "array", "items": {"type": "integer"},
            "description": "Sorted, unique line numbers a `line` event fired on.",
        },
        "lines_never_executed": {
            "type": "array", "items": {"type": "integer"},
            "description": (
                "Sorted line numbers among the program's statically-"
                "detected executable lines that never appear in "
                "`lines_executed` — the cheap 'which branch never ran' view."
            ),
        },
    }


#: One `branches[]` entry's own properties — `branch_reachability`'s result
#: (1.16.0). Read straight off `branch_reachability._record`'s own dict
#: literal, not designed independently of it.
_BRANCH_REACHABILITY_ENTRY_PROPERTIES: dict = {
    "line": {"type": "integer", "minimum": 1},
    "kind": {"type": "string", "enum": ["if", "elif", "else", "while", "for"]},
    "condition": {
        "type": "string",
        "description": (
            "Source text of the guard reaching this arm — the accumulated "
            "conjunction of every ancestor guard on the path, negated "
            "('not (...)') for an elif/else arm exactly the way Python's "
            "own control flow negates it."
        ),
    },
    "verdict": {
        "type": "string", "enum": ["reachable", "dead", "unknown"],
        "description": (
            "reachable: z3 found a satisfying input (always a real "
            "witness, whichever mechanism decided it). dead: PROVEN "
            "unreachable — z3 found no satisfying input across every case "
            "considered; for a for-loop body within the unroll cap, this "
            "means every concrete iteration was checked, never just one. "
            "unknown: the solver's own timeout expired, a construct on "
            "this one path could not be translated even though the "
            "upfront scan let it through (`_record_unknown`), THIS arm's "
            "guard was checked on only the first iteration of a while/"
            "above-cap-for loop and came back unsatisfiable (proof on one "
            "iteration is not proof for all of them), or the guard "
            "depends on a value a non-unrolled loop computed (tainted, "
            "never solved) — see `reason` and codecalc/"
            "branch_reachability.py's LOOPS section for which. Never a "
            "crash, and never `dead` for the last two loop-related cases: "
            "a false proof-of-absence is the one error class this shape "
            "promises not to produce."
        ),
    },
    "reason": {
        "type": "string",
        "enum": ["loop body analysed for the first iteration only",
                 "depends on a value computed by a loop"],
        "description": (
            "Present only on a `verdict: unknown` produced by the "
            "conservative (non-unrolled) loop path — see codecalc/"
            "branch_reachability.py's `_REASON_FIRST_ITERATION_ONLY`/"
            "`_REASON_TAINTED_BY_LOOP`. Absent for every other `unknown` "
            "(a solver timeout, or an untranslatable construct)."
        ),
    },
    "witness": {
        "type": "object",
        "description": (
            "Present only when verdict is reachable: one concrete input "
            "dict (parameter name -> value) that reaches this arm — shaped "
            "to pass straight to compare_edge_cases's `test_inputs`."
        ),
    },
    "boundary_inputs": {
        "type": "array",
        "description": (
            "One entry per `Compare` node in THIS arm's own guard (not its "
            "ancestors) that has a numeric side to bound — empty for a "
            "guard with none (a bare string-equality guard, for instance) "
            "and for an else arm (no guard of its own)."
        ),
        "items": {
            "type": "object",
            "required": ["guard", "operator", "min_input", "max_input", "equality_edge_input"],
            "properties": {
                "guard": {"type": "string"},
                "operator": {"type": "string", "enum": ["==", "!=", "<", "<=", ">", ">="]},
                "min_input": {
                    "type": ["object", "null"],
                    "description": (
                        "A full input dict at the MINIMUM value of the "
                        "compared expression that still satisfies this "
                        "arm's own full path condition (z3 Optimize — no "
                        "artificial box; an unbounded direction is detected "
                        "from the Optimize handle itself, see min_note). "
                        "null when no such value exists at all (always null "
                        "for a dead branch) OR the true minimum is unbounded."
                    ),
                },
                "min_note": {
                    "type": "string",
                    "description": (
                        "Present only when min_input is null BECAUSE the "
                        "expression is unbounded below under this arm's "
                        "path condition — absent for a plain unsatisfiable "
                        "or solver-timeout null, which say nothing more."
                    ),
                },
                "max_input": {
                    "type": ["object", "null"],
                    "description": "As min_input, at the MAXIMUM value.",
                },
                "max_note": {
                    "type": "string",
                    "description": "As min_note, for max_input (unbounded above).",
                },
                "equality_edge_input": {
                    "type": ["object", "null"],
                    "description": (
                        "A full input dict where the compared expression "
                        "equals the guard's own literal threshold, checked "
                        "against the guards ABOVE this one only — so the "
                        "edge can appear even when it sits just outside "
                        "this particular arm. null when the other side of "
                        "the comparison is not a literal, or no such input "
                        "exists."
                    ),
                },
            },
        },
    },
}


def _branch_reachability_properties() -> dict:
    """`branch_reachability`'s own result shape (1.16.0) — see
    `codecalc/branch_reachability.py`'s module docstring for the mechanism
    and `docs/design/2026-09-08-branch-reachability.md` for why the
    boundary/loop/refusal lines were drawn where they were.
    """
    return {
        "ok": {"const": True},
        "supported": {
            "type": "boolean",
            "description": (
                "False only when a construct on some path could not be "
                "translated despite passing the upfront scan (an "
                "unbound/undefined name is the one case that scan cannot "
                "catch, since name binding is a flow property) — the "
                "branch it broke is `verdict: unknown`, marked here rather "
                "than only buried in one entry. A plain solver timeout "
                "does NOT flip this; see `verdict`'s own description."
            ),
        },
        "inputs": {
            "type": "object",
            "description": "Resolved name -> 'int'/'bool'/'str' for every analyzed parameter.",
            "additionalProperties": {"type": "string", "enum": list(_TYPE_NAMES_FOR_SCHEMA)},
        },
        "branches": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["line", "kind", "condition", "verdict", "boundary_inputs"],
                "properties": _BRANCH_REACHABILITY_ENTRY_PROPERTIES,
            },
        },
        "dead_count": {"type": "integer", "minimum": 0},
        "reachable_count": {"type": "integer", "minimum": 0},
        "unknown_count": {"type": "integer", "minimum": 0},
        "truncated": {
            "type": "boolean",
            "description": "True when `max_branches` was reached before every branch in the source was discovered.",
        },
        "suggested_test_inputs": {
            "type": "array",
            "description": (
                "Every witness and every non-null boundary input, deduped, "
                "ordered by the line of the branch it came from — ready to "
                "pass as compare_edge_cases's `test_inputs`."
            ),
            "items": {"type": "object"},
        },
    }


#: Mirrors `branch_reachability._TYPE_NAMES` without importing that module
#: at schema-build time — the same reasoning `build_doctor_schema` states
#: for its own late imports, applied here to keep this module's own import
#: graph from growing a dependency on the tool module it is documenting.
_TYPE_NAMES_FOR_SCHEMA = ("int", "bool", "str")


def _plan_order_properties() -> dict:
    """`plan_order`'s own result shape (1.27.0). Every key is always there, null
    where it does not apply."""
    ids = {"type": "array", "items": {"type": "string"}}
    maybe_ids = {"type": ["array", "null"], "items": {"type": "string"}}
    return {
        "ok": {"const": True},
        "outcome": {
            "type": "string", "enum": ["ordered", "cyclic", "unknown"],
            "description": (
                "ordered: there is a schedule. cyclic: the dependencies allow none, "
                "see `cycle`. unknown: the solver ran out of time, see `reason`. Not "
                "called `verdict`: that key says how a run ended, and nothing ran here."
            ),
        },
        "order": {**maybe_ids, "description": (
            "Every step after all it depends on: `waves`, one after the other.")},
        "waves": {
            "type": ["array", "null"], "items": ids,
            "description": (
                "Steps in one wave can run at the same time. Of all schedules with the "
                "fewest waves, the one that puts the first step of the input as early as "
                "possible, then the second, and so on. Within a wave: input order."
            ),
        },
        "wave_count": {"type": ["integer", "null"], "minimum": 1},
        "wave_count_proven_minimal": {
            "type": "boolean",
            "description": (
                "Whether it is proven that no schedule has fewer waves, given these "
                "dependencies, exclusions and capacity. True exactly when `outcome` is "
                "ordered: a schedule that is not proven minimal is never returned."
            ),
        },
        "proven_by": {
            "type": ["string", "null"], "enum": ["graph", "solver", None],
            "description": (
                "What rules out fewer waves. graph: counting, by the longest chain, the "
                "capacity or a group of steps that must all be apart. solver: z3 "
                "found that one wave fewer is impossible."
            ),
        },
        "cycle": {**maybe_ids, "description": (
            "Only when cyclic: each step has to come before the next, and the first is "
            "repeated at the end. There can be other cycles.")},
        "critical_path": {
            "type": ["object", "null"],
            "required": ["steps", "total_cost"],
            "properties": {"steps": ids, "total_cost": {"type": "number", "minimum": 0}},
            "description": (
                "The chain of dependencies with the highest total cost. Null unless every "
                "step has a cost. Leaves out exclusions and capacity, which can make the "
                "plan take longer."
            ),
        },
        "slack": {
            "type": ["object", "null"],
            "additionalProperties": {"type": "number", "minimum": 0},
            "description": (
                "For each step, how much later it could start without making the critical "
                "path longer. Null when `critical_path` is."
            ),
        },
        "reason": {"type": ["string", "null"],
                   "description": "Only when unknown. For people, not a branch target."},
    }


def build_schema(dialect: str | None = None, schema_id: str | None = None) -> dict:
    """The published schema, as a dict. Single source of truth.

    `dialect` and `schema_id` are injected by `scripts/check_contract.py` rather
    than defaulted here — see the note above on why no URL literal lives in this
    package. Called with neither, the result is the same document without its
    two identifier keys, which is still a valid 2020-12 output schema.

    `additionalProperties` is left open deliberately. Forward compatibility is
    the reason: adding a field has to be a MINOR change, and a closed schema
    would make every addition breaking for any client that validates strictly.
    The rule that pairs with it — clients MUST ignore fields they do not know —
    is stated in the docs and in the descriptions below.
    """
    identifiers = {}
    if dialect:
        identifiers["$schema"] = dialect
    if schema_id:
        identifiers["$id"] = schema_id
    return {
        **identifiers,
        "title": "codecalc execution result",
        "description": (
            f"The result contract for codecalc's execution tools, version "
            f"{CONTRACT_VERSION}. Generated from codecalc/contract.py by "
            f"scripts/check_contract.py — edit the module, not this file."
        ),
        "type": "object",
        "required": ["ok", "contract_version"],
        "properties": {
            "contract_version": {
                "type": "string",
                "pattern": r"^\d+\.\d+\.\d+$",
                "description": (
                    "Semver of this contract, as served. MAJOR is the only "
                    "component that may break a reader."
                ),
            },
            "ok": {
                "type": "boolean",
                "description": (
                    "True only when the code ran and exited 0. A program that "
                    "runs correctly and exits non-zero is ok=false with "
                    "exit_code set and verdict=RTE — measured: exit(3) returns "
                    "ok=false, exit_code=3, verdict=RTE. So `ok` does NOT "
                    "separate 'codecalc worked' from 'your program worked'; "
                    "read `verdict` and `exit_code` for that, and `code` to "
                    "tell a rejected request from a failed run."
                ),
            },
        },
        # SIX execution shapes, discriminated so that exactly one branch can
        # match:
        #
        #   envelope       verdict present, backend in (rust, python), NO `events`
        #   execution_trace  verdict present, backend in (rust, python), `events` present
        #   session        backend == "session-worker"
        #   compact        verdict present, NO backend key
        #   rejected       no verdict at all, carries `error`
        #   run_lifecycle  a run_id, a state, and NO verdict/error/backend
        #
        # `execution_trace` (1.14.0) is `trace_execution`'s own shape: the
        # identical envelope `execute_code` returns, plus a per-line event
        # trace and a static branch/line-coverage report. It would otherwise
        # double-match `envelope` (this schema's own `additionalProperties`
        # is left open, so an envelope-shaped def does not by itself reject
        # a result carrying EXTRA keys) — closed by adding `not: {required:
        # [events]}` to `envelope`'s own def, the same technique `compact`/
        # `rejected` already use against `backend`/`verdict`.
        #
        # The first version of this schema had two branches and asserted that
        # `executor.execute` was the single choke point for every execution
        # result. Cross-vendor review disproved it in three places at once:
        # `compact_result` rebuilds a four-key result, the native streaming path
        # returns raw executor JSON, and sessions bypass the function entirely.
        # All three produced results that NEITHER branch accepted — a published
        # document that the product fails, which is worse than no document.
        #
        # A second cross-vendor review (F2) found the same defect one surface
        # over: run_submit / run_inspect-while-active / run_cancel return
        # responses stamped `contract_version` that matched none of the four —
        # ok=true with a run_id, no verdict, no backend, no error. `run_lifecycle`
        # is that fifth shape. It is discriminated AWAY from a TERMINAL
        # run_inspect (which returns a full envelope, or a rejected-shaped
        # failure, plus run_* extras) by forbidding verdict/error/backend: a
        # terminal success carries `verdict`, a terminal failure carries `error`,
        # so neither collides with this branch and `oneOf`'s exactly-one rule
        # holds.
        #
        # THREE VERIFICATION shapes, added in 1.5.0:
        #
        #   translation_verification   `passed` present
        #   optimization_verification  `accepted` present
        #   edge_case_comparison       `divergence_count` present
        #
        # Before this version, `verify_translation` and `verify_optimization`
        # were stamped `contract_version` the same as every other tool (see
        # `codecalc/server.py`'s `_coded` wrapper, applied to all 53 tools) but
        # matched NONE of the five execution shapes above — the same defect
        # `run_lifecycle` closed for the background-run tools, found here by
        # re-reading docs/contract/README.md's own caveat that these results
        # were "additive, and undocumented". `translation.aggregate()` also
        # had a real omission behind that gap, not just a shape to document
        # around: it never set `ok` at all, which review caught as
        # inconsistent with `verify_optimization`'s own `{"ok": True,
        # "accepted": False, ...}` early return — `ok` means "the tool
        # completed and produced a real answer", never the verdict, so a
        # mismatch is `ok=True` exactly like a pass. Fixed at the source
        # (`aggregate` now always sets it), so `translation_verification`
        # requires `ok` the same as every other branch here.
        #
        # `compare_edge_cases` has the same gap and closes it the same way:
        # its `ok: false` refusal ("provide at least one snippet") already
        # matches `rejected` (ok + error, no verdict) and needed no new
        # branch; only its `ok: true` success shape — `divergence_count`,
        # `divergences`, `results` — was unmodeled, which `edge_case_comparison`
        # now covers.
        #
        # ONE MORE, added in 1.10.0: `comparison_rows` for `compare_execution`.
        # It had the identical gap `edge_case_comparison` closed above — an
        # `ok: true` success shape (`count`, `succeeded`, `results`,
        # `fastest`, `fastest_note`, `discrepancies`) that matched no branch
        # here, found the same way: `compare_execution`'s per-language ROWS
        # never carried `error`/`code`/`remedy` at all (see
        # `errors.stamp_row`), so fixing that meant giving the shape those
        # rows live in a schema to be checked against, rather than adding a
        # field to a document that never covered the result in the first
        # place. Its own refusal shape does not exist — `compare_execution`
        # has none; an empty `snippets` dict just returns an empty table
        # (`count: 0`), still `comparison_rows`, not `rejected`.
        #
        # None of the four collides with the five execution shapes or with
        # each other: none of them ever carries `verdict`, `backend`, or
        # `run_id`/`state`; `accepted`, `divergence_count`, and `count`
        # together with `results` (a compare_execution row array, never a
        # dependency array — see `_comparison_row_properties`) appear on no
        # other shape in this document. A `verify_optimization` measurement
        # failure — baseline or candidate — is `{ok: false, error: ...,
        # code: ...}` with no `accepted` key, so it matches `rejected` rather
        # than `optimization_verification`, exactly like `compare_edge_cases`'s
        # own refusal.
        # ONE MORE, added in 1.15.0: `session_snapshot_result`, for
        # `session_snapshot`. It is not an execution result at all — no
        # `verdict`, no `backend`, no `run_id`/`state` — the same "unmodeled
        # success shape" gap `comparison_rows`/`edge_case_comparison` closed
        # above, found the same way: every tool's result is stamped
        # `contract_version` (server.py's `_coded` wrapper covers all 53),
        # but nothing published what a SUCCESSFUL `session_snapshot` call
        # returns. Discriminated by `action` (`"save"|"restore"|"list"|
        # "delete"`), a property no other branch here declares at all, so it
        # cannot collide with any of the eight above; a FAILING call (`ok:
        # false`) matches `rejected` instead, same as every other tool.
        #
        # ONE MORE, added in 1.26.0: `benchmark_result`, the same unmodeled
        # success shape again. Discriminated by `estimate_basis`, which no
        # other branch declares.
        #
        # ONE MORE, added in 1.27.0: `plan_order`, discriminated by `outcome`.
        "oneOf": [
            {"$ref": "#/$defs/execution_envelope"},
            {"$ref": "#/$defs/execution_trace"},
            {"$ref": "#/$defs/session_result"},
            {"$ref": "#/$defs/compact_result"},
            {"$ref": "#/$defs/rejected"},
            {"$ref": "#/$defs/run_lifecycle"},
            {"$ref": "#/$defs/translation_verification"},
            {"$ref": "#/$defs/optimization_verification"},
            {"$ref": "#/$defs/edge_case_comparison"},
            {"$ref": "#/$defs/comparison_rows"},
            {"$ref": "#/$defs/session_snapshot_result"},
            {"$ref": "#/$defs/branch_reachability"},
            {"$ref": "#/$defs/benchmark_result"},
            {"$ref": "#/$defs/plan_order"},
        ],
        "$defs": {
            "execution_envelope": {
                "title": "a request that reached a runtime",
                "description": (
                    "Returned when the code was handed to a language runtime, "
                    "whether or not it then succeeded. Both backends return "
                    "every key listed here; scripts/check_parity.py runs both "
                    "and diffs the key sets."
                ),
                "type": "object",
                "required": list(ENVELOPE_KEYS),
                # `trace_execution` (1.14.0) stamps this SAME envelope plus an
                # `events` array — additive, but additive is exactly what
                # would otherwise make BOTH this branch and `execution_trace`
                # validate at once (this def's `additionalProperties` is left
                # open, per this file's own module docstring), which fails
                # `oneOf`'s exactly-one rule rather than merely under-
                # documenting the result. `events` appears on no other shape
                # in this document, so excluding it here is what keeps a
                # trace result matching `execution_trace` ALONE — the same
                # `not: {required: [...]}` technique `compact_result` and
                # `rejected` already use against `backend`/`verdict`.
                "not": {"required": ["events"]},
                "properties": _execution_envelope_properties(),
            },
            "execution_trace": {
                "title": "a trace_execution result",
                "description": (
                    "trace_execution's own shape (1.14.0): the identical "
                    "execution_envelope execute_code returns for the SAME "
                    "python3 program, plus a per-line event trace and a "
                    "static branch/line-coverage report. Discriminated from "
                    "`execution_envelope` by `events` — required here, "
                    "excluded there (see that def's own `not` clause)."
                ),
                "type": "object",
                "required": [*ENVELOPE_KEYS, "events", "event_count",
                             "steps_before_truncation", "truncated",
                             "discarded_events", "events_consistent",
                             "branches", "lines_executed", "lines_never_executed"],
                "properties": {
                    **_execution_envelope_properties(),
                    **_execution_trace_only_properties(),
                },
            },
            "session_result": {
                "title": "a result from a warm session worker",
                "description": (
                    "`execute_code(session_id=...)` runs in a persistent worker "
                    "rather than a fresh sandbox, so the fields a fresh run "
                    "reports about ITS environment — language, platform, "
                    "workdir, per-run timings — do not apply and are absent "
                    "rather than faked. `unenforced` is still required and is "
                    "the field that matters most here: a worker cannot apply "
                    "several ceilings a fresh sandbox can, and it says so."
                ),
                # `stdout`/`stderr`/`exit_code`/`output_truncated`/`session` are
                # NOT required, because a session call whose worker DIED never
                # ran the code and has none of them: it returns verdict RTE,
                # backend session-worker, `error`, a worker_failure code and the
                # disclosure list, and nothing else.
                #
                # Found by CI, on a runner where the worker could not start,
                # after both a local suite and a cross-vendor review had passed.
                # Neither reached it because both ran where sessions work. What
                # `unenforced` and `verdict` being required buys is that a
                # session result still cannot omit its disclosures.
                "type": "object",
                "required": ["ok", "verdict", "backend", "unenforced"],
                "properties": {
                    "ok": {"type": "boolean"},
                    "backend": {"const": SESSION_BACKEND},
                    # A boolean flag meaning "this ran in a session", NOT the
                    # session id. Written as a string first, from the field's
                    # name rather than from its value; the validator caught it.
                    "session": {"type": "boolean"},
                    "confined": {"type": "boolean"},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "stdout": {"type": "string"},
                    "stderr": {"type": "string"},
                    "exit_code": {"type": ["integer", "null"]},
                    "output_truncated": {"type": "boolean"},
                    "unenforced": {"type": "array", "items": {"type": "string"}},
                    "dependencies": _dependencies_property(),
                    "warnings": _warnings_property(),
                    **{k: v for k, v in _error_properties().items() if k != "ok"},
                },
            },
            "compact_result": {
                "title": "a deliberately small result",
                "description": (
                    "What `execute_code(compact=True)` returns. Diagnostics a "
                    "caller can live without are dropped to save tokens; "
                    "`unenforced`, `output_error` and (new — see below) "
                    "`code`/`error`/`remedy`/`code_inferred` are NOT "
                    "droppable and appear whenever they say anything, which "
                    "is the whole difference between this and the version of "
                    "compact mode that was a defect (#117). No `backend` "
                    "key, which is what distinguishes this branch from the "
                    "full envelope.\n\n"
                    "`code`/`error`/`remedy`/`code_inferred` are the ENTIRE "
                    "content of a \"rejected before execution\" failure "
                    "(validation, permission_denied, ...) — that shape has "
                    "no `verdict`/`stdout`/`exit_code` to fall back on, so "
                    "compact mode dropping all four used to leave such a "
                    "failure with nothing to say at all: `execute_code"
                    "(\"nosuchlang\", ..., compact=True)` came back `code: "
                    "\"internal\"` where `compact=False` on the identical "
                    "call correctly gave `validation`, because `errors."
                    "ensure_code` ran AFTER compaction had already dropped "
                    "the `error` text it needed to classify from. `errors."
                    "ensure_code` now runs BEFORE compaction instead (see "
                    "`server.compact_result`'s own docstring).\n\n"
                    "`stderr` (#323) is the same shape of gap for an "
                    "EXECUTED-and-failed result: present whenever `ok` is "
                    "false, `exit_code` is a nonzero integer, or `verdict` "
                    "is not `OK`, and absent on a clean run. Before this "
                    "fix `stderr` was dropped unconditionally, so "
                    "`execute_code(compact=True)` on a program that wrote "
                    "its own failure reason to stderr and exited nonzero "
                    "reported `ok: false` with nothing that said why."
                ),
                "type": "object",
                "required": ["ok", "verdict", "stdout", "exit_code"],
                "not": {"required": ["backend"]},
                "properties": {
                    "ok": {"type": "boolean"},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "stdout": {"type": "string"},
                    "stderr": {"type": "string"},
                    "exit_code": {"type": ["integer", "null"]},
                    "unenforced": {"type": "array", "items": {"type": "string"}},
                    "output_error": {"type": ["string", "null"]},
                    "dependencies": _dependencies_property(),
                    "warnings": _warnings_property(),
                    **{k: v for k, v in _error_properties().items() if k != "ok"},
                },
            },
            "run_lifecycle": {
                "title": "a background-run lifecycle response",
                "description": (
                    "Returned by run_submit, by run_inspect WHILE the run is "
                    "still active (state running/cancelling), and by run_cancel. "
                    "It names the run — `run_id` and `state` — but nothing ran "
                    "yet through it, so there is no `verdict`, no `backend`, and "
                    "no `error`. A TERMINAL run_inspect does not use this shape: "
                    "it returns the full execution envelope (or, on a failed "
                    "run, the rejected error shape) merged with the same run_* "
                    "extras. Forbidding verdict/error/backend here is what keeps "
                    "this branch from colliding with those, so exactly one "
                    "oneOf branch matches any stamped run response."
                ),
                "type": "object",
                "required": ["ok", "run_id", "state"],
                "not": {"anyOf": [
                    {"required": ["verdict"]},
                    {"required": ["error"]},
                    {"required": ["backend"]},
                ]},
                "properties": {
                    "ok": {"type": "boolean"},
                    "run_id": {"type": "string"},
                    "provider_id": {"type": "string"},
                    "started_at": {"type": "number"},
                    "deadline": {"type": "number"},
                    "state": {
                        "type": "string",
                        "description": (
                            "The run's lifecycle state — running/cancelling "
                            "before it settles, or a terminal state reported by "
                            "run_cancel on an already-finished run. Left as a "
                            "free string rather than a closed enum: the states "
                            "are owned by run_supervisor, and pinning them here "
                            "would be a second declaration that could drift."
                        ),
                    },
                    "cleaned": {"type": "boolean"},
                    "cancelled": {"type": "boolean"},
                },
            },
            "rejected": {
                "title": "a request rejected before execution",
                "description": (
                    "Returned when nothing ran — an unknown language, a "
                    "malformed request, an executor that could not start. "
                    "Measured: executor.execute('nosuchlang', 'x') returns "
                    "exactly ok/error/backend. There is no verdict because "
                    "there was no run to classify."
                ),
                "type": "object",
                "required": ["ok", "error"],
                "properties": _error_properties(),
                "not": {"required": ["verdict"]},
            },
            "translation_verification": {
                "title": "a verify_translation result",
                "description": (
                    "The `verify_translation` tool's result: did a source "
                    "program and a claimed port agree, across every test "
                    "input, with real evidence either way (see "
                    "translation.classify_case/aggregate). `grade`/"
                    "`grade_basis`/`grade_rules_version` are always present — "
                    "server.py grades every call, pass or not — from "
                    "codecalc.grades, itself a closed, versioned vocabulary. "
                    "`ok` is always true here — it means the tool completed "
                    "and produced a real answer, never the verdict; read "
                    "`passed` for that."
                ),
                "type": "object",
                "required": [*TRANSLATION_EVIDENCE_KEYS,
                             "grade", "grade_basis", "grade_rules_version"],
                "properties": {
                    **_translation_evidence_properties(),
                    "grade": {"type": "string", "enum": sorted(grades.GRADES)},
                    "grade_basis": {"type": "string"},
                    "grade_rules_version": {"type": "string"},
                },
            },
            "optimization_verification": {
                "title": "a verify_optimization result",
                "description": (
                    "The `verify_optimization` tool's result: is `candidate` a "
                    "genuine optimisation of `original` — same outputs "
                    "(`verification`, the embedded correctness check) AND "
                    "measurably, significantly faster (`speedup`/`inference`). "
                    "`speedup`/`inference`/`min_speedup`/`language`/`detail` "
                    "are each present only on SOME of the tool's returns — "
                    "see optimization.verify_optimization's own `return` "
                    "statements — so none of them is required here; `ok`, "
                    "`accepted`, `reason` and the embedded `verification` are "
                    "the ones every success path carries. A MEASUREMENT "
                    "failure (baseline or candidate timing failed, e.g. a "
                    "timeout) is `{ok: false, error: ..., code: ...}` with no "
                    "`accepted` key at all — that shape already matches "
                    "`rejected` above and is deliberately NOT modeled here, "
                    "so the two branches cannot both match the same result."
                ),
                "type": "object",
                "required": ["ok", "accepted", "reason", "verification",
                             "grade", "grade_basis", "grade_rules_version"],
                "properties": {
                    "ok": {"type": "boolean"},
                    "accepted": {"type": "boolean"},
                    "reason": {"type": "string"},
                    "detail": {
                        "type": "string",
                        "description": (
                            "Present only when accepted is false because the "
                            "correctness gate failed, on the test inputs (speed "
                            "was then never measured) or on the output at the "
                            "timed sizes: a faster wrong answer is not an "
                            "optimisation. `reason` names the sizes."
                        ),
                    },
                    "verification": {
                        "type": "object",
                        "description": (
                            "The embedded correctness check — verify_translation's "
                            "BARE return value, called directly rather than "
                            "through the graded MCP tool. No grade, no "
                            "contract_version: those are attached only at the "
                            "MCP tool boundary, which this internal call never "
                            "crosses."
                        ),
                        "required": list(TRANSLATION_EVIDENCE_KEYS),
                        "properties": _optimization_evidence_properties(),
                    },
                    "outputs_compared": {
                        "type": "object",
                        "description": (
                            "Present once speed was measured: how far the two "
                            "programs' outputs were compared. `up_to` is the "
                            "largest timed size where they matched, null when "
                            "none did. `not_compared` lists the first of the "
                            "other sizes the candidate ran at, and "
                            "`not_compared_count` counts them all: a very fast "
                            "candidate is tried at larger sizes than the "
                            "original, and nothing is known about its output "
                            "there."
                        ),
                        "required": ["up_to", "not_compared", "not_compared_count"],
                        "properties": {
                            "up_to": {"type": ["integer", "null"]},
                            "not_compared": {"type": "array", "items": {"type": "integer"}},
                            "not_compared_count": {"type": "integer", "minimum": 0},
                        },
                    },
                    "speedup": _speedup_properties(),
                    "inference": _inference_properties(),
                    "min_speedup": {"type": "number"},
                    "language": {"type": "string"},
                    "grade": {"type": "string", "enum": sorted(grades.GRADES)},
                    "grade_basis": {"type": "string"},
                    "grade_rules_version": {"type": "string"},
                },
            },
            "edge_case_comparison": {
                "title": "a compare_edge_cases result",
                "description": (
                    "The `compare_edge_cases` tool's SUCCESS result: the same "
                    "logic run in N languages on edge-case inputs, with a "
                    "per-input matrix (`results`) and the subset that "
                    "diverged (`divergences`). Its own refusal — "
                    "`{ok: false, error: 'provide at least one ... snippet'}` "
                    "— already matches `rejected` above (ok + error, no "
                    "verdict) and is not modeled here; only the ok=true shape "
                    "needed a branch."
                ),
                "type": "object",
                "required": ["ok", "inputs", "languages", "divergence_count",
                             "results", "divergences", "output_truncated",
                             "inconclusive_inputs"],
                "properties": {
                    "ok": {"type": "boolean"},
                    "inputs": {"type": "array", "items": {"type": "string"}},
                    "languages": {"type": "array", "items": {"type": "string"}},
                    "divergence_count": {"type": "integer", "minimum": 0},
                    "output_truncated": {
                        "type": "integer", "minimum": 0,
                        "description": "How many inputs had at least one run's output over the cap.",
                    },
                    "inconclusive_inputs": {
                        "type": "array", "items": {"type": "string"},
                        "description": (
                            "The inputs, in full, that were not fully compared. Their absence "
                            "from divergences is not agreement."
                        ),
                    },
                    "results": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["input", "runs"],
                            "properties": {
                                "input": {"type": "string"},
                                "runs": {
                                    "type": "object",
                                    "description": "language -> that language's run, keyed by the `snippets` dict's own keys.",
                                    "additionalProperties": _edge_case_run_properties(),
                                },
                            },
                        },
                    },
                    "divergences": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["input", "languages", "kind", "runs"],
                            "properties": {
                                "input": {"type": "string"},
                                "languages": {"type": "array", "items": {"type": "string"}},
                                "differs_at": {
                                    "type": "integer", "minimum": 0,
                                    "description": (
                                        "Present when outputs that look the same in their "
                                        "shown part differ later: the character offset "
                                        "where they first do."
                                    ),
                                },
                                "excerpts": {
                                    "type": "object",
                                    "description": "Present with differs_at: language -> its output from there.",
                                    "additionalProperties": {"type": "string"},
                                },
                                "kind": {
                                    "type": "string", "enum": ["content", "order", "undetermined"],
                                    "description": (
                                        "content: the output (or ok-status) "
                                        "itself differs · order: same lines, "
                                        "same ok-status, different order · "
                                        "undetermined: certainly different, but "
                                        "output was cut and which of the two "
                                        "cannot be told."
                                    ),
                                },
                                "runs": {
                                    "type": "object",
                                    "description": "same shape as results[].runs, restricted to the diverging languages.",
                                },
                            },
                        },
                    },
                },
            },
            "benchmark_result": {
                "title": "a benchmark result",
                "description": (
                    "The `benchmark` tool's SUCCESS result: one program timed "
                    "at growing sizes, and the growth class that fits. A "
                    "refusal, or a run that failed or timed out, is `rejected` "
                    "above; a failed measurement also carries `runs` (the "
                    "sizes finished before it) and `detail` (the failing run)."
                ),
                "type": "object",
                "required": ["ok", "language", "method", "estimate",
                             "estimate_basis", "auto_scaled", "candidate_scores",
                             "doubling_ratios", "runs", "outputs_differ", "output_truncated"],
                "properties": {
                    "ok": {"const": True},
                    "language": {"type": "string"},
                    "method": {"const": "empirical"},
                    "estimate": {
                        "type": "string",
                        "description": "A growth class such as 'O(n)', or 'inconclusive (...)' with the reason.",
                    },
                    "estimate_basis": {
                        "type": "string",
                        "enum": ["noise-floor", "curve-fit", "ratio-median", "inconclusive"],
                        "description": "Which rule decided `estimate`.",
                    },
                    "auto_scaled": {
                        "type": "boolean",
                        "description": "True when the requested sizes ran too fast to time and larger ones were used.",
                    },
                    "best_score": {
                        "description": "The best of `candidate_scores` that needs no start-up time below zero, or the best if none does. Absent when `estimate_basis` is 'noise-floor'.",
                        "anyOf": [_benchmark_score(), {"type": "null"}],
                    },
                    "candidate_scores": {
                        "type": "array",
                        "description": "Every candidate curve, best fit first. Empty for 'noise-floor'.",
                        "items": _benchmark_score(),
                    },
                    "doubling_ratios": {"type": "array", "items": {"type": "number"}},
                    "ratio_confidence": {
                        "type": "string",
                        "description": "How far the median of `doubling_ratios` can be trusted. Absent for 'noise-floor'.",
                    },
                    "baseline_ms": {
                        "type": "number",
                        "description": "The fastest size's time, taken off before the ratios. Absent for 'noise-floor'.",
                    },
                    "outputs_differ": {
                        "type": ["boolean", "null"],
                        "description": (
                            "True when the repeats of any size printed different output, so the "
                            "program does not do the same work each time. Null when none is seen "
                            "to, but a cut output leaves it open."
                        ),
                    },
                    "output_truncated": {
                        "type": "integer", "minimum": 0,
                        "description": "At how many sizes output was cut at the output cap.",
                    },
                    "runs": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["n", "ok", "duration_ms", "all_runs_ms",
                                         "stdout", "stderr", "outputs_differ", "output_truncated"],
                            "properties": {
                                "n": {"type": "integer"},
                                "ok": {"type": "boolean"},
                                "duration_ms": {
                                    "type": ["number", "null"],
                                    "description": "The fastest of `all_runs_ms`.",
                                },
                                "all_runs_ms": {"type": "array", "items": {"type": "number"}},
                                "stdout": {
                                    "type": "string",
                                    "description": "The first 200 characters of the last run's output.",
                                },
                                "outputs_differ": {
                                    "type": ["boolean", "null"],
                                    "description": (
                                        "Did the repeats at this size print different output? Null "
                                        "when they agree in what was kept of a cut output."
                                    ),
                                },
                                "output_truncated": {
                                    "type": "boolean",
                                    "description": "Was the output of any repeat cut at the output cap?",
                                },
                                "stderr": {"type": "string"},
                            },
                        },
                    },
                },
            },
            "comparison_rows": {
                "title": "a compare_execution result",
                "description": (
                    "The `compare_execution` tool's result: the same code run "
                    "in N languages side by side (`results`), the fastest "
                    "language that actually succeeded (`fastest`), and any "
                    "cross-language discrepancies noticed along the way "
                    "(`discrepancies` — e.g. one language produced output "
                    "while a sibling silently produced none). `compare_"
                    "execution` has no refusal shape of its own the way "
                    "`compare_edge_cases` does: an empty `snippets` dict "
                    "still returns this shape, with `count: 0`.\n\n"
                    "`ok` is always `true` once the comparison ran — it means "
                    "\"this tool produced a real table\", never \"every "
                    "language succeeded\"; read each row's OWN `ok` for that, "
                    "and a row's `code`/`error`/`remedy` (new in 1.10.0 — see "
                    "`_comparison_row_properties`/`errors.stamp_row`) for "
                    "WHY a row that needed a runtime this host does not have, "
                    "or timed out, failed. An ordinary program failure (a "
                    "real RTE/OLE `exit_code`) carries none of the three, "
                    "matching the INTENDED reading that `code` means a "
                    "failed REQUEST, not a failed program — the same reading "
                    "`errors.ensure_code` applies to the top-level "
                    "execute_code envelope itself."
                ),
                "type": "object",
                "required": ["ok", "count", "succeeded", "results", "fastest",
                             "fastest_note", "outputs_differ", "output_truncated",
                             "discrepancies"],
                "properties": {
                    "ok": {"const": True},
                    "count": {"type": "integer", "minimum": 0},
                    "succeeded": {
                        "type": "integer", "minimum": 0,
                        "description": "How many rows both ran AND reported a duration — see `fastest`'s own docstring for why duration is part of this count.",
                    },
                    "results": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["language", "ok", "stdout", "stderr",
                                         "exit_code", "duration_ms", "timed_out",
                                         "output_truncated", "cold_retry"],
                            "properties": _comparison_row_properties(),
                        },
                    },
                    "fastest": {
                        "type": ["string", "null"],
                        "description": "The language with the lowest duration_ms among rows that both succeeded and reported one; null when none did, and null unless `outputs_differ` is false.",
                    },
                    "fastest_note": {
                        "type": ["string", "null"],
                        "description": "Non-null exactly when `fastest` is null, naming why.",
                    },
                    "outputs_differ": {
                        "type": ["boolean", "null"],
                        "description": (
                            "Whether the rows that did not fail printed "
                            "different stdout, compared as verify_translation "
                            "compares it, order included. null when output "
                            "was cut and what was kept shows no difference, "
                            "which is not agreement. false when fewer than "
                            "two rows did not fail."
                        ),
                    },
                    "output_truncated": {
                        "type": "integer", "minimum": 0,
                        "description": "How many rows had output over the cap.",
                    },
                    "discrepancies": {
                        "type": "array",
                        "description": (
                            "Always present, empty when there is nothing to "
                            "disclose. Two shapes share this array — a "
                            "still-timed-out-after-retry row (`timed_out: "
                            "true`, `sibling_durations_ms`, `variance_note`) "
                            "and a silent-output row (`issue` names 'no "
                            "stdout while another language produced some') "
                            "— deliberately left as loosely-typed objects "
                            "rather than a second internal oneOf: this is a "
                            "diagnostic aid, not a value a caller is expected "
                            "to branch structurally on."
                        ),
                        "items": {
                            "type": "object",
                            "required": ["language", "issue"],
                            "properties": {
                                "language": {"type": "string"},
                                "issue": {"type": "string"},
                            },
                        },
                    },
                },
            },
            "session_snapshot_result": {
                "title": "a session_snapshot result",
                "description": (
                    "session_snapshot(session_id, action=...) archives or "
                    "restores a session's workspace files. `action` "
                    "discriminates the four success shapes this tool can "
                    "return; a failure (`ok: false`) matches `rejected` "
                    "instead, same as every other tool. The archive itself is "
                    "stored OUTSIDE the jailed session workspace — sandboxed "
                    "code run inside a session can never read or tamper with "
                    "it — so nothing here overlaps `session_result`'s own "
                    "shape, which describes what runs INSIDE one."
                ),
                "type": "object",
                "required": ["ok", "action"],
                "properties": {
                    "ok": {"const": True},
                    "action": {
                        "type": "string",
                        "enum": ["save", "restore", "list", "delete"],
                    },
                    "session_id": {"type": "string"},
                },
                "allOf": [
                    {
                        "if": {"properties": {"action": {"const": "save"}},
                              "required": ["action"]},
                        "then": {
                            "required": ["snapshot_id", "bytes", "files",
                                        "created_at", "label"],
                            "properties": {
                                "snapshot_id": {"type": "string"},
                                "bytes": {
                                    "type": "integer", "minimum": 0,
                                    "description": "The archive's own size on disk (post-gzip), not the sum of the files it holds.",
                                },
                                "files": {"type": "integer", "minimum": 0},
                                "created_at": {"type": "string"},
                                "label": {"type": ["string", "null"]},
                            },
                        },
                    },
                    {
                        "if": {"properties": {"action": {"const": "list"}},
                              "required": ["action"]},
                        "then": {
                            "required": ["session_id", "snapshots"],
                            "properties": {
                                "snapshots": {
                                    "type": "array",
                                    "description": "Oldest first, by created_at.",
                                    "items": {
                                        "type": "object",
                                        "required": ["snapshot_id", "bytes",
                                                    "files", "created_at", "label"],
                                        "properties": {
                                            "snapshot_id": {"type": "string"},
                                            "bytes": {"type": ["integer", "null"]},
                                            "files": {"type": ["integer", "null"]},
                                            "created_at": {"type": ["string", "null"]},
                                            "label": {"type": ["string", "null"]},
                                        },
                                    },
                                },
                            },
                        },
                    },
                    {
                        "if": {"properties": {"action": {"const": "delete"}},
                              "required": ["action"]},
                        "then": {
                            "required": ["session_id", "snapshot_id", "deleted"],
                            "properties": {
                                "snapshot_id": {"type": "string"},
                                "deleted": {
                                    "type": "boolean",
                                    "description": "false for a snapshot_id that was already gone — delete is idempotent, not an error on a repeat call.",
                                },
                            },
                        },
                    },
                    {
                        "if": {"properties": {"action": {"const": "restore"}},
                              "required": ["action"]},
                        "then": {
                            "description": (
                                "The restored session's own session_start "
                                "shape (session_id/language/stateful/workdir/"
                                "files), plus what this call itself restored."
                            ),
                            "required": ["session_id", "language", "stateful",
                                        "workdir", "files", "restored_files",
                                        "bytes"],
                            "properties": {
                                "session_id": {"type": "string"},
                                "language": {"type": "string"},
                                "stateful": {"type": "boolean"},
                                "workdir": {"type": "string"},
                                "files": {
                                    "type": "array",
                                    "description": "The restored workspace's own file listing (session_files' own shape), NOT a count — see action=\"save\"'s `files`, which is one.",
                                },
                                "restored_files": {"type": "integer", "minimum": 0},
                                "bytes": {
                                    "type": "integer", "minimum": 0,
                                    "description": "Bytes actually written to disk by this restore (uncompressed), not the archive's own on-disk size.",
                                },
                                "replaced": {
                                    "type": "boolean",
                                    "description": "Present and true only when replace=True restored into the SAME session_id that named the snapshot's origin, instead of starting a new one.",
                                },
                                "confined": {"type": "boolean"},
                                "unenforced": {"type": "array", "items": {"type": "string"}},
                            },
                        },
                    },
                ],
            },
            "branch_reachability": {
                "title": "a branch_reachability result",
                "description": (
                    "The `branch_reachability` tool's result (1.16.0): every "
                    "if/elif/else arm and while/for(range) loop in one "
                    "python3 function, decided reachable/dead/unknown by "
                    "z3 rather than shown from one concrete run. Carries "
                    "neither `verdict` nor `backend` (nothing here ran), "
                    "which is what keeps it from colliding with the six "
                    "execution shapes above; `count`/`succeeded`/`fastest`/"
                    "`accepted`/`divergence_count`/`passed`/`action` — the "
                    "other non-execution shapes' own discriminators — never "
                    "appear here either. Its own refusal (an unsupported "
                    "construct, a non-python `language`, more than one "
                    "top-level function, no function and no `inputs`) is "
                    "`{ok: false, error, code: 'validation'}` with no "
                    "shape-specific key, so it already matches `rejected` "
                    "above and needed no branch of its own — the identical "
                    "pattern `compare_edge_cases`'s and `verify_"
                    "optimization`'s own refusal shapes follow."
                ),
                "type": "object",
                "required": ["ok", "supported", "inputs", "branches", "dead_count",
                             "reachable_count", "unknown_count", "truncated",
                             "suggested_test_inputs"],
                "not": {"anyOf": [{"required": ["verdict"]}, {"required": ["backend"]}]},
                "properties": _branch_reachability_properties(),
            },
            "plan_order": {
                "title": "a plan_order result",
                "description": (
                    "The `plan_order` tool's result (1.27.0): steps that depend on "
                    "each other, in an order with the fewest parallel waves, or the "
                    "cycle that rules one out. No other shape has `outcome`. It carries no "
                    "`grade`: `wave_count_proven_minimal` and `proven_by` say what was "
                    "proven and how. A refused request, a plan over the size limit and a "
                    "solver process that failed are `rejected` above."
                ),
                "type": "object",
                "required": list(_plan_order_properties()),
                "not": {"anyOf": [{"required": ["verdict"]}, {"required": ["backend"]}]},
                "properties": _plan_order_properties(),
            },
        },
    }


#: Built once. The schema is a constant; rebuilding it per call would only add
#: a way for two callers to see different documents.
RESULT_SCHEMA = build_schema()


def build_doctor_schema(dialect: str | None = None, schema_id: str | None = None) -> dict:
    """The schema for `codecalc doctor --json`.

    Under THIS contract's version and policy rather than a third number of its
    own. The doctor payload is machine-readable output a client programs
    against, which is exactly what the policy in docs/contract/README.md is
    for; a separate `doctor_schema_version` would mean two documents to keep in
    step, two deprecation windows, and two chances to forget one.

    `runtimes[].status` is a CLOSED enum, so by that policy adding a fifth state
    is a MAJOR change — the same rule `code` and `verdict` follow, for the same
    reason: a strictly validating client rejects an unknown member before any
    application logic can degrade it.
    """
    from .doctor import RUNTIME_STATES
    from .registry import RELIABILITY_TIERS

    identifiers = {}
    if dialect:
        identifiers["$schema"] = dialect
    if schema_id:
        identifiers["$id"] = schema_id
    return {
        **identifiers,
        "title": "codecalc doctor report",
        "description": (
            f"`codecalc doctor --json`, version {CONTRACT_VERSION} — the same "
            "contract version and policy as the execution result. Generated "
            "from codecalc/contract.py by scripts/check_contract.py."
        ),
        "type": "object",
        "required": ["contract_version", "codecalc_version", "healthy", "python",
                     "backend", "execution_providers", "strict_runtime",
                     "install_sandbox", "extras", "grammar_cache",
                     "status_basis",
                     "runtimes", "runtime_summary", "tier_summary",
                     "workspace", "remedies"],
        "properties": {
            "contract_version": {"type": "string", "pattern": r"^\d+\.\d+\.\d+$"},
            "codecalc_version": {"type": "string"},
            "healthy": {
                "type": "boolean",
                "description": (
                    "Deliberately NARROW, and the process exit code follows it: "
                    "true when a workspace is writable, a backend resolved, and "
                    "no `tested`-tier runtime is `unhealthy`. A missing optional "
                    "extra or an uninstalled runtime — of ANY tier — is a fact "
                    "about the host, not a fault, and must not fail an install "
                    "check; a `tested`-tier runtime that RESOLVED and then "
                    "proved broken (a non-executable file, or a failed --deep "
                    "probe) is codecalc's own advertised guarantee failing, and "
                    "does."
                ),
            },
            "python": {
                "type": "object", "required": ["version", "platform"],
                "properties": {"version": {"type": "string"},
                               "platform": {"type": "string"}},
            },
            "backend": {
                "type": "object", "required": ["kind", "binary", "detail"],
                "properties": {
                    "kind": {"type": "string", "enum": list(BACKENDS)},
                    "binary": {"type": ["string", "null"]},
                    "detail": {"type": ["string", "null"]},
                },
            },
            "execution_providers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["interface_version", "provider_id",
                                 "provider_version", "host_class", "strict",
                                 "capabilities", "ready", "technology", "detail"],
                    "properties": {
                        "interface_version": {"type": "string"},
                        "provider_id": {"type": "string"},
                        "provider_version": {"type": "string"},
                        "host_class": {"type": "string"},
                        "strict": {"type": "boolean"},
                        "capabilities": {"type": "object"},
                        "ready": {"type": ["boolean", "null"]},
                        "technology": {"type": ["string", "null"]},
                        "detail": {"type": ["string", "null"]},
                    },
                    "additionalProperties": False,
                },
            },
            "strict_runtime": {
                "type": "object",
                "required": ["available", "docker_present", "cgroup_v2",
                             "runtime", "runtime_registered", "architecture",
                             "docker_version", "image", "image_present",
                             "canary", "detail"],
                "description": (
                    "The gVisor strict-execution boundary's MEASURED "
                    "prerequisites. Doctor calls the same host probe "
                    "the runtime uses. `available` is fail-closed: false with a "
                    "named `detail` on any host that cannot prove the boundary "
                    "(no Docker, no cgroup v2, no runsc, or no executor image) — "
                    "a fact about the host, never a broken install. `canary` is "
                    "null unless --deep, when it launches the image under runsc "
                    "and confirms the runtime OUT OF BAND (docker inspect), not "
                    "from anything the workload printed."
                ),
                "properties": {
                    "available": {"type": "boolean"},
                    "docker_present": {"type": "boolean"},
                    "cgroup_v2": {"type": "boolean"},
                    "runtime": {"type": "string"},
                    "runtime_registered": {"type": "boolean"},
                    "architecture": {"type": ["string", "null"]},
                    "docker_version": {"type": ["string", "null"]},
                    "image": {"type": ["string", "null"]},
                    "image_present": {"type": ["boolean", "null"]},
                    "canary": {
                        "type": ["object", "null"],
                        "required": ["attempted", "ran", "runtime_observed",
                                     "verified_runsc", "detail"],
                        "properties": {
                            "attempted": {"type": "boolean"},
                            "ran": {"type": "boolean"},
                            "runtime_observed": {"type": ["string", "null"]},
                            "verified_runsc": {"type": "boolean"},
                            "detail": {"type": ["string", "null"]},
                        },
                    },
                    "detail": {"type": ["string", "null"]},
                },
            },
            "install_sandbox": {
                "type": "object", "required": ["landlock_abi", "confined", "detail"],
                "properties": {"landlock_abi": {"type": ["integer", "null"]},
                               "confined": {"type": "boolean"},
                               "detail": {"type": ["string", "null"]}},
            },
            "grammar_cache": {
                "type": "object",
                "required": ["extra_installed", "cached", "path", "grammars",
                             "detail"],
                "description": (
                    "tree-sitter grammars are NOT in the wheel: they are "
                    "downloaded into a local cache by the prefetch command, "
                    "never by a tool call. Reported so an install can see "
                    "BEFORE analyze_complexity answers with regex-fallback. "
                    "`cached: false` is not a fault."
                ),
                "properties": {
                    "extra_installed": {"type": "boolean"},
                    "cached": {
                        "type": "boolean",
                        "description": (
                            "At least one grammar is on disk. Derived from a "
                            "COUNT, not from the directory existing — the pack "
                            "creates the directory before downloading anything, "
                            "so existence alone reports a warm cache that is not."
                        ),
                    },
                    "path": {"type": ["string", "null"]},
                    "grammars": {"type": "integer", "minimum": 0},
                    "detail": {"type": ["string", "null"]},
                },
            },
            "extras": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "installed", "missing", "remedy"],
                    "properties": {"name": {"type": "string"},
                                   "installed": {"type": "boolean"},
                                   "missing": {"type": "array",
                                               "items": {"type": "string"}},
                                   "remedy": {"type": ["string", "null"]}},
                },
            },
            "status_basis": {
                "type": "string", "enum": ["resolved", "executed"],
                "description": (
                    "Which measurement produced the runtime statuses. "
                    "'resolved' means the command was found on PATH and NOT "
                    "run, so no runtime can be 'available'. 'executed' means "
                    "--deep ran them. Without this a reader cannot tell a host "
                    "with nothing installed from a report that never looked."
                ),
            },
            "runtimes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "command", "status", "path", "version",
                                 "tier"],
                    "properties": {
                        "name": {"type": "string"},
                        "command": {"type": "string"},
                        "status": {
                            "type": "string", "enum": list(RUNTIME_STATES),
                            "description": (
                                "supported = codecalc knows it, nothing resolves "
                                "here · installed = resolves and is executable, "
                                "NOT run · unhealthy = resolves but cannot run: "
                                "was run (hello-world) and failed, its version "
                                "probe never even SPAWNED, or its version probe "
                                "exited non-zero on a flag this code has "
                                "confirmed correct for that command — a nonzero "
                                "exit on an UNCONFIRMED flag guess, OR a version "
                                "probe that merely TIMED OUT (confirmed flag or "
                                "not), is reported as merely unmeasured, never "
                                "unhealthy on its own; a timeout only demotes a "
                                "row that ALSO has a hello-world and that "
                                "hello-world independently failed · available = "
                                "actually executed here and answered (--deep "
                                "only)"
                            ),
                        },
                        "path": {"type": ["string", "null"]},
                        "version": {
                            "type": ["string", "null"],
                            "description": (
                                "the runtime's own version string, read by "
                                "running it with --version. null means NOT "
                                "MEASURED — no --deep, no version flag, or an "
                                "unreadable answer — never 'no version', and "
                                "NEVER a failed probe's error text; see "
                                "`probe_error` for that."
                            ),
                        },
                        "tier": {
                            "type": "string", "enum": list(RELIABILITY_TIERS),
                            "description": (
                                "RELIABILITY, orthogonal to `status` "
                                "above: `status` is what THIS machine just "
                                "resolved or ran; `tier` is how much codecalc's "
                                "own CI has verified this language, project-"
                                "wide. tested = a CI job genuinely executes it "
                                "and checks its output, every PR · best_effort "
                                "= declared, plausibly works, never CI-checked "
                                "· plan_only = never validated anywhere. A row "
                                "can read status=installed and tier=best_effort "
                                "at once — resolution says nothing about "
                                "whether the toolchain actually works."
                            ),
                        },
                        "detail": {"type": "string"},
                        "probe_error": {
                            "type": "string",
                            "description": (
                                "present whenever a --deep version probe ran "
                                "and failed (a nonzero exit, a timeout, or a "
                                "spawn error), whether or not that failure was "
                                "trusted enough to move `status` — e.g. the "
                                "text Apple's java stub prints when no JDK is "
                                "installed. Its PRESENCE does not by itself "
                                "mean `unhealthy`: a nonzero exit on a version "
                                "flag this code has not confirmed is correct "
                                "for that command, OR a timeout (confirmed "
                                "flag or not — a timeout measures the runner, "
                                "not the runtime), is recorded here but leaves "
                                "`status` at `installed`/`available`. Distinct "
                                "from `version`, which never carries this "
                                "text; `detail` carries a one-line human "
                                "summary when the failure WAS trusted enough "
                                "to demote the row."
                            ),
                        },
                        "probe_ms": {
                            "type": "number",
                            "minimum": 0,
                            "description": (
                                "present whenever a --deep version probe was "
                                "attempted at all — the TOTAL wall-clock time "
                                "across every attempt, including a timed-out "
                                "one that got retried once. Lets a runner-"
                                "speed flake be diagnosed from the report "
                                "alone: two rows with identical `status` and "
                                "`probe_error` can be \"answered in 40ms\" and "
                                "\"answered after two 25s timeouts\", and only "
                                "the report, not the status, can tell them "
                                "apart."
                            ),
                        },
                    },
                },
            },
            "runtime_summary": {
                "type": "object",
                "required": list(RUNTIME_STATES),
                "properties": {s: {"type": "integer", "minimum": 0}
                               for s in RUNTIME_STATES},
            },
            "tier_summary": {
                "type": "object",
                "description": (
                    "The RELIABILITY_TIERS mirror of runtime_summary "
                    "above: counts by how much CI has verified each language, "
                    "not by what this host just resolved."
                ),
                "required": list(RELIABILITY_TIERS),
                "properties": {t: {"type": "integer", "minimum": 0}
                              for t in RELIABILITY_TIERS},
            },
            "workspace": {
                "type": "object", "required": ["path", "writable", "error"],
                "properties": {"path": {"type": "string"},
                               "writable": {"type": "boolean"},
                               "error": {"type": ["string", "null"]}},
            },
            "skill_file": {"type": ["string", "null"]},
            "remedies": {"type": "array", "items": {"type": "string"}},
            # The --deep wall-clock budget (contract 1.20.0). All four keys are
            # always present so a reader never branches on existence; the first
            # two are null without --deep.
            "deep_budget_s": {
                "type": ["number", "null"],
                "description": (
                    "The wall-clock budget, in seconds, that bounded this "
                    "`--deep` pass (every version probe and hello-world run "
                    "together; `doctor.DEEP_BUDGET_S`, 180 by default). null "
                    "without --deep."
                ),
            },
            "deep_elapsed_ms": {
                "type": ["number", "null"],
                "description": "Wall-clock time the --deep pass took. null without --deep.",
            },
            "deep_budget_exhausted": {
                "type": "boolean",
                "description": (
                    "true when the budget ran out before every probe and "
                    "hello-world run had been made. The runtimes cut short "
                    "stay `installed` with `probe_error` saying they were not "
                    "probed; an exhausted budget is NOT evidence about any "
                    "runtime and never demotes one or flips `healthy`."
                ),
            },
            "deep_skipped": {
                "type": "integer",
                "minimum": 0,
                "description": (
                    "How many runtime checks (version probes or hello-world "
                    "runs) the budget skipped. 0 without --deep."
                ),
            },
        },
    }


def stamp(result: dict) -> dict:
    """Attach `contract_version` to a result. Mutates and returns it.

    Applied at the single point in `executor.execute` that both backends pass
    through, for the same reason `backend` is attached there: it is the only
    place that can make the two agree without editing either of them.

    Non-dict results are returned untouched rather than raising. A caller that
    somehow has a non-dict here has a worse problem than a missing version, and
    turning it into an exception inside the executor would replace a readable
    failure with an unreadable one.
    """
    if isinstance(result, dict):
        result.setdefault("contract_version", CONTRACT_VERSION)
    return result
