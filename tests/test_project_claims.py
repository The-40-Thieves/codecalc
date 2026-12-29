"""Jobs are handed out once, and only a live claim can save a result.

The three promises of THE-2152 are tested as they would happen: 50 workers in
five processes empty a list of 500 jobs through a transaction-mode pooler, with
some of them walking away in the middle; a worker process is really stopped
(SIGSTOP) until its lease is over; and workers run with clocks that are a day
wrong. A proxy that cuts the connection at COMMIT, on either side of it, shows
what a lost connection means for each call.

Needs Postgres 16+ and the driver, else it skips (tests/_project_db.py). Without
PgBouncer the parts that go through it use a direct connection, and say so.
"""

# ruff: noqa: S608 - `query` takes no parameters; every value in it is made here

from __future__ import annotations

import ast
import collections
import dataclasses
import json
import os
import pathlib
import random
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _project_db import cases_follow_source, has_pooler, new_database, query, require_postgres

from codecalc.project import claims, database, keys, migrations, outbox, record
from codecalc.project.claims import Attempt, ClaimLost, IncompleteRun, Run
from codecalc.project.database import Address, Database, Tx
from codecalc.project.errors import (
    NotAllowed,
    NotCurrent,
    NotFound,
    ProjectError,
    SchemaTooNew,
    SchemaTooOld,
    Unavailable,
)
from codecalc.values import FloatRule, encode

FAILS: list[str] = []
COUNT = [0]


def check(name: str, cond: object, detail: object = "") -> None:
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else detail}", flush=True)
    if not cond:
        FAILS.append(name)


def raised_by(work) -> BaseException | None:
    try:
        work()
    except Exception as exc:
        return exc
    return None


def raises(kind: type[BaseException], work) -> bool:
    try:
        work()
    except kind:
        return True
    return False


# ---- making a project ------------------------------------------------------

HASH = "'sha256:' || encode(sha256(convert_to({}, 'UTF8')), 'hex')"


def make_project(url: str, tries: int = 5) -> uuid.UUID:
    cases_follow_source(url)
    return query(url, "insert into codecalc.projects (name, source_language, rules_version, tries_per_job) "
                      f"values ('p', 'python', 1, {tries}) returning id")[0][0]


def make_member(url: str, project: uuid.UUID, name: str, languages: str = '{"node": "22"}',
                access: str = "owner") -> uuid.UUID:
    return query(url, "insert into codecalc.members (project_id, name, kind, access, system, codecalc_version, "
                      f"languages) values ('{project}', '{name}', 'agent', '{access}', 'linux', '0', "
                      f"'{languages}') returning id")[0][0]


def add_cases(url: str, unit: str, *, trap: bool = True) -> None:
    """Two visible cases and a held-back one, so 3 to run, and a trap, with the real
    text and hashes: the record refuses a full run that states a hidden case's text or
    hash, and a bare "3" is in most hashes. `unit` is SQL for the ids of the units."""
    for table, origin, inputs in (("cases", "edge", (1, 2)), ("hidden_cases", "edge", (3,)),
                                  ("hidden_cases", "trap", (4,) if trap else ())):
        for i in inputs:
            text = encode([i]), encode(1), origin
            query(url, f"insert into codecalc.{table} (unit_id, input, expected, origin, hash) select id, '"
                       + "', '".join((*text, record.case_hash(*text, table == "hidden_cases"))) + f"' from ({unit}) x")


def make_unit(url: str, project: uuid.UUID, name: str, *after: uuid.UUID) -> uuid.UUID:
    unit = query(url, "insert into codecalc.units (project_id, name, params, returns, float_rule, file_path, "
                      f"git_commit, source_hash, position) values ('{project}', '{name}', '[]', 'int', "
                      """'{"ulps": 0}', 'a.py', """
                      f"repeat('a', 40), {HASH.format(repr(name))}, {len(after)}) returning id")[0][0]
    for other in after:
        query(url, f"insert into codecalc.unit_dependencies values ('{unit}', '{other}')")
    add_cases(url, f"select '{unit}'::uuid as id")
    return unit


def make_job(url: str, project: uuid.UUID, unit: uuid.UUID, language: str = "node") -> uuid.UUID:
    return query(url, "insert into codecalc.jobs (project_id, unit_id, language) values "
                      f"('{project}', '{unit}', '{language}') returning id")[0][0]


def job(url: str, ident: uuid.UUID) -> dict:
    names = ("status", "holder", "claim_number", "tries_used", "matched_run_id", "needs_person_reason", "lease_until",
             "empty_claims")
    return dict(zip(names, query(url, f"select {', '.join(names)} from codecalc.jobs where id = '{ident}'")[0],
                    strict=True))


def end_lease(url: str, ident: uuid.UUID) -> None:
    query(url, f"update codecalc.jobs set lease_until = clock_timestamp() where id = '{ident}'")


def an_attempt() -> Attempt:
    return Attempt(id=uuid.uuid4(), route="direct", code_hash="sha256:" + uuid.uuid4().hex * 2)


def a_run(db: Database, unit: uuid.UUID, verdict: str = "passed", scope: str = "full",
          language: str = "node") -> Run:
    with db.transaction() as tx:
        given = record.case_set(tx, unit, scope=scope)
        built_on = claims.ports_below(tx, unit, language) if scope == "full" else None
    total = sum(case["origin"] != "trap" for case in given.cases)
    good = total if verdict == "passed" else 1
    return Run(id=uuid.uuid4(), scope=scope, verdict=verdict, system="linux", language_version="22",
               codecalc_version="0", source_hash=given.source_hash, case_set_hash=given.case_set_hash,
               float_rule=given.float_rule, rules_version=given.rules_version, cases_total=total, cases_matched=good,
               cases_mismatched=total - good, output_cut=False, trap_caught=scope == "full" or None, built_on=built_on)


def send(db: Database, member: uuid.UUID, claim: claims.Claim, verdict: str = "passed",
         scope: str = "full") -> claims.Submission:
    attempt, run = an_attempt(), a_run(db, claim.unit_id, verdict, scope, claim.language)
    return db.run(lambda tx: claims.submit(tx, member, claim.job_id, claim.claim_number, attempt, run))


# ---- worker processes ------------------------------------------------------

def many(url: str, members: list[str]) -> None:
    """One machine: a thread for each member, until every job has matched."""
    claims.LEASE_S = 3      # so that the claims that are walked away from come back during the test
    db = Database(Address.parse(url), statement_timeout_s=60, lock_timeout_s=60)
    said = threading.Lock()

    def worker(member: uuid.UUID) -> None:
        while True:
            got = claims.claim_next(db, member)
            if got is None:
                with db.transaction() as tx:
                    if not tx.value("select count(*) from codecalc.jobs where status <> 'matched'"):
                        return
                time.sleep(0.05)
                continue
            # The first claim of every tenth job is walked away from; the first try of
            # every seventh fails.
            number = int(got.job_id.hex[-4:], 16)
            outcome, tried = "left", None
            if not (number % 10 == 0 and got.claim_number == 1):
                fails = number % 7 == 0 and got.tries_used == 0
                sent = send(db, member, got, "failed" if fails else "passed")
                if fails and sent.outcome == "counted":
                    sent = send(db, member, got)
                outcome, tried = sent.outcome, sent.job_status
            with said:
                print(json.dumps([str(got.job_id), got.claim_number, outcome, tried]), flush=True)

    threads = [threading.Thread(target=worker, args=(uuid.UUID(m),)) for m in members]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)


def one(url: str, member: str, lease_s: str, clock_off_s: str) -> None:
    """Claim, say so, wait for a line, then do what it says."""
    off = float(clock_off_s)
    if off:
        real = time.time
        time.time = lambda: real() + off
    claims.LEASE_S = float(lease_s)
    db, me = Database(Address.parse(url)), uuid.UUID(member)
    got = claims.claim_next(db, me)
    print(json.dumps([str(got.job_id), got.claim_number, time.time()] if got else None), flush=True)
    for line in sys.stdin:
        try:
            if line.strip() == "renew":
                db.run(lambda tx: claims.renew(tx, me, got.job_id, got.claim_number))
                print(json.dumps("renewed"), flush=True)
            else:
                sent = send(db, me, got)
                print(json.dumps([sent.outcome, sent.job_status, sent.try_number]), flush=True)
        except ProjectError as exc:
            print(json.dumps(type(exc).__name__), flush=True)


def start(*args: object, prefix: tuple[str, ...] = ()) -> subprocess.Popen:
    return subprocess.Popen([*prefix, sys.executable, __file__, *map(str, args)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)


def ask(worker: subprocess.Popen, line: str = "") -> object:
    if line:
        worker.stdin.write(line + "\n")
        worker.stdin.flush()
    return json.loads(worker.stdout.readline())


if len(sys.argv) > 1:
    {"many": lambda u, *m: many(u, list(m)), "one": one}[sys.argv[1]](*sys.argv[2:])
    sys.exit(0)

require_postgres()
POOLED = has_pooler()
if not POOLED:
    print("note: no PgBouncer here, so nothing below goes through a pooler")


# ---- the rules of one claim ------------------------------------------------

url = new_database(pooled=POOLED)
db = Database(Address.parse(url))
project = make_project(url, tries=2)
ann, bob = make_member(url, project, "ann"), make_member(url, project, "bob", '{"rust": "1.9", "node": "22"}')
base = make_unit(url, project, "base")
top = make_unit(url, project, "top", base)
base_node, top_node = make_job(url, project, base), make_job(url, project, top)
base_rust, top_rust = make_job(url, project, base, "rust"), make_job(url, project, top, "rust")
base_cobol = make_job(url, project, base, "cobol")

first = claims.claim_next(db, ann)
check("the claim is number 1 of the only job ann can do", first and (first.job_id, first.claim_number, first.language,
      first.tries_used, first.tries_per_job) == (base_node, 1, "node", 0, 2), first)
left = query(url, f"select extract(epoch from lease_until - now()) from codecalc.jobs where id = '{base_node}'")[0][0]
check("the lease is ten minutes of the database's clock", 595 < left <= 600, left)
check("nothing more for ann: rust is not installed, top waits for base", claims.claim_next(db, ann) is None)
second = claims.claim_next(db, bob)
check("bob gets the rust job", second and second.job_id == base_rust, second)
check("a stranger is told so, not `no jobs`", raises(NotFound, lambda: claims.claim_next(db, uuid.uuid4())))

check("only the holder can renew", raises(ClaimLost, lambda: db.run(
    lambda tx: claims.renew(tx, bob, base_node, 1))))
check("only the current number can renew", raises(ClaimLost, lambda: db.run(
    lambda tx: claims.renew(tx, ann, base_node, 0))))
query(url, f"update codecalc.jobs set lease_until = now() + interval '5 s' where id = '{base_node}'")
until = db.run(lambda tx: claims.renew(tx, ann, base_node, 1))
check("renewing gives a full lease again", until == job(url, base_node)["lease_until"]
      and query(url, f"select lease_until > now() + interval '590 s' from codecalc.jobs where id = '{base_node}'")[0][0])

check("somebody else's claim is not released", db.run(lambda tx: claims.release(tx, bob, base_node, 1)) is False
      and job(url, base_node)["status"] == "claimed")
check("release gives the job back", db.run(lambda tx: claims.release(tx, ann, base_node, 1)) is True
      and job(url, base_node)["status"] == "open")
check("releasing twice is harmless", db.run(lambda tx: claims.release(tx, ann, base_node, 1)) is False)
again = claims.claim_next(db, ann)
check("the next claim has the next number", again and (again.job_id, again.claim_number) == (base_node, 2), again)

end_lease(url, base_node)
check("an ended lease is not renewed, though nobody took the job",
      raises(ClaimLost, lambda: db.run(lambda tx: claims.renew(tx, ann, base_node, 2))))
late = send(db, ann, again)
check("a result after the lease is evidence only", (late.outcome, late.try_number, late.tries_used) ==
      ("claim_lost", None, 0) and job(url, base_node)["matched_run_id"] is None, late)
check("... and is kept", query(url, "select claim_number, try_number from codecalc.attempts") == [(2, None)])
check("expire puts the job back", db.run(lambda tx: claims.expire(tx, project)) == 1
      and job(url, base_node)["status"] == "open")
check("... and leaves live claims alone", job(url, base_rust)["status"] == "claimed"
      and db.run(lambda tx: claims.expire(tx, project)) == 0)

# ---- submitting ------------------------------------------------------------

third = claims.claim_next(db, ann)
attempt, run = an_attempt(), a_run(db, base, "failed")


def send_third(tx):
    return claims.submit(tx, ann, base_node, 3, attempt, run)


failed = db.run(send_third)
check("a failed try is counted, and the claim goes on", (failed.outcome, failed.job_status, failed.try_number,
      failed.tries_used, failed.already_saved) == ("counted", "claimed", 1, 1, False), failed)
twice = db.run(send_third)
check("sending it again changes nothing", (twice.outcome, twice.try_number, twice.tries_used, twice.already_saved)
      == ("counted", 1, 1, True) and job(url, base_node)["tries_used"] == 1, twice)
check("an attempt id is not used for two things", raises(ValueError, lambda: db.run(
    lambda tx: claims.submit(tx, bob, base_rust, 1, attempt, run))))
check("a number that was never handed out is refused", raises(NotFound, lambda: db.run(
    lambda tx: claims.submit(tx, ann, base_node, 9, an_attempt(), a_run(db, base)))))

other = send(db, bob, third)
check("somebody else's submit under the live number does not count", (other.outcome, other.try_number) ==
      ("claim_lost", None) and job(url, base_node)["status"] == "claimed", other)
own = send(db, ann, again)
check("nor does the holder's own older claim", (own.outcome, own.try_number) == ("claim_lost", None)
      and job(url, base_node)["status"] == "claimed", own)

old = a_run(db, base)
query(url, f"update codecalc.units set source_hash = {HASH.format(repr('changed'))} where id = '{base}'")
was = job(url, base_node)
stale = db.run(lambda tx: claims.submit(tx, ann, base_node, 3, an_attempt(), old))
check("a run of older source is not a try, and keeps the claim", (stale.outcome, stale.job_status, stale.try_number)
      == ("judge_again", "claimed", None), stale)
check("... but neither renews it nor counts as a result in time", job(url, base_node) == was, (was, job(url, base_node)))

old = a_run(db, base)
query(url, f"""update codecalc.units set float_rule = '{{"ulps": 1}}' where id = '{base}'""")
stale = db.run(lambda tx: claims.submit(tx, ann, base_node, 3, an_attempt(), old))
check("... nor is a run under another float rule", stale.outcome == "judge_again", stale)

check("... and the tries start again: no port of this source has failed", job(url, base_node)["tries_used"] == 0,
      job(url, base_node))
send(db, ann, third, "failed")
last = send(db, ann, third, "inconclusive")
check("out of tries: a person is needed, and is told why", (last.outcome, last.job_status, last.tries_used) ==
      ("counted", "needs_person", 2) and "2 of 2 tries" in (job(url, base_node)["needs_person_reason"] or ""), last)
check("nobody is offered it", claims.claim_next(db, ann) is None)

done = send(db, bob, second)
check("a full pass by an owner matches the job", (done.outcome, done.job_status) == ("counted", "matched"), done)
after = claims.claim_next(db, bob)
check("top waits per language: rust can start, node cannot", after and after.job_id == top_rust, after)
check("... and node still waits", claims.claim_next(db, ann) is None)
shown = send(db, bob, after, "passed", "visible")
check("passing only the visible cases is not a match", shown.job_status == "checking", shown)

query(url, "update codecalc.projects set rules_version = 2")
check("a codecalc with older rules is not given a job", raises(SchemaTooNew, lambda: claims.claim_next(db, bob)))
late_run = a_run(db, base)
check("... nor may it submit", raises(SchemaTooNew, lambda: db.run(
    lambda tx: claims.submit(tx, ann, base_node, 3, an_attempt(), late_run))))
record.RULES_VERSION = 3
check("a codecalc with newer rules is not either", raises(SchemaTooOld, lambda: claims.claim_next(db, bob)))
record.RULES_VERSION = 2
back = claims.claim_next(db, bob)
check("a stale job is offered again, with its tries counted from 0", back and (back.job_id, back.claim_number,
      back.tries_used) == (base_rust, 2, 0), back)
sent = send(db, bob, back)
check("... and its attempts are numbered on", (sent.job_status, sent.try_number, sent.tries_used) == ("matched", 2, 1),
      sent)

lowered = make_job(url, project, base, "ruby")
query(url, f"update codecalc.jobs set tries_used = 2 where id = '{lowered}'")
check("a job left without tries is shown to a person", db.run(lambda tx: claims.expire(tx, project)) == 1
      and job(url, lowered)["status"] == "needs_person", job(url, lowered))
query(url, f"update codecalc.jobs set status = 'open', tries_used = 0, empty_claims = 10 where id = '{lowered}'")
check("so is one that was let go of after ten empty claims", db.run(lambda tx: claims.expire(tx, project)) == 1
      and job(url, lowered)["status"] == "needs_person", job(url, lowered))
record.RULES_VERSION = 1


# ---- a run that did not cover everything -----------------------------------

url = new_database(pooled=POOLED)
db = Database(Address.parse(url))
project = make_project(url)
ann = make_member(url, project, "ann")
unit = make_unit(url, project, "u")
only = make_job(url, project, unit)
got = claims.claim_next(db, ann)


def partly(work, scope: str, total: int, verdict: str = "passed") -> bool:
    good = total if verdict == "passed" else 0
    run = dataclasses.replace(a_run(db, unit, verdict, scope), cases_total=total, cases_matched=good,
                              cases_mismatched=total - good)
    return raises(IncompleteRun, lambda: db.run(lambda tx: work(tx, run)))


def under_the_claim(tx, run):
    return claims.submit(tx, ann, only, 1, an_attempt(), run)


check("1 of 3 cases is not a full pass", partly(under_the_claim, "full", 1))
check("1 of 3 cases is not a full failure", partly(under_the_claim, "full", 1, "failed"))
check("1 of 2 visible cases is not a visible pass", partly(under_the_claim, "visible", 1))
check("... and nothing was stored", query(url, "select count(*) from codecalc.attempts") == [(0,)]
      and job(url, only)["status"] == "claimed")


def blind(work, **more) -> bool:
    run = dataclasses.replace(a_run(db, unit, "failed"), **more)
    return raises(IncompleteRun, lambda: db.run(lambda tx: work(tx, run)))


check("a full failure whose trap was missed says nothing", blind(under_the_claim, trap_caught=False)
      and blind(under_the_claim, trap_caught=None))
check("nor does a failure that shows no mismatch", blind(under_the_claim, cases_matched=3, cases_mismatched=0))
check("... and none of them used a try", job(url, only)["tries_used"] == 0
      and query(url, "select count(*) from codecalc.attempts") == [(0,)])
send(db, ann, got, "passed", "visible")
waiting = db.run(lambda tx: claims.next_check(tx, ann))
check("nor does an owner's check settle anything with a missed trap", blind(
    lambda tx, run: claims.submit_check(tx, ann, only, waiting.attempt_id, waiting.code_hash, run, reopening=waiting.reopening), trap_caught=False)
    and job(url, only)["status"] == "checking")
check("nor does an owner's check pass with 1 of 3", partly(
    lambda tx, run: claims.submit_check(tx, ann, only, waiting.attempt_id, waiting.code_hash, run, reopening=waiting.reopening), "full", 1))
query(url, "delete from codecalc.hidden_cases where origin = 'trap'")
check("without a trap there is no full pass", partly(
    lambda tx, run: claims.submit_check(tx, ann, only, waiting.attempt_id, waiting.code_hash, run, reopening=waiting.reopening), "full", 3))
query(url, "delete from codecalc.hidden_cases")
query(url, "delete from codecalc.cases")
bare = dataclasses.replace(a_run(db, unit), cases_total=1, cases_matched=1, cases_mismatched=0)
check("without cases there is none either", raises(IncompleteRun, lambda: db.run(
    lambda tx: claims.submit_check(tx, ann, only, waiting.attempt_id, waiting.code_hash, bare, reopening=waiting.reopening))) and job(url, only)["status"] == "checking")


# ---- what a run got wrong --------------------------------------------------

url = new_database(pooled=POOLED)
db = Database(Address.parse(url))
project = make_project(url)
ann = make_member(url, project, "ann")
unit = make_unit(url, project, "u")
only = make_job(url, project, unit)


def wrong_at(scope: str, detail: str) -> Run:
    return dataclasses.replace(a_run(db, unit, "failed", scope), first_mismatch={"input": detail})


def kept(run: Run) -> list[tuple]:
    """What the run's own row says, and what the owners' table says."""
    return [tuple(row) for row in query(
        url, "select r.first_mismatch, m.first_mismatch from codecalc.runs r left join codecalc.full_run_mismatches m "
             f"on m.run_id = r.id where r.id = '{run.id}'")]


def submits(run: Run):
    attempt = an_attempt()
    return lambda tx: claims.submit(tx, ann, only, got.claim_number, attempt, run)


def stored(work) -> object:
    try:
        return db.run(work)
    except ProjectError as exc:
        return exc


got = claims.claim_next(db, ann)
seen, full = wrong_at("visible", "seen"), wrong_at("full", "from a full run")
answer = stored(submits(seen))
check("a visible run keeps its first mismatch", kept(seen) == [({"input": "seen"}, None)], (answer, kept(seen)))
again = submits(full)
answer = stored(again)
check("that of a full run goes to the owners' table, not into the run",
      kept(full) == [(None, {"input": "from a full run"})], (answer, kept(full)))
answer = stored(again)
check("... also when it is sent again", getattr(answer, "already_saved", False) and len(kept(full)) == 1, answer)
end_lease(url, only)
late = wrong_at("full", "late")
answer = stored(submits(late))
check("... and when it comes too late to count", getattr(answer, "outcome", "") == "claim_lost"
      and kept(late) == [(None, {"input": "late"})], (answer, kept(late)))
got = claims.claim_next(db, ann)
send(db, ann, got, "passed", "visible")
waiting = db.run(lambda tx: claims.next_check(tx, ann))
checked = wrong_at("full", "checked")
answer = stored(lambda tx: claims.submit_check(tx, ann, only, waiting.attempt_id, waiting.code_hash, checked, reopening=waiting.reopening))
check("... and for an owner's check", getattr(answer, "outcome", "") == "settled"
      and kept(checked) == [(None, {"input": "checked"})], (answer, kept(checked)))


# ---- a text that holds a hidden case ---------------------------------------
# An agent on an owner's machine may choose the model, the path and what its port
# prints. No answer may tell it whether it wrote down a hidden case.

SECRET, GUESS = encode([3]), encode([5])


def a_world(tries: int = 5, languages: tuple[str, ...] = ("node",)) -> None:
    global url, db, project, ann, unit, jobs
    url = new_database(pooled=POOLED)
    db = Database(Address.parse(url))
    project = make_project(url, tries)
    ann = make_member(url, project, "ann", json.dumps(dict.fromkeys(languages, "1")))
    unit = make_unit(url, project, "u")
    jobs = {language: make_job(url, project, unit, language) for language in languages}


def said(run_id: uuid.UUID) -> dict:
    """What a guest could read of an attempt and its run."""
    names = ("model", "file_path", "system", "language_version", "codecalc_version", "r.first_mismatch")
    row = query(url, f"select {', '.join(names)} from codecalc.runs r join codecalc.attempts a on a.id = r.attempt_id "
                     f"where r.id = '{run_id}'")
    return dict(zip(names, row[0], strict=True)) if row else {}


def counted() -> int:
    return sum(times for _, times in db.run(lambda tx: claims.withheld(tx, ann)))


def statements(work) -> tuple[object, list[str]]:
    """What came back, and every statement that was sent for it."""
    sent, real = [], Tx._run

    def noting(tx, sql, params, **more):
        sent.append(sql)
        return real(tx, sql, params, **more)
    Tx._run = noting
    try:
        return stored(work), sent
    finally:
        Tx._run = real


answers = {}
for text in (GUESS, SECRET):
    a_world()
    got = claims.claim_next(db, ann)
    attempt = dataclasses.replace(an_attempt(), model=f"m {text}", file_path=f"{text}.js")
    run = dataclasses.replace(a_run(db, unit, "failed", "visible"), system=f"s {text}", language_version=text,
                              codecalc_version=text, first_mismatch={"input": encode([1]), "got": text})
    answers[text] = statements(lambda tx, n=got.job_id, a=attempt, r=run: claims.submit(tx, ann, n, 1, a, r))
    now = said(run.id)
    if text == GUESS:
        check("a text without a hidden case is stored as it is", now == {
            "model": f"m {text}", "file_path": f"{text}.js", "system": f"s {text}", "language_version": text,
            "codecalc_version": text, "r.first_mismatch": {"input": encode([1]), "got": text}} and counted() == 0, now)
    else:
        check("one that holds one is replaced by one fixed word", set(map(str, now.values())) == {
            "withheld", "{'withheld': True}"}, (answers[text][0], now))
        check("... which is counted once for the attempt, for owners", counted() == 1)
        again = stored(lambda tx, n=got.job_id, a=attempt, r=run: claims.submit(tx, ann, n, 1, a, r))
        check("... and not again when it is sent again", getattr(again, "already_saved", False) and counted() == 1, again)
check("both get the same answer", isinstance(answers[SECRET][0], claims.Submission)
      and answers[SECRET][0] == answers[GUESS][0], (answers[GUESS][0], answers[SECRET][0]))
check("... after the same statements", answers[SECRET][1] == answers[GUESS][1] and len(answers[GUESS][1]) > 5)

ident, digest = query(url, "select id::text, hash from codecalc.hidden_cases where origin <> 'trap'")[0]
for what, detail, hides in (
        ("its id", {"got": f"case {ident}"}, True), ("its hash", {"a": [{"b": digest}]}, True),
        ("its input as JSON", {"input": json.loads(SECRET)}, True), ("its input as a name", {SECRET: 1}, True),
        ("its input as JSON in a list", {"got": [json.loads(SECRET)]}, True),
        ("only an answer that a visible case has too", {"input": encode([2]), "expected": encode(1)}, False)):
    a_world()
    if hides:       # the ids are new in every database
        now_id, now_hash = query(url, "select id::text, hash from codecalc.hidden_cases where origin <> 'trap'")[0]
        detail = json.loads(json.dumps(detail).replace(ident, now_id).replace(digest, now_hash))
    got = claims.claim_next(db, ann)
    run = dataclasses.replace(a_run(db, unit, "failed", "visible"), first_mismatch=detail)
    answer = stored(submits(run)) if (only := got.job_id) else None
    check(f"a visible run's mismatch that holds {what}: {'withheld' if hides else 'kept'}",
          said(run.id).get("r.first_mismatch") == ({"withheld": True} if hides else detail), (answer, said(run.id)))
a_world()
query(url, f"insert into codecalc.hidden_cases (unit_id, input, expected, origin, hash) select unit_id, input, '[\"i\",\"9\"]', "
           f"'trap', {HASH.format(repr('another trap'))} from codecalc.cases where input = '{encode([1])}'")
got = claims.claim_next(db, ann)
only = got.job_id
run = dataclasses.replace(a_run(db, unit, "failed", "visible"), first_mismatch={"input": encode([1])})
answer = stored(submits(run))
check("a trap on a visible input does not hide that input", said(run.id).get("r.first_mismatch") == {"input": encode([1])},
      (answer, said(run.id)))

# Counted, but nothing to see, where no try is used: or an agent could ask for ever.
a_world(languages=("node", "ruby", "go"))
got = claims.claim_next(db, ann)
only = got.job_id


def probe(text: str = SECRET, verdict: str = "failed", scope: str = "visible", **more) -> object:
    run = dataclasses.replace(a_run(db, unit, verdict, scope), **more)
    attempt = dataclasses.replace(an_attempt(), model=text)
    return stored(lambda tx: claims.submit(tx, ann, only, got.claim_number, attempt, run))


old = [probe(source_hash="sha256:" + "0" * 64) for _ in range(5)]
check("a run of older source with such a text changes nothing that shows", {getattr(a, "outcome", a) for a in old}
      == {"judge_again"} and job(url, only)["status"] == "claimed" and counted() == 5, (old, counted()))
answer = probe()
check("at the next try the job goes to a person", (answer.outcome, answer.job_status, answer.tries_used)
      == ("counted", "needs_person", 1), answer)
now = {name: job(url, ident) for name, ident in jobs.items()}
check("... with the unit's other free jobs", {row["status"] for row in now.values()} == {"needs_person"}, now)
check("... and the reason, which guests can read, does not say why", not re.search(
    "hidden|text|withheld|guess", " ".join(row["needs_person_reason"] for row in now.values())), now)
check("... owners are told", db.run(lambda tx: claims.withheld(tx, ann)) == [("u", 6)])
gus = make_member(url, project, "gus", access="guest")
check("... and nobody else", raises(NotAllowed, lambda: db.run(lambda tx: claims.withheld(tx, gus))))
db.run(lambda tx: claims.reopen(tx, ann, only))
check("reopening starts the count again", counted() == 0 and job(url, only)["status"] == "open")
got = claims.claim_next(db, ann)
only = got.job_id
check("... so the work goes on", probe(GUESS).job_status == "claimed" and probe().job_status == "claimed")
probe()
answer = probe(verdict="passed", scope="full")
check("a proven match stands", answer.job_status == "matched", answer)

# An owner's check of a job whose unit has used up its count.
a_world()
got = claims.claim_next(db, ann)
only = got.job_id
for _ in range(2):
    probe()
probe(verdict="passed")
waiting = db.run(lambda tx: claims.next_check(tx, ann))
check("a passed try still goes to an owner's check", waiting is not None and counted() == 3, counted())
odd = dataclasses.replace(a_run(db, unit, "failed"), system=SECRET)
answer = stored(lambda tx: claims.submit_check(tx, ann, only, waiting.attempt_id, waiting.code_hash, odd, reopening=waiting.reopening))
check("... which, failing, leaves the job to a person", getattr(answer, "job_status", "") == "needs_person"
      and said(odd.id)["system"] == "withheld" and counted() == 4, (answer, counted()))

long = dataclasses.replace(an_attempt(), model="x" * (claims.MAX_TEXT + 1))
check("a very long text is refused before anybody looks what is in it", isinstance(raised_by(
    lambda: db.run(lambda tx: claims.submit(tx, ann, only, 1, long, a_run(db, unit, "failed", "visible")))), ValueError))


# ---- jobs that would wait for ever -----------------------------------------

url = new_database(pooled=POOLED)
db = Database(Address.parse(url))
project = make_project(url)
ann = make_member(url, project, "ann", '{"node": "22", "rust": "1.9"}')
outside = make_unit(url, project, "outside")
even = make_unit(url, project, "even", outside)
odd = make_unit(url, project, "odd", even)
query(url, f"insert into codecalc.unit_dependencies values ('{even}', '{odd}')")
user = make_unit(url, project, "user", odd)
jobs = {name: make_job(url, project, u) for name, u in (
    ("outside", outside), ("even", even), ("odd", odd), ("user", user))}


def claim_and(status: str) -> str:
    """Claim, match if asked to, and the name of the job."""
    got = claims.claim_next(db, ann)
    if got is None:
        return "nothing"
    if status == "match":
        send(db, ann, got)
    return next(name for name, ident in jobs.items() if ident == got.job_id)


held = [claim_and("hold") for _ in range(3)]
check("inside a loop only what a function calls outside it is waited for", held == ["outside", "odd", "nothing"], held)
for name in held[:2]:
    db.run(lambda tx, ident=jobs[name]: claims.release(tx, ann, ident, 1))
order = [claim_and("match") for _ in range(4)]
check("functions that call each other are handed out, then what calls them", order[0] == "outside"
      and set(order[1:3]) == {"even", "odd"} and order[3] == "user", order)
check("nothing is stuck", db.run(lambda tx: claims.stuck(tx, project)) == [])

clock = make_unit(url, project, "clock")
query(url, f"update codecalc.units set not_recordable_reason = 'reads the time' where id = '{clock}'")
jobs = {"clock": make_job(url, project, clock), "caller": make_job(url, project, make_unit(url, project, "caller", clock)),
        "rusty": make_job(url, project, make_unit(url, project, "rusty", outside), "rust")}
failing = make_unit(url, project, "failing")
jobs["failing"] = make_job(url, project, failing)
jobs["after"] = make_job(url, project, make_unit(url, project, "after", failing))
query(url, f"update codecalc.jobs set status = 'needs_person' where id = '{jobs['failing']}'")
check("none of these is handed out", claim_and("hold") == "nothing")
why = {s.unit: s.reason for s in db.run(lambda tx: claims.stuck(tx, project))}
check("each is listed with its reason", set(why) == {"clock", "caller", "rusty", "after"}
      and "reads the time" in why["clock"] and "calls clock" in why["caller"]
      and "outside, which has no job in rust" in why["rusty"] and "waits for a person" in why["after"], why)
# The database sends only dependencies that can be part of a loop, by position.
# Random projects with random positions: nothing that is in one may be left out.
draw = random.Random(2152)  # noqa: S311 -- not a secret, and the same every time
wrong = with_loops = 0
for _ in range(40):
    drawn = make_project(url)
    size = draw.randint(2, 9)
    query(url, "insert into codecalc.units (project_id, name, params, returns, float_rule, file_path, git_commit, "
               f"source_hash, position) select '{drawn}', 'u' || n, '[]', 'int', '{{\"ulps\": 0}}', 'a.py', "
               f"repeat('a', 40), {HASH.format('n::text')}, "
               f"(array[{', '.join(str(draw.randint(-3, 6)) for _ in range(size))}])[n + 1] "
               f"from generate_series(0, {size - 1}) n")
    ids = {name: str(ident) for ident, name in query(
        url, f"select id, name from codecalc.units where project_id = '{drawn}'")}
    calls_made = {(ids[f"u{a}"], ids[f"u{b}"]) for a, b in (
        (draw.randrange(size), draw.randrange(size)) for _ in range(draw.randint(1, 14))) if a != b}
    if calls_made:
        query(url, "insert into codecalc.unit_dependencies values " + ", ".join(f"('{a}', '{b}')" for a, b in calls_made))
    expected = claims.edges_in_loops(sorted(calls_made))
    with_loops += bool(expected)
    wrong += db.run(lambda tx, p=drawn: claims._loops(tx, p)) != expected
check("loops are found whatever the positions are", wrong == 0 and with_loops > 10, (wrong, with_loops))
query(url, f"delete from codecalc.projects where id <> '{project}'")
check("the loop finder agrees with a small example", claims.edges_in_loops(
    [(1, 2), (2, 3), (3, 1), (3, 4), (4, 5), (5, 4), (5, 6)]) == {(1, 2), (2, 3), (3, 1), (4, 5), (5, 4)})
check("... and a long chain is no problem", claims.edges_in_loops([(i, i + 1) for i in range(20000)]) == set())


# ---- claimed again and again for nothing -----------------------------------

url = new_database(pooled=POOLED)
db = Database(Address.parse(url))
project = make_project(url, tries=3)
ann, bob = make_member(url, project, "ann"), make_member(url, project, "bob")
gus = make_member(url, project, "gus", access="guest")
unit = make_unit(url, project, "u")
only = make_job(url, project, unit)
for how in ("lapse", "release"):
    for _ in range(9):
        got = claims.claim_next(db, ann)
        end_lease(url, only)
    got = claims.claim_next(db, ann)
    check(f"{how}: the tenth claim is still handed out", got is not None and got.tries_used == 0, got)
    if how == "lapse":
        end_lease(url, only)
        check("a guest is not offered an eleventh, and changes nothing", claims.claim_next(db, gus) is None
              and job(url, only)["status"] == "claimed")
        check("an owner is not either", claims.claim_next(db, ann) is None)
    else:
        db.run(lambda tx, n=got.claim_number: claims.release(tx, ann, only, n))
    now = job(url, only)
    check(f"{how}: ... and then a person must look, without a try being used", (now["status"], now["tries_used"]) ==
          ("needs_person", 0) and "10 times" in (now["needs_person_reason"] or ""), now)
    check(f"{how}: reopen", db.run(lambda tx: claims.reopen(tx, ann, only)) and job(url, only)["status"] == "open")
for _ in range(9):
    got = claims.claim_next(db, ann)
    end_lease(url, only)
got = claims.claim_next(db, ann)
send(db, ann, got, "failed")
end_lease(url, only)
check("a stored try starts the count again", claims.claim_next(db, ann) is not None)
end_lease(url, only)

# ---- reopening -------------------------------------------------------------

check("only a job that needs a person is reopened", db.run(lambda tx: claims.reopen(tx, ann, only)) is False)
query(url, "update codecalc.jobs set status = 'needs_person', holder = null, lease_until = null, tries_used = 3")
check("a guest may not reopen", raises(NotAllowed, lambda: db.run(lambda tx: claims.reopen(tx, gus, only))))
for wrong in (0, 4):
    check(f"{wrong} more tries is refused",
          raises(ValueError, lambda n=wrong: db.run(lambda tx: claims.reopen(tx, ann, only, n))))
check("one more try", db.run(lambda tx: claims.reopen(tx, ann, only, 1)) is True)
check("... twice is harmless", db.run(lambda tx: claims.reopen(tx, ann, only, 1)) is False)
check("... and it is one", send(db, ann, claims.claim_next(db, ann), "failed").job_status == "needs_person")

# ---- an owner's check ------------------------------------------------------


def to_checking() -> uuid.UUID:
    db.run(lambda tx: claims.reopen(tx, ann, only))
    send(db, gus, claims.claim_next(db, gus), "passed", "visible")
    return db.run(lambda tx: claims.next_check(tx, ann)).attempt_id


def reopenings(ident: uuid.UUID) -> int:
    """What `next_check` would say now."""
    return query(url, f"select reopenings from codecalc.jobs where id = '{ident}'")[0][0]


def settle(member: uuid.UUID, attempt_id: uuid.UUID, run: Run) -> claims.CheckResult:
    code = query(url, f"select code_hash from codecalc.attempts where id = '{attempt_id}'")[0][0]
    return db.run(lambda tx: claims.submit_check(tx, member, only, attempt_id, code, run, reopening=reopenings(only)))


check("nothing to check yet", db.run(lambda tx: claims.next_check(tx, ann)) is None)
cobol = make_member(url, project, "cob", '{"cobol": "3"}')
tried = to_checking()
check("a check is offered only in a language the owner has", db.run(lambda tx: claims.next_check(tx, cobol)) is None)
check("a guest is not offered one", raises(NotAllowed, lambda: db.run(lambda tx: claims.next_check(tx, gus))))
check("a guest cannot settle one", raises(NotAllowed, lambda: settle(gus, tried, a_run(db, unit))))
check("a run of the visible cases settles nothing",
      raises(ValueError, lambda: settle(ann, tried, a_run(db, unit, "passed", "visible"))))
before = job(url, only)["tries_used"]
bad = settle(ann, tried, a_run(db, unit, "failed"))
check("a failed check gives the job back without a new try", (bad.outcome, bad.job_status) == ("settled", "open")
      and job(url, only)["tries_used"] == before, (bad, job(url, only)))
for broken in ({"trap_caught": False}, {"cases_matched": 3, "cases_mismatched": 0}):
    query(url, "update codecalc.jobs set status = 'needs_person'")
    tried = to_checking()
    settle(ann, tried, a_run(db, unit))
    blind_run = dataclasses.replace(a_run(db, unit, "failed"), **broken)
    check(f"a failure that proves nothing does not undo a match: {broken}",
          raises(IncompleteRun, lambda t=tried, r=blind_run: settle(bob, t, r)) and job(url, only)["status"] == "matched")
    query(url, "update codecalc.jobs set matched_run_id = null, status = 'needs_person'")
tried = to_checking()
settle(ann, tried, a_run(db, unit, "failed"))
for first, then in (("failed", "passed"), ("passed", "failed")):
    if first == "passed":
        tried = to_checking()
        settle(ann, tried, a_run(db, unit, first))
    again = a_run(db, unit, then)
    other = settle(bob, tried, again)
    now = job(url, only)
    check(f"{first}, then {then}: the job differs, and says why", (other.outcome, other.job_status, now["status"],
          now["matched_run_id"]) == ("settled", "differs", "differs", None) and "disagree" in now["needs_person_reason"],
          (other, now))
    check("... also when it is sent again", settle(bob, tried, again).job_status == "differs")
    check("... and nobody is offered it", claims.claim_next(db, ann) is None)
db.run(lambda tx: claims.reopen(tx, ann, only))
check("an inconclusive run does not undo a reopening", settle(bob, tried, a_run(db, unit, "inconclusive")).outcome
      == "too_late" and job(url, only)["status"] == "open")
query(url, "update codecalc.jobs set status = 'needs_person'")
tried = to_checking()
settle(ann, tried, a_run(db, unit))
check("an inconclusive run contradicts nothing", settle(bob, tried, a_run(db, unit, "inconclusive")).outcome == "too_late"
      and job(url, only)["status"] == "matched")
query(url, "update codecalc.jobs set status = 'needs_person', matched_run_id = null")
tried = to_checking()
settle(ann, tried, a_run(db, unit, "failed"))
got = claims.claim_next(db, gus)
check("once it is claimed again, a contradiction is only stored", settle(bob, tried, a_run(db, unit)).outcome == "too_late"
      and job(url, only)["status"] == "claimed")
db.run(lambda tx: claims.release(tx, gus, only, got.claim_number))
check("... also after that claim was given back", settle(bob, tried, a_run(db, unit)).outcome == "too_late"
      and job(url, only)["status"] == "open")
query(url, "update codecalc.jobs set status = 'needs_person', holder = null, lease_until = null")
tried = to_checking()
query(url, "update codecalc.jobs set tries_used = 3")
check("a failed check of the last try needs a person",
      settle(ann, tried, a_run(db, unit, "failed")).job_status == "needs_person")
tried = to_checking()
older = a_run(db, unit)
query(url, f"update codecalc.units set source_hash = {HASH.format(repr('newer'))}")
check("a check of older source leaves it waiting", settle(ann, tried, older).outcome == "judge_again"
      and job(url, only)["status"] == "checking")
check("... and its tries were those of the older source", job(url, only)["tries_used"] == 0, job(url, only))
check("a check of other code than the attempt's is refused", raises(ValueError, lambda: db.run(
    lambda tx: claims.submit_check(tx, ann, only, tried, "sha256:" + "0" * 64, a_run(db, unit), reopening=reopenings(only))))
    and job(url, only)["status"] == "checking")
# Stored while it judged another source, so nobody looked whether it proves anything.
ahead = "sha256:" + "d" * 64
settle(ann, tried, dataclasses.replace(a_run(db, unit, "failed"), source_hash=ahead, trap_caught=False))
query(url, f"update codecalc.units set source_hash = '{ahead}'")
settled = [settle(who, tried, a_run(db, unit)) for who in (ann, bob)]
check("a run that missed its trap contradicts nothing later either", job(url, only)["status"] == "matched", settled)
query(url, "update codecalc.jobs set status = 'needs_person', matched_run_id = null")
tried = to_checking()
gate, results = threading.Barrier(2), []


def race(member: uuid.UUID) -> None:
    ready = a_run(db, unit)
    gate.wait(10)
    results.append((settle(member, tried, ready), ready))


owners = [threading.Thread(target=race, args=(m,)) for m in (ann, bob)]
for t in owners:
    t.start()
for t in owners:
    t.join(60)
check("two owners at once: one settles it, the other is too late, both runs are kept",
      sorted((x.outcome, x.job_status) for x, _ in results) == [("settled", "matched"), ("too_late", "matched")],
      results)
won = next(ready for x, ready in results if x.outcome == "settled")
resent = settle(ann, tried, won)
check("sending the check again changes nothing", (resent.outcome, resent.already_saved) == ("settled", True)
      and job(url, only)["matched_run_id"] == won.id, resent)


# ---- the clock inside one long transaction ---------------------------------

url = new_database(pooled=POOLED)
db = Database(Address.parse(url))
project = make_project(url)
ann, bob = make_member(url, project, "ann"), make_member(url, project, "bob")
unit = make_unit(url, project, "u")
only = make_job(url, project, unit)
claims.LEASE_S = 1
slow = claims.claim_next(db, ann)
claims.LEASE_S = 600
ready = a_run(db, unit)
with db.transaction() as tx:
    tx.now()                    # now() stands still from here on
    time.sleep(1.5)
    paused = claims.submit(tx, ann, only, slow.claim_number, an_attempt(), ready)
check("a pause after the transaction began does not stretch the lease", paused.outcome == "claim_lost", paused)


# ---- two claims at the same moment -----------------------------------------

second_job = make_job(url, project, make_unit(url, project, "second"))
quick = Database(Address.parse(url), lock_timeout_s=1)
with db.transaction() as tx:
    a = claims.claim(tx, ann)
    try:
        b = quick.run(lambda other: claims.claim(other, bob), attempts=1)
    except ProjectError as exc:
        b = exc     # it waited
check("a claim that is not committed yet is skipped, not waited for", isinstance(b, claims.Claim)
      and {a.job_id, b.job_id} == {only, second_job}, (a, b))
db.run(lambda tx: claims.release(tx, ann, a.job_id, a.claim_number))
db.run(lambda tx: claims.release(tx, bob, b.job_id, b.claim_number))
query(url, f"delete from codecalc.jobs where id = '{second_job}'")


# ---- a change of source at the same moment as a match ----------------------

mine = claims.claim_next(db, ann)
ready = a_run(db, unit)
going = threading.Event()
answers: list[object] = []


def change() -> None:
    with Database(Address.parse(url)).transaction() as other:
        other.execute(f"update codecalc.units set source_hash = {HASH.format(repr('later'))} where id = %s", unit)
        going.set()
        time.sleep(0.5)


changer = threading.Thread(target=change)
changer.start()
going.wait(10)
answers.append(db.run(lambda tx: claims.submit(tx, ann, only, mine.claim_number, an_attempt(), ready)))
changer.join(60)
check("a match waits for a change of source and then sees it", answers[0].outcome == "judge_again", answers)


# ---- a change of source while a result waits for the job -------------------

url = new_database(pooled=POOLED)
db = Database(Address.parse(url))
project = make_project(url)
ann = make_member(url, project, "ann")
unit = make_unit(url, project, "u")
only = make_job(url, project, unit)
got = claims.claim_next(db, ann)
# Of the visible cases: a full run holds the unit still, and then the change waits.
old, out = a_run(db, unit, "failed", "visible"), []
with db.transaction() as tx:
    tx.execute("select 1 from codecalc.jobs where id = %s for update", only)
    sender = threading.Thread(target=lambda: out.append(Database(Address.parse(url)).run(
        lambda tx: claims.submit(tx, ann, only, 1, an_attempt(), old))))
    sender.start()
    time.sleep(1)
    with Database(Address.parse(url)).transaction() as other:
        other.execute("update codecalc.units set source_hash = %s where id = %s", "sha256:" + "c" * 64, unit)
sender.join(60)
check("a source that changed while the result waited for the job is seen", out and out[0].outcome == "judge_again"
      and job(url, only)["tries_used"] == 0, out)


# ---- a lost connection while committing ------------------------------------

class Cutter:
    """A proxy that ends the connection when the client commits: before the server
    hears of it, or after the server did it and before the client is told."""

    def __init__(self, target: str) -> None:
        parts = urlsplit(target)
        self.to = (parts.hostname, parts.port)
        self.server = socket.create_server(("127.0.0.1", 0))
        login = parts.netloc.rpartition("@")[0]
        self.url = urlunsplit(parts._replace(netloc=f"{login}@127.0.0.1:{self.server.getsockname()[1]}"))
        self.cut: str | None = None
        self.cuts = 0
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            client, _ = self.server.accept()
            threading.Thread(target=self.carry, args=(client,), daemon=True).start()

    def carry(self, client: socket.socket) -> None:
        server = socket.create_connection(self.to)
        try:
            while True:
                for side in select.select([client, server], [], [])[0]:
                    data = side.recv(65536)
                    if not data:
                        return
                    if side is client and self.cut and re.search(rb"(?i)(?<![a-z_])commit(?![a-z_])", data):
                        how, self.cut = self.cut, None
                        self.cuts += 1
                        if how == "after":
                            server.sendall(data)
                            server.recv(65536)
                        return
                    (server if side is client else client).sendall(data)
        except OSError:
            pass
        finally:
            client.close()
            server.close()


direct = new_database()
project = make_project(direct)
ann = make_member(direct, project, "ann")
units = [make_unit(direct, project, f"u{i}") for i in range(4)]
jobs = [make_job(direct, project, u) for u in units]
cutter = Cutter(direct)
db = Database(Address.parse(cutter.url))
with db.transaction() as tx:
    tx.now()

for when, cuts in (("after", 1), ("before", 2)):
    cutter.cut = when
    got = claims.claim_next(db, ann)
    held = query(direct, "select id, claim_number from codecalc.jobs where status = 'claimed'")
    check(f"cut {when} the commit: the claim returned is the only new one", cutter.cuts == cuts and got
          and (got.job_id, got.claim_number) in held and len(held) == cuts, (got, held, cutter.cuts))

attempt, run = an_attempt(), a_run(db, got.unit_id)


def resend(tx):
    return claims.submit(tx, ann, got.job_id, got.claim_number, attempt, run)


for when, already in (("before", False), ("after", True)):
    cutter.cut = when
    check(f"cut {when} the commit: submit says the outcome is unknown", raises(Unavailable, lambda: db.run(resend)))
    if already:
        break
sent = db.run(resend)
check("... and sending it again stores it once", sent.already_saved and sent.outcome == "counted" and
      query(direct, "select count(*) from codecalc.runs")[0][0] == 1 and job(direct, got.job_id)["status"] == "matched",
      sent)

# The trap in looking a claim up: ours was not saved, and another thread of the
# same member got the same job under the same number.
real_run, calls = db.run, []


def run_with_a_rival(work, **more):
    calls.append(1)
    if len(calls) == 1:
        def lose(tx):
            work(tx)
            raise Unavailable("lost", outcome_unknown=True)     # rolls back: not saved
        try:
            return real_run(lose, **more)
        finally:
            rivals.append(real_run(lambda tx: claims.claim(tx, ann)))
    return real_run(work, **more)


rivals: list[claims.Claim] = []
db.run = run_with_a_rival
mine = claims.claim_next(db, ann)
check("a rival's claim of the same job and number is not taken for ours", mine and rivals
      and mine.job_id != rivals[0].job_id, (mine, rivals))

# The server is still busy with our commit when we look: wait for it.
del db.run
slow = Database(Address.parse(direct))
calls, landed = [], []


def commit_late() -> None:
    with slow.transaction() as tx:
        landed.append(claims.claim(tx, ann))
        began_late.set()
        time.sleep(1)


def run_and_lose(work, **more):
    calls.append(1)
    if len(calls) == 1:
        late = threading.Thread(target=commit_late)
        late.start()
        began_late.wait(10)
        # What `work` would have remembered before the commit.
        real_claim, claims.claim = claims.claim, lambda tx, member: landed[0]
        try:
            work(None)
        finally:
            claims.claim = real_claim
        raise Unavailable("lost", outcome_unknown=True)
    return real_run(work, **more)


query(direct, "update codecalc.jobs set status = 'open', holder = null, lease_until = null where status = 'claimed'")
began_late = threading.Event()
db.run = run_and_lose
mine = claims.claim_next(db, ann)
check("a commit that lands while we look is found", mine == landed[0] and len(calls) == 2, (mine, landed, calls))


# ---- a guest key -----------------------------------------------------------

url = new_database(pooled=POOLED)
project = make_project(url, tries=2)
ann = make_member(url, project, "ann")
unit = make_unit(url, project, "u")
make_job(url, project, unit)
make_job(url, project, make_unit(url, project, "v", unit))
owner = Database(Address.parse(url))
with owner.transaction() as tx:
    invited = keys.create_guest(tx, Address.parse(url), project, "gus", languages={"node": "22"})
guest, gus = Database(invited.address), invited.member_id

got = claims.claim_next(guest, gus)
check("a guest can claim", got is not None)
check("... renew", guest.run(lambda tx: claims.renew(tx, gus, got.job_id, got.claim_number)))
check("... release", guest.run(lambda tx: claims.release(tx, gus, got.job_id, got.claim_number)))
got = claims.claim_next(guest, gus)
attempt = an_attempt()
run = dataclasses.replace(a_run(guest, got.unit_id, "failed", "visible"), first_mismatch={"input": "1"})
tried = [guest.run(lambda tx: claims.submit(tx, gus, got.job_id, got.claim_number, attempt, run)) for _ in range(2)]
check("... fail a try, and send it again", [(t.job_status, t.tries_used, t.already_saved) for t in tried]
      == [("claimed", 1, False), ("claimed", 1, True)], tried)
old = dataclasses.replace(a_run(guest, got.unit_id, "failed", "visible"), source_hash="sha256:" + "0" * 64)
check("... hear that a run is out of date", guest.run(lambda tx: claims.submit(
    tx, gus, got.job_id, got.claim_number, an_attempt(), old)).outcome == "judge_again")
check("... ask what is stuck", guest.run(lambda tx: claims.stuck(tx, project)) == [])
end_lease(url, got.job_id)
check("... leave a late result as evidence", send(guest, gus, got, "passed", "visible").outcome == "claim_lost")
query(url, f"update codecalc.jobs set holder = '{ann}' where holder = '{gus}'")
check("... not expire somebody else's claim", raises(NotAllowed, lambda: guest.run(lambda tx: claims.expire(tx, project))))
got = claims.claim_next(guest, gus)
check("... take a job whose lease ended", got and got.claim_number == 3, got)
check("... whose number and tries are what the attempts say", query(
    url, "select j.tries_used, count(a.id) from codecalc.jobs j left join codecalc.attempts a on a.job_id = j.id "
         f"and a.try_number is not null where j.id = '{got.job_id}' group by j.id") == [(1, 1)])
check("... finds nothing to do, without being refused", claims.claim_next(guest, gus) is None)
check("... is refused a full run", raises(NotAllowed, lambda: send(guest, gus, got)))
check("... and checking and reopening", all(raises(NotAllowed, lambda w=w: guest.run(w)) for w in (
    lambda tx: claims.next_check(tx, gus), lambda tx: claims.reopen(tx, gus, got.job_id))))

# The source changes after submit compared it: a guest cannot lock the unit. With no
# try used yet, or the change would have to wait for the job.
query(url, f"update codecalc.jobs set tries_used = 0, tries_at_claim = tries_at_claim - tries_used where id = '{got.job_id}'")
save_as_it_was = claims._save
changes = []


def change_then_save(*args):
    times = save_as_it_was(*args)
    if not changes:
        changes.append(query(url, f"update codecalc.units set source_hash = {HASH.format(repr('x'))} "
                                  f"where id = '{unit}' returning id"))
    return times


claims._save = change_then_save
moved = send(guest, gus, got, "passed", "visible")
claims._save = save_as_it_was
check("... a change of source at the last moment is not a refusal", changes and moved.outcome == "judge_again", moved)
check("... and the refused save left no try behind", query(
    url, f"select count(*) from codecalc.attempts where job_id = '{got.job_id}' and try_number is not null") == [(1,)]
      and job(url, got.job_id)["tries_used"] == 0, job(url, got.job_id))
passed = send(guest, gus, got, "passed", "visible")
check("... and passes on to an owner's check", passed.job_status == "checking", passed)
todo = owner.run(lambda tx: claims.next_check(tx, ann))
full = a_run(owner, unit)
settled = owner.run(lambda tx: claims.submit_check(tx, ann, todo.job_id, todo.attempt_id, todo.code_hash, full, reopening=todo.reopening))
check("... which matches the job", settled.job_status == "matched", settled)

real_guest_run, calls = guest.run, []


def commit_and_lose(work, **more):
    calls.append(real_guest_run(work, **more))
    if len(calls) == 1:
        raise Unavailable("lost", outcome_unknown=True)
    return calls[-1]


guest.run = commit_and_lose
got = claims.claim_next(guest, gus)
del guest.run
check("... finds its claim after a lost commit", got and calls == [got, True], calls)
send(guest, gus, got, "failed", "visible")
query(url, f"update codecalc.units set source_hash = {HASH.format(repr('while a guest works'))} "
           f"where id = '{got.unit_id}'")
check("... starts its tries again when the source changes under its claim", job(url, got.job_id)["tries_used"] == 0)
moved = send(guest, gus, got, "failed", "visible")
check("... and its next try is the first", (moved.outcome, moved.tries_used, moved.try_number) == ("counted", 1, 2), moved)
query(url, f"update codecalc.jobs set empty_claims = 1 where id = '{got.job_id}'")
for _ in range(9):
    end_lease(url, got.job_id)
    got = claims.claim_next(guest, gus)
guest.run(lambda tx: claims.release(tx, gus, got.job_id, got.claim_number))
check("... whose tenth claim for nothing goes to a person", job(url, got.job_id)["status"] == "needs_person")
guest.close()
keys.remove_guests(owner, project)


# ---- an owner adds a case between two reads of a guest's submit ------------

url = new_database(pooled=POOLED)
project = make_project(url, tries=3)
ann = make_member(url, project, "ann")
unit = make_unit(url, project, "u")
only = make_job(url, project, unit)
owner = Database(Address.parse(url))
with owner.transaction() as tx:
    invited = keys.create_guest(tx, Address.parse(url), project, "gus", languages={"node": "22"})
guest, gus = Database(invited.address), invited.member_id
got = claims.claim_next(guest, gus)
read_cases, added = record.case_set, []


def after_an_owner(tx, *args, **more):
    if not added:
        added.append(owner.run(lambda other: record._insert_cases(other, unit, [record.NewCase([50], 1, "edge")])))
    return read_cases(tx, *args, **more)


run = a_run(guest, unit, "passed", "visible")
record.case_set = after_an_owner
try:
    answer = guest.run(lambda tx: claims.submit(tx, gus, only, 1, an_attempt(), run))
except ProjectError as exc:
    answer = exc
record.case_set = read_cases
check("a case that is added while a result is saved: judge again, not refused for good", added == [1]
      and getattr(answer, "outcome", None) == "judge_again" and job(url, only)["tries_used"] == 0, answer)

# ---- jobs that nobody is offered, and no owner has looked at ---------------

idle = {name: make_job(url, project, make_unit(url, project, name)) for name in ("crashed", "let go", "used up", "fine", "at work")}
query(url, f"update codecalc.jobs set status = 'claimed', holder = '{gus}', empty_claims = 10, "
           f"lease_until = now() - interval '1 min' where id = '{idle['crashed']}'")
query(url, f"update codecalc.jobs set empty_claims = 10 where id = '{idle['let go']}'")
query(url, f"update codecalc.jobs set tries_used = 3 where id = '{idle['used up']}'")
query(url, f"update codecalc.jobs set status = 'claimed', holder = '{gus}', empty_claims = 10, "
           f"lease_until = now() + interval '5 min' where id = '{idle['at work']}'")
for who, reader in (("a guest", guest), ("an owner", owner)):
    told = {s.unit: s.reason for s in reader.run(lambda tx: claims.stuck(tx, project))}
    check(f"{who} is told of jobs that no machine will be offered", set(told) == {"crashed", "let go", "used up"}
          and "10 times" in told["crashed"] and "10 times" in told["let go"] and "3 of 3" in told["used up"]
          and all("owner" in reason for reason in told.values()), told)
owner.run(lambda tx: claims.expire(tx, project))
check("... until an owner's `expire` has put them before a person", guest.run(lambda tx: claims.stuck(tx, project)) == [])
guest.close()
keys.remove_guests(owner, project)


# ---- three layers, with guests' keys ----------------------------------------
# No machine has the full key, so nothing is matched until an owner looks. A
# project has to get through all its layers before that.

url = new_database(pooled=POOLED)
project = make_project(url, tries=3)
ann, bob = make_member(url, project, "ann"), make_member(url, project, "bob")
base = make_unit(url, project, "base")
mid = make_unit(url, project, "mid", base)
top = make_unit(url, project, "top", mid)
units = {"base": base, "mid": mid, "top": top}
jobs = {name: make_job(url, project, unit) for name, unit in units.items()}
query(url, "update codecalc.units set position = case name when 'base' then 0 when 'mid' then 1 else 2 end")
elsewhere = make_job(url, project, mid, "rust")
owner = Database(Address.parse(url))
with owner.transaction() as tx:
    invited = [keys.create_guest(tx, Address.parse(url), project, name, languages={"node": "22"}) for name in ("gus", "gil")]
(guest, gus), (other_guest, gil) = ((Database(i.address), i.member_id) for i in invited)


def states() -> dict[str, tuple]:
    return {name: (row["status"], row["tries_used"]) for name, ident in jobs.items() for row in [job(url, ident)]}


def climb(want: tuple[str, ...]) -> list[str]:
    """A guest claims and passes the visible cases, as often as it is handed one of these."""
    done = []
    for _ in want:
        got = claims.claim_next(guest, gus)
        if got is None:
            break
        send(guest, gus, got, "passed", "visible")
        done.append(next(name for name, ident in jobs.items() if ident == got.job_id))
    return done


def full_check(name: str, verdict: str = "passed", member: uuid.UUID = ann) -> claims.CheckResult:
    made, code = query(url, f"select id, code_hash from codecalc.attempts where job_id = '{jobs[name]}' and try_number is "
                            "not null order by try_number desc limit 1")[0]
    ready = a_run(owner, units[name], verdict)
    return owner.run(lambda tx: claims.submit_check(tx, member, jobs[name], made, code, ready, reopening=reopenings(jobs[name])))


order = climb(("base", "mid", "top"))
check("guests alone get a three-layer project through to `checking`, from the bottom up", order == ["base", "mid", "top"]
      and states() == dict.fromkeys(jobs, ("checking", 1)), (order, states()))
early = full_check("top")
check("a caller that passes before what it calls is matched has to wait", (early.outcome, early.job_status)
      == ("waits", "checking") and job(url, jobs["top"])["matched_run_id"] is None, early)
passed_run = query(url, f"select r.id from codecalc.runs r join codecalc.attempts a on a.id = r.attempt_id "
                        f"where a.job_id = '{jobs['top']}' and r.scope = 'full'")[0][0]
check("... and the database says so too", raises(NotCurrent, lambda: owner.run(lambda tx: tx.execute(
    "update codecalc.jobs set status = 'matched', matched_run_id = %s where id = %s", passed_run, jobs["top"]))))
order = []
while (todo := owner.run(lambda tx: claims.next_check(tx, ann))) and len(order) < 4:
    name = next(n for n, ident in jobs.items() if ident == todo.job_id)
    order.append((name, full_check(name).job_status))
check("an owner is offered them from the bottom up, and each becomes matched", order
      == [("base", "matched"), ("mid", "matched"), ("top", "matched")], order)

answer = full_check("base", "failed", bob)
check("when the lowest differs, all that was built on it is open again, with its tries", answer.job_status == "differs"
      and states() == {"base": ("differs", 1), "mid": ("open", 1), "top": ("open", 1)}
      and job(url, jobs["mid"])["matched_run_id"] is None, (answer, states()))
check("... in that language only", job(url, elsewhere)["status"] == "open" and job(url, elsewhere)["tries_used"] == 0)
check("... and is not handed out until that is settled", claims.claim_next(guest, gus) is None)

owner.run(lambda tx: claims.reopen(tx, ann, jobs["base"], 3))
climb(("base",))
work = claims.claim_next(guest, gus)
check("once it is in `checking` again, its caller is handed out", work and work.job_id == jobs["mid"], work)
full_check("base")
full_check("base", "failed", bob)
now = job(url, jobs["mid"])
check("one that a guest is working on is pulled back, too", (now["status"], now["holder"], now["lease_until"],
      now["tries_used"], now["empty_claims"]) == ("open", None, None, 1, 0), now)
check("... the guest hears it when it renews", raises(ClaimLost, lambda: guest.run(
    lambda tx: claims.renew(tx, gus, work.job_id, work.claim_number))))
late = send(guest, gus, work, "passed", "visible")
check("... and what it sends is kept as evidence", (late.outcome, late.job_status, late.tries_used)
      == ("claim_lost", "open", 1), late)

# At the same moment: the guest has claimed, and not saved it yet.
owner.run(lambda tx: claims.reopen(tx, ann, jobs["base"], 3))
climb(("base",))
full_check("base")
answers = []
with other_guest.transaction() as tx:
    got = claims.claim(tx, gil)
    checker = threading.Thread(target=lambda: answers.append(full_check("base", "failed", bob)))
    checker.start()
    time.sleep(1)
checker.join(60)
check("a claim that is being saved at that moment is not missed", got and got.job_id == jobs["mid"]
      and answers[0].job_status == "differs" and states()["mid"] == ("open", 1), (got, answers, states()))
# One that slipped through all the same is caught when its result comes.
query(url, f"update codecalc.jobs set status = 'claimed', holder = '{gus}', claim_number = claim_number + 1, "
           f"lease_until = now() + interval '9 min' where id = '{jobs['mid']}'")
slipped = dataclasses.replace(work, claim_number=job(url, jobs["mid"])["claim_number"])
late = send(guest, gus, slipped, "passed", "visible")
check("a result that was built on one that differs does not count", (late.outcome, late.job_status)
      == ("claim_lost", "open") and states()["mid"] == ("open", 1), (late, states()))

owner.run(lambda tx: claims.reopen(tx, ann, jobs["base"], 3))
climb(("base", "mid"))
query(url, f"update codecalc.jobs set tries_used = 3 where id = '{jobs['mid']}'")
full_check("base")
full_check("base", "failed", bob)
now = job(url, jobs["mid"])
check("one without a try left goes to a person, since nobody could claim it", now["status"] == "needs_person"
      and "base" in now["needs_person_reason"], now)
query(url, f"update codecalc.jobs set status = 'open', tries_used = 0, needs_person_reason = null where id in ('{jobs['mid']}', "
           f"'{jobs['base']}')")
climb(("base", "mid"))
got = claims.claim_next(owner, ann)
sent = send(owner, ann, got)
check("an owner's own full pass of a caller waits as well", got.job_id == jobs["top"] and sent.job_status == "checking", sent)

# ---- matched only while everything below is matched ---


def from_scratch() -> None:
    """All three matched, one try each."""
    query(url, "update codecalc.jobs set status = 'open', tries_used = 0, holder = null, lease_until = null, "
               "matched_run_id = null, needs_person_reason = null, empty_claims = 0")
    climb(("base", "mid", "top"))
    for name in jobs:
        assert full_check(name).job_status == "matched", (name, states())


def new_source(name: str, text: str) -> None:
    query(url, f"update codecalc.units set source_hash = {HASH.format(repr(text))} where id = '{units[name]}'")


from_scratch()
new_source("base", "base, second version")
check("a new source at the bottom sends everything above it back to be checked, with its tries", states()
      == {"base": ("stale", 1), "mid": ("checking", 1), "top": ("checking", 1)}
      and not any(job(url, jobs[n])["matched_run_id"] for n in jobs), states())
check("... where a full pass waits, and no owner is offered it", full_check("mid").outcome == "waits"
      and owner.run(lambda tx: claims.next_check(tx, ann)) is None)
climb(("base",))
order = []
while (todo := owner.run(lambda tx: claims.next_check(tx, ann))) and len(order) < 4:
    name = next(n for n, ident in jobs.items() if ident == todo.job_id)
    order.append((name, full_check(name).job_status))
check("... until the bottom is matched again, and then they follow", order
      == [("base", "matched"), ("mid", "matched"), ("top", "matched")], order)

new_source("base", "base, third version")
climb(("base",))
full_check("base")
failed = full_check("mid", "failed")
check("a caller that fails on what is new below it has failed; two systems do not disagree", failed.job_status == "open"
      and states()["mid"] == ("open", 1), (failed, states()))

from_scratch()
new_source("mid", "mid, second version")
work = claims.claim_next(guest, gus)
check("with a new source in the middle, a guest works on that, and the top has to be checked", work.job_id == jobs["mid"]
      and states() == {"base": ("matched", 1), "mid": ("claimed", 0), "top": ("checking", 1)}, states())
new_source("base", "base, fourth version")
check("when the bottom changes meanwhile, the guest keeps its claim", guest.run(
    lambda tx: claims.renew(tx, gus, work.job_id, work.claim_number)) and states()
    == {"base": ("stale", 1), "mid": ("claimed", 0), "top": ("checking", 1)}, states())
done = send(guest, gus, work, "passed", "visible")
check("... its result counts, and waits for the bottom", (done.outcome, done.job_status) == ("counted", "checking")
      and full_check("mid").outcome == "waits", done)

for how, sql in {"a new case": "insert into codecalc.cases (unit_id, input, expected, origin, hash) select "
                               f"'{base}', 'x', 'y', 'edge', {HASH.format(repr('a new case'))}",
                 "somebody by hand": f"update codecalc.jobs set status = 'open', matched_run_id = null where id = '{jobs['base']}'",
                 "the job is deleted": None}.items():
    from_scratch()
    if sql is None:
        query(url, f"delete from codecalc.jobs where id = '{jobs['base']}'")
    else:
        query(url, sql)
    now = {n: job(url, jobs[n])["status"] for n in ("mid", "top")}
    check(f"it does not matter why the bottom is no longer matched: {how}", now == {"mid": "checking", "top": "checking"}, now)
jobs["base"] = make_job(url, project, base)
from_scratch()
late_call = make_unit(url, project, "called late")
query(url, f"insert into codecalc.unit_dependencies values ('{mid}', '{late_call}')")
now = {n: job(url, jobs[n])["status"] for n in jobs}
check("nor whether the call itself is new", now == {"base": "matched", "mid": "checking", "top": "checking"}, now)
query(url, f"delete from codecalc.units where id = '{late_call}'")

# A new call, while the match of what it calls ends: whichever comes first, one
# waits for the other, and neither for each other.
later = Database(Address.parse(url))


def add_call(tx, *, source: str | None = None) -> None:
    """As an owner changes `mid`, perhaps with a new source at the same time."""
    row = tx.row("select name, returns, file_path, git_commit, source_hash from codecalc.units where id = %s", mid)
    record.put_unit(tx, project, params=[], float_rule=FloatRule(), depends_on=[base, newly], **{
        **row, "source_hash": source or row["source_hash"]})


def end_match(tx, how: str) -> None:
    if how == "a new source":
        tx.execute("update codecalc.units set source_hash = %s where id = %s", "sha256:" + uuid.uuid4().hex * 2, newly)
    else:
        tx.execute("update codecalc.jobs set status = 'differs', matched_run_id = null where unit_id = %s", newly)


for how in ("a new source", "differs"):
    for call_first in (True, False):
        for source in (None, "sha256:" + "5" * 64):
            from_scratch()
            newly = make_unit(url, project, f"newly {uuid.uuid4().hex[:6]}")
            jobs["newly"], units["newly"] = make_job(url, project, newly), newly
            climb(("newly",))
            assert full_check("newly").job_status == "matched", states()
            steps = [lambda tx, s=source: add_call(tx, source=s), lambda tx, h=how: end_match(tx, h)]
            first, second = steps if call_first else reversed(steps)
            went: list = []

            def other(second=second, went=went) -> None:
                try:
                    later.run(second, attempts=1)
                    went.append("saved")
                except ProjectError as exc:
                    went.append(repr(exc))
            with owner.transaction() as tx:
                first(tx)
                t = threading.Thread(target=other)
                t.start()
                time.sleep(0.4)
            t.join(20)
            now = {n: job(url, jobs[n])["status"] for n in ("newly", "mid", "top")}
            check(f"a call added {'just before' if call_first else 'just after'} its function's match ends ({how}, "
                  f"{'new' if source else 'same'} source above)", went == ["saved"] and now["newly"] != "matched"
                  and now["mid"] != "matched" and now["top"] != "matched", (went, now))
            query(url, f"delete from codecalc.units where id = '{newly}'")
            del jobs["newly"], units["newly"]
    query(url, f"update codecalc.units set source_hash = {HASH.format(repr('mid again'))} where id = '{mid}'")
later.close()

# The change at the bottom and the match above it at the same moment.
from_scratch()
new_source("mid", "mid, third version")
climb(("mid",))
answers = []
with owner.transaction() as tx:
    tx.execute("update codecalc.units set source_hash = %s where id = %s", "sha256:" + "e" * 64, base)
    checker = threading.Thread(target=lambda: answers.append(full_check("mid")))
    checker.start()
    time.sleep(1)
checker.join(60)
check("a match that is being made at that moment is not missed", answers[0].outcome == "waits"
      and states()["mid"] == ("checking", 1), (answers, states()))
query(url, "update codecalc.projects set rules_version = 2")
query(url, "update codecalc.projects set rules_version = 1")
from_scratch()
query(url, "update codecalc.projects set rules_version = 2")
check("new comparison rules make all of them stale, as before", {row[0] for row in states().values()} == {"stale"}, states())
query(url, "update codecalc.projects set rules_version = 1")

for each in (guest, other_guest):
    each.close()
keys.remove_guests(owner, project)


# ---- when a job is free ----------------------------------------------------
# One rule, in the database (codecalc.not_free). Four places go by it: the claim,
# the guard on a guest who writes the claim by hand, the outbox's advice, and `stuck`.

url = new_database(pooled=POOLED)
owner = Database(Address.parse(url))
with owner.transaction() as tx:
    project = record.create_project(tx, name="free", source_language="python", tries_per_job=3)
    ann = record.join(tx, project, name="ann", kind="machine", languages={"node": "22"})
    invited = keys.create_guest(tx, Address.parse(url), project, "gus", languages={"node": "22"})
guest, gus = Database(invited.address), invited.member_id
jobs, units = {}, {}


def put(name: str, text: str, *after: str) -> None:
    """The function as a new look at the original finds it. Records nothing."""
    units[name] = owner.run(lambda tx: record.put_unit(
        tx, project, name=name, params=["int"], returns="int", float_rule=FloatRule(), file_path="a.py", git_commit="a" * 40,
        source_hash=record.source_hash(text), position=len(after), depends_on=[units[a] for a in after]))
    jobs[name] = owner.run(lambda tx: record.add_job(tx, units[name], "node"))


def record_again(name: str, answer: int) -> None:
    """As recording.save does it: these cases and no others."""
    def work(tx: Tx) -> None:
        record._delete_cases_besides(tx, units[name], [])
        record._insert_cases(tx, units[name], [
            record.NewCase([1], answer, "edge"), record.NewCase([2], answer, "edge"),
            record.NewCase([777], answer + 1, "edge", held_back=True), record.NewCase([1], answer + 5, "trap")])
    owner.run(work)


def by_hand(name: str) -> bool:
    """Whether a guest gets the job by writing the claim itself, past claims.py."""
    try:
        with guest.transaction() as tx:
            tx.execute("update codecalc.jobs set status = 'claimed', holder = %s, claim_number = claim_number + 1, "
                       "tries_used = case when status = 'stale' then 0 else tries_used end, empty_claims = empty_claims + 1, "
                       "lease_until = clock_timestamp() + interval '9 min', updated_at = now() where id = %s", gus, jobs[name])
            raise LookupError       # so that nothing is kept
    except LookupError:
        return True
    except NotAllowed:
        return False


def free(name: str) -> bool | dict:
    """Whether the job is free, if everybody agrees; else what each one says."""
    said = {"by hand": by_hand(name), "the outbox": guest.run(lambda tx: outbox._claimable(tx, gus, jobs[name]))}
    with owner.transaction() as aside:
        # A claim passes over what is locked, so it can only get this one.
        aside.execute("select 1 from codecalc.jobs where id <> %s for update", jobs[name])
        try:
            with guest.transaction() as tx:
                said["the claim"] = claims.claim(tx, gus) is not None
                raise LookupError
        except LookupError:
            pass        # nothing was kept
    return next(iter(said.values())) if len(set(said.values())) == 1 else said


def why_stuck(name: str) -> str:
    return " / ".join(s.reason for s in guest.run(lambda tx: claims.stuck(tx, project)) if s.unit == name)


def visible_pass(name: str) -> str:
    got = guest.run(lambda tx: claims.claim(tx, gus))
    assert got and got.job_id == jobs[name], (name, got)
    return send(guest, gus, got, "passed", "visible").job_status


def checked(name: str, verdict: str = "passed") -> claims.CheckResult:
    todo = owner.run(lambda tx: claims.next_check(tx, ann))
    assert todo and todo.job_id == jobs[name], (name, todo)
    ready = a_run(owner, units[name], verdict)
    return owner.run(lambda tx: claims.submit_check(tx, ann, todo.job_id, todo.attempt_id, todo.code_hash, ready,
                                                    reopening=todo.reopening))


put("low", "low 1")
put("high", "high 1", "low")
check("without a recorded case there is nothing to judge by, so no job", free("low") is False
      and "no visible case" in why_stuck("low"), (free("low"), why_stuck("low")))
owner.run(lambda tx: record._insert_cases(tx, units["low"], [record.NewCase([777], 1, "edge", held_back=True)]))
check("... nor with hidden ones only", free("low") is False, free("low"))
record_again("low", 1)
record_again("high", 1)
check("with visible cases it is free", free("low") is True and why_stuck("low") == "", (free("low"), why_stuck("low")))
query(url, f"update codecalc.members set languages = '{{\"rust\": \"1.9\"}}' where id = '{gus}'")
check("a member is not told to claim a job in a language it does not have", guest.run(
    lambda tx: (outbox._claimable(tx, gus, jobs["low"]), claims.claim(tx, gus))) == (False, None))
query(url, f"update codecalc.members set languages = '{{\"node\": \"22\"}}' where id = '{gus}'")
check("what calls it is not, and that is nothing to report", free("high") is False and why_stuck("high") == "",
      (free("high"), why_stuck("high")))
visible_pass("low")
check("a pass of the visible cases is enough for the caller", free("high") is True, free("high"))
owner.run(lambda tx: record._insert_cases(tx, units["low"], [record.NewCase([3], 1, "edge")]))
check("a pass of what the cases were before is not", free("high") is False and "an owner" in why_stuck("high")
      and "low" in why_stuck("high"), (free("high"), why_stuck("high")))
check("... until an owner's check of the port with the new ones", checked("low").job_status == "matched"
      and free("high") is True, free("high"))

put("low", "low 2")
check("a new source with the cases of the old one is not handed out", free("low") is False
      and "record them again" in why_stuck("low"), (free("low"), why_stuck("low")))
check("... nor what calls it", free("high") is False and "low" in why_stuck("high"), (free("high"), why_stuck("high")))
put("low", "low 1")
check("... the old source back again has its cases", free("low") is True and why_stuck("low") == "", free("low"))
got = guest.run(lambda tx: claims.claim(tx, gus))
put("low", "low 3")
answer = send(guest, gus, got, "passed", "visible")
check("a port that passes the old cases is no pass of the new source", (answer.outcome, answer.job_status)
      == ("judge_again", "claimed"), answer)
told = dataclasses.replace(a_run(guest, units["low"], "passed", "visible"), source_hash=record.source_hash("low 3"))
answer = guest.run(lambda tx: claims.submit(tx, gus, got.job_id, got.claim_number, an_attempt(), told))
check("... also when the run names the new source", (answer.outcome, answer.job_status) == ("judge_again", "claimed"), answer)
record_again("low", 2)
if job(url, jobs["low"])["status"] == "claimed":
    check("... and after recording again it can pass", send(guest, gus, got, "passed", "visible").job_status == "checking")
put("low", "low 4")
check("an owner is not offered a check against old cases", owner.run(lambda tx: claims.next_check(tx, ann)) is None
      and "record them again" in why_stuck("low"), why_stuck("low"))
made = query(url, f"select id, code_hash from codecalc.attempts where job_id = '{jobs['low']}' and try_number is not null "
                  "order by try_number desc limit 1")[0]
told = dataclasses.replace(a_run(owner, units["low"]), source_hash=record.source_hash("low 4"))
answer = owner.run(lambda tx: claims.submit_check(tx, ann, jobs["low"], *made, told, reopening=reopenings(jobs["low"])))
check("... and cannot settle one", (answer.outcome, answer.job_status) == ("judge_again", "checking"), answer)
answer = raised_by(lambda: owner.run(lambda tx: tx.execute(
    "update codecalc.jobs set status = 'matched', matched_run_id = %s where id = %s", told.id, jobs["low"])))
check("... nor write the match by hand", isinstance(answer, NotCurrent), answer)
query(url, f"update codecalc.jobs set status = 'checking', matched_run_id = null where id = '{jobs['low']}'")
record_again("low", 3)
check("recorded again, it is offered", checked("low").job_status == "matched" and free("high") is True, free("high"))

query(url, f"update codecalc.units set not_recordable_reason = 'reads the time' where id = '{units['high']}'")
check("what cannot be recorded is not free", free("high") is False and "reads the time" in why_stuck("high"), free("high"))
query(url, f"update codecalc.units set not_recordable_reason = null where id = '{units['high']}'")


def reopened(name: str) -> bool:
    return owner.run(lambda tx: claims.reopen(tx, ann, jobs[name]))


for column, most, words in (("empty_claims", 10, "10 times"), ("tries_used", 3, "3 of 3")):
    query(url, f"update codecalc.jobs set {column} = {most} where id = '{jobs['high']}'")
    check(f"nor one with {column} used up", free("high") is False and words in why_stuck("high"), (free("high"), why_stuck("high")))
    check("... and an owner who reads that can reopen it at once", reopened("high") and free("high") is True
          and why_stuck("high") == "", (free("high"), why_stuck("high")))
    query(url, f"update codecalc.jobs set {column} = 0 where id = '{jobs['high']}'")
query(url, f"update codecalc.jobs set status = 'stale', tries_used = 3, empty_claims = 10 where id = '{jobs['high']}'")
check("a stale job's tries do not count, so the reason is the claims", why_stuck("high").startswith("claimed 10 times"),
      why_stuck("high"))
check("... and it can be reopened", reopened("high") and free("high") is True, free("high"))
check("a free one is not reopened", reopened("high") is False)
query(url, f"update codecalc.jobs set status = 'open', tries_used = 0, empty_claims = 10 where id = '{jobs['high']}'")
put("high", "high 2", "low")
record_again("high", 1)
check("claims that came to nothing were for the older source", free("high") is True
      and job(url, jobs["high"])["empty_claims"] == 0, (free("high"), job(url, jobs["high"])))

query(url, f"update codecalc.jobs set status = 'open', empty_claims = 0 where id = '{jobs['high']}'")
got = guest.run(lambda tx: claims.claim(tx, gus))
end_lease(url, jobs["high"])
check("a claim that has ended is free", got.job_id == jobs["high"] and free("high") is True, free("high"))
put("low", "low 5")
check("... and is reported like the others when it cannot go on", "low" in why_stuck("high"), why_stuck("high"))

# All is well when the claim is chosen, and not any more when the guard looks.
record_again("low", 5)
query(url, f"update codecalc.jobs set status = 'needs_person', holder = null, lease_until = null where id = '{jobs['high']}'")
visible_pass("low")
reopened("high")
quick, answers = claims._CLAIM, []
claims._CLAIM = quick.replace("updated_at = now()", "updated_at = case when pg_sleep(1.5)::text = 'x' then null else now() end", 1)
taker = threading.Thread(target=lambda: answers.append(raised_by(lambda: answers.append(
    guest.run(lambda tx: claims.claim(tx, gus))))))
taker.start()
time.sleep(0.5)
query(url, f"update codecalc.jobs set status = 'needs_person' where id = '{jobs['low']}'")
taker.join(30)
claims._CLAIM = quick
check("a claim beside a change below it is not a refusal: there is nothing to do", answers == [None, None], answers)
# An owner's check counts for the ports that it ran against. The low port is replaced
# while a check of the high one runs, and the replacement matches first.
query(url, f"update codecalc.jobs set status = 'open', holder = null, lease_until = null, empty_claims = 0 where id = '{jobs['high']}'")


def replace_low(answer: int) -> None:
    query(url, f"update codecalc.jobs set status = 'open', matched_run_id = null where id = '{jobs['low']}'")
    record_again("low", answer)
    visible_pass("low")
    checked("low")


replace_low(6)
visible_pass("high")
begun = owner.run(lambda tx: claims.next_check(tx, ann))
assert begun.job_id == jobs["high"], begun


def finish_check(verdict: str, **more) -> claims.CheckResult:
    ready = dataclasses.replace(a_run(owner, units["high"], verdict), built_on=begun.built_on, **more)
    return owner.run(lambda tx: claims.submit_check(tx, ann, begun.job_id, begun.attempt_id, begun.code_hash, ready, reopening=begun.reopening))


replace_low(7)
answer = finish_check("passed")
check("a check that ran with a port that was replaced meanwhile does not match the caller", (answer.outcome, answer.job_status)
      == ("judge_again", "checking") and job(url, jobs["high"])["status"] == "checking", answer)
check("... nor does it give the job back", finish_check("failed").outcome == "judge_again"
      and job(url, jobs["high"])["status"] == "checking")
answer = raised_by(lambda: owner.run(lambda tx: tx.execute(
    "update codecalc.jobs set status = 'matched', matched_run_id = (select r.id from codecalc.runs r where r.attempt_id = %s "
    "and r.verdict = 'passed' and r.scope = 'full' limit 1) where id = %s", begun.attempt_id, jobs["high"])))
check("... and the database refuses the match as well", isinstance(answer, NotCurrent), answer)
answer = checked("high")
check("a check with the present ones settles it, and what the old ones said contradicts nothing",
      (answer.outcome, answer.job_status) == ("settled", "matched"), answer)
check("a full run that does not say what it ran against is refused", raises(ValueError, lambda: owner.run(
    lambda tx: claims.submit_check(tx, ann, begun.job_id, begun.attempt_id, begun.code_hash,
                                   dataclasses.replace(a_run(owner, units["high"]), built_on=None), reopening=begun.reopening))))

# The same for an owner that ports it and judges it in one go.
record_again("high", 2)
got = owner.run(lambda tx: claims.claim(tx, ann))
ready = a_run(owner, got.unit_id)
replace_low(8)
answer = owner.run(lambda tx: claims.submit(tx, ann, got.job_id, got.claim_number, an_attempt(), ready))
check("nor does an owner's own full run of a port", (answer.outcome, answer.job_status) == ("judge_again", "claimed"), answer)

# Whatever the answer was, a retry hears the same one, however late it comes.
first = (an_attempt(), dataclasses.replace(a_run(owner, got.unit_id, "failed", "visible"), source_hash="sha256:" + "0" * 64))


def resend(what=first) -> tuple:
    answer = owner.run(lambda tx: claims.submit(tx, ann, got.job_id, got.claim_number, *what))
    return answer.outcome, answer.already_saved


said = [resend(), resend()]
end_lease(url, got.job_id)
said.append(resend())
check("`judge_again` stays that after the lease has ended", said == [("judge_again", False)] + 2 * [("judge_again", True)], said)
late = (an_attempt(), a_run(owner, got.unit_id, "failed", "visible"))
said = [resend(late)]
query(url, f"update codecalc.jobs set lease_until = clock_timestamp() + interval '9 min' where id = '{got.job_id}'")
said.append(resend(late))
check("... and `claim_lost` stays that as well", said == [("claim_lost", False), ("claim_lost", True)], said)
guest.close()
keys.remove_guests(owner, project)


# ---- when something below changes ------------------------------------------
# A job is matched only while its deciding run was made with the ports that lie
# below it now. Here with functions that call each other, where one matches before
# what it calls, and with calls that are added and taken away.

def new_world(*names: str) -> None:
    """The names that `put`, `record_again` and the others work with, for a new project."""
    global url, owner, project, ann, bob, guest, gus, jobs, units
    url = new_database(pooled=POOLED)
    owner = Database(Address.parse(url))
    with owner.transaction() as tx:
        project = record.create_project(tx, name="below", source_language="python", tries_per_job=50)
        ann = record.join(tx, project, name="ann", kind="machine", languages={"node": "22"})
        bob = record.join(tx, project, name="bob", kind="machine", languages={"node": "22"})
        invited = keys.create_guest(tx, Address.parse(url), project, "gus", languages={"node": "22"})
    guest, gus = Database(invited.address), invited.member_id
    jobs, units = {}, {}
    for name in names:
        put(name, name)
        record_again(name, 1)


def calls(name: str, *called: str) -> None:
    put(name, name, *called)


def port(name: str, code: str) -> claims.Submission:
    """A guest claims this one and hands in this code, which passes the visible cases."""
    with owner.transaction() as aside:
        aside.execute("select 1 from codecalc.jobs where id <> %s for update", jobs[name])
        got = guest.run(lambda tx: claims.claim(tx, gus))
    assert got and got.job_id == jobs[name], (name, got, job(url, jobs[name]))
    attempt = dataclasses.replace(an_attempt(), code_hash=record.source_hash(code))
    run = a_run(guest, units[name], "passed", "visible")
    return guest.run(lambda tx: claims.submit(tx, gus, got.job_id, got.claim_number, attempt, run))


def full(name: str, verdict: str = "passed", member: uuid.UUID | None = None, reopening: int | None = None) -> str:
    """An owner's check of the latest try, with everything as it is now."""
    made = query(url, f"select id, code_hash from codecalc.attempts where job_id = '{jobs[name]}' and try_number is not null "
                      "order by try_number desc limit 1")[0]
    ready = a_run(owner, units[name], verdict)
    number = reopenings(jobs[name]) if reopening is None else reopening
    answer = owner.run(lambda tx: claims.submit_check(tx, member or ann, jobs[name], *made, ready, reopening=number))
    return f"{answer.outcome} {answer.job_status}"


def settle_all(most: int = 40) -> list[str]:
    """An owner checks what is offered until nothing is, and everything passes."""
    done = []
    while len(done) < most and (todo := owner.run(lambda tx: claims.next_check(tx, ann))):
        name = next(n for n, ident in jobs.items() if ident == todo.job_id)
        full(name)
        done.append(name)
    return done


def statuses() -> dict[str, str]:
    return {name: job(url, ident)["status"] for name, ident in jobs.items()}


def wrongly_matched() -> list[tuple]:
    return query(url, "select u.name from codecalc.jobs j join codecalc.units u on u.id = j.unit_id "
                      "join codecalc.runs r on r.id = j.matched_run_id where j.status = 'matched' "
                      "and (r.built_on <> codecalc.ports_below(j.unit_id, j.language) or codecalc.waits_for(j.id) is not null)")


for size in (2, 3):
    ring = [f"r{i}" for i in range(size)]
    new_world(*ring, "out", "top")
    for i, name in enumerate(ring):
        calls(name, ring[(i + 1) % size])
    calls("out", "r0")
    calls("top", "out")
    for name in (*ring, "out", "top"):
        port(name, f"{name} 1")
    said = [full("r0"), full("r1", "failed")]
    check(f"loop of {size}: one matches before what it calls", said == ["settled matched", "settled open"], said)
    port("r1", "r1 2")
    said = full("r1")
    check(f"loop of {size}: ... and goes back when that matches with another port", said == "settled matched"
          and statuses()["r0"] == "checking" and statuses()["r1"] == "matched" and not wrongly_matched(), (said, statuses()))
    order = settle_all()
    check(f"loop of {size}: ... and it ends, with one check of each", sorted(order) == sorted(set(order))
          and set(statuses().values()) == {"matched"} and not wrongly_matched(), (order, statuses()))
    # Again with everything matched, also what calls the loop from outside.
    query(url, f"update codecalc.jobs set status = 'open', matched_run_id = null where id = '{jobs['r1']}'")
    order = [name for name in (*ring, "out", "top") if statuses()[name] == "checking"]
    full("r0")
    full("out")
    port("r1", "r1 3")
    full("r1")
    check(f"loop of {size}: a caller outside it goes back as well", statuses()["out"] == "checking"
          and statuses()["top"] == "checking" and not wrongly_matched(), (order, statuses()))
    order = settle_all()
    check(f"loop of {size}: ... and all of it settles, with one check of each", len(order) == len(set(order))
          and set(statuses().values()) == {"matched"} and not wrongly_matched(), (order, statuses()))
    check(f"loop of {size}: a check that changes no port sends nobody back", full("r1", member=bob) == "too_late matched"
          and set(statuses().values()) == {"matched"}, statuses())
    guest.close()

new_world("low", "high", "top", "other")
calls("top", "high")
for name in jobs:
    port(name, f"{name} 1")
settle_all()
for what, called in (("added", ("low",)), ("taken away", ())):
    assert set(statuses().values()) == {"matched"}, statuses()
    calls("high", *called)
    check(f"a call that is {what} sends the function and what is above it back", statuses()
          == {"low": "matched", "high": "checking", "top": "checking", "other": "matched"} and not wrongly_matched(), statuses())
    check(f"... the check with a call {what} settles them", settle_all() == ["high", "top"], statuses())
calls("high")
check("the same calls again change nothing", set(statuses().values()) == {"matched"}, statuses())
# Whatever a trigger may miss: a failure of what the record holds now is never too late.
query(url, "alter table codecalc.unit_dependencies disable trigger user")
query(url, f"insert into codecalc.unit_dependencies values ('{units['high']}', '{units['other']}')")
query(url, "alter table codecalc.unit_dependencies enable trigger user")
said = full("high", "failed")
check("a real mismatch takes a match away, also one that rests on other ports", said == "settled open"
      and statuses()["high"] == "open" and statuses()["top"] == "checking", (said, statuses()))
guest.close()

# With many matched above a change they go back without a look at each, but never
# those in the same loop, or it would not end.
new_world("a", "b", *(f"up{n}" for n in range(30)))
calls("a", "b")
calls("b", "a")
for n in range(30):
    calls(f"up{n}", "a")
for name in jobs:
    port(name, f"{name} 1")
settle_all()
query(url, f"update codecalc.jobs set status = 'open', matched_run_id = null where id = '{jobs['b']}'")
full("a")
for n in range(30):
    full(f"up{n}")
port("b", "b 2")
full("b")
now = collections.Counter(statuses().values())
check("many above a port that was replaced: all go back but the one that matched", now == {"checking": 31, "matched": 1}
      and statuses()["b"] == "matched", now)
order = settle_all()
check("... and all settle with one check each", len(order) == 31 and set(statuses().values()) == {"matched"}
      and not wrongly_matched(), (len(order), statuses()))
guest.close()

# The same code again is the same port, whoever sends it.
new_world("one")
port("one", "X")
said = [full("one", "failed"), port("one", "X").job_status, full("one", member=bob)]
check("a failure is not retried away with the same code", said == ["settled open", "checking", "settled differs"], said)
check("... only an owner's reopening starts afresh", owner.run(lambda tx: claims.reopen(tx, ann, jobs["one"])))
said = [port("one", "X").job_status, full("one")]
check("... and then the same code may pass", said == ["checking", "settled matched"], said)
query(url, f"update codecalc.jobs set status = 'open', matched_run_id = null where id = '{jobs['one']}'")
port("one", "V")
full("one", "failed")
query(url, f"update codecalc.jobs set empty_claims = 10 where id = '{jobs['one']}'")
owner.run(lambda tx: claims.expire(tx, project))
said = [statuses()["one"], owner.run(lambda tx: claims.reopen(tx, ann, jobs["one"])), port("one", "V").job_status, full("one")]
check("reopened for another reason, the failure is still there", said == ["needs_person", True, "checking", "settled differs"], said)
owner.run(lambda tx: claims.reopen(tx, ann, jobs["one"]))
port("one", "U")
full("one", "failed")
query(url, f"update codecalc.jobs set status = 'needs_person' where id = '{jobs['one']}'")
owner.run(lambda tx: claims.reopen(tx, ann, jobs["one"], forget_failures=True))
said = [port("one", "U").job_status, full("one")]
check("... unless the owner says that it is to be forgotten", said == ["checking", "settled matched"], said)
query(url, f"update codecalc.jobs set status = 'open', matched_run_id = null where id = '{jobs['one']}'")
port("one", "Y")
said = [full("one", "failed"), port("one", "Z").job_status, full("one")]
check("other code is another port", said == ["settled open", "checking", "settled matched"], said)
query(url, f"update codecalc.jobs set status = 'open', matched_run_id = null where id = '{jobs['one']}'")
got = owner.run(lambda tx: claims.claim(tx, ann))
said = []
for verdict in ("failed", "passed"):
    mine = dataclasses.replace(an_attempt(), code_hash=record.source_hash("W"))
    ready = a_run(owner, units["one"], verdict)
    said.append(owner.run(lambda tx, m=mine, r=ready: claims.submit(tx, ann, got.job_id, got.claim_number, m, r)).job_status)
check("... also when an owner ports and judges in one go", said == ["claimed", "differs"], said)
guest.close()

# A check that was handed out before a reopening, and comes back after it.
def differs(name: str, code: str) -> None:
    port(name, code)
    full(name, "failed")
    port(name, code)
    full(name)
    assert statuses()[name] == "differs", statuses()


new_world("late")
differs("late", "L")
owner.run(lambda tx: claims.reopen(tx, ann, jobs["late"]))
port("late", "L")
check("a check carries the number of the reopening", owner.run(lambda tx: claims.next_check(tx, ann)).reopening == 1)
said = [full("late", "passed", bob, 0), statuses()["late"]]
check("a pass from before a reopening does not match the job", said == ["judge_again checking", "checking"], said)
said = [full("late", "failed", bob, 0), full("late", "inconclusive", bob, 0), statuses()["late"]]
check("... nor does a failure give it back", said == 2 * ["judge_again checking"] + ["checking"], said)
said = [full("late"), full("late", "failed", bob, 0), statuses()["late"]]
check("... or contradict a pass from after it, though it is stored later", said
      == ["settled matched", "too_late matched", "matched"], said)
check("... all of them are kept", query(url, "select count(*) from codecalc.runs where scope = 'full' and reopening = 0")
      == [(6,)])
check("a number that was never given out is refused", raises(ValueError, lambda: full("late", "passed", bob, 2)))
said = full("late", "failed", bob)
check("one of the present number still counts", said == "settled differs", said)

# Reopened for another reason: that forgets no failure, wherever it comes in.
new_world("late")
port("late", "M")
query(url, f"update codecalc.jobs set status = 'needs_person' where id = '{jobs['late']}'")
owner.run(lambda tx: claims.reopen(tx, ann, jobs["late"]))
port("late", "M")
said = [full("late", "failed", bob, 0), full("late")]
check("a late failure from before such a reopening does not settle the job, but a pass beside it still differs", said
      == ["judge_again checking", "settled differs"], said)
owner.run(lambda tx: claims.reopen(tx, ann, jobs["late"]))
port("late", "N")
query(url, f"update codecalc.jobs set status = 'needs_person' where id = '{jobs['late']}'")
owner.run(lambda tx: claims.reopen(tx, ann, jobs["late"]))
port("late", "N")
said = [full("late"), full("late", "failed", bob, 2)]
check("... also when the pass came first", said == ["settled matched", "settled differs"], said)
guest.close()

# A project that was made before runs had that number (migration 0005).
now_known = migrations.all_migrations
migrations.all_migrations = lambda: {ident: sql for ident, sql in now_known().items() if ident < "0005"}
url = new_database(pooled=POOLED)
owner = Database(Address.parse(url))
with owner.transaction() as tx:
    project = record.create_project(tx, name="old", source_language="python")
    ann = record.join(tx, project, name="ann", kind="machine", languages={"node": "22"})
    invited = keys.create_guest(tx, Address.parse(url), project, "gus", languages={"node": "22"})
guest, gus = Database(invited.address), invited.member_id
jobs, units = {}, {}
for name, when in (("before", "- interval '1 hour'"), ("after", "")):
    put(name, name)
    record_again(name, 1)
    tried = uuid.uuid4()
    query(url, "insert into codecalc.attempts (id, job_id, member_id, claim_number, try_number, outcome, route, code_hash) "
               f"values ('{tried}', '{jobs[name]}', '{gus}', 1, 1, 'counted', 'direct', '{record.source_hash('P')}')")
    query(url, "insert into codecalc.runs (id, attempt_id, scope, verdict, system, language_version, codecalc_version, "
               "source_hash, case_set_hash, float_rule, rules_version, built_on, cases_total, cases_matched, cases_mismatched, "
               f"output_cut, trap_caught, created_at) select gen_random_uuid(), '{tried}', 'full', 'failed', 's', '1', '0', "
               "source_hash, case_set_hash, float_rule, 1, codecalc.ports_below(id, 'node'), 3, 2, 1, false, true, "
               f"clock_timestamp() {when} from codecalc.units where id = '{units[name]}'")
    query(url, f"update codecalc.jobs set claim_number = 1, reopened_at = clock_timestamp() - interval '1 minute' where id = '{jobs[name]}'")
migrations.all_migrations = now_known
check("an older project says that it needs a migration", raises(SchemaTooOld, lambda: owner.run(lambda tx: tx.now())))
check("... which runs", database.migrate(Address.parse(url)) == tuple(i for i in now_known() if i >= "0005"))
said = [port(name, "P").job_status for name in jobs]
check("... a guest from before it goes on with its key", said == 2 * ["checking"], said)
said = {name: full(name) for name in jobs}
check("... and runs without a number count as they did: by the time of the reopening", said
      == {"before": "settled matched", "after": "settled differs"}, said)
guest.close()

# Nothing to judge a port by any more: nobody is offered the check, and somebody hears why.
new_world("gone", "bare")
for name in ("gone", "bare"):
    port(name, name)
    owner.run(lambda tx, n=name: record._delete_cases_besides(tx, units[n], []))
    owner.run(lambda tx, n=name: record._insert_cases(tx, units[n], []))
query(url, f"update codecalc.units set not_recordable_reason = 'reads the time' where id = '{units['gone']}'")
check("a port that nothing can judge is not offered to an owner", owner.run(lambda tx: claims.next_check(tx, ann)) is None)
check("... and is listed with the reason", "reads the time" in why_stuck("gone") and "no visible case" in why_stuck("bare"),
      (why_stuck("gone"), why_stuck("bare")))
guest.close()

# All of it at once, with a loop in it: no deadlock, and nothing stays matched wrongly.
new_world("r0", "r1", "r2", "out", "top")
for i in range(3):
    calls(f"r{i}", f"r{(i + 1) % 3}")
calls("out", "r0")
calls("top", "out")
for name in jobs:
    port(name, name)
before = query(url, "select deadlocks from pg_stat_database where datname = current_database()")
until, trouble, finished = time.monotonic() + 8, [], collections.Counter()


def busy(what: str, step) -> None:
    db = Database(Address.parse(url), lock_timeout_s=20)
    draw = random.Random(what)  # noqa: S311 -- not a secret
    while time.monotonic() < until:
        try:
            finished[what] += bool(step(db, draw))
        except ProjectError as exc:
            trouble.append((what, repr(exc)[:200]))
    db.close()


def checks(db: Database, draw: random.Random) -> bool:
    todo = db.run(lambda tx: claims.next_check(tx, ann))
    if todo:
        ready = dataclasses.replace(a_run(db, todo.unit_id, draw.choice(("passed", "inconclusive"))),
                                    built_on=todo.built_on)
        db.run(lambda tx: claims.submit_check(tx, ann, todo.job_id, todo.attempt_id, todo.code_hash, ready, reopening=todo.reopening))
    return bool(todo)


def ports(db: Database, draw: random.Random) -> bool:
    got = claims.claim_next(db, bob)
    if got:
        mine = an_attempt()
        run = a_run(db, got.unit_id, draw.choice(("passed", "passed", "failed")), "visible")
        time.sleep(draw.uniform(0, 0.02))
        db.run(lambda tx: claims.submit(tx, bob, got.job_id, got.claim_number, mine, run))
        db.run(lambda tx: claims.release(tx, bob, got.job_id, got.claim_number))
    return bool(got)


def edits(db: Database, draw: random.Random) -> bool:
    name, called = draw.choice((("top", ["out"]), ("top", ["out", "r1"]), ("out", ["r0"]), ("out", ["r0", "r2"])))
    db.run(lambda tx: record.put_unit(
        tx, project, name=name, params=["int"], returns="int", float_rule=FloatRule(), file_path="a.py", git_commit="a" * 40,
        source_hash=record.source_hash(name), depends_on=[units[c] for c in called]))
    time.sleep(draw.uniform(0, 0.4))
    return True


crew = [threading.Thread(target=busy, args=(f"{kind.__name__} {n}", kind)) for kind, many_of in ((checks, 3), (ports, 3), (edits, 1))
        for n in range(many_of)]
for t in crew:
    t.start()
for t in crew:
    t.join(60)
time.sleep(1.2)     # the server's counters come late
after = query(url, "select deadlocks from pg_stat_database where datname = current_database()")
check("checks, ports and edits at the same moment: nobody is refused, and nobody waits for each other", not trouble
      and before == after, (trouble[:4], before, after))
did = collections.Counter()
for who, times in finished.items():
    did[who.split()[0]] += times
check("... they did work", min(did[kind] for kind in ("checks", "ports", "edits")) >= 3, did)
query(url, "update codecalc.jobs set status = 'open', tries_used = 0, empty_claims = 0, needs_person_reason = null "
           "where status = 'needs_person'")
order = []
while (got := claims.claim_next(owner, bob)) is not None:
    send(owner, bob, got, "passed", "visible")
    order += settle_all()
order += settle_all()
check("... and afterwards all of it settles, with no job matched on ports that are gone", set(statuses().values()) == {"matched"}
      and not wrongly_matched() and len(order) < 40, (order, statuses(), wrongly_matched()))
guest.close()


# ---- clocks that are wrong -------------------------------------------------

source = pathlib.Path(claims.__file__).read_text(encoding="utf-8")
used = {n.id for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Name)} | {
    n.attr for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Attribute)}
imported = {a.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import | ast.ImportFrom) for a in n.names}
check("claims.py has no way to read this machine's clock", "datetime" in imported and "Tx" in used
      and not ({"time", "monotonic", "utcnow", "today", "now"} & (used | imported)))

url = new_database(pooled=POOLED)
project = make_project(url)
ann, bob = make_member(url, project, "ann"), make_member(url, project, "bob")
DAY = 86400
fake = next((p for p in ("/usr/bin/faketime",) if pathlib.Path(p).exists()), None)
print(f"note: wrong clocks come from {'faketime' if fake else 'a changed time.time'}")
for name, off in (("a day fast", DAY), ("a day slow", -DAY)):
    unit = make_unit(url, project, name)
    ident = make_job(url, project, unit)
    prefix = (fake, "-f", f"{off:+d}s") if fake else ()
    holder = start("one", url, ann, 600, 0 if fake else off, prefix=prefix)
    said = ask(holder)
    check(f"{name}: the worker's clock really is", abs(said[2] - time.time() - off) < 300, said)
    lease = query(url, f"select extract(epoch from lease_until - now()) from codecalc.jobs where id = '{ident}'")[0][0]
    check(f"{name}: its lease is ten minutes from the database's now", 500 < lease <= 600, lease)
    thief = start("one", url, bob, 600, 0 if fake else off, prefix=prefix)
    check(f"{name}: another such worker cannot take a live claim", ask(thief) is None)
    check(f"{name}: it can renew and match in time", ask(holder, "renew") == "renewed"
          and ask(holder, "submit") == ["counted", "matched", 1])
    for w in (holder, thief):
        w.stdin.close()
        w.wait(30)


# ---- a worker that is really paused ----------------------------------------

if hasattr(signal, "SIGSTOP"):
    ident = make_job(url, project, make_unit(url, project, "paused"))
    sleeper = start("one", url, ann, 2, 0)
    said = ask(sleeper)
    os.kill(sleeper.pid, signal.SIGSTOP)
    db = Database(Address.parse(url))
    check("while the lease lasts nobody else gets the job", claims.claim_next(db, bob) is None)
    time.sleep(2.5)
    taken = claims.claim_next(db, bob)
    check("after it, somebody else does, under a new number", taken and (str(taken.job_id), taken.claim_number)
          == (said[0], said[1] + 1), (said, taken))
    os.kill(sleeper.pid, signal.SIGCONT)
    check("the paused worker cannot renew", ask(sleeper, "renew") == "ClaimLost")
    answer = ask(sleeper, "submit")
    now = job(url, ident)
    check("... and cannot save its result", answer == ["claim_lost", "claimed", None]
          and (now["status"], now["holder"], now["tries_used"]) == ("claimed", bob, 0), (answer, now))
    check("the new holder can", send(db, bob, taken).job_status == "matched")
    sleeper.stdin.close()
    sleeper.wait(30)
else:
    print("note: no SIGSTOP here, so no process was paused")


# ---- 50 workers, 500 jobs --------------------------------------------------

url = new_database(pooled=POOLED)
project = make_project(url)
query(url, "insert into codecalc.units (project_id, name, params, returns, float_rule, file_path, git_commit, "
           "source_hash, position) select "
           f"'{project}', 'u' || n, '[]', 'int', '{{\"ulps\": 0}}', 'a.py', repeat('a', 40), {HASH.format('n::text')}, n / 100 "
           "from generate_series(0, 499) n")
add_cases(url, "select id from codecalc.units")
# Every unit after the first hundred needs the one a hundred before it.
query(url, "insert into codecalc.unit_dependencies select b.id, a.id from codecalc.units a join codecalc.units b "
           "on substr(b.name, 2)::int = substr(a.name, 2)::int + 100")
query(url, f"insert into codecalc.jobs (project_id, unit_id, language) select '{project}', id, 'node' from codecalc.units")
members = [make_member(url, project, f"w{i}") for i in range(50)]
began = time.monotonic()
machines = [start("many", url, *members[i::5]) for i in range(5)]
out: list[str] = []
for m in machines:
    try:
        said, _ = m.communicate(timeout=300)
        out += said.splitlines()
    except subprocess.TimeoutExpired:
        m.kill()
        check("a machine finished in time", False)
print(f"note: 50 workers on 5 machines emptied the list in {time.monotonic() - began:.1f} s, "
      f"{'through PgBouncer' if POOLED else 'directly'}")
handed = [json.loads(line) for line in out]
check("every machine ended well", all(m.returncode == 0 for m in machines), [m.returncode for m in machines])
per_claim = collections.Counter((j, n) for j, n, *_ in handed)
check("no job was handed out twice under one number", max(per_claim.values(), default=0) == 1,
      per_claim.most_common(3))
totals = query(url, "select count(*) filter (where status = 'matched'), count(distinct id), sum(claim_number), "
                    "sum(tries_used) from codecalc.jobs")[0]
check("all 500 jobs matched", totals[:2] == (500, 500), totals)
check("every number the database gave out reached exactly one worker", totals[2] == len(handed), (totals, len(handed)))
passes = query(url, "select count(*), count(distinct a.job_id) from codecalc.runs r join codecalc.attempts a "
                    "on a.id = r.attempt_id where r.verdict = 'passed' and a.try_number is not null")[0]
check("each job was done once: one counted pass each", tuple(passes) == (500, 500), passes)
check("two tries never share a number, and all are counted", totals[3] == query(
    url, "select count(*) from codecalc.attempts where try_number is not null")[0][0], totals)
outcomes = collections.Counter(o for *_, o, _ in handed)
check("some claims were walked away from, and those jobs came back", outcomes["left"] > 10, outcomes)
print(f"note: {len(handed)} claims, {dict(outcomes)}")

print(f"\n=== {len(FAILS)} FAILURES in {COUNT[0]} checks ===" if FAILS
      else f"\n=== ALL {COUNT[0]} CHECKS PASS: claims ===")
sys.exit(1 if FAILS else 0)
