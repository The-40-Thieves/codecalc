"""Stable error codes for the result contract.

Every failing tool result carried a free-form English sentence and nothing
else — 121 distinct `"error":` strings across the package. A caller could show
them to a human and could do nothing else with them: "unknown language 'foo'",
"expression too long", "uv not found" and "session worker died" are four
different situations that a program has to tell apart by matching prose that
nobody promised to keep stable.

So this adds a `code` beside the message rather than replacing it. The message
stays human-facing and free to improve; the code is the part a caller may
branch on, and the part this module promises not to churn.

TWO MECHANISMS, AND THE SECOND IS TRANSITIONAL
`classify()` maps an EXCEPTION to a code and is the mechanism worth having: it
keys on the exception type, which the code that raised it chose deliberately.

That was going to be enough. It is not. The first draft attached it only to
`guarded_call`, on the assumption that symbolic tools raise and it catches
them. Measured against the eight most reachable failures — a bad expression,
an unknown language, an unknown session, a blown recursion ceiling — it
reached ZERO of them, because those paths `return {"ok": False, ...}` directly
and never raise. An assumption about control flow, disproved by running it.

So `ensure_code()` is the second mechanism: it fills in a code for a failing
result that has none, by matching the message. Message matching is fragile —
improve a sentence and the classification changes with it — so a code derived
that way is marked `code_inferred: true` and is NOT the same claim as one
attached at the raise site.

The distinction is the point. `scripts/check_claims.py` counts inferred codes
and floors the total, so the transitional half is visible and shrinking rather
than quietly permanent.
"""

from __future__ import annotations

#: The taxonomy. Values are the wire format and are API: renaming one is a
#: breaking change to the result contract, which is the whole point of having
#: them. Deliberately coarse — eight buckets a caller can act on differently,
#: not a catalogue of every way a call can fail.
VALIDATION = "validation"                    # the request was malformed or out of range
RUNTIME_UNAVAILABLE = "runtime_unavailable"  # a language/compiler is not installed here
TIMEOUT = "timeout"                          # a wall clock or CPU deadline expired
RESOURCE_EXHAUSTED = "resource_exhausted"    # memory, output or process ceiling hit
PERMISSION_DENIED = "permission_denied"      # refused by a jail, ACL or elevation gate
DEPENDENCY_MISSING = "dependency_missing"    # an optional extra is not installed
WORKER_FAILURE = "worker_failure"            # a session worker died or desynced
INTERNAL = "internal"                        # a defect here, not in the request

#: Every code, for the gate and for callers that want to validate.
ALL_CODES = frozenset({
    VALIDATION, RUNTIME_UNAVAILABLE, TIMEOUT, RESOURCE_EXHAUSTED,
    PERMISSION_DENIED, DEPENDENCY_MISSING, WORKER_FAILURE, INTERNAL,
})

#: What a caller can do about each, in one line. Returned by the MCP surface so
#: the remedy travels with the code instead of living only in documentation
#: somebody has to find.
REMEDIES = {
    VALIDATION: "fix the arguments and retry; the message names the field",
    RUNTIME_UNAVAILABLE: "install the runtime, or call list_languages to see what this host has",
    TIMEOUT: "raise `timeout`, or reduce the work; a partial result is not returned",
    RESOURCE_EXHAUSTED: "raise the relevant ceiling (max_memory_mb, max_output_kb) or reduce the work",
    PERMISSION_DENIED: "the path or operation is outside what this server permits; it will not succeed on retry",
    DEPENDENCY_MISSING: "install the named extra; the message gives the exact pip command",
    WORKER_FAILURE: "the session is unusable — call session_stop and start a new one",
    INTERNAL: "a defect in codecalc; the message is worth reporting verbatim",
}


def describe(exc: BaseException) -> str:
    """The text of an exception, or what its type says when it has none."""
    text = str(exc)
    if text.strip():
        return text
    if isinstance(exc, ZeroDivisionError):
        return "division by zero"
    if isinstance(exc, MemoryError):
        return "it needs more memory than there is"
    if type(exc).__name__ == "PrecisionExhausted":  # SymPy's
        return "a number in it could not be worked out precisely enough"
    return f"{type(exc).__name__}, with no further explanation"


def classify(exc: BaseException) -> str:
    """Map an exception to a code. Pure, and exception-type first.

    Ordering matters. `MissingExtra` subclasses `ImportError` on purpose (see
    optional.py), so it has to be tested BEFORE the ImportError branch or every
    absent extra reports as an internal defect — which is the opposite of
    actionable, since the caller can fix a missing extra and cannot fix a bug.

    Type before message, always. Matching on message text is how a classifier
    becomes wrong silently when someone improves a sentence, so `_from_message`
    below is the last resort and is only consulted for exception types that
    carry no useful class.
    """
    from .optional import MissingExtra

    if isinstance(exc, MissingExtra):
        return DEPENDENCY_MISSING
    if isinstance(exc, TimeoutError):
        return TIMEOUT
    if isinstance(exc, MemoryError):
        return RESOURCE_EXHAUSTED
    if isinstance(exc, RecursionError):
        # Depth is a resource here: the guard exists so a deeply nested
        # expression cannot take the process down, and the caller's remedy is
        # to simplify the input, same as any other ceiling.
        return RESOURCE_EXHAUSTED
    if isinstance(exc, PermissionError):
        return PERMISSION_DENIED
    if isinstance(exc, FileNotFoundError):
        # A missing executable is the common case on this path — a language
        # whose runtime is not installed. A missing FILE is validation, but the
        # executor reports that through its own result shape rather than here.
        return RUNTIME_UNAVAILABLE
    if isinstance(exc, ImportError):
        return DEPENDENCY_MISSING
    if isinstance(exc, ValueError):
        _msg = str(exc)
        # CPython's OWN printer ceiling (`sys.set_int_max_str_digits`,
        # default 4300 digits) on an int->str conversion — a materialized
        # integer that grew too many digits to render, not a malformed
        # request. A plain ValueError is VALIDATION below (the caller typo'd
        # something), but this one is the same bucket as safe_expr's
        # MAX_NUMERIC_DIGITS: a ceiling, whose remedy is to shrink the
        # operands, never "report a bug" (GH #326, THE-1091). Checked before
        # the blanket ValueError branch, same as MissingExtra before
        # ImportError above. BOTH fragments of CPython's actual message are
        # required, not just "int_max_str_digits" alone (cross-vendor
        # review, finding 4 of the same round) — that single word is a
        # plausible substring of ordinary caller prose in a way the full
        # phrase "integer string conversion" is not, and a false match here
        # tells a genuine validation failure it is a resource ceiling
        # instead, which is the wrong remedy in the wrong direction.
        if "integer string conversion" in _msg and "int_max_str_digits" in _msg:
            return RESOURCE_EXHAUSTED
    if isinstance(exc, (ValueError, TypeError, KeyError, IndexError, ArithmeticError)):
        return VALIDATION
    if isinstance(exc, OSError):
        return INTERNAL
    return _from_message(str(exc))


#: Message fragments consulted ONLY for exceptions with no informative type.
#: Ordered, first match wins, lowercase comparison.
#: The first version of this list had ten entries and classified four of the
#: seven most reachable failures as INTERNAL — including a bad expression and
#: an unknown session id. INTERNAL's remedy is "a defect in codecalc; the
#: message is worth reporting verbatim", so that told a caller who mistyped an
#: expression to go and file a bug. A wrong code is worse than a missing one,
#: because it is actionable in the wrong direction.
#:
#: INTERNAL is the fallback and should be RARE. If a common failure lands there,
#: the list is wrong, not the failure.
_MESSAGE_HINTS = (
    # resource ceilings — before the parse hints, because "expression too long"
    # is a ceiling and contains no parse vocabulary but sits near it
    ("timed out", TIMEOUT),
    ("timeout", TIMEOUT),
    ("memory ceiling", RESOURCE_EXHAUSTED),
    ("memory", RESOURCE_EXHAUSTED),
    ("too long", RESOURCE_EXHAUSTED),
    ("too deeply nested", RESOURCE_EXHAUSTED),
    ("too many", RESOURCE_EXHAUSTED),
    ("resource limit", RESOURCE_EXHAUSTED),
    ("exceeded", RESOURCE_EXHAUSTED),
    # CPython >=3.14 reworded the recursion/stack failure from "maximum
    # recursion depth exceeded" to "stack overflow" (and SymPy's own parser
    # surfaces "Stack overflow ... during compilation"). classify() maps
    # RecursionError by TYPE, but a site that swallows it and returns its text
    # reaches here — without this hint the reworded message falls to INTERNAL
    # on 3.14 while the identical failure was RESOURCE_EXHAUSTED on <3.14.
    ("stack overflow", RESOURCE_EXHAUSTED),
    # dependency
    ("not installed", DEPENDENCY_MISSING),
    ("ships in the", DEPENDENCY_MISSING),
    # permission / jail
    ("permission", PERMISSION_DENIED),
    ("escapes", PERMISSION_DENIED),
    ("outside", PERMISSION_DENIED),
    ("refus", PERMISSION_DENIED),
    # worker / session lifecycle
    ("worker", WORKER_FAILURE),
    ("session is", WORKER_FAILURE),
    ("desync", WORKER_FAILURE),
    # runtime availability
    ("runtime unavailable", RUNTIME_UNAVAILABLE),
    ("not found in path", RUNTIME_UNAVAILABLE),
    # validation — the largest bucket, and the one INTERNAL was stealing
    ("unknown language", VALIDATION),
    ("unknown session", VALIDATION),
    ("no such file", VALIDATION),
    ("no such directory", VALIDATION),
    ("parse error", VALIDATION),
    ("could not parse", VALIDATION),
    ("could not be tokenised", VALIDATION),
    ("sympify", VALIDATION),
    ("unexpected character", VALIDATION),
    ("invalid", VALIDATION),
    ("must be", VALIDATION),
    ("empty", VALIDATION),
    # a batch of argument-validation rejections (percentage's zero
    # total, calc_stats/percentiles/benchmark/compare_edge_cases' "need N
    # more" inputs, collision_probability/compare_threshold/bitop's range and
    # operator checks, human_duration/epoch_time/bitop's sign checks,
    # convert_units/physical_constants/bitop's "unknown X" lookups) carried
    # none of the vocabulary above and fell to INTERNAL — telling a caller who
    # passed a zero total or a negative duration to go file a bug about
    # codecalc's own defect. Every hint below is bad-argument phrasing, never
    # used for a true internal failure (checked against every `"error":`
    # literal in the package before adding them). "unknown" broadens the two
    # specific `unknown language`/`unknown session` entries above rather than
    # replacing them, so their history stays intact.
    ("at least", VALIDATION),
    ("is zero", VALIDATION),
    ("negative", VALIDATION),
    (">=", VALIDATION),
    ("unknown", VALIDATION),
    # SymPy's NotImplementedError for an equation it has no method for. The
    # request is one to rephrase, not a defect here.
    ("when the argument is not real", VALIDATION),
    ("no algorithms are implemented", VALIDATION),
)


def _from_message(message: str) -> str:
    low = message.lower()
    for needle, code in _MESSAGE_HINTS:
        if needle in low:
            return code
    return INTERNAL


#: Maps safe_expr.classify_unsafe()'s neutral categories to this taxonomy.
#: Lives HERE, not in safe_expr.py: safe_expr must not know this
#: module's codes (it screens caller strings and has no business owning a
#: result-contract concern), so it hands back "security"/"ceiling"/
#: "validation" and the CALLER decides what those mean. Keeping the mapping
#: in one place rather than duplicated at every exact.py/logic.py call site
#: is what makes it a single source of truth instead of two chances to drift.
#: A jail refusal ("security": `__import__`, attribute access, a string
#: literal) is not the same failure as a ceiling ("ceiling": a heavy-argument
#: cap like `factorial(100000)`) — one will never succeed on retry, the other
#: succeeds if the caller reduces the work. Conflating them was a past
#: regression: a blanket security mapping turned `factorial(100000)`'s
#: correct `resource_exhausted` into `permission_denied`.
_SAFE_EXPR_CATEGORY_CODES = {
    "security": PERMISSION_DENIED,
    "ceiling": RESOURCE_EXHAUSTED,
    "validation": VALIDATION,
}


def code_for_safe_expr_category(category: str) -> str:
    """The taxonomy code for a safe_expr.classify_unsafe() category.

    Falls back to INTERNAL for an unrecognised category rather than raising:
    a typo'd category should degrade loudly the same way error_result's own
    code validation does, not crash the caller that trusted it.
    """
    return _SAFE_EXPR_CATEGORY_CODES.get(category, INTERNAL)


def error_result(code: str, message: str, **extra) -> dict:
    """The failing half of the result contract.

    `code` is validated rather than trusted: a typo'd code is worse than no
    code, because a caller branching on it silently takes the wrong branch and
    nothing raises. An unknown code becomes INTERNAL and says so in the
    message, which is a loud failure at the point of the mistake.
    """
    if code not in ALL_CODES:
        message = f"[unclassified code {code!r}] {message}"
        code = INTERNAL
    return {"ok": False, "code": code, "error": message,
            "remedy": REMEDIES[code], **extra}


def ensure_code(result: dict) -> dict:
    """Give a failing result a code if it has none. Mutates and returns it.

    The transitional half. Applied where every tool result passes on its way
    out, so the model-facing surface is covered without editing 121 return
    sites — but the code comes from the MESSAGE, which is a weaker claim than
    one chosen at the raise site, so it is labelled `code_inferred: true`.

    A caller can therefore tell the two apart, and so can the gate: the goal is
    for this function to have less to do over time, not to be the answer.

    Only touches results that are failing and codeless. A successful result
    gets nothing — a `code` on an `ok: True` payload would read as a warning
    and there is no such thing here.

    A result that reached a runtime — `verdict` is present exactly when the
    code ran (contract.py's module docstring) — and carries no `error` of its
    own is an ORDINARY per-run outcome, not a request codecalc itself refused:
    `verdict`/`exit_code` already tell that story. `docs/contract/README.md`'s
    "The program ran and failed" vs "Rejected before execution" draws this
    exact line, and its own worked RTE example (`sys.exit(3)`) shows no `code`
    at all — `code` marks a failed REQUEST, not a failed PROGRAM. Before this,
    an empty `error` fell through `_from_message` to `internal` regardless: a
    program that behaved exactly as written (a real `RTE`/`OLE`/`MLE`) or a
    plain wall-clock timeout came back "a defect in codecalc; the message is
    worth reporting verbatim" — the wrong direction for a model that just
    wrote a program which failed on its own terms. `errors.stamp_row` already
    draws the identical line one level down, for `compare_execution`/
    `compare_edge_cases`'s per-row results; this is the same rule applied
    where every OTHER tool result passes through `ensure_code` — `execute_
    code`, `execute_code_stream`, `run_inspect`, `session_run` among them.

    TLE is the one deliberate exception: a wall-clock or CPU deadline is
    something the caller CAN act on (raise `timeout`), the same actionable
    shape every other coded failure has, so it is classified `timeout` (still
    `code_inferred: true` — nothing chose it at a raise site) even though it
    also carries no `error`. An ordinary RTE/OLE/MLE gets no code at all: none
    of the eight taxonomy entries means "a program you ran exited badly on its
    own terms" — `internal` is a defect in codecalc, not a verdict about a
    caller's program — so leaving `code` unset is the honest answer here, not
    a gap a ninth enum member would need to fill.

    A COMPILE failure (`phase: "compile"`, a nonzero `exit_code`/`verdict:
    "RTE"` from `rustc`/`gcc`/whatever the language's plan compiles with, no
    `error`) is deliberately the SAME as an ordinary run failure, not a
    fourth case: retrying the identical request cannot succeed either way —
    the fix is in the PROGRAM (its source has a syntax error), same as a
    program that ran and exited 3 on its own terms. Neither backend emits a
    distinct verdict for a compile failure (`contract.VERDICTS` is
    `OK`/`TLE`/`OLE`/`MLE`/`RTE`, the same five either way) — introducing one
    is a closed-enum, MAJOR-adjacent decision this function does not make on
    its own; `phase` already tells a caller compiling and running are
    different steps, and `stderr` already carries the compiler's own
    diagnostic. See docs/contract/README.md's "The program ran and failed"
    section for a worked compile-failure example.
    """
    if not isinstance(result, dict) or result.get("ok") is not False:
        return result
    if result.get("code"):
        return result
    if not result.get("error") and result.get("verdict") is not None:
        if result.get("timed_out") or result.get("verdict") == "TLE":
            result["code"] = TIMEOUT
            result["remedy"] = REMEDIES[TIMEOUT]
            result["code_inferred"] = True
        return result
    code = _from_message(str(result.get("error") or ""))
    result["code"] = code
    result["remedy"] = REMEDIES[code]
    result["code_inferred"] = True
    return result


def stamp_row(row: dict, *, timed_out: bool = False, timeout_message: str | None = None) -> dict:
    """`ensure_code`, applied to a SUB-result embedded inside an `ok: true`
    tool response — `compare_execution`'s per-language rows, `compare_edge_
    cases`'s per-language runs, and anything else in their shape. Mutates and
    returns `row`.

    Those tools' own top-level `ok` means "the comparison ran", not "every
    language succeeded" (the same distinction `ok` already draws for a whole
    result — see contract.py's description of it), so `server.py`'s `_coded`
    wrapper never reaches these rows: it only classifies a result whose OWN
    `ok` is false, and the row is nested three keys deep inside one that says
    `true`. Without this, a row for a language with no runtime installed
    carried `stderr` prose and nothing a caller could branch on.

    `row["ok"]` not being exactly `False` (a language never even attempted,
    or a row shape with no `ok` at all) is left untouched — same rule
    `ensure_code` itself follows.

    A row already carrying its own `error` (the executor set one — a spawn
    failure, e.g. "runtime unavailable for the ... phase: ...") is classified
    from THAT text.

    A row with no `error` of its own but `timed_out=True` has nothing to
    classify from — the raw envelope never sets `error` for an ordinary
    program timeout, only `stderr`, and a killed process is free to have left
    real PROGRAM output there before the signal landed (executor/src/main.rs
    substitutes a safe placeholder only when `stderr` was empty). Feeding
    that to a message-matching classifier risks a code derived from the
    CALLER's program text rather than from codecalc's own diagnosis, so
    `timeout_message` — built by the CALLER, never copied from `stdout`/
    `stderr` — is what gets classified instead, when given.

    Any other `ok: False` row — an ordinary RTE/OLE that ran to completion
    and failed on its own terms, with no `error` and no timeout — is left
    with no `code` at all. That is the INTENDED reading of `verdict`/
    `exit_code` vs `code` (see docs/contract/README.md's "The program ran
    and failed" vs "Rejected before execution" shapes): a failed PROGRAM is
    told apart from a failed REQUEST by `verdict`'s presence, and `code`
    is meant to mark only the latter. `ensure_code` itself now applies the
    identical rule directly to a `verdict`-bearing, error-less result — see
    its own docstring — so this row-level function and the top-level
    execution envelope agree; that was not always true (a plain RTE/TLE
    through `execute_code` used to come back `code: "internal"`, fixed
    alongside this docstring).
    """
    if row.get("ok") is not False:
        return row
    if not row.get("error") and timed_out and timeout_message:
        row["error"] = timeout_message
    if row.get("error"):
        ensure_code(row)
    return row
