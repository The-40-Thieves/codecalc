"""Two commands of a project's owner that run code: `judge` and `record`.

    codecalc project judge      run the ports that wait for a full check against
                                every case, hidden ones too, and save the verdicts
    codecalc project record     run an original function, show the person what
                                would be saved, and save it after a yes

Both go through the same steps:
  1. refuse where a program could not be closed in (`refusals`);
  2. start the process that runs the programs (confined.py);
  3. only then ask for the full key.
What a program was given and what it should have said is never printed by `judge`,
nor put into a file or an error. Nobody but a person gives these commands: no tool
of the server can, and `record`, which has to show the hidden cases, only works at a
terminal.
"""

from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import math
import os
import platform
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar
from uuid import UUID, uuid4

from codecalc import __version__, function_check
from codecalc import errors as codes
from codecalc.function_check import FunctionSpec
from codecalc.values import FloatRule, decode

from . import claims, confined, keys, record, recording
from .database import Row, Tx
from .errors import NotFound, ProjectError, TimedOut, Unavailable

T = TypeVar("T")

#: Of a file with code. The record's own limit for a text is far below.
_MAX_CODE = 4 * 1024 * 1024
#: Seconds for one program.
TIMEOUT = 15


class NotHere(ProjectError):
    """This command cannot be given on this computer, or not by this user."""

    code = codes.PERMISSION_DENIED


class ChooseOne(ProjectError):
    """What was given is for one port, and several are meant."""

    code = codes.VALIDATION


class CodeNotHere(ProjectError):
    """The code that was sent is not in this copy of the repository."""

    code = codes.VALIDATION


# ---- where these commands are refused ---------------------------------------

def refusals() -> str | None:
    """Why neither command can be given here, or None. Before the key is asked for."""
    return confined.missing() or _can_become_root()


def _can_become_root() -> str | None:
    """Such a user's programs can read any memory, this command's too."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if subprocess.run(["sudo", "-n", "true"], stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=20, check=False).returncode == 0:
            return ("this user can become root without a password (sudo), and so can every program it runs. If sudo only "
                    "remembers the password that you gave a moment ago, `sudo -k` ends that")
    # Whoever may talk to these is root in all but name.
    given = os.environ.get("DOCKER_HOST", "")
    for place in ("/var/run/docker.sock", "/run/docker.sock", "/run/podman/podman.sock", "/run/containerd/containerd.sock",
                  "/var/lib/incus/unix.socket", "/var/lib/lxd/unix.socket", "/var/snap/lxd/common/lxd/unix.socket",
                  given.removeprefix("unix://") if given.startswith("unix://") else ""):  # fmt: skip
        with contextlib.suppress(OSError):
            if place and Path(place).is_socket() and os.access(place, os.W_OK):
                return f"this user can start containers through {place}, and so become root"
    return None


@contextlib.contextmanager
def _opened(*, key_from_stdin: bool = False, language: str | None = None) -> Iterator[tuple[keys.OwnerDatabase, confined.Runner]]:
    """The database with the full key, and the runner, in the order that matters."""
    if why := refusals():
        raise NotHere(f"this command is not given here: {why}")
    # Before that anybody could take the silence for the question, and type the key where it shows.
    _say_now("Checking that programs can be closed in here"
             + ("" if key_from_stdin else ". Wait for the question before you type the key"))
    with confined.start() as runner:
        if language and language not in runner.languages:
            raise NotHere(runner.unable[language])
        if not runner.languages:
            raise NotHere(f"no language runs here under these rules: {'; '.join(runner.unable.values())}")
        with keys.owner_key(stdin=key_from_stdin) as db, function_check.running_with(runner.execute):
            yield db, runner


# ---- judging one port -------------------------------------------------------

@dataclass(frozen=True)
class Judged:
    verdict: str
    total: int
    matched: int
    mismatched: int
    trap_caught: bool
    output_cut: bool
    #: Holds a case: for the record's owners only.
    first_mismatch: dict[str, Any] | None
    #: Not one program came as far as the first call.
    never_loaded: bool
    #: Some program did not come as far as that, and not by the port's own fault.
    trouble: bool = False


def judge_port(port: FunctionSpec, cases: Iterable[Row], rule: FloatRule, *, timeout: int = TIMEOUT) -> Judged:
    """Every case in a program of its own. Runs through function_check.running_with.

    A trap is a case with a wrong answer. A port that is given it has to be found
    wrong; if it is not, this judge cannot tell right from wrong, and says neither."""
    function = function_check._checked(port)
    count = {"match": 0, "mismatch": 0, "inconclusive": 0}
    traps, first, cut, loaded, trouble = [], None, False, False, False
    for case in cases:
        outcome, reason, result = _one(function, case, rule, timeout)
        cut |= result.cut
        loaded |= not result.unstarted
        trouble |= result.unstarted and not result.wrong
        if case["origin"] == "trap":
            traps.append(outcome == "mismatch")
            continue
        count[outcome] += 1
        if outcome == "mismatch" and first is None:
            first = {"input": case["input"], "expected": case["expected"], "got": _short(result.text), "reason": _short(reason)}
    caught, total = bool(traps) and all(traps), sum(count.values())
    if caught and count["mismatch"]:
        verdict = "failed"
    elif caught and total and count["match"] == total:
        verdict = "passed"
    else:
        verdict = "inconclusive"
    return Judged(verdict, total, count["match"], count["mismatch"], caught, cut, first, not loaded, trouble)


def _one(function: function_check._Function, case: Row, rule: FloatRule, timeout: int
         ) -> tuple[str, str, function_check._Result]:
    nothing = function_check._Result()
    try:
        expected = function_check._Result(case["expected"], decode(case["expected"]))
        call = function.literals(decode(case["input"]))
    except ValueError as exc:
        return "inconclusive", f"the case cannot be used: {exc}", nothing
    try:
        found, _ = function_check._run_side(function, {0: call}, timeout, no_net=True)
        result = found[0]
        outcome, reason = function_check._classify(expected, result, rule)
    except (ValueError, RecursionError, MemoryError, OverflowError) as exc:
        # From what the program printed, so it is the port's doing.
        return "mismatch", f"the target gave something that cannot be read ({type(exc).__name__})", nothing
    return *function_check._need_whole_output(outcome, reason, expected, result), result


def _short(text: str | None, most: int = 2000) -> str | None:
    """Of what a program printed, as the database can keep it: it takes no NUL
    and no half of a character."""
    if text is None:
        return None
    text = "".join("\ufffd" if ch == "\0" or "\ud800" <= ch <= "\udfff" else ch for ch in text[:most + 1])
    return text if len(text) <= most else text[:most] + "..."


# ---- the code that is judged ------------------------------------------------

def port_code(repository: Path, check: claims.Check, sent_by: str) -> tuple[str, str]:
    """The text of the port, and its hash worked out from that very text.
    CodeNotHere unless it is exactly what was sent."""
    where = f"It was sent by {_plain(sent_by)}, commit {_plain(check.git_commit or 'not given')}"
    if check.file_path is None or check.file_path == claims.WITHHELD:
        raise CodeNotHere(f"the record does not say in which file the code is; a person has to look. {where}")
    name = _plain(check.file_path)
    data = _read_inside(repository, check.file_path)
    if data is None:
        raise CodeNotHere(f"{name} is not a file in this copy of the repository. {where}. Check that out first")
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise CodeNotHere(f"{name} is not text. {where}") from None
    found = record.source_hash(text)
    if found != check.code_hash:
        raise CodeNotHere(f"{name} is here, but it is not the code that was sent. {where}. Check that out first")
    return text, found


def _read_inside(folder: Path, path: str) -> bytes | None:
    """The file at `path` below `folder`, or None: also for one that is reached
    through a link or leaves the folder, since others wrote that path."""
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts or "\0" in path:
        return None
    here = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=here)
            os.close(here)
            here = deeper
        file = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=here)
    except OSError:
        return None
    finally:
        os.close(here)
    if not stat.S_ISREG(os.fstat(file).st_mode):
        os.close(file)
        return None
    with os.fdopen(file, "rb") as opened:
        data = opened.read(_MAX_CODE + 1)
    return data if len(data) <= _MAX_CODE else None


def _plain(text: str) -> str:
    """What others wrote, for a terminal: no control characters, not endless."""
    return "".join(ch if ch.isprintable() else "?" for ch in text[:200])


def port_name(language: str, name: str, code: str) -> str:
    """The function's name in the port. The original's if the port has it, or
    that name as the port's language usually writes it."""
    words = [word for part in name.split("_") for word in _words(part)]
    camel = "".join(word.capitalize() for word in words)
    for guess in (name, "_".join(words).lower(), camel[:1].lower() + camel[1:], camel):
        if guess and guess in _identifiers(code):
            return guess
    raise CodeNotHere(f"the {language} code has no function that is called {_plain(name)}, in any usual spelling. "
                      "Say what it is called with --function")


def _identifiers(code: str) -> set[str]:
    return {word for line in code.splitlines() for word in "".join(
        ch if ch.isalnum() or ch in "_$?!" else " " for ch in line).split()}


def _words(part: str) -> list[str]:
    out = [""]
    for before, ch in zip(" " + part, part, strict=False):
        if ch.isupper() and not before.isupper() and out[-1]:
            out.append("")
        out[-1] += ch
    return [word for word in out if word]


# ---- judge ------------------------------------------------------------------

#: Seconds. Verdicts are saved a multiple of this after the command began to read.
_FULL = 60


@dataclass(frozen=True)
class _Work:
    check: claims.Check
    unit: Row
    cases: record.CaseSet
    sent_by: str
    #: Other functions of the project that the original calls.
    calls: tuple[str, ...] = ()

    def fits(self, only: str | None, language: str | None) -> bool:
        place = f"{_tidy(self.unit['file_path'])}:{self.unit['name']}"
        return only in (None, place) and language in (None, self.check.language)

    def __str__(self) -> str:
        return f"{_plain(self.unit['name'])} ({self.check.language}, sent by {_plain(self.sent_by)})"


class _UndoneError(Exception):
    pass


def _owner_member(tx: Tx, project_id: UUID, languages: dict[str, str]) -> UUID:
    """Under a name of its own: this machine's guest has the plain one, and
    `join` would make an owner of it. The same goes for a guest, still there or
    removed, that was given the name that is used here."""
    name = plain = f"{platform.node()[:80] or 'computer'} (owner commands)"
    for number in itertools.count(2):
        access = tx.value("select access from codecalc.members where project_id = %s and name = %s", project_id, name)
        if access in (None, "owner"):
            return record.join(tx, project_id, name=name, kind="machine", languages=languages, quietly=True)
        name = f"{plain} {number}"
    raise AssertionError


def _read(tx: Tx, project_id: UUID | None, languages: dict[str, str]) -> tuple[UUID, list[_Work], list[_Work], int]:
    """All of one moment, and nothing is written: guests can read when a member
    came. The second list is for when none of the first can be judged. Last, how
    many wait besides these."""
    found = record.project(tx, project_id)["id"]
    claims._same_rules(tx, found)
    first: list[_Work] = []
    then: list[_Work] = []
    with contextlib.suppress(_UndoneError), tx.savepoint():
        for checks, out in zip(claims.all_checks(tx, _owner_member(tx, found, languages)), (first, then), strict=True):
            for check in checks:
                unit = tx.row("select name, file_path, params, returns from codecalc.units where id = %s", check.unit_id)
                calls = tx.rows("select n.name from codecalc.unit_dependencies d join codecalc.units n on n.id = d.depends_on "
                                "where d.unit_id = %s and n.id <> d.unit_id order by n.name", check.unit_id)
                sent_by = tx.value("select coalesce(m.name, 'a member that was removed') from codecalc.attempts a "
                                   "left join codecalc.members m on m.id = a.member_id where a.id = %s", check.attempt_id)
                out.append(_Work(check, unit or {}, record.case_set(tx, check.unit_id, scope="full"), sent_by,
                                 tuple(row["name"] for row in calls)))
        raise _UndoneError
    waiting = tx.value("select count(*) from codecalc.jobs where project_id = %s and status = 'checking'", found)
    return found, first, then, waiting - len(first) - len(then)


def _say_now(text: str) -> None:
    print(text, flush=True)


def judge(db: keys.OwnerDatabase, runner: confined.Runner, repository: Path, *, project_id: UUID | None = None,
          function: str | None = None, only: str | None = None, language: str | None = None, timeout: int = TIMEOUT,
          say: Callable[[str], None] = _say_now, counts: bool = False) -> bool:
    """Every check that waits now and that this computer can make, or those that `only`
    (path:name) and `language` choose. True if each got a verdict that settled its
    job, and none waits besides. `function` is for one port. `counts` is for a person: how many cases there are is not for agents,
    nor how long each port takes.

    HOW LONG A PORT RUNS IS UP TO THE PORT, and depends on the cases. So no time is
    saved from which a guest could tell it: all is read at once, all is saved at
    once, and in between there is no connection and only full minutes."""
    began = time.monotonic()
    project_id, first, then, others = db.run(lambda tx: _read(tx, project_id, runner.languages))
    db.disconnect()
    chosen = only is not None or language is not None
    works = [work for work in (*first, *then) if work.fits(only, language)]
    if chosen and not works:
        say("no port that you chose waits for a check that this computer can make now")
        return False
    if others and not chosen:
        say(f"{others} port(s) wait that this computer cannot judge now: their language does not run here, their function has "
            "to be recorded again, or a function that they call is not matched yet")
    if not works:
        say("nothing waits for a check that this computer can make now")
        return not others
    # A verdict on one says that it ran with the recorded ports of what it calls
    # (Run.built_on). Here only its own file is run, so there is none.
    left = [(work, (f"it calls {', '.join(map(_plain, work.calls))}. codecalc cannot yet run a port together with the recorded "
                    "ports of what it calls, so it goes on waiting")) for work in works if work.calls]
    works = [work for work in works if not work.calls]
    if function and len(works) > 1:
        raise ChooseOne("--function is for one port, and several wait: " + ", ".join(map(str, works))
                        + ". Choose one with --only PATH:NAME, and --language if it is there in several")
    if works:
        say("Nothing is saved before every port is judged. If you stop this command, nothing is.")
    settled = chosen or not others
    done: list[tuple[_Work, Judged, str, claims.Run]] = []
    for number, work in enumerate(works, 1):
        if counts:
            say(f"judging {number} of {len(works)}: {work}")
        try:
            done.append((work, *_judge_one(repository, runner, work, function, timeout)))
        except confined.CannotConfine as exc:
            # The runner itself. What else it would say is not to be trusted.
            raise confined.CannotConfine(f"{exc}. That was while {work} was judged. Nothing was saved") from None
        except Exception as exc:
            left.append((work, _why(exc)))
    if done:
        if counts:
            say("All are judged. They are saved at the next full minute")
        time.sleep(_until_full(time.monotonic() - began))
        with _saving("the verdicts"):
            saved = db.run(lambda tx: _save_all(tx, project_id, runner.languages, done))
        for (work, judged, *_), result in zip(done, saved, strict=True):
            if isinstance(result, str):
                left.append((work, result))
                continue
            line = _say_result(judged, result)
            settled = settled and result.outcome == "settled"
            if counts and result.outcome in ("settled", "waits"):
                line += f" ({judged.matched} of {judged.total} cases match)"
            say(f"{work}: {line}")
    if left:
        say("Not judged:")
        for work, why in left:
            say(f"  {work}: {why}")
    return settled and not left


#: What this command has saved. Whatever stops it later must not deny that.
_saved: list[str] = []


@contextlib.contextmanager
def _saving(what: str) -> Iterator[None]:
    """A Ctrl-C in here may come before or after the moment that counts."""
    try:
        yield
    except KeyboardInterrupt:
        raise TimedOut(f"stopped while it saved, so {what} may be saved or not, all or none. Give the command again to "
                       "see") from None
    _saved.append(what)


def _until_full(passed: float) -> float:
    """Seconds from now to the next full minute since the command began to read."""
    return (math.floor(passed / _FULL) + 1) * _FULL - passed


def _why(exc: Exception) -> str:
    """An error of ours never holds a case. What another one says may."""
    return str(exc) if isinstance(exc, ProjectError) else f"it could not be judged ({type(exc).__name__})"


def _judge_one(repository: Path, runner: confined.Runner, work: _Work, function: str | None, timeout: int
               ) -> tuple[Judged, str, claims.Run]:
    check, unit, given = work.check, work.unit, work.cases
    text, found = port_code(repository, check, work.sent_by)
    name = function or port_name(check.language, unit["name"], text)
    try:
        port = FunctionSpec(check.language, text, name, tuple(unit["params"]), unit["returns"])
        judged = judge_port(port, given.cases, FloatRule(**given.float_rule), timeout=timeout)
    except ValueError as exc:
        raise CodeNotHere(f"this code cannot be run as a function: {exc}") from None
    if judged.never_loaded:
        # It passed the visible cases somewhere, so this says more about this
        # computer or the name than about the port.
        raise CodeNotHere(f"the code does not compile or load here, with a function that is called {_plain(name)}. If it is "
                          "called something else, say so with --function")
    if judged.trouble and judged.verdict == "inconclusive":
        raise CodeNotHere("some of its programs did not start or compile in time here, so this says nothing about the port. "
                          "Give the command again, perhaps with a longer --timeout")
    uname = platform.uname()
    return judged, found, claims.Run(
        id=uuid4(), scope="full", verdict=judged.verdict, system=f"{uname.system} {uname.machine}",
        language_version=runner.languages[check.language], codecalc_version=__version__, source_hash=given.source_hash,
        case_set_hash=given.case_set_hash, float_rule=given.float_rule, rules_version=record.RULES_VERSION,
        cases_total=judged.total, cases_matched=judged.matched, cases_mismatched=judged.mismatched,
        output_cut=judged.output_cut, trap_caught=judged.trap_caught, first_mismatch=judged.first_mismatch,
        built_on=check.built_on)  # fmt: skip


def _save_all(tx: Tx, project_id: UUID, languages: dict[str, str], done: list[tuple[_Work, Judged, str, claims.Run]]
              ) -> list[claims.CheckResult | str]:
    """In one transaction, so that all have one time. Why, for one that is refused:
    it does not keep the others from being saved."""
    member, now = _owner_member(tx, project_id, languages), datetime.now(UTC)
    out: list[claims.CheckResult | str] = []
    for work, _, found, run in done:
        check = work.check
        try:
            with tx.savepoint():
                out.append(claims.submit_check(tx, member, check.job_id, check.attempt_id, found,
                                               replace(run, finished_at=now), reopening=check.reopening))
        except (ProjectError, ValueError) as exc:
            if getattr(exc, "retryable", False) or isinstance(exc, (TimedOut, Unavailable)):
                raise       # Not about this one. `run` begins again, or nothing is saved.
            out.append(_why(exc))
    return out


def _say_result(judged: Judged, result: claims.CheckResult) -> str:
    if result.outcome == "judge_again":
        return "something it was judged by changed meanwhile, so this run does not count. Give the command again"
    if result.outcome == "waits":
        return "passed, but a function that it calls is not matched yet. It has to be judged again then"
    if result.outcome == "too_late":
        return f"the job changed meanwhile and is `{result.job_status}`: this run did not decide it, and left it as it is"
    return f"{judged.verdict}; the job is now `{result.job_status}`"


# ---- record -----------------------------------------------------------------

def _commit_of(repository: Path, path: str, text: bytes) -> str:
    """The commit that holds exactly this file. Others have to find it."""
    # The repository's own settings can name programs. None is needed to read what
    # is there, so nothing is fetched, by no protocol, and no repository counts
    # that only lies inside another one.
    settings = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")} | {
        "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

    def git(*args: str) -> bytes | None:
        try:
            done = subprocess.run(["git", "-c", "safe.bareRepository=explicit", "-c", "protocol.allow=never",
                                   "-C", str(repository), *args], stdin=subprocess.DEVNULL, env=settings,
                                  capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout if done.returncode == 0 else None

    commit = git("rev-parse", "--verify", "HEAD^{commit}")
    if commit is None:
        raise CodeNotHere(f"{repository} is not a git repository with a commit")
    commit = commit.decode().strip()
    # `./`: from this folder, which may not be the top of the repository.
    saved = git("cat-file", "blob", f"{commit}:./{path}")
    if saved is None or saved.replace(b"\r\n", b"\n") != text.replace(b"\r\n", b"\n"):
        raise CodeNotHere(f"{_plain(path)} is not in the last commit as it is here. Commit it first, so that others can find it")
    return commit


def _inputs(spec: FunctionSpec, tests: str | None, inputs: str | None, generated: int, say: Callable[[str], None]
            ) -> list[recording.Input]:
    found = []
    if tests:
        from_tests = recording.inputs_from_tests(Path(tests).read_text(encoding="utf-8"), spec)
        found += from_tests.inputs
        for line, why in from_tests.skipped:
            say(f"{tests}:{line}: not used: {why}")
    if inputs:
        # Not splitlines: a text in JSON may hold U+2028 as it is.
        for number, line in enumerate(Path(inputs).read_text(encoding="utf-8").split("\n"), 1):
            if line.strip():
                try:
                    found.append(recording.Input(json.loads(line), "real"))
                except (ValueError, RecursionError) as exc:
                    raise ValueError(f"{inputs}:{number}: this is not JSON: {exc}") from None
    return [*found, *recording.edge_inputs(spec), *recording.generated_inputs(spec, generated)]


def _depends_on(tx: Tx, project_id: UUID, names: Iterable[str]) -> tuple[UUID, ...]:
    """`path:name` each."""
    out = []
    for name in names:
        path, _, function = name.rpartition(":")
        found = tx.value("select id from codecalc.units where project_id = %s and file_path = %s and name = %s",
                         project_id, _as_recorded(tx, project_id, _tidy(path), function), function)
        if found is None:
            raise NotFound(f"the project has no function {_plain(name)}. Record it first, as path:name")
        out.append(found)
    return tuple(out)


def _tidy(path: str) -> str:
    """One spelling for each file, since the path is part of what a function is known by: ./a//b.py is a/b.py."""
    return str(PurePosixPath(path)) if path else path


def _as_recorded(tx: Tx, project_id: UUID, path: str, function: str) -> str:
    """`path` (_tidy) in the spelling that this function has in the project. These
    commands write only tidy ones, but record.put_unit takes any."""
    found = [row["file_path"] for row in tx.rows("select file_path from codecalc.units where project_id = %s and name = %s "
                                                 "order by file_path", project_id, function) if _tidy(row["file_path"]) == path]
    if len(found) > 1:
        raise ChooseOne(f"the project has {_plain(function)} several times for one file: {', '.join(map(_plain, found))}. "
                        "Only one of them can be meant, so remove the others first")
    return found[0] if found else path


_HELP = ("yes: save exactly this. no: save nothing. drop 3 5: leave out these cases. "
         'mask [0, "user", "email"]: replace what is there in the first argument of every input, and run them again. '
         "show: all of it once more")


def review(plan: recording.Plan, ask: Callable[[str], str], say: Callable[[str], None], *,
           show_held_back: bool = False, seen: recording.Recorded = recording.Recorded(),  # noqa: B008 - frozen
           replace_existing: bool = False) -> recording.ConfirmedPlan | None:
    """Show the person everything that would be sent, and what of `seen` would be
    removed, until a yes or a no."""
    shown = None
    while True:
        if shown != plan.digest:
            preview = plan.preview()
            say(json.dumps(preview, indent=1, ensure_ascii=True))
            shown = preview["digest"]
            if gone := seen.besides(plan):
                say("REMOVED FROM THE PROJECT after a yes:" if replace_existing else
                    "RECORDED, and not in this list. A yes is refused without --replace, which removes them:")
                for text in gone:
                    say(f"  {json.dumps(text)}")        # Whole, as the new ones are shown.
        if named := plan.preview()["sent"]["shown_after_held_back"]:
            say("HELD BACK UNTIL NOW, and visible to agents after a yes:")
            for text in named:
                say(f"  {json.dumps(text)}")
        try:
            said = ask("Save this? (yes, no, drop, mask, show, help) ").strip()
        except EOFError:
            return None
        word, _, rest = said.partition(" ")
        try:
            if said == "yes":
                return recording.confirm(plan, shown)
            if said == "no":
                return None
            if said == "show":
                shown = None
            elif word == "drop" and rest:
                plan = recording.drop_cases(plan, map(int, rest.replace(",", " ").split()), show_held_back=show_held_back)
            elif word == "mask" and rest:
                path = json.loads(rest)
                if not isinstance(path, list):
                    raise ValueError('the path has to be a JSON list that starts with the position of an argument: [0, "email"]')
                plan = recording.mask_field(plan, path, show_held_back=show_held_back)
            else:
                say(_HELP)
        except (ValueError, RecursionError, recording.PlanRefused) as exc:
            say(f"not done: {exc}")


def _ask_person(prompt: str) -> str:
    print(prompt, end="", flush=True)
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line


# ---- the command line -------------------------------------------------------

def _whole(least: int, most: int) -> Callable[[str], int]:
    def number(text: str) -> int:
        value = int(text)
        if not least <= value <= most:
            raise argparse.ArgumentTypeError(f"a whole number from {least} to {most}")
        return value
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codecalc project", description="Commands for the owner of a shared project. "
                                     "They ask for the project's full key. See docs/project-keys.md.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for name, about in (("judge", "check the ports that wait against every case, hidden ones too"),
                        ("record", "record what an original function answers, after you have seen it")):
        one = commands.add_parser(name, help=about, description=about)
        one.add_argument("--project", type=UUID, help="its id; not needed if the database holds only one")
        one.add_argument("--repo", type=Path, default=Path(), help="the folder that the paths in the project start from")
        one.add_argument("--timeout", type=_whole(1, function_check.MAX_TIMEOUT), default=TIMEOUT, help="seconds for each program")
        if name == "judge":
            one.add_argument("--only", metavar="PATH:NAME", help="judge only the ports of this recorded function")
            one.add_argument("--language", choices=sorted(confined.LANGUAGES), help="judge only the ports in this language")
            one.add_argument("--function", help="what the port calls the function, if not as usual in its language. For one port")
            one.add_argument("--key-from-stdin", action="store_true", help="read the full key from a pipe")
            continue
        one.add_argument("file", help="the file with the function, inside --repo. It has to run by itself")
        one.add_argument("function", help="its name")
        one.add_argument("--language", required=True, choices=sorted(confined.LANGUAGES))
        one.add_argument("--param", action="append", default=[], metavar="TYPE", help="type of a parameter, one for each, in order")
        one.add_argument("--returns", required=True, metavar="TYPE")
        one.add_argument("--tests", metavar="FILE", help="a Python test file to take inputs from")
        one.add_argument("--inputs", metavar="FILE", help="more inputs: a JSON list of arguments on each line")
        one.add_argument("--generated", type=_whole(0, 200), default=30, metavar="N", help="how many inputs to make up")
        one.add_argument("--held-back", type=float, default=0.2, metavar="SHARE", help="share of cases that agents never see")
        calls = one.add_mutually_exclusive_group()
        calls.add_argument("--calls", action="append", metavar="PATH:NAME", help="a recorded function that this one calls. "
                           "Without this, those that are recorded stay")
        calls.add_argument("--no-calls", action="store_const", const=[], dest="calls", help="it calls none")
        one.add_argument("--position", type=_whole(0, 1_000_000), help="its place in the order of work. Without this it stays, "
                         "and is 0 for a new one")
        one.add_argument("--ulps", type=_whole(0, 1_000_000), help="how many steps apart two floats may be and still match. "
                         "Without this it stays, and is 0 for a new one")
        one.add_argument("--replace", action="store_true", help="remove recorded cases that are not in the new list")
        one.add_argument("--assume-stable", action="store_true", help="record it although it names a clock or a random source")
        one.add_argument("--show-held-back", action="store_true", help="let agents see inputs that were held back before")
    return parser


def main(argv: list[str]) -> int:
    """0: done. 1: something was left, refused or not settled, and it was said what. 2: not a
    command."""
    args = _parser().parse_args(argv)
    _saved.clear()
    try:
        return (_main_judge if args.command == "judge" else _main_record)(args)
    except KeyboardInterrupt:
        why = "stopped" if _saved else "stopped, and saved nothing"
    except Exception as exc:
        # An error of ours never holds a case. What another one says may.
        why = str(exc) if args.command == "record" or isinstance(exc, (ProjectError, OSError)) else (
            f"it failed with {type(exc).__name__}" + ("" if _saved else ", and saved nothing"))
        if isinstance(exc, Unavailable) and not exc.outcome_unknown and not _saved:
            why += ". Nothing was saved"
    if _saved:
        why += f". Before that, {_saved[-1]} had been saved"
    print(f"codecalc project {args.command}: {why}", file=sys.stderr)
    return 1


def _main_judge(args: argparse.Namespace) -> int:
    repository = args.repo.resolve(strict=True)
    with _opened(key_from_stdin=args.key_from_stdin, language=args.language) as (db, runner):
        _say_languages(runner)
        done = judge(db, runner, repository, project_id=args.project, function=args.function, only=_place(args.only),
                     language=args.language, timeout=args.timeout, counts=sys.stdout.isatty())
    return 0 if done else 1


def _place(name: str | None) -> str | None:
    """path:name, as it is recorded."""
    if name is None:
        return None
    path, _, function = name.rpartition(":")
    return f"{_tidy(path)}:{function}"


def _say_languages(runner: confined.Runner) -> None:
    for why in runner.unable.values():
        print(f"no ports in that language are judged here: {why}")


def _main_record(args: argparse.Namespace) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise NotHere("this command shows cases that agents must not see, so it works only at a terminal")
    repository = args.repo.resolve(strict=True)
    args.file = _tidy(args.file)
    data = _read_inside(repository, args.file)
    if data is None:
        raise CodeNotHere(f"{_plain(args.file)} is not a file inside {repository}. Give its path from that folder on, not "
                          "through a link")
    text = data.decode()
    if args.function not in _identifiers(text):
        raise CodeNotHere(f"{_plain(args.file)} has no function that is called {_plain(args.function)}")
    commit = _commit_of(repository, args.file, data)
    spec = FunctionSpec(args.language, text, args.function, tuple(args.param), args.returns)
    inputs = _inputs(spec, args.tests, args.inputs, args.generated, print)
    with _opened(language=args.language) as (db, _):
        def begin(tx: Tx) -> tuple[recording.Unit, recording.SavedSplit, recording.Recorded]:
            project_id = record.project(tx, args.project)["id"]
            path = _as_recorded(tx, project_id, args.file, args.function)
            seen = recording.recorded(tx, project_id, path, args.function)
            unit = recording.Unit(project_id, spec, path, commit, record.source_hash(text),
                                  seen.position if args.position is None else args.position,
                                  seen.depends_on if args.calls is None else _depends_on(tx, project_id, args.calls))
            return unit, recording.saved_split(tx, unit), seen

        unit, saved, seen = db.run(begin)
        rule = seen.float_rule if args.ulps is None else FloatRule(args.ulps)
        print("Running the original. What would be saved is shown after that.", flush=True)
        plan = recording.record(unit, inputs, float_rule=rule, held_back=args.held_back, timeout=args.timeout, saved=saved,
                                assume_stable=args.assume_stable, show_held_back=args.show_held_back)
        confirmed = review(plan, _ask_person, print, show_held_back=args.show_held_back, seen=seen, replace_existing=args.replace)
        if confirmed is None:
            print("nothing was saved")
            return 1
        try:
            with _saving("the cases"):
                done = db.run(lambda tx: recording.save(tx, confirmed, replace_existing=args.replace, seen=seen))
        except recording.ExistingCases as exc:
            raise CodeNotHere(f"{exc.count} recorded case(s) are not in this list. Nothing was saved. "
                              "Give the command with --replace to remove them") from None
        print(f"saved: {done.added} new case(s), {done.removed} removed")
    return 0
