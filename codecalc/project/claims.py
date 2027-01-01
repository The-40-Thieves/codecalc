"""Handing out jobs: claim, renew, release, expire, submit. And for owners:
checking what passed under a guest key, and reopening what needs a person.

A CLAIM is a job, a claim number and a lease. The number goes up by one each
time the job is handed out, so work done under an older claim can be told apart
for ever. The lease says until when the holder may save a result.

WHO DECIDES THE TIME: the database, and with clock_timestamp(), not now(). now()
stands still inside a transaction, so a worker that was paused after opening one
would still look in time. This module never reads the machine's clock, and a
caller must not compare `lease_until` with one either: renew by elapsed time
(`time.monotonic`), every RENEW_EVERY_S.

IF THE CONNECTION IS LOST WHILE COMMITTING, nobody knows whether it was saved:
  - claim: `claim_next` looks. See there.
  - renew, release, submit: do the same again. Each gives the same answer twice;
    submit because the attempt's id is made on the machine.

GUESTS. Every statement here runs with the caller's own rights, and a guest key
may be allowed little. So nothing here reads cases, a row of `projects` or
`units` is locked only by an owner who is about to mark a job as matched (a lock
needs the right to update), and `matched_run_id` is written only then. A login
that may not update that one column cannot mark anything as matched, because the
schema wants it filled. What a guest may do is in migration 0002 and keys.py.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from codecalc import errors as codes

from . import record
from .database import Database, Row, Tx, to_json
from .errors import (
    Conflict,
    NotAllowed,
    NotCurrent,
    NotFound,
    ProjectError,
    SchemaTooNew,
    SchemaTooOld,
    TimedOut,
    Unavailable,
)

#: How long a claim lasts without a renewal.
LEASE_S = 600
#: How often to renew while work continues: two renewals may fail.
RENEW_EVERY_S = 180
#: Claims in a row that bring no result in time before a person must look. Every
#: one may have cost an agent's tokens, and none of them counts as a try.
MAX_EMPTY_CLAIMS = 10
#: Attempts and runs of one unit with a text that held a hidden case, before a
#: person must look.
MAX_WITHHELD = 3
#: What is stored instead of such a text.
WITHHELD = "withheld"
#: Longest `model`, `system` and versions, and longest `file_path`. A text of any
#: length could hold any number of guesses, and take longer when it is stored.
MAX_TEXT, MAX_PATH = 500, 1000
#: Guests can read it, and an agent will: it must not say what was found.
_LOOK = "an owner has to look at this function before more work on it"


class ClaimLost(ProjectError):
    """The lease ended, or the job was handed to somebody else. Stop working on
    it; `submit` still stores a finished attempt, as evidence that does not count."""

    code = codes.VALIDATION


class IncompleteRun(ProjectError):
    """The run did not cover every recorded case, or proves nothing: its judge
    missed the trap, or it says "failed" and shows no mismatch, or the unit has no
    cases or no trap to judge by. Nothing was stored."""

    code = codes.VALIDATION


@dataclass(frozen=True)
class Claim:
    job_id: UUID
    unit_id: UUID
    language: str
    claim_number: int
    #: The database's clock. For showing, never for comparing with this machine's.
    lease_until: datetime
    tries_used: int
    tries_per_job: int


@dataclass(frozen=True)
class Attempt:
    """A port that was tried. `id` is made on the machine (uuid4), once per
    attempt, and stays the same when it is sent again."""

    id: UUID
    route: Literal["direct", "description", "middle_language", "team"]
    code_hash: str
    model: str | None = None
    file_path: str | None = None
    git_commit: str | None = None
    tokens: int | None = None
    #: None is unknown, not zero.
    cost_usd: Decimal | None = None


@dataclass(frozen=True)
class Run:
    """What the judge said about an attempt. The two hashes, the float rule and the
    rules version are those of the record.case_set whose cases it ran."""

    id: UUID
    scope: Literal["visible", "full"]
    verdict: Literal["passed", "failed", "inconclusive"]
    system: str
    language_version: str
    codecalc_version: str
    source_hash: str
    case_set_hash: str
    #: As in the unit: asdict(function_check.FloatRule()).
    float_rule: dict[str, Any]
    rules_version: int
    cases_total: int
    cases_matched: int
    cases_mismatched: int
    output_cut: bool
    trap_caught: bool | None = None
    #: That of a full run is stored where only owners can read it, not in the run.
    first_mismatch: dict[str, Any] | None = None
    #: This machine's clock, for display.
    finished_at: datetime | None = None
    #: A full run must have it: Check.built_on, or `ports_below` from BEFORE the
    #: ports of what this function calls were fetched.
    built_on: str | None = None


@dataclass(frozen=True)
class Submission:
    """
    counted      it was a try, and the job moved on. `job_status` is `matched`,
                 `checking`, `needs_person`, `differs` (a full run that
                 contradicts another one of the same code), or `claimed`: not
                 passed, tries left, same claim, lease renewed.
    judge_again  the source, the cases, the rules or (for a full run) a port that it
                 is built on changed since the run, or the source has and its cases
                 were not recorded again yet. Not a try, and the job was not
                 touched: same claim, same lease. Read them again, run again, and
                 send it with new ids.
    claim_lost   the lease had ended or the job was handed out again. Stored as
                 evidence; the job was not touched.
    """

    #: Of an attempt sent twice, what it was the first time.
    outcome: Literal["counted", "judge_again", "claim_lost"]
    #: As it is now, which for an attempt sent twice may be later news.
    job_status: str
    #: None unless counted.
    try_number: int | None
    tries_used: int
    tries_per_job: int
    #: This attempt was already stored; nothing was changed.
    already_saved: bool = False


@dataclass(frozen=True)
class Check:
    """An attempt that passed the visible cases and waits for a full run. For the
    machine that runs it, not for an agent: a `file_path` that is WITHHELD tells
    that a guess was right. Its code cannot be found, so a person has to look."""

    job_id: UUID
    unit_id: UUID
    language: str
    attempt_id: UUID
    file_path: str | None
    git_commit: str | None
    code_hash: str
    #: Goes into the run as it is. See Run.built_on.
    built_on: str
    #: How often the job had been reopened. Goes back with the run, as it is.
    reopening: int


@dataclass(frozen=True)
class CheckResult:
    """
    settled      the run decided the job: `matched`; `open`, or `needs_person`
                 when it did not pass and no try is left; or `differs`, when it
                 contradicts another full run of the same code.
    waits        passed, but something this function calls is not matched yet. The
                 job still waits for a check, which has to be made again then.
    judge_again  the source, the cases, the rules or a port that it is built on
                 changed since the run, or the job was reopened. It still waits for
                 a check: take it from `next_check` again.
    too_late     another check was first and this one does not contradict it, or
                 the job moved on. The run is stored; the job was not touched.
    """

    outcome: Literal["settled", "waits", "judge_again", "too_late"]
    #: As it is now.
    job_status: str
    #: This run was already stored; nothing was changed. `too_late` then only says
    #: that the job has moved on, perhaps because of this very run.
    already_saved: bool = False


# A job that can be handed out (codecalc.not_free in migration 0001) in a language
# the member has. Calls inside a loop count here, unless `loops` names the unit
# (see `claim`). A stale job starts its tries again: it is different work now.
#
# `= (select ... limit 1)`, not `in`: Postgres may run an `in` subquery more than
# once, and each time would lock another row. `for update of c` keeps the lock
# off the joined tables, which a guest may not lock.
_CLAIM = """
update codecalc.jobs j
   set status = 'claimed', holder = %s, claim_number = j.claim_number + 1,
       tries_used = case when j.status = 'stale' then 0 else j.tries_used end,
       empty_claims = j.empty_claims + 1,
       lease_until = clock_timestamp() + make_interval(secs => %s), updated_at = now()
 where j.id = (
       select c.id
         from codecalc.members m
         join codecalc.projects p on p.id = m.project_id
         join codecalc.jobs c on c.project_id = p.id
         join codecalc.units u on u.id = c.unit_id
        where m.id = %s
          and m.languages ? c.language
          and p.rules_version = %s
          and c.status in ('open', 'stale', 'claimed')
          and not exists (select 1 from codecalc.not_free(c, c.unit_id = any(%s::uuid[])))
        order by u.position, c.created_at, c.id
        limit 1
          for update of c skip locked)
returning j.id, j.unit_id, j.language, j.claim_number, j.lease_until, j.tries_used,
          (select p.tries_per_job from codecalc.projects p where p.id = j.project_id) as tries_per_job
"""


def claim(tx: Tx, member_id: UUID) -> Claim | None:
    """The next job for this member, or None: nothing it can do right now, though
    a dependency that passes or a lease that ends may change that; `stuck` lists
    what only a person can change. Functions that call each other in a loop are
    handed out as if they did not, once nothing else is left.

    SchemaTooNew or SchemaTooOld when the project compares results by other rules
    than this codecalc: its judge must not work here.

    Use `claim_next` unless the claim must share a transaction with other work."""
    row = _take(tx, member_id, set())
    if row is None:
        member = _member(tx, member_id)
        _same_rules(tx, member["project_id"])
        # Only now, because it goes through every dependency of the project.
        loops = _loops(tx, member["project_id"])
        row = _take(tx, member_id, loops) if loops else None
    if row is None:
        if member["access"] == "owner":
            # What was passed over for good must be shown to a person, and this
            # is when nobody else may be looking. A guest's key is refused it.
            expire(tx, member["project_id"])
        return None
    return Claim(job_id=row["id"], unit_id=row["unit_id"], language=row["language"],
                 claim_number=row["claim_number"], lease_until=row["lease_until"],
                 tries_used=row["tries_used"], tries_per_job=row["tries_per_job"])


def claim_next(db: Database, member_id: UUID) -> Claim | None:
    """`claim` in its own transaction.

    If the connection is lost during the commit, the job may be ours without our
    knowing. Claiming again blindly would take a second one and leave the first
    idle until its lease ends. But the claim was read before the commit, so look
    for exactly it. Job and number are not enough: had ours not been saved, another
    thread of the same member could hold the job under that same number, and two
    would work on it. The lease end, in microseconds, tells them apart.
    """
    seen: list[Claim] = []

    def work(tx: Tx) -> Claim | None:
        seen.clear()
        got = claim(tx, member_id)
        if got:
            seen.append(got)
        return got

    try:
        return db.run(work)
    except Unavailable as exc:
        if not exc.outcome_unknown:
            raise
    if not seen:
        return None     # there was no job; `expire` runs again next time
    ours = seen[0]

    def look(tx: Tx) -> bool:
        # `for update` waits for the lost transaction if the server is still busy
        # with it; a plain read would miss a commit that lands a moment later. By
        # id only: a row that does not fit yet would not be waited for.
        row = tx.row("select claim_number, holder, lease_until from codecalc.jobs where id = %s for update",
                     ours.job_id)
        return row is not None and (row["claim_number"], row["holder"], row["lease_until"]) == (
            ours.claim_number, member_id, ours.lease_until)

    try:
        if db.run(look):
            return ours
    except TimedOut:
        pass        # still locked: leave that job, its lease ends by itself
    # Not saved. Once more, and a second loss is the caller's to hear about.
    return db.run(lambda tx: claim(tx, member_id))


def renew(tx: Tx, member_id: UUID, job_id: UUID, claim_number: int) -> datetime:
    """A new full lease; when it ends. ClaimLost if the old one has ended, even
    when nobody else took the job: the holder may have missed anything since."""
    for again in (True, False):
        try:
            with tx.savepoint():
                row = tx.row(
                    "update codecalc.jobs set lease_until = clock_timestamp() + make_interval(secs => %s), "
                    "updated_at = now() where id = %s and claim_number = %s and holder = %s "
                    "and lease_until > clock_timestamp() returning lease_until", LEASE_S, job_id, claim_number, member_id)
            break
        except NotAllowed:
            # The guard on a guest looks a moment later, and the lease may have
            # ended in between. If so, there is nothing to renew the second time.
            if not again:
                raise
    if row is None:
        raise ClaimLost(f"claim {claim_number} of job {job_id} has ended")
    return row["lease_until"]


def release(tx: Tx, member_id: UUID, job_id: UUID, claim_number: int) -> bool:
    """Give the job back untried. False if this claim no longer held it, which is
    fine: there was nothing to give back. A job that was claimed too often for
    nothing goes to a person instead."""
    return tx.execute(
        "update codecalc.jobs set holder = null, lease_until = null, updated_at = now(), "
        "       status = case when empty_claims >= %s then 'needs_person' else 'open' end, "
        "       needs_person_reason = case when empty_claims >= %s "
        "           then format('claimed %%s times in a row without a result', empty_claims) end "
        "where id = %s and claim_number = %s and holder = %s",
        MAX_EMPTY_CLAIMS, MAX_EMPTY_CLAIMS, job_id, claim_number, member_id) == 1


def expire(tx: Tx, project_id: UUID) -> int:
    """Put jobs whose lease ended back on the list, or before a person when they
    have no tries left or were claimed too often for nothing; how many. For an
    owner's key, since it touches other members' claims.

    A guest's `claim` takes a job whose lease ended without this."""
    return tx.execute(
        "with due as ("
        "  select j.id, 'claims' = any(f.why) as empty, 'tries' = any(f.why) as used_up, p.tries_per_job"
        "    from codecalc.jobs j join codecalc.projects p on p.id = j.project_id"
        "    cross join lateral (select array(select why from codecalc.not_free(j, false)) as why) f"
        "   where p.id = %s and ((j.status = 'claimed' and j.lease_until <= clock_timestamp())"
        # Free and yet never offered: the project's number of tries was lowered,
        # or something other than this module let go of a claim.
        "                        or (j.status in ('open', 'stale') and f.why && array['claims', 'tries']))"
        "   order by j.id for update of j skip locked) "
        "update codecalc.jobs j set holder = null, lease_until = null, updated_at = now(), "
        "       status = case when due.empty or due.used_up then 'needs_person' else 'open' end, "
        "       needs_person_reason = case "
        "           when due.used_up then format('used %%s of %%s tries', j.tries_used, due.tries_per_job) "
        "           when due.empty then format('claimed %%s times in a row without a result', j.empty_claims) end "
        "  from due where j.id = due.id", project_id)


@dataclass(frozen=True)
class Stuck:
    """A job that no machine will be offered until a person changes something."""

    job_id: UUID
    unit: str
    language: str
    reason: str


def stuck(tx: Tx, project_id: UUID) -> list[Stuck]:
    """Every free job that waits for something which will not happen by itself,
    once for each reason; a claimed one is free once its lease has ended. Also one
    in `checking` that no owner is offered. A job in `needs_person` or `differs` is
    not here, since it says so itself, but what waits for it is."""
    rows = tx.rows(
        "select j.id, u.name, j.language, j.tries_used, p.tries_per_job, j.empty_claims, u.not_recordable_reason, "
        "       f.why, j.unit_id, f.needs as depends_on, n.name as needs, n.not_recordable_reason as needs_why_not, "
        "       exists (select 1 from codecalc.cases c where c.unit_id = n.id) as needs_has_cases, "
        "       n.cases_source_hash = n.source_hash as needs_recorded, needed.status as needs_status "
        "  from codecalc.jobs j join codecalc.units u on u.id = j.unit_id "
        "  join codecalc.projects p on p.id = j.project_id "
        "  cross join lateral codecalc.not_free(j, false) f "
        "  left join codecalc.units n on n.id = f.needs "
        "  left join codecalc.jobs needed on needed.unit_id = n.id and needed.language = j.language "
        " where j.project_id = %s and f.why <> 'held' and (j.status <> 'checking' "
        "      or f.why in ('not_recordable', 'no_cases', 'old_cases')) "
        " order by u.name, j.language, n.name nulls first, f.why", project_id)
    loops = _loops(tx, project_id) if any(row["why"] == "calls" for row in rows) else set()
    found = []
    for row in rows:
        if (str(row["unit_id"]), str(row["depends_on"])) not in loops and (reason := _reason(row)):
            found.append(Stuck(row["id"], row["name"], row["language"], reason))
    return found


def _reason(row: Row) -> str | None:
    """What a person has to do. None if a machine, or time, will do it."""
    look = "so no machine is offered it: an owner has to look at it and reopen it"
    needs, language, status = row["needs"], row["language"], row["needs_status"]
    match row["why"]:
        case "claims":
            return f"claimed {row['empty_claims']} times in a row without a result, {look}"
        case "tries":
            return f"used {row['tries_used']} of {row['tries_per_job']} tries, {look}"
        case "not_recordable":
            return (f"its results cannot be recorded ({row['not_recordable_reason']}), so no port of it can be judged: "
                    "change the original, or port it by hand")
        case "no_cases":
            return "it has no visible case to judge a port by: an owner has to record some"
        case "old_cases":
            return "its source changed after its cases were recorded: an owner has to record them again"
    if status is None or row["needs_why_not"] is not None:
        return (f"it calls {needs}, " + (
            f"whose results cannot be recorded ({row['needs_why_not']}): change that original, or port it by hand and "
            "take it off this unit's dependencies" if row["needs_why_not"] is not None else
            f"which has no job in {language}: add one, or take it off this unit's dependencies"))
    if not row["needs_has_cases"]:
        return f"it calls {needs}, which has no visible case to judge a port by: an owner has to record some"
    if not row["needs_recorded"]:
        return f"it calls {needs}, whose source changed after its cases were recorded: an owner has to record them again"
    if status in ("needs_person", "differs"):
        return f"it calls {needs}, whose {language} job waits for a person ({status})"
    if status == "checking":
        return f"it calls {needs}, whose {language} port passed before its cases or the rules changed: an owner has to check it"
    return None


def submit(tx: Tx, member_id: UUID, job_id: UUID, claim_number: int, attempt: Attempt, run: Run) -> Submission:
    """Store an attempt with its run, and move the job on if the claim still
    holds. Safe to send again with the same ids.

    Every attempt under a live claim is a try, inconclusive ones too: otherwise a
    port that never ends could be tried for ever.

    A full pass matches the job only when everything it calls is matched; until
    then it is `checking`, and it goes back there when that ends or changes (send_to_check in
    migration 0001). If something it calls `differs`, this port was built on
    results that do not stand: `claim_lost`, and the job is free again.

    A TEXT THAT HOLDS A HIDDEN CASE is not stored: WITHHELD takes its place. What
    a visible run got wrong may still hold a hidden case's ANSWER, because visible
    cases often have the same one; its input, id and hash are withheld. The
    answer does not tell, or an agent could ask here whether a guess is right. It
    is counted, see `withheld`; from MAX_WITHHELD on, the next try that does not
    pass sends the job to a person, with the unit's other free ones. Only a try,
    because their number is limited: a result that uses none could be sent, and
    the status looked at, for ever. ValueError for a text over MAX_TEXT or
    MAX_PATH, whatever is in it.

    NotAllowed for a full run by a guest, who cannot have seen every case.
    IncompleteRun if it did not cover every case of its scope. SchemaTooNew or
    SchemaTooOld if this codecalc judges by other rules than the project."""
    _short(attempt, run)
    full_run = run.scope == "full"
    full_pass = full_run and run.verdict == "passed"
    member = _member(tx, member_id)
    if run.scope == "full" and member["access"] != "owner":
        raise NotAllowed("a guest key cannot run every case; send a run of the visible ones")
    project, unit, job = _lock(tx, member, job_id, hold_still=full_run)
    if not 1 <= claim_number <= job["claim_number"]:
        raise NotFound(f"job {job_id} was never handed out under number {claim_number}")

    # A statement of its own: only now, with the row locked, is the time right.
    live = (job["claim_number"] == claim_number and job["holder"] == member_id
            and tx.value("select %s::timestamptz > clock_timestamp()", job["lease_until"]))

    before = _saved(tx, job_id, member_id, claim_number, attempt, run)
    if before is not None:
        return Submission(before["outcome"], job["status"], before["try_number"], job["tries_used"],
                          project["tries_per_job"], already_saved=True)

    _same_rules(tx, member["project_id"])
    if live and _on_sand(tx, job):
        # The record gives such a job back by itself. Here for a claim that was
        # made at the same moment.
        release(tx, member_id, job_id, claim_number)
        live, job = False, {**job, "status": tx.value("select status from codecalc.jobs where id = %s", job_id)}
    current = _current(tx, run, unit, project, job)
    if current:
        _whole(tx, job["unit_id"], run)
    if not (live and current):
        # Not a new lease, and not a result in time: a machine that keeps judging
        # something old would otherwise hold the job for ever.
        outcome = "judge_again" if live else "claim_lost"
        _save(tx, member, job, member_id, claim_number, attempt, run, outcome, None)
        return Submission(outcome, job["status"], None, job["tries_used"],
                          project["tries_per_job"])

    # Not tries_used + 1: a stale job counts from 0 again, attempts do not.
    number = tx.value("select coalesce(max(try_number), 0) + 1 from codecalc.attempts where job_id = %s", job_id)
    too_many = _save(tx, member, job, member_id, claim_number, attempt, run, "counted", number) >= MAX_WITHHELD
    used, allowed = job["tries_used"] + 1, project["tries_per_job"]
    if too_many:
        _set_aside(tx, job["unit_id"])
    if full_run and (said := _disagree(tx, job_id, attempt.code_hash, run)):
        status = "differs"
        tx.execute("update codecalc.jobs set status = 'differs', needs_person_reason = %s, holder = null, "
                   "lease_until = null, tries_used = %s, empty_claims = 0, updated_at = now() where id = %s",
                   said, used, job_id)
    elif full_pass and tx.value("select codecalc.waits_for(%s)", job_id) is None:
        status = "matched"
        _match(tx, "update codecalc.jobs set status = 'matched', matched_run_id = %s, holder = null, "
                   "lease_until = null, tries_used = %s, empty_claims = 0, updated_at = now() where id = %s",
               run.id, used, job_id)
    elif run.verdict != "passed" and used < allowed and not too_many:
        status = "claimed"
        # Not `renew`: a lease that ends between the check above and this must
        # not fail the save.
        tx.execute("update codecalc.jobs set tries_used = %s, empty_claims = 0, "
                   "lease_until = clock_timestamp() + make_interval(secs => %s), updated_at = now() where id = %s",
                   used, LEASE_S, job_id)
    else:
        status = "checking" if run.verdict == "passed" else "needs_person"
        reason = (None if status == "checking" else _LOOK if too_many
                  else f"used {used} of {allowed} tries; the last run {run.verdict}")
        try:
            with tx.savepoint():
                tx.execute("update codecalc.jobs set status = %s, needs_person_reason = %s, holder = null, "
                           "lease_until = null, tries_used = %s, empty_claims = 0, updated_at = now() where id = %s",
                           status, reason, used, job_id)
        except NotAllowed:
            # A guest cannot hold the unit still, so the source may have changed
            # since it was compared, and the database refuses the pass. Again from
            # the start, where the change is seen.
            if unit_state(tx, job["unit_id"]) == unit:
                raise
            raise Conflict("the unit changed while this was being saved") from None
    return Submission("counted", status, number, used, allowed)


def next_check(tx: Tx, member_id: UUID) -> Check | None:
    """A job that waits for an owner's full run, in a language this member has, and
    whose calls are all matched, so from the bottom up. Functions that call each
    other in a loop come once nothing else is left.

    Nothing is reserved: two owners may get the same one, and `submit_check`
    makes that harmless. Picked at random, so that they seldom do, and so that
    one whose code cannot be fetched does not stand in front of the rest."""
    first, then = _checks(tx, member_id, 1)
    return next(iter(first or then), None)


def all_checks(tx: Tx, member_id: UUID) -> tuple[list[Check], list[Check]]:
    """Every one that `next_check` could give now, for an owner who makes them
    together. The second list is those that come only once none of the first is
    left."""
    return _checks(tx, member_id, None)


def _checks(tx: Tx, member_id: UUID, most: int | None) -> tuple[list[Check], list[Check]]:
    project_id = _owner(tx, member_id)["project_id"]
    first = [_check_of(row) for row in _waiting(tx, member_id, set(), most)]
    if first and most is not None:
        return first, []
    loops = _loops(tx, project_id)
    then = [_check_of(row) for row in _waiting(tx, member_id, loops, most)] if loops else []
    return first, [check for check in then if check not in first]


def _check_of(row: Row) -> Check:
    return Check(
        job_id=row["id"], unit_id=row["unit_id"], language=row["language"], attempt_id=row["attempt_id"],
        file_path=row["file_path"], git_commit=row["git_commit"], code_hash=row["code_hash"], built_on=row["built_on"],
        reopening=row["reopenings"])


def _waiting(tx: Tx, member_id: UUID, ignored: set[tuple[str, str]], most: int | None) -> list[Row]:
    return tx.rows(
        "select j.id, j.unit_id, j.language, j.reopenings, a.id as attempt_id, a.file_path, a.git_commit, a.code_hash, "
        "codecalc.ports_below(j.unit_id, j.language) as built_on "
        "from codecalc.members m join codecalc.jobs j on j.project_id = m.project_id "
        "join lateral (select * from codecalc.attempts where job_id = j.id and try_number is not null "
        "              order by try_number desc limit 1) a on true "
        "where m.id = %s and j.status = 'checking' and m.languages ? j.language and not exists ("
        "  select 1 from codecalc.not_free(j, false) f where f.why in ('not_recordable', 'no_cases', 'old_cases')) "
        "and not exists ("
        "  select 1 from codecalc.unit_dependencies d where d.unit_id = j.unit_id "
        "     and (d.unit_id, d.depends_on) not in (select * from unnest(%s::uuid[], %s::uuid[])) "
        "     and not exists (select 1 from codecalc.jobs needed where needed.unit_id = d.depends_on "
        "                        and needed.language = j.language and needed.status = 'matched')) "
        "order by random() limit %s", member_id, *_columns(ignored), most)


def submit_check(tx: Tx, member_id: UUID, job_id: UUID, attempt_id: UUID, code_hash: str, run: Run, *,
                 reopening: int) -> CheckResult:
    """Store an owner's full run of an attempt that is already saved, and settle
    the job. Not a new try: the attempt was one. Safe to send again. `code_hash`
    is that of the code that was run, worked out from the file and not copied from
    the Check: ValueError if it is not the attempt's. `reopening` is copied from
    the Check. Texts as in `submit`.

    An inconclusive run gives a waiting job back too, as in `submit`: the port did
    not pass. But it contradicts nothing. A passed and a failed run of the same code
    do, whichever came first and whoever sent the code, as long as both judged what
    the record holds now, with the same ports below, and no owner reopened the job in
    between: then it `differs`, and the record takes back what was built on it
    (take_back_callers in migration 0001). Not while somebody works on the job.

    A failed run of the code that is matched takes the match away in any case.

    A CHECK FROM BEFORE A REOPENING is stored and does not settle the job. If that
    reopening forgot the earlier runs, it forgets this one, too. If it did not, a
    pass and a failure still contradict each other, whichever side they are from."""
    _short(None, run)
    member = _owner(tx, member_id)
    if run.scope != "full":
        raise ValueError("a check runs every case")
    # Held still for a failed run as well: it is compared with an earlier pass.
    project, unit, job = _lock(tx, member, job_id, hold_still=True)
    latest = tx.row("select id, claim_number, code_hash from codecalc.attempts where job_id = %s and try_number is not null "
                    "order by try_number desc limit 1", job_id)
    if not 0 <= reopening <= job["reopenings"]:
        raise ValueError(f"job {job_id} was reopened {job['reopenings']} times, so no check has the number {reopening}")
    saved = tx.row("select attempt_id, verdict from codecalc.runs where id = %s", run.id)
    if saved is not None and saved["attempt_id"] != attempt_id:
        raise ValueError(f"run id {run.id} is already used for something else")
    # The same code is the same port, also when it was sent again as another try.
    is_latest = latest is not None and latest["code_hash"] == code_hash
    waiting = job["status"] == "checking" and is_latest
    if saved is not None:
        settled = tx.value("select status = 'differs' or matched_run_id is not distinct from %s "
                           "from codecalc.jobs where id = %s", run.id, job_id)
        waits = waiting and saved["verdict"] == "passed" and tx.value("select codecalc.waits_for(%s)", job_id)
        return CheckResult("settled" if settled else "waits" if waits else "judge_again" if waiting else "too_late",
                           job["status"], already_saved=True)
    checked = tx.row("select job_id, code_hash from codecalc.attempts where id = %s", attempt_id)
    if checked is None or checked["job_id"] != job_id:
        raise NotFound(f"no attempt {attempt_id} of job {job_id}")
    if checked["code_hash"] != code_hash:
        raise ValueError(f"the code that was run is not that of attempt {attempt_id}: its hash is another one")

    _same_rules(tx, member["project_id"])
    current = _current(tx, run, unit, project, job)
    if current:
        _whole(tx, job["unit_id"], run)
    _, run, times = _withhold(tx, member, job["unit_id"], None, run)
    _save_run(tx, attempt_id, member_id, run, reopening)
    if not current or reopening < job["runs_forgotten_before"]:
        return CheckResult("judge_again" if waiting else "too_late", job["status"])
    untouched = is_latest and latest["claim_number"] == job["claim_number"] and job["status"] not in ("claimed", "stale")
    if untouched and (said := _disagree(tx, job_id, code_hash, run)):
        tx.execute("update codecalc.jobs set status = 'differs', matched_run_id = null, needs_person_reason = %s, "
                   "updated_at = now() where id = %s", said, job_id)
        return CheckResult("settled", "differs")
    # The triggers let no match stand whose run is outdated, so its pass was found
    # above. If one is left all the same, this failure is no less real.
    if untouched and job["status"] == "matched" and run.verdict == "failed":
        waiting = True
    elif reopening != job["reopenings"]:
        return CheckResult("judge_again" if waiting else "too_late", job["status"])
    if not waiting:
        return CheckResult("too_late", job["status"])
    if run.verdict == "passed" and tx.value("select codecalc.waits_for(%s)", job_id) is not None:
        return CheckResult("waits", "checking")
    if run.verdict == "passed":
        _match(tx, "update codecalc.jobs set status = 'matched', matched_run_id = %s, updated_at = now() "
                   "where id = %s", run.id, job_id)
        return CheckResult("settled", "matched")
    used, allowed = job["tries_used"], project["tries_per_job"]
    status, reason = "open", None
    if times >= MAX_WITHHELD:
        _set_aside(tx, job["unit_id"])
        status, reason = "needs_person", _LOOK
    elif used >= allowed:
        status, reason = "needs_person", f"used {used} of {allowed} tries; an owner's full run {run.verdict}"
    tx.execute("update codecalc.jobs set status = %s, needs_person_reason = %s, matched_run_id = null, updated_at = now() "
               "where id = %s", status, reason, job_id)
    return CheckResult("settled", status)


def _match(tx: Tx, sql: str, *params: object) -> None:
    """In a loop, a port below may be replaced by another try after this run was
    compared: a try holds nothing but its own job. The record refuses the match
    then, and from the start again the change is seen."""
    try:
        with tx.savepoint():
            tx.execute(sql, *params)
    except NotCurrent:
        raise Conflict("something this run was judged by changed while it was being saved") from None


def _disagree(tx: Tx, job_id: UUID, code_hash: str, run: Run) -> str | None:
    """Whether full runs of this code passed and failed, by what the record holds
    now, and on which systems. `run` is stored already, and is one that is current."""
    if run.verdict == "inconclusive":
        return None
    said = {row["verdict"]: row["systems"] for row in tx.rows(
        "select r.verdict, string_agg(distinct r.system, ', ') as systems "
        "from codecalc.runs r join codecalc.attempts a on a.id = r.attempt_id join codecalc.jobs j on j.id = a.job_id "
        "where j.id = %s and a.code_hash = %s and r.scope = 'full' and r.verdict in ('passed', 'failed') "
        # One that ran with other ports below shows that, and not that two systems disagree.
        "and r.built_on = %s and r.source_hash = %s and r.case_set_hash = %s and r.float_rule = %s::jsonb "
        "and r.rules_version = %s and case when r.reopening is null then r.created_at > coalesce(j.reopened_at, '-infinity') "
        "                         else r.reopening >= j.runs_forgotten_before end "
        # As in `_whole`, for one that was stored while it was not current.
        "and r.trap_caught and (r.verdict = 'passed' or r.cases_mismatched > 0) group by r.verdict",
        job_id, code_hash, run.built_on, run.source_hash, run.case_set_hash, to_json(run.float_rule), run.rules_version)}
    if len(said) < 2:
        return None
    return f"full runs of the same port disagree: passed on {said['passed']}, failed on {said['failed']}"


def reopen(tx: Tx, member_id: UUID, job_id: UUID, tries: int | None = None, *,
           forget_failures: bool = False) -> bool:
    """An owner gives a job that waits for a person that many more tries; None is as
    many as the project gives a new job, which is also the most. That is one in
    `needs_person` or `differs`, or a free one that no machine is offered because
    of its tries or claims, which `stuck` lists. False for any other, as when
    this is sent twice.

    A job in `differs` starts afresh: what full runs said before contradicts none
    from now on. One that is reopened for another reason does not, or a failure
    could get lost on the way: the same code that failed a full run and passes one
    now still ends in `differs`. `forget_failures` is for an owner who knows that
    and wants to give that code another chance."""
    member = _owner(tx, member_id)
    project, _, job = _lock(tx, member, job_id, hold_still=False)
    allowed = project["tries_per_job"]
    tries = allowed if tries is None else tries
    if not 1 <= tries <= allowed:
        raise ValueError(f"tries must be 1 to {allowed}, the number this project gives a job")
    if job["status"] not in ("needs_person", "differs") and not tx.value(
            "select count(*) filter (where why = 'held') = 0 and count(*) filter (where why in ('claims', 'tries')) > 0 "
            "from codecalc.jobs j cross join lateral codecalc.not_free(j, false) where j.id = %s", job_id):
        return False
    forget = forget_failures or job["status"] == "differs"
    tx.execute("update codecalc.jobs set status = 'open', holder = null, lease_until = null, tries_used = %s, empty_claims = 0, "
               "needs_person_reason = null, updated_at = now(), "
               "reopenings = reopenings + 1, reopened_at = case when %s then clock_timestamp() else reopened_at end, "
               "runs_forgotten_before = case when %s then reopenings + 1 else runs_forgotten_before end where id = %s",
               allowed - tries, forget, forget, job_id)
    # A person has looked. Below the limit it goes on: that was not why.
    tx.execute("update codecalc.withheld_texts set times = 0 where unit_id = %s and times >= %s",
               job["unit_id"], MAX_WITHHELD)
    return True


def withheld(tx: Tx, member_id: UUID) -> list[tuple[str, int]]:
    """Units and how many attempts and runs came with a text that held a hidden
    case, since a person last reopened one of its jobs for that. For a person,
    NEVER for an agent: it is the answer to "was my guess right". So is a stored
    `model`, `file_path`, `system` or version that reads WITHHELD."""
    member = _owner(tx, member_id)
    return [(row["name"], row["times"]) for row in tx.rows(
        "select u.name, w.times from codecalc.withheld_texts w join codecalc.units u on u.id = w.unit_id "
        "where u.project_id = %s and w.times > 0 order by w.times desc, u.name", member["project_id"])]


def unit_state(tx: Tx, unit_id: UUID) -> Row | None:
    """What `submit` compares a run with. NOT for filling a `Run`: that takes all
    its values from the record.case_set whose cases it ran."""
    return tx.row("select source_hash, coalesce(cases_source_hash = source_hash, false) as recorded, "
                  "codecalc.case_set_version(id) as case_set_hash, float_rule "
                  "from codecalc.units where id = %s", unit_id)


def _lock(tx: Tx, member: Row, job_id: UUID, *, hold_still: bool) -> tuple[Row, Row, Row]:
    """The job, locked, with its project and unit; those are held still as well
    when the job may become matched or `differs`, which in one project happens one
    at a time: a match looks at those above it, and in a loop they look back. In record.py's order: the trigger that checks a match
    locks project and unit, and a change of source or rules holds one of them
    while it waits for the job."""
    place = tx.row("select project_id, unit_id from codecalc.jobs where id = %s", job_id)
    if place is None or place["project_id"] != member["project_id"]:
        raise NotFound(f"no job {job_id} in this member's project")
    if hold_still:
        tx.execute("select 1 from codecalc.projects where id = %s for no key update", place["project_id"])
        tx.execute("select 1 from codecalc.units where id = %s for share", place["unit_id"])
    job = tx.row("select id, unit_id, language, status, holder, claim_number, lease_until, tries_used, "
                 "reopenings, runs_forgotten_before from codecalc.jobs "
                 "where id = %s for update", job_id)
    # After the wait for the job, or a change during it would not be seen.
    project = tx.row("select tries_per_job, rules_version from codecalc.projects where id = %s", place["project_id"])
    unit = unit_state(tx, place["unit_id"])
    if project is None or unit is None or job is None:
        raise NotFound(f"job {job_id} was deleted")
    return project, unit, job


def ports_below(tx: Tx, unit_id: UUID, language: str) -> str:
    """For the `built_on` of a full run: which ports lie below this function. For
    an owner. Ask BEFORE fetching them, so that a change in between is noticed."""
    return tx.value("select codecalc.ports_below(%s, %s)", unit_id, language)


def _current(tx: Tx, run: Run, unit: Row, project: Row, job: Row) -> bool:
    if run.scope == "full" and run.built_on != ports_below(tx, job["unit_id"], job["language"]):
        return False
    return (unit["recorded"] and run.source_hash == unit["source_hash"] and run.case_set_hash == unit["case_set_hash"]
            and run.float_rule == unit["float_rule"] and run.rules_version == project["rules_version"])


def _whole(tx: Tx, unit_id: UUID, run: Run) -> None:
    """IncompleteRun unless a passed or failed run covered every case that its
    scope has now. Its hashes say which cases it was given, not that it ran them."""
    if run.verdict == "inconclusive":
        return
    if run.verdict == "failed" and not run.cases_mismatched:
        raise IncompleteRun("the run says that it failed and shows no mismatch; run the cases again")
    if run.scope == "full" and not run.trap_caught:
        raise IncompleteRun("the judge did not notice the trap, so what it says about the other cases proves nothing; "
                            "run them all again")
    given = record.case_set(tx, unit_id, scope=run.scope)
    if given.case_set_hash != run.case_set_hash:
        # Changed since `_current` looked, which a guest cannot prevent. From the
        # start again: then it is `judge_again`, and not this run's fault.
        raise Conflict("the cases changed while this was being saved")
    origins = [case["origin"] for case in given.cases]
    real = sum(origin != "trap" for origin in origins)
    if not real:
        raise IncompleteRun(f"this unit has no recorded cases that a {run.scope} run could judge by; record some first")
    if run.cases_total != real:
        # No number: an agent that reads this need not be told how many are held
        # back. (A guest that asks the server's statistics can count them.)
        raise IncompleteRun(f"the run did not cover all the cases that a {run.scope} run has to; run them all again")
    if run.scope == "full" and run.verdict == "passed" and real == len(origins):
        raise IncompleteRun("this unit has no trap case, so nothing shows that the judge can tell right from wrong; "
                            "record one first")


def _on_sand(tx: Tx, job: Row) -> bool:
    """Whether two systems disagree about something that this function calls."""
    return tx.value("select exists (select 1 from codecalc.unit_dependencies d join codecalc.jobs needed "
                    "on needed.unit_id = d.depends_on and needed.language = %s and needed.status = 'differs' "
                    "where d.unit_id = %s)", job["language"], job["unit_id"])


def _same_rules(tx: Tx, project_id: UUID) -> None:
    have, mine = tx.value("select rules_version from codecalc.projects where id = %s", project_id), record.RULES_VERSION
    if have is not None and have > mine:
        raise SchemaTooNew(f"this project compares results by newer rules ({have}) than this codecalc has ({mine}). "
                           "Update codecalc on this machine")
    if have is not None and have < mine:
        raise SchemaTooOld(f"this project still compares results by older rules ({have}) than this codecalc has "
                           f"({mine}). An owner has to move it to the new ones first")


def _take(tx: Tx, member_id: UUID, loops: set[tuple[str, str]]) -> Row | None:
    for again in (True, False):
        try:
            with tx.savepoint():
                return tx.row(_CLAIM, member_id, LEASE_S, member_id, record.RULES_VERSION, _columns(loops)[0])
        except NotAllowed:
            # The guard on a guest's claim looks a moment later. If something
            # changed in between, the next choice sees it.
            if not again:
                raise
    raise AssertionError("unreachable")


def _columns(edges: set[tuple[str, str]]) -> tuple[str, str]:
    """Callers, and what each of them calls, as two arrays."""
    ordered = sorted(edges)
    callers, called = ("{" + ",".join(edge[i] for edge in ordered) + "}" for i in (0, 1))
    return callers, called


def _loops(tx: Tx, project_id: UUID) -> set[tuple[str, str]]:
    """The project's dependencies that are part of a loop, as text.

    A project may have many thousands, and every machine without work asks, so
    only those that can be part of one leave the database. Around a loop the
    position cannot go down at every step, and the steps that do not go down
    reach, laid end to end, over all of its positions. So only a dependency that
    lies within such a stretch matters: none at all where each unit comes after
    what it calls. It holds for any positions, but useless ones (all the same)
    save nothing. Twice the position, because ranges that touch are joined."""
    found = tx.value(
        "with calls as (select d.unit_id, d.depends_on, 2 * u.position::bigint as caller, "
        "                      2 * n.position::bigint as called "
        "                 from codecalc.unit_dependencies d join codecalc.units u on u.id = d.unit_id "
        "                 join codecalc.units n on n.id = d.depends_on where u.project_id = %s), "
        "stretches as (select range_agg(int8range(caller, called, '[]')) as all_of_them from calls "
        "               where called >= caller) "
        # One text and not a row each: reading rows took most of the time.
        "select string_agg(unit_id || ' ' || depends_on, ',') from calls, stretches "
        " where all_of_them @> int8range(least(caller, called), greatest(caller, called), '[]')", project_id)
    return edges_in_loops([tuple(edge.split(" ")) for edge in found.split(",")]) if found else set()


def edges_in_loops(edges: list[tuple[Any, Any]]) -> set[tuple[Any, Any]]:
    """Tarjan's algorithm: the edges whose two ends can reach each other. Without
    recursion, since a chain of calls can be longer than Python's stack."""
    after: dict[Any, list[Any]] = {}
    for a, b in edges:
        after.setdefault(a, []).append(b)
        after.setdefault(b, [])
    number: dict[Any, int] = {}
    lowest: dict[Any, int] = {}
    group: dict[Any, Any] = {}
    waiting: list[Any] = []
    for root in after:
        path = [] if root in number else [(root, iter(after[root]))]
        while path:
            at, rest = path[-1]
            if at not in number:
                number[at] = lowest[at] = len(number)
                waiting.append(at)
            following = next(rest, None)
            if following is None:
                path.pop()
                if path:
                    lowest[path[-1][0]] = min(lowest[path[-1][0]], lowest[at])
                if lowest[at] == number[at]:
                    while at not in group:
                        group[waiting.pop()] = at
            elif following not in number:
                path.append((following, iter(after[following])))
            elif following not in group:
                lowest[at] = min(lowest[at], number[following])
    return {(a, b) for a, b in edges if group[a] == group[b]}


def _owner(tx: Tx, member_id: UUID) -> Row:
    """For a clear message. What stops a guest is what its key may do."""
    member = _member(tx, member_id)
    if member["access"] != "owner":
        raise NotAllowed("only an owner's key can do this")
    return member


def _member(tx: Tx, member_id: UUID) -> Row:
    row = tx.row("select project_id, access, has_table_privilege('codecalc.hidden_cases', 'select') as sees_hidden "
                 "from codecalc.members where id = %s", member_id)
    if row is None:
        raise NotFound(f"no member {member_id}; join the project again")
    return row


def _saved(tx: Tx, job_id: UUID, member_id: UUID, claim_number: int, attempt: Attempt, run: Run) -> Row | None:
    """This very submission, if it is stored already. An id used for anything else
    is a mistake in the caller, and answering "already saved" would lose work."""
    row = tx.row("select a.job_id, a.member_id, a.claim_number, a.code_hash, a.try_number, a.outcome, r.id as run_id "
                 "from codecalc.attempts a left join codecalc.runs r on r.attempt_id = a.id and r.id = %s "
                 "where a.id = %s", run.id, attempt.id)
    if row is None:
        return None
    if (row["job_id"], row["member_id"], row["claim_number"], row["code_hash"], row["run_id"]) != (
            job_id, member_id, claim_number, attempt.code_hash, run.id):
        raise ValueError(f"attempt id {attempt.id} is already used for something else")
    return row


def _short(attempt: Attempt | None, run: Run) -> None:
    if (run.scope == "full") != (run.built_on is not None):
        raise ValueError("built_on says which ports a full run ran with: a full run must have it, and no other may")
    for name, text, most in (("model", attempt and attempt.model, MAX_TEXT),
                             ("file_path", attempt and attempt.file_path, MAX_PATH), ("system", run.system, MAX_TEXT),
                             ("language_version", run.language_version, MAX_TEXT),
                             ("codecalc_version", run.codecalc_version, MAX_TEXT)):
        if text and len(text) > most:
            raise ValueError(f"{name} is longer than {most} characters")


def _withhold(tx: Tx, member: Row, unit_id: UUID, attempt: Attempt | None, run: Run) -> tuple[Attempt | None, Run, int]:
    """The same without any text that holds a hidden case, and how often there was
    one in this unit. The same statements run whether there is one or not.

    Nothing at all with a guest's key: it cannot ask, and must not be told."""
    if not member["sees_hidden"]:
        return attempt, run, 0
    texts = {} if attempt is None else {"model": attempt.model, "file_path": attempt.file_path}
    asked = {**texts, **{name: getattr(run, name) for name in (
        "system", "language_version", "codecalc_version", "source_hash", "case_set_hash")}}
    # What a full run got wrong goes where only owners can read it.
    detail = None if run.scope == "full" else run.first_mismatch
    found = _look(tx, unit_id, asked, detail)
    kept = {name: WITHHELD if found[name] else text for name, text in asked.items()}
    kept_detail = {WITHHELD: True} if found["first_mismatch"] else detail
    # The triggers look through what is stored, and are quicker with the short
    # word than with what it replaced. So look here through the other of the two:
    # together that takes as long for a right guess as for a wrong one.
    _look(tx, unit_id, {name: text if found[name] else text and WITHHELD for name, text in asked.items()},
          detail if found["first_mismatch"] else detail and {WITHHELD: True})
    # Always written, so that every submit writes the same.
    times = tx.value("insert into codecalc.withheld_texts as w (unit_id, times) values (%s, %s) "
                     "on conflict (unit_id) do update set times = w.times + excluded.times returning times",
                     unit_id, int(any(found.values())))
    if attempt is not None:
        attempt = replace(attempt, **{name: kept.pop(name) for name in texts})
    if run.scope != "full":
        run = replace(run, first_mismatch=kept_detail)
    return attempt, replace(run, **kept), times


def _look(tx: Tx, unit_id: UUID, texts: dict[str, str | None], detail: dict[str, Any] | None) -> Row:
    """Which of these hold a hidden case of the unit."""
    return tx.row("select " + ", ".join(f"codecalc.holds_hidden(%s, %s::text) as {name}" for name in texts)
                  + ", codecalc.mismatch_holds_hidden(%s, %s::jsonb) as first_mismatch",
                  *(value for text in texts.values() for value in (unit_id, text)), unit_id,
                  None if detail is None else to_json(detail)) or {}


def _set_aside(tx: Tx, unit_id: UUID) -> None:
    """The unit's free jobs go to a person. One that is locked just now is being
    worked on, and its next try finds the same count."""
    tx.execute("update codecalc.jobs set status = 'needs_person', needs_person_reason = %s, updated_at = now() "
               "where id in (select id from codecalc.jobs where unit_id = %s and status in ('open', 'stale') "
               "order by id for update skip locked)", _LOOK, unit_id)


def _save(tx: Tx, member: Row, job: Row, member_id: UUID, claim_number: int, attempt: Attempt, run: Run,
          outcome: str, try_number: int | None) -> int:
    """How often the unit had a text that was withheld."""
    attempt, run, times = _withhold(tx, member, job["unit_id"], attempt, run)
    tx.execute(
        "insert into codecalc.attempts (id, job_id, member_id, claim_number, try_number, outcome, route, model, "
        "file_path, git_commit, code_hash, tokens, cost_usd) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        attempt.id, job["id"], member_id, claim_number, try_number, outcome, attempt.route, attempt.model, attempt.file_path,
        attempt.git_commit, attempt.code_hash, attempt.tokens, attempt.cost_usd)
    _save_run(tx, attempt.id, member_id, run, job["reopenings"])
    return times


def _save_run(tx: Tx, attempt_id: UUID, member_id: UUID, run: Run, reopening: int) -> None:
    """`reopening` is of a full run only."""
    # Guests may read `runs`, and a full run may have failed on a hidden case.
    detail, full = run.first_mismatch, run.scope == "full"
    values = {
        "id": run.id, "attempt_id": attempt_id, "member_id": member_id, "scope": run.scope, "verdict": run.verdict,
        "system": run.system, "language_version": run.language_version, "codecalc_version": run.codecalc_version,
        "source_hash": run.source_hash, "case_set_hash": run.case_set_hash, "float_rule": to_json(run.float_rule),
        "rules_version": run.rules_version, "built_on": run.built_on, "cases_total": run.cases_total,
        "cases_matched": run.cases_matched, "cases_mismatched": run.cases_mismatched, "output_cut": run.output_cut,
        "trap_caught": run.trap_caught, "first_mismatch": None if detail is None or full else to_json(detail),
        "finished_at": run.finished_at}
    if full:
        # Not for a visible one: a guest whose login was made before this column
        # came may not even name it.
        values["reopening"] = reopening
    marks = ", ".join("%s::jsonb" if name in ("float_rule", "first_mismatch") else "%s" for name in values)
    tx.execute(f"insert into codecalc.runs ({', '.join(values)}) values ({marks})", *values.values())  # noqa: S608
    if full and detail is not None:
        record.put_full_mismatch(tx, run.id, detail)
