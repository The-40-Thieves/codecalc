"""Finished results that the project has not confirmed yet, in a file on this machine.

A result is on disk before anything is sent, so a dropped connection, a claimed
project, a crash or a power cut costs no work. It is sent under the ids it was
saved with, so sending it twice stores it once.

    save      on disk when it returns
    send      everything that waits, oldest first
    deliver   save, send, and what became of this one

STATES
    waiting   not known to be in the project
    sent      the project answered. Kept for a week, for whoever waits for the answer
    refused   the project will never take it. Kept, with the reason, until a
              person deletes the file or `retry` puts it back in line

ONE SENDER AT A TIME. Two codecalc processes would otherwise both send everything
that waits, and one could write down a refusal over the other's success. The
others wait, and find their answer in the file if the sender sent theirs too.

THE FILE HOLDS NO KEY, and only its owner can read it. That keeps other users
out, not programs of the same user. What is read back is therefore checked like
any input: types, ranges, and the layout of the file. Claim, hashes and rules are
checked by `claims.submit`. What no check finds is a well-formed result that says
"passed" and was written by somebody else. Against that there is only the rule for
keys: `send` passes `keys.allow`, which refuses any but a guest's key. With that a
program under test could forge a result; it can only say that the visible cases passed, and
then an owner runs all of them. An agent that runs commands as this user can
write here, as it can read the key.

NO FULL RUN. It knows hidden cases, and a program that codecalc runs can read this
file. `save` refuses one, and one that is in the file all the same is not sent.
Whoever judges against hidden cases writes to the project directly.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import cache
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from codecalc import errors as codes
from codecalc.run_supervisor import _close_lock, _lock_file

from . import claims
from .claims import Attempt, Run, Submission
from .database import Database, Tx, to_json
from .errors import (
    AccessRefused,
    ConstraintBroken,
    NotAllowed,
    NotCurrent,
    NotFound,
    ProjectError,
    TimedOut,
    Unavailable,
)

#: How long an answer is kept for whoever may still ask for it.
_KEEP_SENT_S = 7 * 24 * 3600
#: Sendings of one result when the connection drops while the project saves it.
_SENDINGS = 4
#: How long to wait for a row that somebody else holds. Short: the other jobs'
#: results wait behind it, and this one is sent again next time.
_ROW_WAIT_MS = 1000
#: How long to wait for another process that is writing to the file.
_BUSY_S = 30


class OutboxUnusable(ProjectError):
    """The local file cannot be read or written. From `save`: the result is NOT
    on disk, and the caller holds the only copy."""

    code = codes.RESOURCE_EXHAUSTED


class ProjectClaimed(AccessRefused):
    """An anonymous project refused its password: somebody claimed it, which ends
    the old one at once. Nothing is lost; the new address goes to `project_join`."""


class WrongDatabase(ProjectError):
    """The address leads to a database without this project. Nothing was sent."""

    code = codes.VALIDATION


@dataclass(frozen=True)
class Result:
    """Everything `claims.submit` needs."""

    member_id: UUID
    job_id: UUID
    claim_number: int
    attempt: Attempt
    run: Run


@dataclass(frozen=True)
class Answer:
    submission: Submission
    #: Only for `claim_lost`: the job was free to be claimed when this was sent.
    can_claim_again: bool = False

    @property
    def advice(self) -> str | None:
        """What to do about a result that came too late to count."""
        if self.submission.outcome != "claim_lost":
            return None
        kept = "the claim had ended, so this attempt is stored as evidence and did not change the job"
        if self.can_claim_again:
            return f"{kept}. The job is still open: claim it again and submit the same code to use the work"
        return f"{kept}, which is now: {self.submission.job_status}"


@dataclass(frozen=True)
class Refused:
    attempt_id: str
    #: Never the content of a case.
    reason: str
    #: This machine's clock.
    saved_at: float
    #: None when what is in the file is not a result.
    result: Result | None


@dataclass
class Sent:
    """What one `send` did, by attempt id."""

    answers: dict[UUID, Answer] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)
    #: Results still waiting afterwards.
    waiting: int = 0
    #: Why it stopped, when something is still waiting.
    problem: Exception | None = None


@dataclass(frozen=True)
class Delivery:
    state: Literal["sent", "waiting", "refused"]
    #: When sent.
    answer: Answer | None = None
    #: When refused.
    reason: str | None = None
    #: When waiting. The result is safe; `send` tries again.
    problem: Exception | None = None


# ---- a result as text ------------------------------------------------------
# Field by field, both ways, because the file may have been changed. Pickle would
# run what it reads. A number that Postgres has no room for is stopped here: the
# project would answer it like a defect of codecalc, and block what is behind it.

def _text(value: Any) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("not a text that can be stored")
    value.encode()      # a lone surrogate raises UnicodeEncodeError, a ValueError
    return value


def _up_to(most: int) -> Callable[[Any], str]:
    def read(value: Any) -> str:
        if len(_text(value)) > most:
            raise ValueError(f"longer than {most} characters")
        return value
    return read


def _commit(value: Any) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", _text(value)):
        raise ValueError("not a whole commit id: 40 or 64 hex digits, in lower case")
    return value


def _hash(value: Any) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", _text(value)):
        raise ValueError("not `sha256:` and 64 hex digits, in lower case")
    return value


def _uuid(value: Any) -> UUID:
    if str(UUID(_text(value))) != value:
        raise ValueError("not an id")
    return UUID(value)


def _whole(bits: int) -> Callable[[Any], int]:
    def read(value: Any) -> int:
        if type(value) is not int or not 0 <= value < 2 ** (bits - 1):
            raise ValueError("not a number in range")
        return value
    return read


def _money(value: Any) -> Decimal:
    try:
        amount = Decimal(_text(value))
    except InvalidOperation:
        raise ValueError("not an amount") from None
    if not (amount.is_finite() and 0 <= amount <= 999_999):
        raise ValueError("not an amount in range")
    return amount


def _moment(value: Any) -> datetime:
    moment = datetime.fromisoformat(_text(value))
    if moment.tzinfo is None:
        raise ValueError("a time without a time zone")
    return moment


def _flag(value: Any) -> bool:
    if type(value) is not bool:
        raise ValueError("not true or false")
    return value


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("not an object")
    to_json(value)
    return value


def _one_of(*known: str) -> Callable[[Any], Any]:
    def read(value: Any) -> str:
        if value not in known:
            raise ValueError(f"not one of {', '.join(known)}")
        return value
    return read


def _visible(value: Any) -> str:
    if value != "visible":
        raise ValueError("a full run is not kept here, because it can hold a hidden case" if value == "full"
                         else "not a scope")
    return value


def _maybe(read: Callable[[Any], Any]) -> Callable[[Any], Any]:
    return lambda value: None if value is None else read(value)


def _made(kind: type, readers: dict[str, Callable[[Any], Any]]) -> Callable[[Any], Any]:
    def read(value: Any) -> Any:
        if not isinstance(value, dict) or value.keys() != readers.keys():
            raise ValueError(f"not the fields of {kind.__name__}")
        made = {}
        for name, reader in readers.items():
            try:
                made[name] = reader(value[name])
            except ValueError as exc:
                raise ValueError(f"{name}: {exc}") from None
        return kind(**made)
    return read


_READ_ATTEMPT = _made(Attempt, {
    "id": _uuid, "route": _one_of("direct", "description", "middle_language", "team"), "code_hash": _hash,
    "model": _maybe(_up_to(claims.MAX_TEXT)), "file_path": _maybe(_up_to(claims.MAX_PATH)),
    "git_commit": _maybe(_commit),
    "tokens": _maybe(_whole(64)), "cost_usd": _maybe(_money)})
_READ_RUN = _made(Run, {
    "id": _uuid, "scope": _visible, "verdict": _one_of("passed", "failed", "inconclusive"),
    "system": _up_to(claims.MAX_TEXT), "language_version": _up_to(claims.MAX_TEXT),
    "codecalc_version": _up_to(claims.MAX_TEXT), "source_hash": _text,
    "case_set_hash": _text, "float_rule": _object, "rules_version": _whole(32), "cases_total": _whole(32),
    "cases_matched": _whole(32), "cases_mismatched": _whole(32), "output_cut": _flag,
    "trap_caught": _maybe(_flag), "first_mismatch": _maybe(_object), "finished_at": _maybe(_moment)})
_READ_RESULT = _made(Result, {
    "member_id": _uuid, "job_id": _uuid, "claim_number": _whole(64), "attempt": _READ_ATTEMPT, "run": _READ_RUN})
_READ_ANSWER = _made(Answer, {
    "submission": _made(Submission, {
        "outcome": _one_of("counted", "judge_again", "claim_lost"), "job_status": _text,
        "try_number": _maybe(_whole(32)), "tries_used": _whole(32), "tries_per_job": _whole(32),
        "already_saved": _flag}),
    "can_claim_again": _flag})


def _plain(value: Any) -> str:
    if isinstance(value, (UUID, Decimal)):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise ValueError(f"a {type(value).__name__} cannot be stored")


def _encode(value: Result | Answer) -> str:
    return json.dumps(asdict(value), default=_plain, allow_nan=False)


def _decode(text: Any, read: Callable[[Any], Any]) -> Any:
    """ValueError for anything that `_encode` would not have written."""
    try:
        return read(json.loads(_text(text)))
    except RecursionError:
        raise ValueError("nested too deeply") from None


# ---- the file --------------------------------------------------------------

_LAYOUT = (
    ("create table results (seq integer primary key autoincrement, attempt_id text not null unique, "
     "body text not null, state text not null check (state in ('waiting', 'sent', 'refused')), "
     "answer text, reason text, saved_at real not null, settled_at real)"),
    "create index results_by_state on results (state, seq)",
    "create table about (name text primary key, value text not null)",
)
_LAYOUT_SQL = "select type, name, sql from sqlite_master order by name"


@cache
def _expected_layout() -> list[tuple]:
    con = sqlite3.connect(":memory:")
    try:
        for statement in _LAYOUT:
            con.execute(statement)
        return con.execute(_LAYOUT_SQL).fetchall()
    finally:
        con.close()


def _path(project_id: UUID) -> Path:
    if not isinstance(project_id, UUID):
        raise TypeError("a project id is a UUID")
    return Path.home() / ".codecalc" / "outbox" / f"{project_id}.db"


def _check(path: Path, kind: Callable[[int], bool], forbidden: int) -> None:
    """lstat, never open: closing a second handle to a database file would drop
    the locks that SQLite holds on it in another thread."""
    about = path.lstat()
    if not kind(about.st_mode):
        problem = "is a link, or not what it should be"
    elif not hasattr(os, "geteuid"):
        return      # Windows: the mode says nothing there; the file has the rights of the user's profile
    elif about.st_uid != os.geteuid():
        problem = "belongs to another user"
    elif about.st_mode & forbidden:
        problem = "is open to other users. Take their rights away with chmod"
    else:
        return
    raise OutboxUnusable(f"{path} {problem}")


def _sync_folder(path: Path) -> None:
    """A new name in a folder survives a power cut only after this."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=_BUSY_S, isolation_level=None)
    # A commit returns when the data is on the disk, and so is the removal of the
    # journal (that is `extra`): without it a power cut could undo the commit.
    for setting in ("journal_mode = delete", "synchronous = extra", "fullfsync = on", "trusted_schema = off"):
        con.execute(f"pragma {setting}")
    return con


def _create(path: Path) -> None:
    """Built under another name and then linked, so that whoever sees the file
    sees all of it, and two processes that make it at once end with one."""
    folder, base = path.parent, path.parent.parent
    base.mkdir(mode=0o755, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    _check(base, stat.S_ISDIR, 0o022)
    _check(folder, stat.S_ISDIR, 0o077)
    _sync_folder(base.parent)
    _sync_folder(base)
    new = folder / f".new-{secrets.token_hex(8)}"
    try:
        os.close(os.open(new, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        con = _connect(new)
        try:
            con.execute("begin")
            for statement in _LAYOUT:
                con.execute(statement)
            con.execute("commit")
        finally:
            con.close()
        try:
            os.link(new, path)
        except FileExistsError:
            pass        # another process made it first, with the same layout
    finally:
        new.unlink(missing_ok=True)
    _sync_folder(folder)


@contextmanager
def _open(project_id: UUID, *, make: bool = False) -> Iterator[sqlite3.Connection | None]:
    """The file; None if there is none and `make` is off. A connection for each
    use, so that none is open when codecalc forks."""
    path = _path(project_id)
    con = None
    try:
        if not path.is_symlink() and not path.exists():
            if not make:
                yield None
                return
            _create(path)
        _check(path.parent, stat.S_ISDIR, 0o077)
        _check(path, stat.S_ISREG, 0o077)
        con = _connect(path)
        if con.execute(_LAYOUT_SQL).fetchall() != _expected_layout():
            raise OutboxUnusable(f"{path} was written by another version of codecalc, or changed by something else")
        yield con
    except (sqlite3.Error, OSError) as exc:
        raise OutboxUnusable(f"the results kept in {path} cannot be read or written: {exc}") from None
    finally:
        if con is not None:
            con.close()


@contextmanager
def _writing(con: sqlite3.Connection) -> Iterator[None]:
    con.execute("begin immediate")
    try:
        yield
        con.execute("commit")
    except BaseException:
        if con.in_transaction:
            con.execute("rollback")
        raise


def save(project_id: UUID, result: Result) -> int:
    """Its place in line. When this returns, the result is on disk. The same
    result again is the same place.

    ValueError when it is not one that can be sent, or its attempt id was used for
    another; OutboxUnusable when the disk is full or the file is damaged."""
    text = _encode(result)
    if _decode(text, _READ_RESULT) != result:
        raise ValueError("this result would not come back from the file as it is")
    with _open(project_id, make=True) as con, _writing(con):
        have = con.execute("select seq, body from results where attempt_id = ?", (str(result.attempt.id),)).fetchone()
        if have is None:
            return con.execute("insert into results (attempt_id, body, state, saved_at) values (?, ?, 'waiting', ?)",
                               (str(result.attempt.id), text, time.time())).lastrowid
        if have[1] != text:
            raise ValueError(f"attempt id {result.attempt.id} is already used for something else")
        return have[0]


def waiting(project_id: UUID) -> int:
    """How many results the project does not have yet, as far as we know."""
    with _open(project_id) as con:
        return 0 if con is None else con.execute("select count(*) from results where state = 'waiting'").fetchone()[0]


def refused(project_id: UUID) -> list[Refused]:
    """What the project will never take, oldest first."""
    with _open(project_id) as con:
        rows = [] if con is None else con.execute(
            "select attempt_id, reason, saved_at, body from results where state = 'refused' order by seq").fetchall()
    found = []
    for attempt_id, reason, saved_at, body in rows:
        try:
            result = _read(attempt_id, body)
        except ValueError:
            result = None
        found.append(Refused(attempt_id, reason, saved_at, result))
    return found


def retry(project_id: UUID, attempt_id: UUID | str) -> bool:
    """Put a refused result back in line, in its old place. False if it was not
    refused. For a person who removed the reason."""
    with _open(project_id) as con:
        if con is None:
            return False
        with _writing(con):
            return con.execute("update results set state = 'waiting', reason = null, settled_at = null "
                               "where attempt_id = ? and state = 'refused'", (str(attempt_id),)).rowcount == 1


def remember_host(project_id: UUID, host: str) -> None:
    """`projects.host`, for the day the project no longer lets us in to read it.
    Call it on starting and joining; `send` keeps it up to date."""
    with _open(project_id, make=True) as con, _writing(con):
        con.execute("insert into about values ('host', ?) on conflict (name) do update set value = excluded.value",
                    (_text(host),))


def explain(project_id: UUID, exc: Exception) -> Exception:
    """`exc`, or ProjectClaimed when that is what it means. For every use of the
    project, not only for sending."""
    if not isinstance(exc, AccessRefused):
        return exc
    try:
        host = _host(project_id)
    except OutboxUnusable:
        return exc
    if host != "neon_anonymous":
        return exc
    return ProjectClaimed("this project was claimed, reconnect: join it again with its new address. "
                          "Finished results are kept on this machine and are sent then")


def _host(project_id: UUID) -> str | None:
    with _open(project_id) as con:
        row = con and con.execute("select value from about where name = 'host'").fetchone()
    return row[0] if row else None


def _read(attempt_id: Any, body: Any) -> Result:
    result = _decode(body, _READ_RESULT)
    if str(result.attempt.id) != attempt_id:
        raise ValueError("the attempt id is another one")
    return result


# ---- sending ---------------------------------------------------------------

class _Stop(Exception):
    """Nothing more can be sent now. The cause is the first argument."""


class _Busy(Exception):
    """Somebody else holds a row that this result needs. The cause is the first argument."""


def _allow(db: Database, project_id: UUID) -> None:
    """The gate for every use of a key. Imported here, so that a codecalc without
    it sends nothing."""
    from . import keys
    try:
        keys.allow(db.address, project_id)
    except AccessRefused as exc:
        raise _Stop(exc) from None


def deliver(db: Database, project_id: UUID, result: Result, *, wait_s: float = 30) -> Delivery:
    """Save a result, send all that waits, and say what became of this one.

    Raises only when it could not be saved; see `save`. Everything after that is
    in the Delivery."""
    seq = save(project_id, result)
    sent = _send(db, project_id, wait_s, seq)
    try:
        with _open(project_id) as con:
            row = con and con.execute("select state, answer, reason from results where seq = ?", (seq,)).fetchone()
    except OutboxUnusable as exc:
        return Delivery("waiting", problem=sent.problem or exc)
    if not row:
        return Delivery("waiting", problem=OutboxUnusable(f"{_path(project_id)} was removed or replaced"))
    state, answer, reason = row
    if state == "sent":
        try:
            return Delivery("sent", answer=_decode(answer, _READ_ANSWER))
        except ValueError:
            return Delivery("sent")     # it did arrive; `project_status` knows the job
    return Delivery(state, reason=reason, problem=sent.problem if state == "waiting" else None)


def send(db: Database, project_id: UUID, *, wait_s: float = 30) -> Sent:
    """Send everything that waits, oldest first. Call it after reconnecting, with
    the new Database, and whenever the project was reached again.

    Does not raise for what can go wrong with the project or the file: `problem`
    says why something is still waiting. `wait_s` is how long to wait while
    another codecalc on this machine is sending."""
    return _send(db, project_id, wait_s, None)


def _send(db: Database, project_id: UUID, wait_s: float, wanted: int | None) -> Sent:
    sent = Sent()
    try:
        _allow(db, project_id)
        until = time.monotonic() + wait_s
        # Again after unlocking, for one that was saved after the last look by a
        # process that then found the lock taken and did not wait.
        while sent.problem is None and waiting(project_id):
            lock = _wait_for_turn(project_id, until, wanted)
            if lock is None:
                break
            try:
                _send_all(db, project_id, sent)
            finally:
                _close_lock(lock)
    except _Stop as stop:
        sent.problem = explain(project_id, stop.args[0])
    except Exception as exc:
        sent.problem = exc
    try:
        sent.waiting = waiting(project_id)
    except OutboxUnusable as exc:
        sent.problem = sent.problem or exc
    return sent


def _wait_for_turn(project_id: UUID, until: float, wanted: int | None) -> int | None:
    """The lock that lets one process send. It ends with its holder, however that
    dies. None when the sender settled `wanted` meanwhile."""
    path = _path(project_id).with_suffix(".lock")
    while True:
        try:
            lock = _lock_file(path, os.O_CREAT | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise OutboxUnusable(f"{path} cannot be locked: {exc}") from None
        if lock is not None:
            return lock
        if wanted is not None:
            with _open(project_id) as con:
                if con and con.execute("select 1 from results where seq = ? and state <> 'waiting'",
                                       (wanted,)).fetchone():
                    return None
        if time.monotonic() >= until:
            raise TimedOut("another codecalc on this computer is still sending this project's results")
        time.sleep(0.05)


def _send_all(db: Database, project_id: UUID, sent: Sent) -> None:
    """In the order they were saved. _Stop leaves the rest waiting.

    A guest may lock the row of a job for as long as it likes. That job's results
    then wait, all of them, to stay in order, and the other jobs' go on.

    NotAllowed has two meanings. The key may lack its rights for a moment, while
    it is being replaced: then nothing may be given up. Or this one result is not
    this member's to send: then it must not block the others. What tells them
    apart is a later result of the same member. If that goes through, the earlier
    one gets one more chance and is then refused."""
    held: list[tuple[int, Result]] = []
    not_allowed = None
    busy: dict[UUID, Exception] = {}
    after = 0
    while True:
        with _open(project_id) as con:
            row = con and con.execute("select seq, attempt_id, body from results where state = 'waiting' "
                                      "and seq > ? order by seq limit 1", (after,)).fetchone()
        if not row:
            break
        after, attempt_id, body = row
        try:
            result = _read(attempt_id, body)
        except ValueError as exc:
            _settle(project_id, after, sent, attempt_id, reason=f"what is in the file is not a result: {exc}")
            continue
        if result.job_id in busy:
            continue
        try:
            went_through = _send_one(db, project_id, after, result, sent)
        except _Busy as exc:
            busy[result.job_id] = exc.args[0]
            continue
        except NotAllowed as exc:
            held.append((after, result))
            not_allowed = exc
            continue
        if not went_through:
            continue
        for seq, earlier in [entry for entry in held if entry[1].member_id == result.member_id]:
            try:
                _send_one(db, project_id, seq, earlier, sent)
            except _Busy as exc:
                busy[earlier.job_id] = exc.args[0]
            except NotAllowed as exc:
                _settle(project_id, seq, sent, str(earlier.attempt.id), reason=str(exc))
            held.remove((seq, earlier))
    if held:
        raise _Stop(not_allowed)
    if busy:
        raise _Stop(next(iter(busy.values())))


def _send_one(db: Database, project_id: UUID, seq: int, result: Result, sent: Sent) -> bool:
    """True if the project took it, False if it refused it for good. NotAllowed
    and _Busy are the caller's to judge; anything else is a _Stop, and a defect of codecalc
    (QueryFailed) is among them: an update can still send the result."""
    attempt_id = str(result.attempt.id)

    def work(tx: Tx) -> tuple[Answer, str]:
        host = tx.value("select host from codecalc.projects where id = %s", project_id)
        if host is None:
            # Not NotFound: a wrong address must not use up every result.
            raise WrongDatabase(f"this database does not hold project {project_id}")
        tx.value("select set_config('lock_timeout', %s, true)", str(_ROW_WAIT_MS))
        try:
            submission = claims.submit(tx, result.member_id, result.job_id, result.claim_number, result.attempt,
                                       result.run)
        except TimedOut as exc:
            if exc.for_a_lock:
                raise _Busy(exc) from None
            raise
        return Answer(submission, submission.outcome == "claim_lost" and _claimable(tx, result.job_id)), host

    try:
        answer, host = _run_to_an_answer(db, work)
        if host != _host(project_id):
            remember_host(project_id, host)
        _settle(project_id, seq, sent, attempt_id, answer=answer)
        return True
    except (NotAllowed, _Busy):
        raise
    except (NotFound, ConstraintBroken, NotCurrent, claims.IncompleteRun) as exc:
        reason = str(exc)
    except ValueError as exc:
        # `submit` says so when the id was used for something else. Any other
        # ValueError is ours, not the result's.
        if not _id_is_used(db, result):
            raise _Stop(exc) from None
        reason = str(exc)
    except Exception as exc:
        raise _Stop(exc) from None
    _settle(project_id, seq, sent, attempt_id, reason=reason)
    return False


def _run_to_an_answer(db: Database, work: Callable[[Tx], Any]) -> Any:
    """`db.run`, and again when the connection dropped during the commit. The ids
    are the same, so one that was saved after all is found and not saved twice."""
    for sending in range(1, _SENDINGS + 1):
        try:
            return db.run(work)
        except Unavailable as exc:
            if not exc.outcome_unknown or sending == _SENDINGS:
                raise
    raise AssertionError("unreachable")


def _claimable(tx: Tx, job_id: UUID) -> bool:
    """Whether the job can be handed out, as `claims.claim` sees it."""
    return bool(tx.value(
        "select j.empty_claims < %s and (j.status = 'stale' or (j.tries_used < p.tries_per_job and (j.status = 'open' "
        "or (j.status = 'claimed' and j.lease_until <= clock_timestamp())))) "
        "and not exists (select 1 from codecalc.unit_dependencies d join codecalc.jobs needed "
        "  on needed.unit_id = d.depends_on and needed.language = j.language and needed.status = 'differs' "
        "  where d.unit_id = j.unit_id) "
        "from codecalc.jobs j join codecalc.projects p on p.id = j.project_id where j.id = %s",
        claims.MAX_EMPTY_CLAIMS, job_id))


def _id_is_used(db: Database, result: Result) -> bool:
    try:
        return db.run(lambda tx: tx.value("select exists (select 1 from codecalc.attempts where id = %s)",
                                          result.attempt.id))
    except Exception as exc:
        raise _Stop(exc) from None


def _settle(project_id: UUID, seq: int, sent: Sent, attempt_id: str, *, answer: Answer | None = None,
            reason: str | None = None) -> None:
    """Write down how it ended. If this fails, the result is sent again and the
    project says that it has it."""
    now = time.time()
    with _open(project_id) as con:
        if con is None:
            raise OutboxUnusable(f"{_path(project_id)} was removed while its results were being sent")
        with _writing(con):
            con.execute("update results set state = ?, answer = ?, reason = ?, settled_at = ? where seq = ?",
                        ("sent" if answer else "refused", answer and _encode(answer), reason, now, seq))
            con.execute("delete from results where state = 'sent' and settled_at < ?", (now - _KEEP_SENT_S,))
    if answer:
        sent.answers[UUID(attempt_id)] = answer
    else:
        sent.refused[attempt_id] = reason or ""
