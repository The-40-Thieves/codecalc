"""Cross-language verification. No LLM anywhere in this module.

verify_translation: given TWO programs the caller already has — a source and a
claimed port — run both on the same inputs and decide whether they agree.
compare_edge_cases: run the same logic in N languages and report where they
diverge.

The tool used to generate the port itself, by calling a second, separately
configured model. That was backwards for a calculator whose caller is already
a language model: it made the differentiated half — the executor proving
equivalence — reachable only through a weaker proposer, and it meant the two
most distinctive tools were the only two that did not work on a fresh install.

The caller proposes. This module decides. See classify_case/aggregate for the
rules, which are deliberately separable from the sandbox so they can be tested
without two runtimes and a built binary.

Both tools compare stdout through the SAME `_normalize` — see
NORMALIZE_TOLERANCE for exactly what it does and does not treat as equivalent.
A per-case result also carries each side's RAW (un-normalized) stdout
alongside the normalized one, so a caller can see what a program actually
wrote even when the normalized comparison calls it a match (codecalc #286).
"""

from __future__ import annotations

import collections
import dataclasses
import itertools
import re
import time
from collections.abc import Callable

from . import errors, executor, guarded, input_gen
from .comparison import NORMALIZE_TOLERANCE as NORMALIZE_TOLERANCE  # part of this module's interface
from .comparison import compare, difference, timed_compare, written_around
from .comparison import normalize as _normalize

#: default edge-case inputs (each is stdin for the program)
DEFAULT_EDGE_INPUTS = ["", "0", "1", "-1", "10", "100", "0.1\n0.2"]

#: Why a case whose output went over the cap is not scored (THE-2129).
TRUNCATED_REASON = "output was longer than the limit, so it was not fully compared"

#: Why two equal outputs are no match. Every byte that is not UTF-8 is read as
#: U+FFFD, so two different ones look the same.
UNDECODED_REASON = "the output has bytes that are not UTF-8 text, which cannot be compared"

#: Why two failures are no evidence of anything.
FAILED_REASON = "both programs failed at run time; their errors are not comparable"

#: Why an input on which a limit of the sandbox ended a program says nothing.
LIMIT_REASON = "a limit on memory or output, or a kill from outside, ended a program that fails there"
SOURCE_LIMIT_REASON = ("a limit on memory or output, or a kill from outside, ended the source program, "
                       "so nothing was compared")

#: How much of each output a compare_edge_cases run shows.
SHOWN_CHARS = 300

_UNDECODED = "\ufffd"

#: What the executors append to a stream they cut: the Python backends' spelling
#: and the Rust one's (executor/src/bounds.rs).
_CUT_MARKERS = (executor.TRUNCATION_MARKER, "\n...[truncated]")


def _run(language: str, code: str, stdin: str, timeout: int = 15) -> dict:
    return executor.execute(language, code, stdin=stdin, timeout=timeout)


def _kept_stdout(result: dict) -> tuple[str, bool]:
    """(normalized stdout, whether it may be only the start of the output).

    The executors end a stdout they cut with a marker, so one without it is
    whole. A program can print the marker itself: on a run with something cut
    that reads as "possibly cut", which only ever makes fewer things certain.

    A cut output keeps the newlines it ended on, since those lines were finished,
    and the spaces after them: compare it with `_may_begin` or `_may_share`.
    """
    out = result.get("stdout", "")
    if result.get("output_truncated"):
        for marker in _CUT_MARKERS:
            if out.endswith(marker):
                return _start_of(out.removesuffix(marker)), True
    return _normalize(out), False


def _start_of(part: str) -> str:
    """The start of an output, normalized as far as it goes: whether spaces at its
    end also end the line, and blank lines the output, only the rest would say."""
    *lines, last = part.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join([*(line.rstrip(" \t") for line in lines), last])


def _may_begin(part: str, whole: str) -> bool:
    """Can a whole output be `whole` if a cut one kept `part`? What was cut can
    be blank, which normalizing drops from the end of `whole`, and of a line."""
    lines = part.rstrip(" \t")
    return (whole.startswith(part) or whole == part.rstrip(" \t\n")
            or (lines != part and whole.startswith(lines + "\n")))


def _may_share(a: str, b: str) -> bool:
    """Can one output have begun with both of these kept parts?"""
    return _may_begin(a, b) or _may_begin(b, a) or a.rstrip(" \t") == b.rstrip(" \t")


def _kept_parts_differ(a: dict, b: dict) -> bool:
    """Is it certain that these two runs' stdouts differ?

    False does not mean they agree.
    """
    (a_out, a_cut), (b_out, b_cut) = _kept_stdout(a), _kept_stdout(b)
    if a_cut and b_cut:
        return not _may_share(a_out, b_out)
    if a_cut:
        return not _may_begin(a_out, b_out)
    if b_cut:
        return not _may_begin(b_out, a_out)
    return a_out != b_out


def _ran(result: dict) -> bool:
    """Did the program run without failing?

    A provider reports `ok` false for any run over the output cap, so a run
    whose only trouble is the cap (OLE with no non-zero exit) still ran.
    """
    return bool(result.get("ok")) or (result.get("verdict") == "OLE"
                                      and result.get("exit_code") in (0, None))


def _never_started(result: dict) -> bool:
    """Is a runtime or compiler missing, or did the request fail another way?

    The executors say so in `error`. A language that runs through a shell script
    has none: there the shell exits with 127, its "command not found".
    """
    if result.get("ok") or result.get("timed_out"):
        return False
    return bool(result.get("error")) or (
        result.get("exit_code") == 127
        and result.get("language") in executor.registry.SHELL_WRAPPED)


#: How a language ends a program that got no more memory, in its runtime's own
#: words. The executor's verdict says it only where the memory was used: a request
#: that is refused at once, such as `[0] * 10**12`, ends the program with an
#: ordinary error. Python's has to end the traceback, and the line it came from may
#: not be a `raise`. In other languages, such as C, Ruby or C#, this is not
#: recognised, and the run counts as a failure of the program.
_NO_MEMORY_EXIT = re.compile(
    r"^Traceback \(most recent call last\):\n(?:.*\n)*?"
    r"(?:  File .*\n(?!    raise\b)(?:    .*\n)*)(?:MemoryError|[\w.]+MemoryError: Unable to allocate .*)\s*\Z"
    r"|^fatal error: (?:runtime: )?(?:out of memory|cannot allocate memory)[^\n]*\n(?:.*\n)*?goroutine \d+ "
    r'|^Exception in thread "[^"\n]*" java\.lang\.OutOfMemoryError\b', re.M)
#: The same for one that the runtime then ends with a signal.
_NO_MEMORY_SIGNAL = re.compile(
    r"^FATAL ERROR: .*JavaScript heap out of memory|^memory allocation of \d+ bytes failed"
    r"|^terminate called after throwing an instance of 'std::bad_alloc'"
    r"|terminating due to uncaught exception of type std::bad_alloc", re.M)


def _limited(run: dict) -> bool:
    """Was a failing run ended by a limit (time, memory, output, processor time,
    file size) or a kill from outside? That says nothing about the program."""
    if _ran(run):
        return False
    text, code = (run.get("stderr") or "").replace("\r\n", "\n"), run.get("exit_code")
    return (bool(run.get("timed_out")) or run.get("verdict") in ("TLE", "MLE")
            or (run.get("verdict") == "OLE" and not _left_by_itself(run))
            or code in (-9, -24, -25)  # SIGKILL, SIGXCPU, SIGXFSZ
            or text.rstrip().endswith("signal: killed")  # `go run`, of the program
            or (code == 1 and _NO_MEMORY_EXIT.search(text) is not None)
            or (_aborted(run) and _NO_MEMORY_SIGNAL.search(text) is not None))


def _left_by_itself(run: dict) -> bool:
    """Is it known that a run over the output cap failed by itself? The cap only cuts
    what is kept: the program runs on to its own exit code. Unknown is one that:

      - got a signal (from 128 a shell reports one)
      - wrote a stream as long as the sandbox lets a file grow, or whose sandbox had
        a lower limit than its own
      - has the exit code of a program that ran out of memory, 1 or in Go 2, while
        the part of stderr that would say so was cut
    """
    code, sizes = run.get("exit_code") or 0, (run.get("stdout_bytes"), run.get("stderr_bytes"))
    if (not 0 < code < 128 or _aborted(run)
            or any(size is None or size >= executor.FSIZE_LIMIT_BYTES for size in sizes)
            or "file_size_limit_clamped_to_hard_rlimit" in (run.get("unenforced") or ())):
        return False
    return not ((code == 1 or (code == 2 and run.get("language") == "go"))
                and (run.get("stderr") or "").endswith(_CUT_MARKERS))


def _whole_characters(run: dict) -> str:
    """The stdout of a stopped run without a character it was stopped inside, which
    reads as U+FFFD. One over the cap that ended with an exit code, not a signal,
    was not stopped inside one: there it is text that the program wrote."""
    out = run.get("stdout", "")
    ended = run.get("verdict") == "OLE" and 0 < (run.get("exit_code") or 0) < 128 and not _aborted(run)
    return out if ended else out.rstrip("\ufffd")


def _aborted(run: dict) -> bool:
    """Did a program abort? A signal is below 0. Windows has none: there it is a
    status from 0x80000000, 3 from the C library's `abort`, or 134 from Node."""
    code = run.get("exit_code")
    return code is not None and (code < 0 or code >= 0x80000000 or (
        code in (3, 134) and str(run.get("platform")).startswith("win")))


def _printed_all(run: dict) -> bool:
    """Is the stdout kept of a run all that the program prints? If it ended by
    itself, also with a failure. A crash can lose what was still in its buffer: a
    signal, below 0, or on Windows a status from 0xC0000000."""
    return not _limited(run) and 0 <= (run.get("exit_code") or 0) < 0xC0000000 and not _kept_stdout(run)[1]


def _stopped_after_other_text(a: dict, b: dict) -> bool:
    """Is it certain that two programs print different text, though a limit ended
    one or both? What a stopped program kept is a start of its output, or less: it
    can lose its buffer. One that ended by itself printed all it prints."""
    if not (_limited(a) or _limited(b)) or any(
            run.get("phase") == "compile" or run.get("output_error") or _never_started(run) for run in (a, b)):
        return False
    a_out, b_out = (_start_of(_whole_characters(run)) if _limited(run) and not _kept_stdout(run)[1]
                    else _kept_stdout(run)[0] for run in (a, b))
    if _printed_all(a):
        return not _may_begin(b_out, a_out)
    if _printed_all(b):
        return not _may_begin(a_out, b_out)
    return not _may_share(a_out, b_out)


def classify_case(a: dict, b: dict) -> tuple[str, str]:
    """Classify one (source_result, target_result) pair. Pure — no I/O.

    Returns (outcome, reason) where outcome is one of:

      "match"         positive evidence of equivalence: both programs RAN and
                      produced identical stdout.
      "mismatch"      positive evidence of NON-equivalence.
      "inconclusive"  no evidence either way. Critically, this is NOT a pass.

    The third outcome is the whole point. The previous implementation had only
    two, so every case had to be forced into one of them, and "both programs
    failed" was forced into "match" on the reasoning that they were in the same
    behaviour class. They are not: a Python ZeroDivisionError and a Go nil-map
    panic are both a non-zero exit with empty stdout, and so is a program that
    was never a translation of anything. Two failures are two absences of
    output, and an absence of output is not evidence.

    That mattered most in the case where the gate mattered most. If the source
    language's runtime is missing, the source fails on EVERY input, so every
    case "matched" and any LLM output whatsoever was certified as verified.
    """
    a_ok, b_ok = _ran(a), _ran(b)
    a_phase, b_phase = a.get("phase"), b.get("phase")

    # A known difference counts, whatever ended the programs after it.
    if _stopped_after_other_text(a, b):
        limit = "time limit" if a.get("timed_out") or b.get("timed_out") else "memory or other limit"
        return "mismatch", f"the outputs already differed before the {limit}"

    # A run that was stopped measured the limit, and one whose runtime is missing
    # measured the host, not the program. Only a compile that finished, and
    # failed, still says something beside either.
    unfinished = [f"{who} {'timed out' if run.get('timed_out') else 'could not be started'}"
                  for who, run in (("the source program", a), ("the translation", b))
                  if _unfinished(run)]
    if a.get("timed_out") and b.get("timed_out"):
        return "inconclusive", "both were stopped at the time limit, so nothing was compared"
    if unfinished and (_unfinished(b) or b_ok or b_phase != "compile"):
        return "inconclusive", f"{' and '.join(unfinished)}, so nothing was compared"

    # A source that will not even build gives nothing to compare against. Check
    # this BEFORE the target's compile status: if the source is broken, the
    # target's state tells us nothing about the translation.
    if not a_ok and a_phase == "compile":
        return "inconclusive", "the source program failed to compile; there is nothing to verify against"

    # A translation that does not compile is wrong, full stop. This is never
    # "the same behaviour" as anything — it is the single most common way an
    # LLM translation fails, and the old code scored it as a match whenever the
    # source happened to error too.
    if not b_ok and b_phase == "compile":
        return "mismatch", "the translation failed to compile"

    # What was not read can hold a difference, or explain one that is seen.
    unread = [who for who, run in (("the source program", a), ("the translation", b))
              if run.get("output_error")]
    if unread:
        return "inconclusive", (f"the output of {' and '.join(unread)} could only partly be read, "
                                "so it was not compared")

    # Only the first part of a cut output exists, so agreement on it says
    # nothing about the rest. A difference inside what both kept is certain.
    if a.get("output_truncated") or b.get("output_truncated"):
        # what a limit ended was looked at above: its stdout can be a start only
        if ((a_ok and b_ok) or not (a_ok or b_ok or _limited(a) or _limited(b))) and _kept_parts_differ(a, b):
            return "mismatch", (f"both {'ran' if a_ok else 'programs failed'}; "
                                "stdout differs in the part that was kept")
        if a_ok == b_ok:
            return "inconclusive", TRUNCATED_REASON

    if a_ok and b_ok:
        a_out, b_out = _normalize(a.get("stdout", "")), _normalize(b.get("stdout", ""))
        if a_out != b_out:
            return "mismatch", "both ran; stdout differs"
        if a_out == "":
            # Both succeeded and both produced NOTHING. Agreeing on an
            # absence of output is not evidence of a match: an exit-0 result
            # with empty stdout is indistinguishable here from one whose
            # output was silently lost (issue #42 — compare_execution saw
            # `node` return ok=True/False with empty stdout on windows-latest
            # while sibling languages produced real output from the same
            # snippet). Scoring two such results as a "match" would let that
            # race certify a translation, or a "winner", on exactly the case
            # where nothing was actually compared — the same blind spot as
            # "both failed" above, one level up: a program that never
            # produced output gives no more evidence than one that crashed.
            return "inconclusive", ("both programs succeeded but produced no "
                                    "output; an absence of output is not "
                                    "evidence of a match")
        if _UNDECODED in a_out:
            return "inconclusive", UNDECODED_REASON
        return "match", ""

    if b_ok and not a_ok and _limited(a):
        return "inconclusive", SOURCE_LIMIT_REASON

    if a_ok != b_ok:
        which = "the translation" if a_ok else "the source program"
        return "mismatch", f"{which} failed while the other succeeded"

    # What one of the two kept begins the other's, or it was dealt with above.
    if _limited(a) or _limited(b):
        return "inconclusive", LIMIT_REASON

    # Both failed at run time. What they printed first was read in full, so a
    # difference in it is one that a user of the port would see.
    if _normalize(a.get("stdout", "")) != _normalize(b.get("stdout", "")):
        return "mismatch", "both programs failed, after printing different output"
    if _UNDECODED in a.get("stdout", ""):
        return "inconclusive", UNDECODED_REASON

    # Possibly both "correctly" raise on this input — but nothing observable
    # here distinguishes that from two unrelated errors, so it is recorded as no
    # evidence rather than guessed either way.
    return "inconclusive", FAILED_REASON


#: Limits on what a caller may loosen, and how long the masks of one call may take in all.
MAX_MASKS, MAX_MASK_LENGTH = 20, 500
MAX_REL, MAX_ABS = 0.01, 1e-6
_MASK_SECONDS = 5


@dataclasses.dataclass(frozen=True)
class Rules:
    """What two outputs may differ in beyond `NORMALIZE_TOLERANCE`: nothing,
    unless the caller asked for it."""
    masks: tuple[str, ...] = ()
    tolerance: dict | None = None  # {"rel", "abs", "why"}
    #: how long each comparison with these masks took: `_MASK_SECONDS` is for all
    seconds: list[float] = dataclasses.field(default_factory=list, compare=False)

    def disclosed(self) -> dict:
        return {"masks_applied": list(self.masks), "tolerance_applied": self.tolerance}


STRICT = Rules()


class MaskError(Exception):
    """The masks could not be applied; `result` is the refusal to return."""

    def __init__(self, result: dict) -> None:
        super().__init__(result["error"])
        self.result = result


def rules_from(mask: list[str] | None, float_tolerance: dict | None) -> Rules:
    """The caller's options, checked. ValueError says what is wrong with them."""
    if mask is not None and (not isinstance(mask, list | tuple) or len(mask) > MAX_MASKS or not all(
            isinstance(m, str) and 0 < len(m) <= MAX_MASK_LENGTH for m in mask)):
        raise ValueError(f"mask must be a list of at most {MAX_MASKS} regular expressions of 1 to "
                         f"{MAX_MASK_LENGTH} characters")
    for pattern in mask or ():
        try:
            re.compile(pattern)
        except (re.error, RecursionError, OverflowError) as exc:
            raise ValueError(f"mask {pattern[:60]!r} is not a valid regular expression: {exc}") from exc
    if float_tolerance is None:
        return Rules(tuple(mask or ()))
    if not isinstance(float_tolerance, dict) or float_tolerance.keys() - {"rel", "abs", "why"}:
        raise ValueError("float_tolerance must be an object with rel, abs and why")
    bounds = {}
    for key, most in (("rel", MAX_REL), ("abs", MAX_ABS)):
        value = float_tolerance.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= most:  # nan too
            raise ValueError(f"float_tolerance {key} must be a number from 0 to {most}")
        bounds[key] = value
    why = float_tolerance.get("why")
    if not isinstance(why, str) or not why.strip():
        raise ValueError("float_tolerance needs a why: the reason this difference is acceptable")
    if not any(bounds.values()):
        raise ValueError("float_tolerance needs rel or abs above 0")
    return Rules(tuple(mask or ()), {**bounds, "why": why.strip()[:200]})


def _compared(a: dict, b: dict, rules: Rules) -> dict:
    """`comparison.compare` on two runs' stdout, under `rules`."""
    args = [_normalize(run.get("stdout", "")) for run in (a, b)]
    if rules == STRICT:
        return compare(*args)
    tolerance = rules.tolerance or {}
    args += [list(rules.masks), *(str(tolerance.get(key, 0)) for key in ("rel", "abs"))]
    if not rules.masks:
        return compare(*args)
    # The masks are the caller's, and one can take exponential time: run them
    # where they can be stopped.
    left = _MASK_SECONDS - sum(rules.seconds)
    outcome = {"code": errors.TIMEOUT} if left <= 0 else guarded.run_guarded(
        timed_compare, *args, cpu_seconds=2 * _MASK_SECONDS, wall_seconds=left)
    if not outcome.get("ok"):
        code = outcome.get("code", errors.INTERNAL)
        why = (f"they may take {_MASK_SECONDS}s in all, and were stopped"
               if code == errors.TIMEOUT else outcome.get("error"))
        raise MaskError(errors.error_result(code, f"the masks could not be applied: {why}"))
    rules.seconds.append(outcome["value"]["seconds"])
    return outcome["value"]["found"]


def judge(a: dict, b: dict, rules: Rules = STRICT) -> tuple[str, str, dict, dict]:
    """`classify_case` under `rules`: (outcome, reason, a, b), the runs with the
    text that was compared added as `compared` where that is not their stdout, and
    `compare`'s `noticed` with it."""
    if rules == STRICT or _ran(a) != _ran(b) or any(
            _unfinished(run) or run.get("phase") == "compile" for run in (a, b)):
        if rules != STRICT and (_limited(a) or _limited(b)):
            # as for a cut output: a mask or a number can reach over the place
            return (*classify_case({**a, "stdout": ""}, {**b, "stdout": ""}), a, b)
        return (*classify_case(a, b), a, b)
    if _kept_stdout(a)[1] or _kept_stdout(b)[1]:
        # a mask or a number can reach across the place where stdout was cut
        return "inconclusive", TRUNCATED_REASON, a, b
    found = _compared(a, b, rules)
    a, b = {**a, "compared": found["a"], "noticed": found["noticed"]}, {**b, "compared": found["b"]}
    if found["difference"]:
        a["difference"], b["difference"] = found["difference"]
    if found["same"]:  # what is left, that both printed something, is unchanged
        text = a.get("stdout", "")
        if not found["undecoded"]:  # a mask covers those bytes
            text = text.replace(_UNDECODED, "?")
        return (*classify_case({**a, "stdout": text}, {**b, "stdout": text}), a, b)
    return (*classify_case(a, b), a, b)


def around_difference(a: dict, b: dict) -> tuple[dict, dict, str]:
    """Two runs that `judge` found to differ, as `case_row` should show them: the
    part around the first difference in place of the start. And where that is, for
    the reason."""
    # Without the marker of an output that was cut, and with the spaces before it.
    texts = [_kept_stdout(run)[0] for run in (a, b)]
    if "difference" in a:
        places = a["difference"], b["difference"]
    elif texts[0] == texts[1]:
        return a, b, ""
    else:
        places = difference(*texts)
    shown = [{**run, "compared": place["shown"], "stdout": written_around(run.get("stdout", ""), text, place["written"])}
             for run, text, place in zip((a, b), texts, places, strict=True)]
    # Under a tolerance, numbers that are close enough can have different lengths.
    at, start = ([place[key] + 1 for place in places] for key in ("at", "start"))
    where = f"stdout differs from character {at[0]} on" + (f" ({at[1]} in the second)" if at[0] != at[1] else "")
    if max(start) > 1:
        where += f", and what is shown begins at character {start[0]}" + (f" ({start[1]} in the second)" if start[0] != start[1] else "")
    return shown[0], shown[1], where


def how_it_ended(run: dict) -> str:
    """How a run ended, if not well; else empty."""
    if run.get("ok"):
        return ""
    if run.get("timed_out"):
        return "was stopped at the time limit"
    code = _exit_code(run, run.get("language"))
    if run.get("language") == "go" and re.search(r"(?:^|\n)signal: [^\n]*\s*$", run.get("stderr") or ""):
        return "was killed by a signal"     # `go run` itself exits with 1
    if code:
        return f"was killed by signal {-code}" if code < 0 else f"exited with code {code}"
    return "printed more than the output limit" if run.get("verdict") == "OLE" else "did not finish"


def noticed(a: dict, b: dict, rules: Rules = STRICT) -> bool:
    """Would every change tried in two matching runs' output be noticed? `a` and
    `b` are as `judge` returned them."""
    return a["noticed"] if "noticed" in a else _compared(a, b, rules)["noticed"]


def _unfinished(result: dict) -> bool:
    return bool(result.get("timed_out")) or _never_started(result)


#: The end of a Python traceback that nothing caught, when it is all that follows:
#: a message of several lines cannot be told from what a program printed next.
_TRACEBACK_END = re.compile(r'(  File "[^\n]*\n)(\s[^\n]*\n)*[A-Za-z_][\w.]*(:[^\n]*)?')
#: What in a program's own source says that it may choose its exit code, or print
#: a stack itself. A word match, in comments too: a veto too many only costs PROVEN.
_NAMES_AN_EXIT = {
    "python3": r"exit|_exit|quit|SystemExit|traceback|logging|excepthook",
    "node": r"exit|exitCode|reallyExit", "deno": r"exit|exitCode", "typescript": r"exit|exitCode",
    "rust": r"exit|ExitCode|Termination", "go": r"Exit|debug|Stack",
    "java": r"exit|halt", "kotlin": r"exit|exitProcess|halt",
}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _exit_code(run: dict, language: str | None) -> int | None:
    """The program's own exit code. `go run` exits with 1 for any other than 0,
    and says on the last line of stderr which one it was."""
    if language == "go":
        # No longer than Windows' largest: a program can print any number itself.
        told = re.search(r"(?:^|\n)exit status (\d{1,10})\s*$", run.get("stderr") or "", re.ASCII)
        if told:
            return int(told[1])
    return run.get("exit_code")


def _crashed(run: dict, language: str | None, source_code: str) -> bool:
    """Does it look as if a program that failed was ended by an error it did not
    catch, or by a signal, rather than that it chose its exit code? By what each
    language itself prints then, unless its source names a way to exit
    (`_NAMES_AN_EXIT`), which can come after the same text. False also means
    "cannot be told"."""
    code = _exit_code(run, language)
    if code is None or run.get("timed_out"):
        return False
    if code < 0:  # a signal
        return True
    text = _ANSI.sub("", (run.get("stderr") or "").replace("\r\n", "\n")).rstrip("\n")
    last = text[text.rfind("\n") + 1:]
    if language == "go" and last.startswith("signal: "):
        return True
    if language not in _NAMES_AN_EXIT or re.search(rf"\b(?:{_NAMES_AN_EXIT[language]})\b", source_code):
        return False
    if language == "python3":
        before, header, after = text.rpartition("Traceback (most recent call last):\n")
        line_before = before.rstrip("\n").rpartition("\n")[2]
        return (code == 1 and bool(header) and (not before or before.endswith("\n"))
                # one from a thread, or from a destructor, does not end the program
                and not line_before.startswith("Exception ")
                and _TRACEBACK_END.fullmatch(after) is not None)
    if language == "node":
        return code == 1 and re.fullmatch(r"Node\.js v\d+\.\d+\.\d+\S*", last) is not None
    if language in ("deno", "typescript"):
        return code == 1 and last.startswith("    at ") and re.search(r"^error: Uncaught ", text, re.M) is not None
    if language == "rust":
        return code == 101 and re.search(r"^thread '.*' (\(\d+\) )?panicked at ", text, re.M) is not None
    if language == "go":
        return (code == 2 and re.search(r"^(panic|fatal error): ", text, re.M) is not None
                and re.search(r"^goroutine \d+ .*\[", text, re.M) is not None)
    return (code == 1 and re.search(r'^Exception in thread "main" ', text, re.M) is not None  # java, kotlin
            and re.match(r"\t(at |\.\.\. \d+ )", last) is not None)


def _failures_apart(a: dict, b: dict, outcome: str, languages: tuple[str, str]) -> str | None:
    """How the exit codes differ of two programs that both fail on an input, "" if
    they do not. None if they do not both fail, one was ended by a limit, they
    printed something else first (`outcome`, from `judge`, is then a mismatch) or
    were not read in full: such an input counts."""
    if outcome == "mismatch" or any(
            _ran(run) or _never_started(run) or run.get("output_truncated") or run.get("output_error")
            or _limited(run) for run in (a, b)):
        return None
    if a.get("phase") != b.get("phase"):
        return None
    code_a, code_b = (_exit_code(run, language) for run, language in zip((a, b), languages, strict=True))
    return "" if code_a == code_b else f"exit code {code_a} for the source program, {code_b} for the translation"


def _stderr(run: dict) -> str:
    """What a run wrote to stderr, without the name of its own folder, which is
    another one on every run."""
    text = run.get("stderr") or ""
    folder = run.get("workdir")
    return _normalize(text.replace(folder, "<dir>") if folder else text)


#: `generate_inputs`: how many inputs in all, by default and at most, and how long
#: may go by before no further one that the caller did not choose is started.
GENERATED_TOTAL, MAX_GENERATED_TOTAL = 20, 50
_GENERATED_SECONDS = 45

#: On how many differences the source is run again, to see whether it repeats itself.
_LOOKS = 3

#: How many inputs have to match before a result may say PROVEN.
PROVEN_MATCHES = 10

#: How much of an input a result shows.
_SHOWN_INPUT = 60


def _shown(text: str) -> str:
    """An input as a result shows it: its start, and how long it is if that is not all."""
    return text if len(text) <= _SHOWN_INPUT else f"{text[:_SHOWN_INPUT]}... ({len(text)} characters)"


@dataclasses.dataclass
class Evidence:
    """What `proof` needs beside a result, which shows only a part of each text."""
    matched: list[tuple[str, str]] = dataclasses.field(default_factory=list)  # (input, output)
    unsure: list[tuple[str, str]] = dataclasses.field(default_factory=list)  # (input, why inconclusive)
    chosen: bool = False  # did one of the caller's own inputs match?

    def why_unsure(self) -> list[str]:
        """One sentence with the reasons, how often each, and on which input first."""
        found: dict[str, list[str]] = {}
        for stdin, why in self.unsure:
            found.setdefault(why, []).append(stdin)
        return [f"{len(self.unsure)} input(s) were inconclusive: " + "; ".join(
            f"on {len(on)}, {why} (first input {_shown(on[0])!r})" for why, on in found.items())] if found else []


def proof(result: dict, evidence: Evidence) -> dict:
    """How much the evidence in `result` proves, beside `passed`: PROVEN, PARTLY
    (nothing differed, but less was shown than PROVEN asks) or NOT, and why. Of
    the inputs that matched, one that was given twice counts once, also if the two
    differ only in white space at the end. PROVEN takes a match on one of the
    caller's own inputs: generated ones may all end in one error message. It is about
    standard output on the inputs that were run, and nothing else.

    `proof` rather than `verdict`: in the result contract, `verdict` is how one
    program's run ended, and clients tell shapes apart by it.
    """
    different = len({stdin.rstrip() for stdin, _ in evidence.matched})
    outputs = len({text for _, text in evidence.matched})
    extra = result.get("generated_inputs") or {}
    aside, not_run = extra.get("set_aside", 0), extra.get("not_run", 0)
    apart = [f"on {found['count']} input(s), the first being {found['first_input']!r}, both programs "
             f"failed, but differently: {found['difference']}; `passed` does not count that" for found in result.get("failed_differently", ())]
    other = extra.get("other_exit_code", 0)
    silent = extra.get("no_output", 0)
    noted = [f"{aside - silent} generated input(s) on which both programs fail were set aside"
             + (f"; on {other} of them the source program appears to have crashed and the exit codes differ"
                if other else "")] if aside > silent else []
    if silent:
        noted.append(f"{silent} generated input(s) on which both programs printed nothing were set aside")
    unsure = evidence.why_unsure()
    counted = f"{different} different input(s) matched, with {outputs} different output(s)"
    left_out = [f"{not_run} generated input(s) were not run, for lack of time"] if not_run else []
    against = []
    if result["mismatched"]:
        against.append(f"{result['mismatched']} input(s) gave different output or a failure")
    if not result["matched"]:
        against.append("nothing matched, so nothing was shown")
    if result["self_check"]["passed"] is False:
        against.append(result["self_check"]["detail"])
    if against:
        return {"proof": "NOT", "proof_reasons": [
            *against, *([counted] if different else []), *unsure, *left_out, *apart, *noted]}
    canary = result.get("canary")
    short = []
    if different < PROVEN_MATCHES:
        short.append(f"{counted}, and PROVEN takes {PROVEN_MATCHES} different inputs")
    if outputs < 2:
        short.append("the source program printed the same output on every matched input, so the inputs may "
                     "all take one path through it: pass test_inputs in the program's own format")
    if not evidence.chosen:
        short.append("no input of the caller's matched: codecalc cannot know the program's input format, "
                     "so pass test_inputs in it")
    short += unsure
    if result["masks_applied"]:
        short.append(f"{len(result['masks_applied'])} mask(s) left text out of the comparison")
    if result["tolerance_applied"]:
        short.append("a float tolerance was used")
    if canary and canary["caught"] is not True:
        short.append(f"the canary was not caught: {canary['detail']}")
    short += left_out + apart
    if short:
        return {"proof": "PARTLY", "proof_reasons": [
            *short, *([counted] if different >= PROVEN_MATCHES else []), *noted]}
    return {"proof": "PROVEN", "proof_reasons": [
        (f"on {different} different inputs, with {outputs} different outputs, both programs gave the same "
         "standard output, and on none a different one; files, stderr and later runs were not compared"), *noted]}


def _port_alone(a: dict, b: dict) -> bool:
    """Was only the port `b` too slow, or not started? One that runs out of memory
    where the source succeeds is a mismatch already."""
    return _unfinished(b) and not (_unfinished(a) or _limited(a))


def left_unchecked(a: dict, b: dict) -> bool:
    """Did exactly one of the two get to finish, or was an output only partly read?"""
    return _unfinished(a) != _unfinished(b) or bool(a.get("output_error") or b.get("output_error"))


def self_check(matched: list[tuple[str, bool]]) -> dict:
    """Would the comparison have noticed a difference on each input it matched?
    `matched` is (input, `comparison.compare`'s `noticed`)."""
    blind = [name for name, noticed in matched if not noticed]
    if blind:
        return {"passed": False,
                "detail": (f"on {len(blind)} of {len(matched)} matched input(s), the first being "
                           f"{_shown(blind[0])!r}, a change to the output went unnoticed")}
    if not matched:
        return {"passed": None, "detail": "no input matched, so there was no match to check"}
    return {"passed": True,
            "detail": f"every change tried was noticed on all {len(matched)} matched input(s)"}


def aggregate(outcomes: list[tuple[str, str]], *, truncated: int = 0,
              unfinished: int = 0, matches: list[tuple[str, bool]] | None = None) -> dict:
    """Turn per-case outcomes into a verdict. Pure — no I/O.

    A translation passes only when there is REAL evidence for it: no mismatch,
    no match that the comparison would have given anything (`matches`, see
    `self_check`), no input whose output was cut (`truncated` counts those) or on which
    other evidence is missing (`unfinished`), and at least one
    case where both programs actually ran and agreed. A run
    that is entirely inconclusive fails with a reason, because "we could not
    check" and "we checked and it was fine" are different answers and the
    caller is entitled to know which one it got.

    `ok` is always True here — it means "the tool completed and produced a
    real answer", never the verdict. `passed=False` (a mismatch, or nothing
    conclusive) is still `ok=True`: the tool did its job and reported a real
    result, the same distinction `verify_optimization`'s own `{"ok": True,
    "accepted": False, ...}` early return already draws between completion
    and the claim being verified. This was a real omission, not a
    documented shape: `aggregate` never set the key at all before, which
    made `verify_translation`'s result the one shape in the published
    contract with no `ok` — fixed here instead of carved into the schema.
    """
    checked = self_check(matches or [])
    matched = sum(1 for o, _ in outcomes if o == "match")
    mismatched = sum(1 for o, _ in outcomes if o == "mismatch")
    inconclusive = sum(1 for o, _ in outcomes if o == "inconclusive")

    if mismatched:
        reason = f"{mismatched} of {len(outcomes)} test input(s) showed different behaviour"
        passed = False
    elif truncated:
        # A large input that was never checked must not hide behind the small
        # ones that were.
        reason = f"could not verify: on {truncated} of {len(outcomes)} test input(s) the {TRUNCATED_REASON}"
        passed = False
    elif unfinished:
        # A port that hangs, or cannot start, on one input must not pass on the others.
        reason = (f"could not verify: on {unfinished} of {len(outcomes)} test input(s) evidence is missing: "
                  "a program timed out, ran into another limit or could not be started, an output was only "
                  "partly read or is not UTF-8 text, or the source program did not repeat its own output")
        passed = False
    elif checked["passed"] is False:
        reason = f"could not verify: {checked['detail']}, so a match there says nothing"
        passed = False
    elif matched == 0:
        # Includes the empty-input case: verifying against nothing is not a pass.
        reason = ("could not verify: no test input produced a successful run of BOTH programs, "
                  "so nothing was actually compared")
        passed = False
    else:
        reason = None
        passed = True

    return {"ok": True, "passed": passed, "reason": reason, "matched": matched,
            "mismatched": mismatched, "inconclusive": inconclusive,
            "total": len(outcomes), "output_truncated": truncated, "self_check": checked}


def vanished_output_side(a: dict, b: dict) -> str | None:
    """Which side reported SUCCESS with no output while the other produced some,
    or failed with none while the other failed after producing some.

    `classify_case` already refuses to score two empty-but-ok results as a
    match, because an exit-0 run with no stdout cannot be distinguished from one
    whose output was lost (#42: `node` returns ok=True with empty stdout on
    windows-latest while sibling languages print normally from the same
    snippet). That reasoning was applied to BOTH sides being empty and not to
    ONE, so the one-sided case fell through to "both ran; stdout differs" and
    was reported as positive evidence of non-equivalence.

    It is not positive evidence. It is the same missing measurement, one level
    over — and it is what made the Windows translation gate flaky: a control
    whose four inputs all agree deterministically reported mismatched=1, then
    passed on re-run with no code change.

    Returning the side rather than a bool because the caller has to re-run
    exactly that one.
    """
    if bool(a.get("ok")) != bool(b.get("ok")) or _ran(a) != _ran(b):
        return None
    a_out, b_out = _normalize(a.get("stdout", "")), _normalize(b.get("stdout", ""))
    if a_out and not b_out:
        return "target"
    if b_out and not a_out:
        return "source"
    return None


def _side(run: dict, which: str) -> dict:
    """One program's half of a case. A request-level failure (no runtime, a
    timeout) carries `error`/`code`/`remedy`, by `errors.stamp_row`'s rule."""
    side = {"ok": bool(run.get("ok")), "phase": run.get("phase"),
            "stdout": run.get("compared", _normalize(run.get("stdout", "")))[:400],
            "stdout_raw": (run.get("stdout") or "")[:400],
            "stderr": (run.get("stderr") or "")[:200]}
    side.update({key: run[key] for key in ("error", "code", "remedy", "code_inferred") if run.get("error") and run.get(key)})
    return errors.stamp_row(side, timed_out=bool(run.get("timed_out")),
                            timeout_message=f"the {which} program timed out (wall-clock)")


def case_row(stdin: str, outcome: str, reason: str, a: dict, b: dict) -> dict:
    """What a verification result shows for one compared input."""
    return {
        "input": _shown(stdin),
        "outcome": outcome,
        "reason": reason,
        # Retained for callers that predate the three-way outcome. Only a
        # real "match" is true here; inconclusive is NOT a match.
        "match": outcome == "match",
        # "stdout" is the NORMALIZED string the match/mismatch decision was
        # made on; "stdout_raw" is exactly what the program wrote, before
        # NORMALIZE_TOLERANCE is applied. #286: the normalized string was
        # the ONLY evidence shown, so a match that folded a genuine
        # separator difference into agreement had nothing in the result
        # a reader could use to notice — both fields are now always
        # present, not only when they differ, so a reader never has to
        # guess whether normalization changed anything.
        "source": _side(a, "source"),
        "target": _side(b, "target"),
    }


def verify_translation(source: str, source_code: str, target: str,
                       target_code: str, test_inputs: list[str] | None,
                       timeout: int = 15, *, mask: list[str] | None = None,
                       float_tolerance: dict | None = None, generate_inputs: bool = False,
                       min_inputs: int | None = None, canary_code: str | None = None,
                       rules: Rules | None = None, evidence: Evidence | None = None) -> dict:
    """Run both versions on the same inputs and decide whether they agree.

    `mask` (regular expressions whose matches do not count) and
    `float_tolerance` ({"rel", "abs", "why"}) loosen the comparison. Both are off
    unless given, and the result names what was applied.

    Without `test_inputs` (None), the default ones are used. `generate_inputs`
    adds the default ones and generated ones (`input_gen`) to the caller's, up to
    `min_inputs` different inputs in all. One of those on which both programs
    fail, or both print nothing, is set aside: it says nothing about the port.
    Where they fail, their exit codes have to be equal for PROVEN, unless the
    source appears to have crashed (`_crashed`): it did not choose its code then. stderr does not
    count, as on a run that succeeds. The result is not PROVEN either if only the
    source runs out of time on one, but `passed` does not depend on that. Anything
    else counts, as on an input that the caller chose.

    `canary_code` is the port with a mistake put in on purpose, in the target's
    language. If no input tells it from the source, the inputs are too weak to
    show much about the port either. One that fails says nothing; see `_try_canary`.

    `rules`, for a caller in this package that goes on comparing, is `mask` and
    `float_tolerance` already checked, with the time that the masks have used, and
    `evidence` gets what a further `proof` needs.

    See classify_case/aggregate for the decision rules — they are separated out
    so they can be tested without a sandbox, two runtimes and a built binary.
    """
    try:
        rules = rules or rules_from(mask, float_tolerance)
        if min_inputs is not None and (not generate_inputs or isinstance(min_inputs, bool)
                                       or not 1 <= min_inputs <= MAX_GENERATED_TOTAL):
            raise ValueError(f"min_inputs must be from 1 to {MAX_GENERATED_TOTAL}, and needs "
                             "generate_inputs")
        if canary_code is not None and not canary_code.strip():
            raise ValueError("canary_code is empty: leave it out, or give a port with one deliberate mistake")
    except ValueError as exc:
        return errors.error_result(errors.VALIDATION, str(exc))
    extra = None
    if generate_inputs:
        given = list(test_inputs or [])
        total = min_inputs or GENERATED_TOTAL
        extra = [x for x in DEFAULT_EDGE_INPUTS if x not in given][:max(0, total - len(set(given)))]
        extra += input_gen.generated(given + extra, total, given)
    elif test_inputs is None:
        given = DEFAULT_EDGE_INPUTS
    else:
        given = test_inputs
    try:
        return _verify(source, source_code, target, target_code, given, extra, canary_code,
                       timeout, rules, evidence or Evidence(), own=bool(test_inputs))
    except MaskError as exc:
        return exc.result


def _verify(source: str, source_code: str, target: str, target_code: str,
            given: list[str], extra: list[str] | None, canary_code: str | None,
            timeout: int, rules: Rules, evidence: Evidence, own: bool) -> dict:
    cases = []
    outcomes: list[tuple[str, str]] = []
    matches = []
    truncated = unfinished = set_aside = not_run = other_code = no_output = 0
    looks, varied = 0, False  # how often the source was run again; did it ever print something else?
    languages = tuple(executor.registry.canonical(name) or name for name in (source, target))
    apart: dict[str, list[str]] = {}  # how both failed differently -> on which inputs
    canary = None if canary_code is None else {
        "caught": None, "input": None,
        "detail": "it was never compared: no input gave a result to compare"}
    try_canary, tried = canary_code is not None, 0  # and on how many inputs it was
    started = time.monotonic()
    for position, stdin in enumerate([*given, *(extra or [])]):
        generated = position >= len(given)
        if generated and time.monotonic() - started >= _GENERATED_SECONDS:
            not_run += 1
            continue
        a = _run(source, source_code, stdin, timeout)
        b = _run(target, target_code, stdin, timeout)
        outcome, reason, a, b = judge(a, b, rules)
        cut = bool(a.get("output_truncated") or b.get("output_truncated"))

        # One side succeeded and printed nothing while the other printed
        # something. Re-run THAT side once and let the two runs decide, rather
        # than reporting a missing measurement as a difference.
        #
        # The re-run is not a retry-until-green: a port that prints nothing is a
        # real divergence and must keep being reported as one. So the second run
        # is evidence about the FIRST, and only the two together produce a
        # verdict —
        #   still empty  -> reproducible, the mismatch stands (signal preserved)
        #   now non-empty -> the runtime is unstable on this input, which is not
        #                    evidence of equivalence either, so: inconclusive.
        #   not finished, or not all read -> still nothing measured: inconclusive.
        #
        # Adopting the second result silently would be the wrong fix: a runtime
        # that produces output only sometimes has not shown the ports agree.
        side = vanished_output_side(a, b) if outcome == "mismatch" else None
        last, moved = (a, b), False
        if side is not None:
            if side == "target":
                retry = _run(target, target_code, stdin, timeout)
            else:
                retry = _run(source, source_code, stdin, timeout)
            last = (a, retry) if side == "target" else (retry, b)
            cut = cut or bool(retry.get("output_truncated"))
            if _unfinished(retry) or retry.get("output_error"):
                outcome = "inconclusive"
                how = ("timed out" if retry.get("timed_out") else
                       "could not be started" if _unfinished(retry) else "was only partly read")
                reason = (f"the {side} produced no output on the first run, and a second run of "
                          f"the same input {how}, so nothing was compared")
            elif _normalize(retry.get("stdout", "")):
                outcome = "inconclusive"
                reason = (f"the {side} produced no output on the first run and "
                          "output on a second run of the same input; the runtime "
                          "is not deterministic here, so neither result is "
                          "evidence about the translation")
            else:
                reason = f"{reason} (the empty side was re-run and was empty again)"
        elif (outcome == "mismatch" and _ran(a) == _ran(b) and b.get("phase") != "compile"
              and (varied or looks < _LOOKS)
              and (time.monotonic() - started < _GENERATED_SECONDS or not (generated or looks))):
            # A difference says something only if the source repeats its own output.
            # Where it is seen not to, every further difference is checked. A source
            # that prints something else only rarely can still go unnoticed.
            looks += 1
            again = _run(source, source_code, stdin, timeout)
            moved = (_ran(again) == _ran(a) and vanished_output_side(a, again) is None
                     and judge(a, again, rules)[0] == "mismatch")
            varied = varied or moved
            if moved:
                outcome = "inconclusive"
                reason = "the source program does not repeat its own output, so nothing was compared"
        # an output that was lost once is no more than one that was only partly read
        lost = outcome == "inconclusive" and ((side is not None and not _ran(a)) or moved)
        difference = None if lost or reason == UNDECODED_REASON else _failures_apart(a, b, outcome, languages)
        why = reason
        nothing = (outcome == "inconclusive" and a.get("ok") and b.get("ok") and not cut
                   and not any(run.get("output_error") or _normalize(run.get("stdout", "")) for run in last))
        if generated and difference and _crashed(a, languages[0], source_code):
            other_code += 1
            reason += f" ({difference}; the source program appears to have crashed)"
            difference = ""
        elif not generated and difference == "" and _stderr(a) != _stderr(b):
            difference = f"stderr differs, with exit code {a.get('exit_code')} for both"
        if difference:
            reason += f" ({difference})"
            apart.setdefault(difference, []).append(stdin)
        if generated and (nothing or difference is not None):
            set_aside += 1  # neither takes it, and nobody asked them to
            no_output += nothing
            reason += "; a generated input, set aside"
            why = None
        elif outcome == "inconclusive":
            # Evidence is missing, unless both ended by themselves, in the same way. On
            # the caller's input that is no pass. On a generated one, which nobody asked
            # the source to take, it only costs PROVEN, but for a port that alone fails to end.
            agree = nothing or difference is not None
            unfinished += _port_alone(*last) or not (generated or agree)
        cut = cut and not generated
        if try_canary and _ran(a) and tried and time.monotonic() - started >= _GENERATED_SECONDS:
            # one that hangs takes the whole time limit on every input
            try_canary = False
            if canary["caught"] is False:
                canary.update(caught=None, detail=(
                    f"not certain: the first {tried} input(s) do not tell it from the source, "
                    "and there was no time to try it on the others"))
        elif try_canary and _ran(a):
            tried += 1
            try_canary = _try_canary(canary, target, canary_code, stdin, a, timeout, rules,
                                     lambda text=stdin: _run(source, source_code, text, timeout))
        truncated += cut  # once per input, whichever run was cut
        outcomes.append((outcome, reason))
        if outcome == "match":
            matches.append((stdin, noticed(a, b, rules)))
            evidence.matched.append((stdin, a["compared"] if rules.masks else _normalize(a.get("stdout", ""))))
            evidence.chosen = evidence.chosen or (own and not generated)
        elif outcome == "inconclusive" and why:
            evidence.unsure.append((stdin, why))
        cases.append(case_row(stdin, outcome, reason, a, b))
    result = {**aggregate(outcomes, truncated=truncated, unfinished=unfinished, matches=matches),
              **rules.disclosed(), "canary": canary,
              "failed_differently": [{"difference": how, "count": len(on), "first_input": _shown(on[0])}
                                     for how, on in apart.items()],
              "generated_inputs": None if extra is None else {
                  "inputs": [_shown(text) for text in extra], "set_aside": set_aside, "not_run": not_run,
                  "other_exit_code": other_code, "no_output": no_output}}
    return {**result, **proof(result, evidence), "cases": cases}


def _try_canary(canary: dict, language: str, code: str, stdin: str, source_run: dict,
                timeout: int, rules: Rules, run_source: Callable[[], dict]) -> bool:
    """Does this input tell the canary from the source? Updates `canary`, and
    returns whether to try it on a further input.

    Only a canary that runs, finishes and prints something else is caught, and
    only where the source gives its own output again: a program that prints the
    time would be told from itself. One that does not even run would be told from
    anything, by any input.
    """
    run = _run(language, code, stdin, timeout)
    if vanished_output_side(source_run, run) == "target":  # printed nothing, or it was lost
        run = _run(language, code, stdin, timeout)
    broken = again = None
    if _unfinished(run):
        again = run.get("timed_out")
        broken = "timed out" if again else "could not be started"
    elif not _ran(run) and run.get("phase") == "compile":
        broken = "does not compile"
    elif run.get("output_error"):
        broken = again = "was only partly read"
    elif not _ran(run):
        broken = again = "failed"
    elif vanished_output_side(source_run, run) == "target":
        broken = again = "printed nothing"
    if broken:
        canary.update(caught=None, detail=(
            f"invalid canary: it {broken} on input {_shown(stdin)!r}, and it has to run, finish and "
            "give a different answer to say anything about the inputs"))
        return bool(again)
    outcome = judge(source_run, run, rules)[0]
    if outcome == "mismatch":
        repeated = run_source()
        if not _ran(repeated) or judge(source_run, repeated, rules)[0] != "match":
            canary.update(caught=None, detail=(
                f"not certain: it differs on input {_shown(stdin)!r}, but there the source program "
                "does not repeat its own output"))
            return True
        canary.update(caught=True, input=_shown(stdin), detail="an input tells it from the source")
    elif outcome == "match" and not canary["detail"].startswith(("invalid", "not certain")):
        canary.update(caught=False, detail="no input tells it from the source: the inputs are too weak")
    return outcome != "mismatch"


def _pair_difference(a: tuple, b: tuple) -> str | None:
    """How two runs of one input certainly differ, each as (ran, stdout, cut).

    "content": the status or the set of lines differs. "order": the same lines
    in another order. "undetermined": they differ, but what was kept cannot say
    which of the two. None: no difference can be shown, which for a cut pair is
    not agreement.
    """
    (a_ran, a_out, a_cut), (b_ran, b_out, b_cut) = a, b
    if a_ran != b_ran:
        return "content"
    if a_cut and b_cut:
        return None if _may_share(a_out, b_out) else "undetermined"
    if a_cut or b_cut:
        part, whole = (a_out, b_out) if a_cut else (b_out, a_out)
        if _may_begin(part, whole):
            return None
        rest = collections.Counter(whole.split("\n"))
        # nothing but blank output may have followed, which drops the blank
        # lines at the end of `part` as well: then only the order differs
        if collections.Counter(part.rstrip(" \t\n").split("\n")) == rest:
            return "undetermined"
        # every line that was kept, the last perhaps unfinished, must be there
        *lines, last = part.split("\n")
        if collections.Counter(lines) - rest:
            return "content"
        rest -= collections.Counter(lines)
        # after a finished line, what was cut can be blank; spaces can end the line
        line = last.rstrip(" \t")
        return "undetermined" if not line or any(x == line or x.startswith(last) for x in rest) else "content"
    # `.split("\n")`, NOT `.splitlines()`: normalizing folds \r\n/\r to \n but
    # leaves VT/FF/FS/GS/RS/NEL/U+2028/U+2029 in place, and `.splitlines()`
    # would fold them into line breaks here, reintroducing #286.
    if a_out == b_out:
        return None
    return "order" if sorted(a_out.split("\n")) == sorted(b_out.split("\n")) else "content"


def _hidden_difference(seen: dict[str, tuple], pairs: list[tuple[str, str]]) -> dict:
    """Where outputs that look the same in their shown part are first proven to
    differ, taken from `pairs`, the ones that diverge. `seen` is as for
    `_pair_difference`."""
    stdout = {lang: run[1] for lang, run in seen.items()}
    offsets = []
    for x, y in pairs:
        (a, a_cut), (b, _) = sorted((seen[x][1:], seen[y][1:]), key=lambda o: len(o[0]))
        at = next((i for i, (c, d) in enumerate(zip(a, b, strict=False)) if c != d), None)
        if at is None:  # `b` only goes on: proof if `a` is whole
            if a_cut or not b[len(a):].strip("\n"):
                continue
            at = len(a)
        if a[:SHOWN_CHARS] == b[:SHOWN_CHARS]:
            offsets.append(at)
    if not offsets:
        return {}
    at = min(offsets)
    return {"differs_at": at,
            "excerpts": {lang: out[at:at + 80] for lang, out in stdout.items()}}


def compare_edge_cases(snippets: dict[str, str],
                       inputs: list[str] | None = None,
                       timeout: int = 15,
                       order_sensitive: bool = True) -> dict:
    """Run the same logic in N languages (snippets: {language: code}) on
    edge-case inputs; report where behavior diverges.

    order_sensitive (default True) matches _normalize/verify_translation's own
    comparison: stdout is compared line-for-line, in order. Output ordering
    (map/dict iteration, sort stability, concurrency) is one of the most
    common genuine divergences between ports, so it is reported by default
    rather than masked. Each divergence carries a "kind" of "content" (the
    line sets themselves differ, or ok-status differs), "order" (same
    lines, same ok-status, different order) or "undetermined" (certainly
    different, but too much was cut to say which) so an order-only difference
    is never silently folded into agreement. Pass order_sensitive=False to
    restore the old order-insensitive comparison (only "content" divergences
    are then reported).

    An input on which any language's run did not finish cleanly for a reason
    outside its program (output cut or only partly read, a timeout, no runtime)
    is listed in `inconclusive_inputs`: it was not fully compared, so its
    absence from `divergences` is not agreement. `output_truncated` counts those
    with cut output. Outputs that are whole are still compared whole there, and
    a cut one up to where it was cut. A run that never happened or was only
    partly read gives no divergence with any other. An ordinary failure of a
    program is compared like any other result.

    Offline-capable: no LLM needed, snippets must be provided per language.

    Like `compare_execution`, the OUTER `ok` is always `True` once the sweep
    ran (its only `ok: false` is the empty-snippets refusal above) — it means
    "this tool produced a real matrix", not "every language succeeded". A
    per-language run that failed for a REQUEST-level reason (no runtime
    installed, a timeout) carries `error`/`code`/`remedy` on its OWN entry in
    `results[i]["runs"][lang]`, via `errors.stamp_row` — the same rule
    `compare_execution`'s rows follow, including leaving an ordinary program
    failure (a real RTE/OLE `exit_code`, no request-level cause) with no
    `code` at all.
    """
    if not snippets:
        return {"ok": False, "error": "provide at least one {language: code} snippet"}
    inputs = inputs if inputs else DEFAULT_EDGE_INPUTS
    results = []
    divergences = []
    inconclusive = []
    truncated = 0
    for stdin in inputs:
        row = {"input": stdin[:60], "runs": {}}
        full_stdout = {}
        unfinished = False
        unread = set()  # never ran, or only partly read: no evidence of anything
        seen = {}  # language -> (ran, kept stdout, whether it was cut)
        for lang, code in snippets.items():
            r = _run(lang, code, stdin, timeout)
            unfinished = unfinished or any(
                r.get(key) for key in ("error", "timed_out", "output_error"))
            if r.get("output_error") or (r.get("error") and not r.get("timed_out")):
                unread.add(lang)
            full_stdout[lang] = _normalize(r.get("stdout", ""))
            seen[lang] = (_ran(r), *_kept_stdout(r))
            # "stdout" is normalized (NORMALIZE_TOLERANCE); "stdout_raw" is
            # exactly what the program wrote. Same reasoning as
            # verify_translation's per-case result (#286): the normalized
            # string alone erases whatever a separator-folding bug would have
            # hidden.
            run_entry = {
                "ok": r.get("ok"), "stdout": full_stdout[lang][:SHOWN_CHARS],
                "stdout_raw": (r.get("stdout") or "")[:300],
                "verdict": r.get("verdict"), "stderr": (r.get("stderr") or "")[:150],
                "output_truncated": bool(r.get("output_truncated")),
            }
            if r.get("error"):
                run_entry["error"] = r["error"]
            errors.stamp_row(
                run_entry, timed_out=bool(r.get("timed_out")),
                timeout_message=f"{lang} timed out after {timeout}s (wall-clock)",
            )
            row["runs"][lang] = run_entry
        cut = any(r["output_truncated"] for r in row["runs"].values())
        truncated += cut
        if cut or unfinished:
            inconclusive.append(stdin)
        kinds = {pair: _pair_difference(seen[pair[0]], seen[pair[1]])
                 for pair in itertools.combinations(
                     [lang for lang in row["runs"] if lang not in unread], 2)}
        diverging = {pair: kind for pair, kind in kinds.items()
                     if kind == "content" or (order_sensitive and kind)}
        if diverging:
            found = set(diverging.values())
            entry = {"input": stdin[:60],
                     "languages": list(row["runs"].keys()),
                     "kind": next(k for k in ("content", "undetermined", "order") if k in found),
                     "runs": row["runs"]}
            entry.update(_hidden_difference(seen, list(diverging)))
            divergences.append(entry)
        results.append(row)

    return {
        "ok": True,
        "inputs": inputs,
        "languages": list(snippets.keys()),
        "divergence_count": len(divergences),
        "results": results,
        "divergences": divergences,
        "output_truncated": truncated,
        "inconclusive_inputs": inconclusive,
    }
