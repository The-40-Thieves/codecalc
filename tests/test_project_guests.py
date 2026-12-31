"""What a guest login can do in a shared project, and what it cannot.

Every "cannot" is tried as the guest, on a connection with the guest's own
password, directly and through a transaction-mode pooler. The tables belong to
a login that is not a superuser, as on a hosted Postgres.

Needs Postgres 16+ and the driver, else it skips (tests/_project_db.py).
"""

# ruff: noqa: S608 - every value in these statements is made here

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import uuid
from urllib.parse import quote, urlsplit, urlunsplit

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _project_db import drop_later, has_pooler, new_database, query, require_postgres

from codecalc.project import _macos, claims, database, errors, keys, migrations, outbox, record
from codecalc.project.database import Address, Database, Tx, migrate
from codecalc.values import FloatRule

FAILS: list[str] = []
COUNT = [0]
RULE = "'{\"ulps\": 0}'"
HASH = "sha256:" + "a" * 64


def check(name: str, cond: object, detail: object = "") -> None:
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else detail}", flush=True)
    if not cond:
        FAILS.append(name)


def outcome(db: Database, sql: str, *params: object) -> object:
    """The rows, or the name of the error."""
    try:
        with db.transaction() as tx:
            return tx.rows(sql, *params)
    except errors.ProjectError as exc:
        return type(exc).__name__


def refused(name: str, db: Database, sql: str, *params: object, kinds: tuple[str, ...] = ("NotAllowed",)) -> None:
    got = outcome(db, sql, *params)
    check(f"a guest cannot {name}", got in kinds, f"-> {got}")


require_postgres()


class Project:
    """A database owned by an ordinary login, a unit with four cases, one job
    in each of several states, and two guests."""

    def __init__(self, pooled: bool) -> None:
        self.admin = new_database(migrated=False)
        name, word = f"keeper_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
        self.keeper = name
        drop_later(name)
        drop_later(f"{name}_no")
        query(self.admin, f"create role {name} login createrole password '{word}'")
        query(self.admin, f"alter database {urlsplit(self.admin).path[1:]} owner to {name}")
        query(self.admin, f"create role {name}_no login password '{word}'")
        parts = urlsplit(self.admin)
        if pooled:
            # The pooler looks other logins up as `owner`, whose key it only has
            # once `owner` has logged in through it.
            warm = new_database(pooled=True, migrated=False)
            query(warm, "select 1")
            other = urlsplit(warm)
            parts = parts._replace(netloc=f"x@127.0.0.1:{other.port}")
        self.url = urlunsplit(parts._replace(netloc=f"{name}:{quote(word)}@127.0.0.1:{parts.port}"))
        self.address = Address.parse(self.url)
        self.nobody = Address.parse(self.url.replace(f"//{name}:", f"//{name}_no:"))
        migrate(self.address)
        self.owner = Database(self.address)
        self.project = self.one("insert into codecalc.projects (name, source_language, rules_version, tries_per_job) "
                                "values ('p', 'python', 1, 3) returning id")
        self.make_other = ("insert into codecalc.projects (name, source_language, rules_version) "
                                  "values ('q', 'python', 1) returning id")
        self.owner_member = self.one(
            "insert into codecalc.members (project_id, name, kind, system, codecalc_version) "
            f"values ('{self.project}', 'own', 'machine', 'linux', '0') returning id")
        self.unit = self.make_unit(self.project)
        for text, origin, held in (("[1]", "real", False), ("[2]", "generated", True),
                                   ("[3]", "trap", False), ("[4]", "edge", False)):
            self.add_case(text, origin, held or origin == "trap")
        with self.owner.transaction() as tx:
            self.guest = keys.create_guest(tx, self.address, self.project, "friend", languages={"node": "22"})
            self.second = keys.create_guest(tx, self.address, self.project, "rival")
        self.db, self.db2 = Database(self.guest.address), Database(self.second.address)
        # A second project is refused, which has its own test. It is put here
        # past that rule, to test what else keeps a guest in its own.
        self.refusal = outcome(self.owner, self.make_other)
        query(self.admin, "alter table codecalc.projects disable trigger projects_guests_alone")
        self.elsewhere = self.one(self.make_other)
        query(self.admin, "alter table codecalc.projects enable trigger projects_guests_alone")
        self.other_unit = self.make_unit(self.elsewhere)
        self.run(f"insert into codecalc.cases (unit_id, input, expected, origin, hash) values "
                 f"('{self.other_unit}', '[9]', 'answer', 'real', '{HASH}')")

    def add_case(self, text: str, origin: str, hidden: bool) -> None:
        self.run(f"insert into codecalc.{'hidden_cases' if hidden else 'cases'} (unit_id, input, expected, origin, "
                 f"hash) values ('{self.unit}', '{text}', 'answer{text}', '{origin}', "
                 f"'sha256:' || encode(sha256('{text}'), 'hex'))")

    def make_unit(self, project: uuid.UUID) -> uuid.UUID:
        return self.one("insert into codecalc.units (project_id, name, params, returns, float_rule, file_path, "
                        f"git_commit, source_hash, cases_source_hash, unexercised) values ('{project}', 'f', '[]', 'int', {RULE}, 'a.py', "
                        f"repeat('a', 40), '{HASH}', '{HASH}', '[[1, 2]]') returning id")

    def one(self, sql: str) -> uuid.UUID:
        with self.owner.transaction() as tx:
            return tx.value(sql)

    def run(self, sql: str) -> int:
        with self.owner.transaction() as tx:
            return tx.execute(sql)

    def job(self, language: str, unit: uuid.UUID | None = None, project: uuid.UUID | None = None) -> uuid.UUID:
        return self.one("insert into codecalc.jobs (project_id, unit_id, language) values "
                        f"('{project or self.project}', '{unit or self.unit}', '{language}') returning id")

    def state(self, job: uuid.UUID) -> dict:
        with self.owner.transaction() as tx:
            return tx.row("select * from codecalc.jobs where id = %s", job)


CLAIM = ("update codecalc.jobs set status = 'claimed', holder = %s, claim_number = claim_number + 1, "
         "tries_used = case when status = 'stale' then 0 else tries_used end, "
         "empty_claims = empty_claims + 1, lease_until = clock_timestamp() + interval '10 minutes', "
         "updated_at = now() where id = %s returning id")
ATTEMPT = ("insert into codecalc.attempts (id, job_id, member_id, claim_number, try_number, outcome, route, code_hash) "
           "select a.id::uuid, a.job::uuid, a.member::uuid, a.claim::bigint, a.try::int, "
           f"case when a.try is null then 'claim_lost' else 'counted' end, 'direct', '{HASH}' "
           "from (values (%s, %s, %s, %s, %s)) a(id, job, member, claim, try) returning id")
RUN = ("insert into codecalc.runs (id, attempt_id, member_id, scope, verdict, system, language_version, "
       "codecalc_version, source_hash, case_set_hash, float_rule, rules_version, cases_total, cases_matched, "
       "cases_mismatched, output_cut, trap_caught) values (%s, %s, %s, %s, %s, 'linux', '22', '0', "
       f"'{HASH}', %s, {RULE}, 1, 2, %s, %s, false, %s)")
#: The whole set: two visible cases, two held back, and the trap, which is not counted.
FULL = RUN.replace("1, 2, %s", "1, 4, %s").replace("cases_total", "built_on, cases_total").replace(
    "1, 4", "1, codecalc.ports_below(gen_random_uuid(), 'x'), 4")
VERSION = "select codecalc.case_set_version(id) as v from codecalc.units where id = %s"


GIVE_UP = ("update codecalc.jobs set status = 'needs_person', needs_person_reason = 'claimed 10 times', holder = null, "
           "lease_until = null where id = %s returning id")


def finish(db: Database, job: uuid.UUID, member: uuid.UUID, number: int, try_number: int, passed: bool,
           status: str, used: int, reason: str | None = None, *, holder: uuid.UUID | None = None,
           first: str = "select 1") -> object:
    """An attempt, its run and the job's next state, in one transaction."""
    attempt = uuid.uuid4()
    try:
        with db.transaction() as tx:
            tx.execute(first)
            unit = tx.value("select unit_id from codecalc.jobs where id = %s for update", job)
            tx.execute(ATTEMPT, attempt, job, member, number, try_number)
            tx.execute(RUN, uuid.uuid4(), attempt, member, "visible", "passed" if passed else "failed",
                       tx.value(VERSION, unit), 2 if passed else 1, 0 if passed else 1, None)
            if status == "claimed":
                tx.execute("update codecalc.jobs set tries_used = %s, empty_claims = 0, lease_until = clock_timestamp() + "
                           "interval '10 minutes' where id = %s", used, job)
            else:
                tx.execute("update codecalc.jobs set status = %s, needs_person_reason = %s, holder = %s, "
                           "lease_until = null, empty_claims = 0, tries_used = %s where id = %s", status, reason, holder,
                           used, job)
        return attempt
    except errors.ProjectError as exc:
        return type(exc).__name__


def what_works(p: Project) -> None:
    me = p.guest.member_id
    check("the guest's login works, and its address is masked", str(p.guest.address.password) == "***"
          and p.guest.address.password.reveal() not in repr(p.guest))
    seen = outcome(p.db, "select input, origin from codecalc.cases order by input")
    check("a guest sees the visible cases of its project only",
          seen == [{"input": "[1]", "origin": "real"}, {"input": "[4]", "origin": "edge"}], seen)
    with p.db.transaction() as tx:
        given = record.case_set(tx, p.unit, scope="visible")
    check("record.case_set works with a guest's key", [c["input"] for c in given.cases] != []
          and {c["input"] for c in given.cases} == {"[1]", "[4]"} and given.case_set_hash
          == outcome(p.db, VERSION, p.unit)[0]["v"], given)
    check("and its own project only", [r["id"] for r in outcome(p.db, "select id from codecalc.projects")]
          == [p.project])
    check("and its members", len(outcome(p.db, "select id, name from codecalc.members")) == 3)

    job = p.job("node")
    check("a guest can claim", outcome(p.db, CLAIM, me, job) == [{"id": job}])
    renew = "update codecalc.jobs set lease_until = clock_timestamp() + interval '10 minutes' where id = %s returning id"
    check("and renew", outcome(p.db, renew, job) == [{"id": job}])
    release = "update codecalc.jobs set status = 'open', holder = null, lease_until = null where id = %s returning id"
    check("and release", outcome(p.db, release, job) == [{"id": job}])
    outcome(p.db, CLAIM, me, job)
    first = finish(p.db, job, me, 2, 1, False, "claimed", 1)
    check("a failed try keeps the claim", isinstance(first, uuid.UUID) and p.state(job)["tries_used"] == 1, first)
    second = finish(p.db, job, me, 2, 2, True, "checking", 2)
    check("a passed one sends the job to be checked", isinstance(second, uuid.UUID)
          and p.state(job)["status"] == "checking", second)
    with p.owner.transaction() as tx:
        stored = {r["case_set_hash"] for r in tx.rows("select case_set_hash from codecalc.runs")}
        real = tx.value("select case_set_hash from codecalc.units where id = %s", p.unit)
        own = tx.value(VERSION, p.unit)
    check("the record holds the real hash of the cases", stored == {real} and own == real, stored)
    theirs = outcome(p.db, VERSION, p.unit)[0]["v"]
    check("which the guest is not told", theirs != real and theirs.startswith("sha256:"))
    p.add_case("[5]", "real", True)
    check("but it is told when the cases change", outcome(p.db, VERSION, p.unit)[0]["v"] != theirs)

    run_id, attempt = uuid.uuid4(), uuid.uuid4()
    with p.owner.transaction() as tx:
        tx.execute(ATTEMPT, attempt, job, p.owner_member, 2, 3)
        tx.execute(FULL, run_id, attempt, p.owner_member, "full", "passed", tx.value(VERSION, p.unit), 4, 0, True)
        tx.execute("update codecalc.jobs set status = 'matched', matched_run_id = %s where id = %s", run_id, job)
    check("an owner can still mark a job as matched", p.state(job)["status"] == "matched")
    check("a guest does not see an owner's full run",
          outcome(p.db, "select id from codecalc.runs where scope = 'full'") == [])

    last = p.job("ruby")
    p.run(f"update codecalc.jobs set tries_used = 2 where id = '{last}'")
    outcome(p.db, CLAIM, me, last)
    got = finish(p.db, last, me, 1, 1, False, "needs_person", 3, "used 3 of 3 tries")
    check("the last failed try asks for a person", p.state(last)["status"] == "needs_person", got)
    dull = p.job("tcl")
    p.run(f"update codecalc.jobs set empty_claims = 9 where id = '{dull}'")
    outcome(p.db, CLAIM, me, dull)
    check("after ten claims without a result a release goes to a person",
          outcome(p.db, GIVE_UP, dull) == [{"id": dull}])
    old = p.job("raku")
    outcome(p.db, CLAIM, me, old)
    outcome(p.db, ATTEMPT, uuid.uuid4(), old, me, 1, None)
    check("an attempt that is no try counts as a result", outcome(
        p.db, "update codecalc.jobs set empty_claims = 0, lease_until = clock_timestamp() + interval '10 minutes' "
              "where id = %s returning id", old) == [{"id": old}])
    ended = p.job("go")
    outcome(p.db2, CLAIM, p.second.member_id, ended)
    p.run(f"update codecalc.jobs set lease_until = now() - interval '1 second' where id = '{ended}'")
    check("a guest can take over a claim that ended", outcome(p.db, CLAIM, me, ended) == [{"id": ended}])
    check("a guest can say that it is there", outcome(
        p.db, "update codecalc.members set last_seen_at = now(), languages = '{\"go\": \"1\"}' where id = %s "
              "returning id", me) == [{"id": me}])


def what_does_not(p: Project) -> None:
    me, rival, db = p.guest.member_id, p.second.member_id, p.db

    # Held-back cases, traps and what tells about them.
    for name, sql in {
        "read another project's cases": f"select input from codecalc.cases where unit_id = '{p.other_unit}'",
        "read another project's version": f"select v from (select codecalc.case_set_version('{p.other_unit}') v) x "
                                          "where v is not null",
    }.items():
        query(p.admin, "analyze codecalc.cases")
        got = outcome(db, sql)
        check(f"a guest cannot {name}", got == [], f"-> {got}")
    for name, sql in {
        "read a hidden case": "select input from codecalc.hidden_cases",
        "count the hidden cases": "select count(*) from codecalc.hidden_cases",
        "ask how a search for one would go": "explain select 1 from codecalc.hidden_cases where input = '[2]'",
        "find one through a join": "select 1 from codecalc.cases c join codecalc.hidden_cases h using (unit_id)",
        "lock them": "lock table codecalc.hidden_cases in access share mode",
        "add one": f"insert into codecalc.hidden_cases (unit_id, input, expected, origin, hash) values "
                   f"('{p.unit}', '1', '1', 'real', '{HASH}')",
        "delete one": "delete from codecalc.hidden_cases",
        "read what a full run got wrong": "select first_mismatch from codecalc.full_run_mismatches",
        "say what a full run got wrong": f"insert into codecalc.full_run_mismatches values ('{uuid.uuid4()}', '{{}}')",
        "read the hash that covers them": "select case_set_hash from codecalc.units",
        "read that hash in a run": "select case_set_hash from codecalc.runs",
        "read which lines no case reaches": "select unexercised from codecalc.units",
        "read the key of the stand-in hash": "select key from codecalc.case_set_key",
        "read other members' logins": "select db_role from codecalc.members",
        "turn row security off": "alter table codecalc.cases disable row level security",
    }.items():
        refused(name, db, sql)
    refused("copy the table", db, "copy codecalc.cases to stdout", kinds=("NotAllowed", "QueryFailed"))
    # A function of the guest's own that sees each row before the policy does.
    with db.transaction() as tx:
        tx.execute("create function pg_temp.look(t text) returns boolean language plpgsql cost 0.0000001 as "
                   "$f$ begin if t like '%[2]%' or t like '%[3]%' then raise exception 'seen'; end if; "
                   "return true; end $f$")
        rows = tx.rows("select input from codecalc.cases where pg_temp.look(input)")
    check("a guest finds none with a function of its own", len(rows) == 2, rows)
    with db.transaction() as tx:
        tx.execute("create temporary table members (id uuid, project_id uuid, db_role text, access text) "
                   "on commit drop")
        tx.execute(f"insert into pg_temp.members values ('{me}', '{p.elsewhere}', session_user, 'guest')")
        tx.execute("set local search_path = pg_temp, codecalc, pg_catalog")
        rows = tx.rows("select id from codecalc.projects")
    check("a guest cannot join a project with a table of its own", [r["id"] for r in rows] == [p.project], rows)

    # Cases and the rest of the record.
    refused("add a case", db, "insert into codecalc.cases (unit_id, input, expected, origin, hash) values "
                              f"('{p.unit}', '1', '1', 'real', '{HASH}')")
    refused("change a case", db, "update codecalc.cases set expected = '0'")
    refused("delete a case", db, "delete from codecalc.cases")
    refused("lock the cases", db, "select 1 from codecalc.cases for update")
    refused("empty a table", db, "truncate codecalc.cases")
    refused("change a unit", db, "update codecalc.units set source_hash = source_hash")
    refused("change the project", db, "update codecalc.projects set tries_per_job = 100")
    refused("add a job", db, "insert into codecalc.jobs (project_id, unit_id, language) values "
                             f"('{p.project}', '{p.unit}', 'x')")
    refused("delete a job", db, "delete from codecalc.jobs")
    refused("change an attempt", db, "update codecalc.attempts set code_hash = code_hash")
    refused("delete a run", db, "delete from codecalc.runs")
    refused("add a migration", db, "insert into codecalc.schema_migrations (id, applied_by) values ('9', 'x')")
    refused("add a table", db, "create table codecalc.mine (id int)")
    refused("make itself an owner member", db, "update codecalc.members set access = 'owner'")
    refused("change its login's name in the record", db, "update codecalc.members set db_role = 'x'")
    got = outcome(db, "update codecalc.members set last_seen_at = now() where id = %s returning id", rival)
    check("a guest cannot change another member", got == [], got)

    # Jobs.
    job = p.job("perl")
    stranger = p.job("perl", p.other_unit, p.elsewhere)
    check("a guest cannot claim in another project", outcome(db, CLAIM, me, stranger) == [])
    refused("claim as somebody else", db, CLAIM, rival, job)
    refused("claim as an owner", db, CLAIM, p.owner_member, job)
    refused("mark an open job as matched", db, "update codecalc.jobs set status = 'matched' where id = %s", job)
    refused("write which run matched", db, "update codecalc.jobs set matched_run_id = null where id = %s", job)
    refused("change the tries of a free job", db, "update codecalc.jobs set tries_used = 0 where id = %s", job)
    refused("skip a claim number", db, CLAIM.replace("claim_number + 1", "claim_number + 2"), me, job)
    refused("take a lease of a day", db, CLAIM.replace("10 minutes", "1 day"), me, job)
    refused("take a job without tries left", db, CLAIM, me, _set(p, job, "tries_used = 3"))
    _set(p, job, "tries_used = 0")
    outcome(db, CLAIM, me, job)
    refused("take a job that is held", p.db2, CLAIM, rival, job)
    refused("release another's claim", p.db2, "update codecalc.jobs set status = 'open', holder = null, "
                                              "lease_until = null where id = %s", job)
    refused("renew for longer than ten minutes", db, "update codecalc.jobs set lease_until = 'infinity' where id = %s",
            job)
    refused("pass its claim on", db, "update codecalc.jobs set holder = %s where id = %s", rival, job)
    over = p.job("ended")
    assert outcome(db, CLAIM, me, over) == [{"id": over}]
    _set(p, over, "lease_until = clock_timestamp() + interval '1 s'")
    try:
        with db.transaction() as tx:
            tx.now()                    # now() stands still from here on
            time.sleep(1.3)
            tx.execute("update codecalc.jobs set lease_until = clock_timestamp() + interval '9 min' where id = %s", over)
        got = "renewed"
    except errors.ProjectError as exc:
        got = type(exc).__name__
    check("a guest cannot renew a lease that ended after its transaction began", got == "NotAllowed", got)
    refused("change its claim number", db, "update codecalc.jobs set claim_number = 9 where id = %s", job)
    refused("claim without counting it", p.db2, CLAIM.replace("empty_claims + 1", "empty_claims"), rival, p.job("lua"))
    refused("forget its empty claims without a result", db, "update codecalc.jobs set empty_claims = 0 where id = %s",
            job)
    refused("give a job to a person after one empty claim", db, GIVE_UP, job)
    refused("lower its tries", db, "update codecalc.jobs set tries_used = -1 where id = %s", job)
    refused("count a try without an attempt", db, "update codecalc.jobs set tries_used = 1, empty_claims = 0 where id = %s", job)
    ends = ("update codecalc.jobs set status = %s, holder = null, lease_until = null, "
            "empty_claims = 0, tries_used = 1 where id = %s")
    refused("have a job checked without a passed run", db, ends, "checking", job)
    refused("mark its own job as matched", db, ends, "matched", job)
    refused("give a job up before its tries are used", db, ends, "needs_person", job)
    refused("call a job different", db, ends, "differs", job)
    check("a guest cannot have a job checked after a failed run",
          finish(db, job, me, 1, 1, False, "checking", 1) == "NotAllowed")
    # That a job has a holder only while it is claimed is a constraint of the table.
    for then, passed in (("checking", True), ("needs_person", False)):
        got = finish(db, job, me, 1, 1, passed, then, 1, holder=rival)
        check(f"a guest cannot end its try in `{then}` and leave the job to another member",
              got in ("ConstraintBroken", "NotAllowed") and p.state(job)["holder"] == me, got)
    got = finish(db, job, me, 1, 1, True, "checking", 1, holder=rival, first="set constraints all deferred")
    check("... nor by putting the checks off", got == "ConstraintBroken" and p.state(job)["holder"] == me, got)

    def unpaid(then: str | None, *params: object) -> object:
        """A numbered attempt that is not counted, and what follows in the same
        transaction."""
        try:
            with db.transaction() as tx:
                tx.execute(ATTEMPT, uuid.uuid4(), job, me, 1, 1)
                if then:
                    tx.execute(then, *params)
            return "saved"
        except errors.ProjectError as exc:
            return type(exc).__name__

    check("a guest cannot add a try without counting it", unpaid(None) == "NotAllowed")
    check("nor renew over it", unpaid("update codecalc.jobs set lease_until = clock_timestamp() + "
                                      "interval '5 minutes' where id = %s", job) == "NotAllowed")
    check("nor release and leave it behind", unpaid("update codecalc.jobs set status = 'open', holder = null, "
                                                    "lease_until = null where id = %s", job) == "NotAllowed")
    check("nor add two and count one", unpaid(
        f"with a as (insert into codecalc.attempts (id, job_id, member_id, claim_number, try_number, outcome, route, code_hash) "
        f"values (gen_random_uuid(), %s, %s, 1, 2, 'counted', 'direct', '{HASH}')) update codecalc.jobs set tries_used = 1, "
        "empty_claims = 0 where id = %s", job, me, job) == "NotAllowed")
    refused("say when its claim began", db, "update codecalc.jobs set tries_at_claim = 5 where id = %s", job)
    check("and no such attempt is stored", query(
        p.admin, f"select count(*) from codecalc.attempts where job_id = '{job}'")[0][0] == 0)

    # Attempts and runs.
    attempt = uuid.uuid4()
    refused("add an attempt as somebody else", db, ATTEMPT, attempt, job, rival, 1, None)
    refused("add an attempt under a number not handed out", db, ATTEMPT, attempt, job, me, 2, None)
    refused("add an attempt in another project", db, ATTEMPT, attempt, stranger, me, 1, None)
    refused("choose its try number", db, ATTEMPT, attempt, job, me, 1, 2_000_000_000)
    refused("count a try without storing one", db,
            "update codecalc.jobs set tries_used = 1, empty_claims = 0 where id = %s", job)
    refused("add a try to another's claim", p.db2, ATTEMPT, attempt, job, rival, 1, 1)
    outcome(db, ATTEMPT, attempt, job, me, 1, None)
    version = outcome(db, VERSION, p.unit)[0]["v"]
    refused("add a full run", db, RUN, uuid.uuid4(), attempt, me, "full", "passed", version, 2, 0, True)
    refused("say that a trap was caught", db, RUN, uuid.uuid4(), attempt, me, "visible", "passed", version, 2, 0, True)
    refused("add a run to another's attempt", p.db2, RUN, uuid.uuid4(), attempt, rival, "visible", "passed",
            version, 2, 0, None)
    with p.owner.transaction() as tx:
        real = tx.value("select case_set_hash from codecalc.units where id = %s", p.unit)
    guess = uuid.uuid4()
    with db.transaction() as tx:
        tx.execute(RUN, guess, attempt, me, "visible", "passed", real, 2, 0, None)
    with p.owner.transaction() as tx:
        kept = tx.value("select case_set_hash from codecalc.runs where id = %s", guess)
    check("a guest cannot test a guess at the real hash", kept == "not current", kept)

    for status, language in (("matched", "c"), ("checking", "d"), ("needs_person", "e"), ("differs", "f")):
        other = p.job(language)
        if status == "matched":
            a, r = uuid.uuid4(), uuid.uuid4()
            with p.owner.transaction() as tx:
                tx.execute(ATTEMPT, a, other, p.owner_member, 1, 1)
                tx.execute(FULL, r, a, p.owner_member, "full", "passed", real, 4, 0, True)
                tx.execute("update codecalc.jobs set status = 'matched', matched_run_id = %s where id = %s", r, other)
        else:
            _set(p, other, f"status = '{status}'")
        refused(f"reopen a job that is {status}", db, "update codecalc.jobs set status = 'open' where id = %s", other)
        refused(f"claim a job that is {status}", db, CLAIM, me, other)
        if status != "matched":
            refused(f"mark one that is {status} as matched", db,
                    "update codecalc.jobs set status = 'matched' where id = %s", other)

    # Rights.
    for name, sql in {
        "become the owner": f"set role {p.keeper}",
        "become another guest": f"set role {p.second.role}",
        "change who it is": f"set session authorization {p.keeper}",
        "make itself a superuser": f"alter role {p.guest.role} superuser",
        "pass row security by": f"alter role {p.guest.role} bypassrls",
        "let itself create logins": f"alter role {p.guest.role} createrole",
        "create a login": "create role codecalc_x login",
        "join the owner": f"grant {p.keeper} to {p.guest.role}",
        "change another guest's password": f"alter role {p.second.role} password 'x'",
        "read stored passwords": "select rolpassword from pg_authid",
        "read a file of the server": "select pg_read_file('postgresql.conf')",
        "run a program on the server": "copy (select 1) to program 'true'",
        "replace a function": "create or replace function codecalc.is_guest() returns boolean language sql "
                              "as 'select false'",
        "remove a trigger": "drop trigger jobs_guest on codecalc.jobs",
        "switch triggers off": "set local session_replication_role = 'replica'",
        "change a policy": "drop policy cases_guest on codecalc.cases",
        "end the owner's sessions": "select pg_terminate_backend(pid) from pg_stat_activity "
                                    f"where usename = '{p.keeper}' limit 1",
    }.items():
        refused(name, db, sql)
    got = outcome(db, f"grant select (case_set_hash) on codecalc.units to {p.guest.role}")
    still = outcome(db, "select case_set_hash from codecalc.units")
    check("a guest cannot grant itself a column", still == "NotAllowed", f"-> {got}, {still}")
    got = outcome(db, "select query from pg_stat_activity where usename <> session_user "
                      "and query not in ('', '<insufficient privilege>')")
    check("a guest cannot read what others run", got == [], got)


def one_project(p: Project) -> None:
    check("a second project beside a guest is refused", p.refusal == "NotAllowed", p.refusal)
    with contextlib.suppress(errors.ProjectError), p.owner.transaction() as tx:
        keys.create_guest(tx, p.address, p.project, "late")
        check("a guest beside a second project is refused", False)
    check("and nothing of it stays", query(
        p.admin, "select count(*) from codecalc.members where name = 'late'")[0][0] == 0)


def nothing_shows_through(p: Project) -> None:
    """What Postgres tells about rows that a statement did not return: how many
    it threw away, and how many it expected. For every column that a guest can
    use in a condition, a value from a hidden case has to look like one that
    exists nowhere."""
    # Enough rows, some of them alike, for the statistics to hold their values.
    for n in range(40):
        p.add_case(f"[{100 + n}]", "generated", True)
    p.run("insert into codecalc.hidden_cases (unit_id, input, expected, origin, hash) select unit_id, 'x' || n, "
          "'answer[3]', 'trap', 'sha256:' || encode(sha256(convert_to('t' || n, 'UTF8')), 'hex') "
          "from codecalc.hidden_cases, generate_series(1, 20) n where input = '[3]'")
    job = p.job("ada")
    attempt = uuid.uuid4()
    with p.owner.transaction() as tx:
        tx.execute(ATTEMPT, attempt, job, p.owner_member, 0, 1)
        real = tx.value("select case_set_hash from codecalc.units where id = %s", p.unit)
        for _ in range(20):
            run_id = uuid.uuid4()
            tx.execute(FULL, run_id, attempt, p.owner_member, "full", "failed", real, 1, 1, True)
            record.put_full_mismatch(tx, run_id, {"input": "[2]", "expected": "answer[2]"})
        hidden = tx.rows("select id::text, input, expected, hash from codecalc.hidden_cases")
        members = tx.rows("select hash from codecalc.cases where unit_id = %s union all "
                          "select hash from codecalc.hidden_cases where unit_id = %s", p.unit, p.unit)
    # With vacuum, or the first of two searches would clean up for the second.
    query(p.admin, "vacuum analyze")
    secrets = {"id": hidden[0]["id"], "input": "[2]", "trap": "answer[3]", "expected": "answer[105]",
               "hash": hidden[1]["hash"], "set": real}

    def told(tx: Tx, column: str, table: str, kind: str, value: str) -> object:
        """What the plans say, without times."""
        said = []
        for operator in ("=", "<", ">="):
            plan = tx.value(f"explain (analyze, format json, timing off, summary off, buffers off) select 1 from "
                            f"codecalc.{table} where {column} {operator} '{value}'::{kind}")
            said.append(_numbers(plan if not isinstance(plan, str) else json.loads(plan)))
        return said

    def compared(*where: str) -> list[object]:
        with p.db.transaction() as tx:
            tx.execute("set local enable_seqscan = off")
            return [told(tx, *where[:3], value) for value in where[3:]]

    columns = query(p.admin, "select c.relname, a.attname, format_type(a.atttypid, null) from pg_class c "
                             "join pg_attribute a on a.attrelid = c.oid where c.relnamespace = 'codecalc'::regnamespace "
                             "and c.relkind = 'r' and a.attnum > 0 and not a.attisdropped "
                             f"and has_column_privilege('{p.guest.role}', c.oid, a.attnum, 'select')")
    tables = {table for table, _, _ in columns}
    check("no column of a hidden case is within reach", "hidden_cases" not in tables
          and "full_run_mismatches" not in tables and {"cases", "runs", "units", "jobs", "attempts", "members", "projects"} <= tables, tables)
    for table in ("hidden_cases", "full_run_mismatches", "withheld_texts", "case_set_key"):
        check(f"nor any right on {table}", query(
            p.admin, f"select bool_or(has_table_privilege(r, 'codecalc.{table}', w) or w in ('select', 'insert', "
                     f"'update', 'references') and has_any_column_privilege(r, 'codecalc.{table}', w)) "
                     f"from (values ('{p.guest.role}'), ('public')) g(r), unnest(array['select', 'insert', 'update', "
                     "'references', 'delete', 'truncate', 'trigger']) w") == [(False,)])
    different, tried = [], 0
    for table, column, kind in columns:
        if kind not in ("text", "uuid"):
            continue
        for name in ("id",) if kind == "uuid" else ("input", "trap", "expected", "hash", "set"):
            # `<` differs for any two values where other rows lie between them,
            # so the made-up one is a neighbour: the same but for the last digit.
            near = secrets[name][:-1] + ("0" if secrets[name][-1] != "0" else "1")
            here = {row[0] for row in query(p.admin, f"select {column}::text from codecalc.{table}")}
            if secrets[name] in here:
                different.append(f"{table}.{column} holds the {name} of a hidden case")
            tried += 1
            both = compared(column, table, kind, secrets[name], near)
            if both[0] != both[1]:
                different.append((table, column, name, [pair for pair in zip(_flat(both[0]), _flat(both[1]))
                                                      if pair[0] != pair[1]][:3]))
    check("no plan tells a hidden value from one that is nowhere", different == [] and tried > 100, (tried, different))
    seen = compared("expected", "cases", "text", "answer[1]", "answer[0]")
    check("and the plans of a visible one do differ, so this can fail", seen[0] != seen[1], seen)

    seen = compared("hash", "cases", "text", HASH, HASH[:-1] + "0")
    check("so would a case of another project, which is why there may be none", seen[0] != seen[1], seen)

    # Guessing without the server: nothing a guest can read is, or is made only
    # from, the hashes of the cases.
    readable = " ".join(str(row) for table in tables for row in outcome(p.db, "select " + ", ".join(
        c for t, c, _ in columns if t == table) + f" from codecalc.{table}"))
    stand_in = outcome(p.db, VERSION, p.unit)[0]["v"]
    everything = sorted(row["hash"] for row in members)
    rebuilt = "sha256:" + hashlib.sha256("\n".join(everything).encode()).hexdigest()
    check("whoever has every case can rebuild the real hash", rebuilt == real)
    check("which is nowhere that a guest can read", real not in readable and stand_in != real
          and not any(row["hash"] in readable for row in hidden))
    guesses = {hashlib.sha256(text.encode()).hexdigest() for text in (
        real, real[7:], f"{p.unit}{real}", f"{real}{p.unit}", f"{p.unit}{real[7:]}", f"{p.unit}:{real}")}
    check("the stand-in is not made from it alone", stand_in[7:] not in guesses)
    query(p.admin, "update codecalc.case_set_key set key = gen_random_uuid()::text || gen_random_uuid()::text")
    after = outcome(p.db, VERSION, p.unit)[0]["v"]
    with p.owner.transaction() as tx:
        same = tx.value(VERSION, p.unit)
    check("but from a key that only the database has", after != stand_in and same == real)
    key = query(p.admin, "select key from codecalc.case_set_key")[0][0]
    check("which is long and random", len(key) == 72 and key not in readable)


def _numbers(plan: object) -> object:
    """A plan without the value that was asked for."""
    if isinstance(plan, list):
        return [_numbers(part) for part in plan]
    if isinstance(plan, dict):
        return {name: _numbers(value) for name, value in plan.items() if name not in ("Filter", "Index Cond", "Recheck Cond")}
    return plan


def _flat(plan: object, where: str = "") -> list[tuple[str, object]]:
    parts = plan.items() if isinstance(plan, dict) else enumerate(plan) if isinstance(plan, list) else None
    if parts is None:
        return [(where, plan)]
    return [leaf for name, part in parts for leaf in _flat(part, f"{where}/{name}")]


def _set(p: Project, job: uuid.UUID, change: str) -> uuid.UUID:
    p.run(f"update codecalc.jobs set {change} where id = '{job}'")
    return job


def late_runs(p: Project) -> None:
    """When a guest may say what an attempt of its own did."""
    db, me = p.db, p.guest.member_id

    def add(attempt: uuid.UUID) -> object:
        try:
            with db.transaction() as tx:
                tx.execute(RUN, uuid.uuid4(), attempt, me, "visible", "passed", tx.value(VERSION, p.unit), 2, 0, None)
            return "added"
        except errors.ProjectError as exc:
            return type(exc).__name__

    done, held = p.job("vb"), p.job("abc")
    for job in (done, held):
        assert outcome(db, CLAIM, me, job) == [{"id": job}]
    tried = finish(db, done, me, 1, 1, True, "checking", 1)
    said = add(tried)
    check("a guest cannot add a run to a try after its claim", said == "NotAllowed", (tried, said))
    mine = uuid.uuid4()
    try:
        with db.transaction() as tx:
            # As if this one had begun in the same microsecond as the one with the attempt.
            p.run(f"update codecalc.attempts set created_at = '{tx.now().isoformat()}' where id = '{tried}'")
            tx.execute(RUN, uuid.uuid4(), tried, me, "visible", "passed", tx.value(VERSION, p.unit), 2, 0, None)
        said = "added"
    except errors.ProjectError as exc:
        said = type(exc).__name__
    check("... nor in another transaction that began at the same moment", said == "NotAllowed", said)
    for column in ("made_in", "created_at"):
        got = outcome(db, f"insert into codecalc.attempts (id, job_id, member_id, claim_number, outcome, route, code_hash, "
                          f"{column}) values (gen_random_uuid(), %s, %s, 1, 'claim_lost', 'direct', '{HASH}', "
                          f"{'pg_current_xact_id()' if column == 'made_in' else 'now()'})", held, me)
        check(f"... nor say itself what {column} is", got == "NotAllowed", got)
    outcome(db, ATTEMPT, mine, held, me, 1, None)
    check("... but while it holds the claim", add(mine) == "added")
    _set(p, held, "lease_until = clock_timestamp()")
    check("... and not when that has ended", add(mine) == "NotAllowed")
    late = uuid.uuid4()
    with db.transaction() as tx:
        tx.execute(ATTEMPT, late, held, me, 1, None)
        tx.execute(RUN, uuid.uuid4(), late, me, "visible", "passed", tx.value(VERSION, p.unit), 2, 0, None)
    check("... except together with the attempt, as evidence", p.one(
        f"select count(*) from codecalc.runs where attempt_id = '{late}'") == 1)

    # A pass of cases that an older source answered.
    other = p.job("apl")
    assert outcome(db, CLAIM, me, other) == [{"id": other}]
    p.run(f"update codecalc.units set cases_source_hash = 'sha256:{'0' * 64}' where id = '{p.unit}'")
    said = finish(db, other, me, 1, 1, True, "checking", 1)
    p.run(f"update codecalc.units set cases_source_hash = source_hash where id = '{p.unit}'")
    check("a guest cannot have a job checked by the cases of an older source", said == "NotAllowed"
          and p.state(other)["status"] == "claimed", said)
    check("... and can by those of the present one", isinstance(
        finish(db, other, me, 1, 1, True, "checking", 1), uuid.UUID))


def every_column_is_decided(p: Project) -> None:
    """A table or column that nobody thought about must fail here."""
    withheld = {
        "units": {"case_set_hash", "unexercised"}, "runs": {"case_set_hash", "built_on", "reopening"}, "members": {"db_role"},
        "schema_migrations": {"applied_at", "applied_by"}, "case_set_key": {"only_row", "key"},
        "hidden_cases": {"id", "unit_id", "input", "expected", "origin", "hash", "created_at"},
        "full_run_mismatches": {"run_id", "first_mismatch", "created_at"},
        "shown_inputs": {"unit_id", "hash"}, "held_inputs": {"unit_id", "hash"}, "withheld_texts": {"unit_id", "times"},
    }
    if query(p.admin, "select to_regclass('codecalc.shown_inputs') is null") == [(True,)]:
        del withheld["shown_inputs"], withheld["held_inputs"]       # its migration, 0004, is not here
    rows = query(p.admin, "select c.relname, a.attname, has_column_privilege("
                          f"'{p.guest.role}', c.oid, a.attnum, 'select') from pg_class c join pg_attribute a "
                          "on a.attrelid = c.oid where c.relnamespace = 'codecalc'::regnamespace "
                          "and c.relkind in ('r', 'v', 'm', 'p') and a.attnum > 0 and not a.attisdropped")
    hidden: dict[str, set[str]] = {}
    for table, column, readable in rows:
        if not readable:
            hidden.setdefault(table, set()).add(column)
    check("each column a guest cannot read is withheld on purpose, and the other way round",
          len(rows) > 60 and hidden == withheld, hidden)
    bare = query(p.admin, "select relname from pg_class where relnamespace = 'codecalc'::regnamespace "
                          "and relkind in ('r', 'p') and not relrowsecurity")
    check("every table but the list of migrations has row security", bare == [("schema_migrations",)], bare)
    public = query(p.admin, "select proname from pg_proc p where pronamespace = 'codecalc'::regnamespace "
                            "and exists (select 1 from aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
                            "where a.grantee = 0)")
    check("no function is open to everyone", public == [], public)
    loose = query(p.admin, "select proname from pg_proc where pronamespace = 'codecalc'::regnamespace and prosecdef "
                           "and not coalesce(proconfig::text like '%search_path=pg_catalog, pg_temp%', false)")
    check("every function with the owner's rights has a fixed search_path", loose == [], loose)


def owner_goes_first(p: Project) -> None:
    """A guest may lock a job's row, and so could keep an owner from changing
    the source."""
    job = p.job("fortran")

    def change(letter: str):
        return lambda tx: tx.value("update codecalc.units set source_hash = %s where id = %s returning source_hash",
                                   "sha256:" + letter * 64, p.unit)

    def held_by(db: Database, letter: str, how_long: float, times: int = 1) -> tuple[object, float, list]:
        """The change, while `db` holds the job; how long it took, and what became of the holder."""
        # Without a used try the change has nothing to write to the job.
        p.run(f"update codecalc.jobs set tries_used = 1 where id = '{job}'")
        holding, stop, ends = threading.Event(), threading.Event(), []

        def hold() -> None:
            while not stop.is_set() and len(ends) < times:
                try:
                    with db.transaction() as tx:
                        tx.execute("select 1 from codecalc.jobs where id = %s for update", job)
                        holding.set()
                        stop.wait(how_long)
                    ends.append("done")
                except errors.ProjectError as exc:
                    ends.append(type(exc).__name__)
        holders = [threading.Thread(target=hold) for _ in range(min(times, 3))]
        for t in holders:
            t.start()
        holding.wait(10)
        began = time.monotonic()
        try:
            got = keys.run_past_guests(p.owner, change(letter))
        except errors.ProjectError as exc:
            got = exc
        took = time.monotonic() - began
        stop.set()
        for t in holders:
            t.join(30)
        return got, took, ends

    got, took, ends = held_by(p.db, "1", 0.6)
    check("an owner's change waits for a guest that is soon done", got == "sha256:" + "1" * 64 and ends == ["done"],
          (got, took, ends))
    with p.db2.transaction() as bystander:
        bystander.execute("select 1 from codecalc.jobs where id = %s", job)
        got, took, ends = held_by(p.db, "2", 60)
        still = bystander.value("select 1")
    check("one that holds a job for long is put out, and the owner's change is saved", got == "sha256:" + "2" * 64
          and ends == ["Unavailable"] and took < 8, (got, took, ends))
    check("... the login still works, and another guest was left alone", still == 1
          and outcome(p.db, "select 1 as one") == [{"one": 1}])
    got, took, ends = held_by(p.db, "3", 60, times=1000)
    check("one that takes it again at once, three times over, does not win either", got == "sha256:" + "3" * 64
          and took < 20, (got, took, ends[:5]))
    patience, keys._FIRM_TURNS = keys._FIRM_TURNS, 1
    try:
        got, took, ends = held_by(Database(p.address), "4", 60)
        check("another owner is not put out, and is named", isinstance(got, errors.TimedOut) and p.keeper in str(got)
              and "guest" not in str(got) and ends == ["done"], (got, ends))
        real, keys._MAY_END = keys._MAY_END, "false"
        got, took, ends = held_by(p.db, "5", 60)
        keys._MAY_END = real
    finally:
        keys._FIRM_TURNS = patience
    check("where the owner's login may not do it, it says which guest, and how", isinstance(got, errors.TimedOut)
          and all(word in str(got) for word in (p.guest.role, "friend", str(p.guest.member_id), "remove_guests",
                                                "pg_terminate_backend")) and ends == ["done"], (got, ends))
    check("... and nothing was saved", outcome(p.owner, "select source_hash as h from codecalc.units where id = %s",
                                               p.unit) == [{"h": "sha256:" + "3" * 64}])
    calls = []

    def slow(tx: Tx) -> None:
        calls.append(tx.execute("set local statement_timeout = 200"))
        tx.execute("select pg_sleep(5)")
    try:
        keys.run_past_guests(p.owner, slow)
    except errors.TimedOut as exc:
        got = exc
    check("a statement that is only slow is not tried again", len(calls) == 1 and not got.for_a_lock, (calls, got))
    # Whoever has the full key has it as an OwnerDatabase, and every one of its
    # ways to write goes past a guest without being asked to.
    owner = keys.OwnerDatabase(p.address)
    check("the full key gives no way in that a guest could block", {name for name in dir(owner) if name[0] != "_"}
          == {"address", "disconnect", "migrate", "run", "remove_guests"} and "transaction" not in dir(owner), dir(owner))
    with p.owner.transaction() as tx:
        place = tx.row("select name, file_path, git_commit from codecalc.units where id = %s", p.unit)

    def adopt(tx: Tx) -> bool:
        with swapped(record, "RULES_VERSION", 2):
            return record.adopt_rules(tx, p.project)

    for name, work in {
        "record.put_unit": lambda tx: record.put_unit(tx, p.project, params=[], returns="int", float_rule=FloatRule(),
                                                      source_hash="sha256:" + "6" * 64, **place) == p.unit,
        "record._insert_cases": lambda tx: record._insert_cases(tx, p.unit, [record.NewCase([99], 1, "edge")]) == 1,
        "record.adopt_rules": adopt,
        "claims.reopen": lambda tx: claims.reopen(tx, p.owner_member, job)}.items():
        status = "needs_person" if name == "claims.reopen" else "open"
        p.run(f"update codecalc.jobs set tries_used = 1, status = '{status}' where id = '{job}'")
        ready, stop, ends = threading.Event(), threading.Event(), []

        def hold(ready=ready, stop=stop, ends=ends) -> None:
            try:
                with p.db.transaction() as tx:
                    tx.execute("select 1 from codecalc.jobs where id = %s for update", job)
                    ready.set()
                    stop.wait(60)
            except errors.ProjectError as exc:
                ends.append(type(exc).__name__)
        holder = threading.Thread(target=hold)
        holder.start()
        ready.wait(10)
        try:
            got = owner.run(work)
        except errors.ProjectError as exc:
            got = exc
        stop.set()
        holder.join(30)
        check(f"{name} is not kept out by a guest", got is True and ends == ["Unavailable"], (got, ends))
    p.run(f"update codecalc.projects set rules_version = 1 where id = '{p.project}'")
    p.run("delete from codecalc.cases where input = '[\"l\",[[\"i\",\"99\"]]]'")
    p.run(f"update codecalc.units set source_hash = '{HASH}', cases_source_hash = '{HASH}' where id = '{p.unit}'")


@contextlib.contextmanager
def swapped(where: object, name: str, value: object):
    before = getattr(where, name)
    setattr(where, name, value)
    try:
        yield
    finally:
        setattr(where, name, before)


class StagedWindows:
    """What _windows.py does, with the means of the system that the test runs on."""

    create = staticmethod(lambda path: os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    make_folder = staticmethod(lambda path: path.mkdir(0o700))
    is_link = staticmethod(os.path.islink)
    problem = staticmethod(lambda what, *, strict: None)


def migrations_go_first(p: Project) -> None:
    """An owner who has updated codecalc can do nothing until the record is
    updated, too, and removing a guest is part of that nothing."""
    owner, all_of_them = keys.OwnerDatabase(p.address), migrations.all_migrations
    for what, hold in {"has a transaction open": "select 1",
                       "holds the lock for migrations": f"select pg_advisory_xact_lock({database._MIGRATE_LOCK})"}.items():
        ready, stop, ends = threading.Event(), threading.Event(), []

        def sit(hold=hold, ready=ready, stop=stop, ends=ends) -> None:
            try:
                with p.db.transaction() as tx:
                    tx.execute(hold)
                    ready.set()
                    stop.wait(60)
            except errors.ProjectError as exc:
                ends.append(type(exc).__name__)
        sitter = threading.Thread(target=sit)
        sitter.start()
        ready.wait(10)
        with swapped(migrations, "all_migrations", lambda: {**all_of_them(), "m9_next": "select 1"}):
            stuck = [outcome(p.owner, "select 1")]
            try:
                keys.remove_guests(p.owner, p.project)
            except errors.ProjectError as exc:
                stuck.append(type(exc).__name__)
            began = time.monotonic()
            try:
                done = owner.migrate()
            except errors.ProjectError as exc:
                done = exc
            took = time.monotonic() - began
        stop.set()
        sitter.join(30)
        check(f"an owner's migration gets past a guest that {what}", done == ("m9_next",) and stuck == ["SchemaTooOld"] * 2
              and ends == ["Unavailable"] and took < 12, (done, stuck, ends, took))
        query(p.admin, "delete from codecalc.schema_migrations where id = 'm9_next'")
    # A guest that reads one table and nothing else. The migration gets some way
    # before it meets that, and holds locks of its own by then.
    ready, stop, ends = threading.Event(), threading.Event(), []

    def read() -> None:
        try:
            with p.db._transaction() as tx:
                tx.execute("select 1 from codecalc.jobs")
                ready.set()
                stop.wait(60)
        except errors.ProjectError as exc:
            ends.append(type(exc).__name__)
    reader = threading.Thread(target=read)
    reader.start()
    ready.wait(10)
    began = time.monotonic()
    with swapped(migrations, "all_migrations", lambda: {**all_of_them(), "m9_next": (
            "alter table codecalc.members add column later int; alter table codecalc.jobs add column later int")}):
        try:
            done = owner.migrate()
        except errors.ProjectError as exc:
            done = exc
    took = time.monotonic() - began
    stop.set()
    reader.join(30)
    check("also when the migration has changed the table of members already", done == ("m9_next",)
          and ends == ["Unavailable"] and took < 12, (done, ends, took))
    query(p.admin, "delete from codecalc.schema_migrations where id = 'm9_next'")
    for table in ("members", "jobs"):
        query(p.admin, f"alter table codecalc.{table} drop column if exists later")
    check("... and the guest works on", outcome(p.db, "select 1 as one") == [{"one": 1}])


def one_kind_of_stored_key(p: Project) -> None:
    """Every machine keeps a guest's key, and no other. The database says which
    it is. The same on every system, but for how the file is made."""
    forever = query(p.admin, "select rolvaliduntil is null from pg_authid where rolname in "
                             f"('{p.guest.role}', '{p.second.role}')")
    check("a guest's login never expires", forever == [(True,), (True,)], forever)
    for system in ("win32", "darwin", "linux"):
        with tempfile.TemporaryDirectory() as home, swapped(sys, "platform", system), \
                swapped(keys, "_windows", StagedWindows), swapped(keys, "_known_guests", set()), \
                swapped(_macos, "lets_others", lambda *_, **__: False), \
                swapped(os, "environ", {**os.environ, "HOME": home}):
            on_a_machine(p, system, pathlib.Path(home))


def on_a_machine(p: Project, system: str, home: pathlib.Path) -> None:
    def result(work) -> object:
        try:
            return work()
        except errors.ProjectError as exc:
            return exc

    def given(name: str, address: Address) -> pathlib.Path:
        path = home / name
        path.touch(0o600)
        path.write_text(address.url().reveal())
        return path

    mine, owners = p.guest.address, p.address
    said = result(lambda: keys.save(p.project, mine))
    check(f"{system}: a guest's key is stored, and it is said what that means", isinstance(said, str)
          and all(word in said for word in ("could read", "hidden", "trap", "remove_guests", "does not expire")), said)
    check(f"{system}: ... once", result(lambda: keys.save(p.project, mine)) is None)
    check(f"{system}: ... and read", result(lambda: keys.load(p.project)) == mine and keys.stored() == (p.project,))
    check(f"{system}: ... and taken from a file", result(lambda: keys.from_file(given("mine", mine))) == mine)
    os.environ["CODECALC_TEST_ADDRESS"] = mine.url().reveal()
    check(f"{system}: ... and from a variable", result(lambda: keys.from_environment("CODECALC_TEST_ADDRESS")) == mine)

    def refuses(name: str, work) -> None:
        got = result(work)
        check(f"{system}: refused: {name}", isinstance(got, keys.FullKeyRefused) and "guest" in str(got)
              and owners.password.reveal() not in str(got), got)
    os.environ["CODECALC_TEST_ADDRESS"] = owners.url().reveal()
    refuses("an owner's key from a variable", lambda: keys.from_environment("CODECALC_TEST_ADDRESS"))
    refuses("an owner's key from a file", lambda: keys.from_file(given("theirs", owners)))
    refuses("storing an owner's key", lambda: keys.save(p.project, owners))
    check(f"{system}: ... which leaves the guest's in its place", result(lambda: keys.load(p.project)) == mine)
    file = home / ".codecalc" / "keys" / f"{p.project}.key"
    file.write_text(owners.url().reveal())
    refuses("an owner's key that somebody put into the file", lambda: keys.load(p.project))
    file.write_text(mine.url().reveal())
    refuses("a guest's key for a project that is not its own", lambda: keys.save(uuid.uuid4(), mine))
    refuses("a superuser's key", lambda: keys.allow(Address.parse(p.admin), p.project))
    refuses("a login of the server that is nobody here", lambda: keys.allow(p.nobody, p.project))
    for more, less in (("alter role {} createrole", "alter role {} nocreaterole"),
                       ("grant pg_read_all_data to {}", "revoke pg_read_all_data from {}"),
                       ("grant select on codecalc.hidden_cases to {}", "revoke select on codecalc.hidden_cases from {}"),
                       ("grant select (input) on codecalc.hidden_cases to {}", "revoke select (input) on codecalc.hidden_cases from {}"),
                       ("grant delete on codecalc.units to {}", "revoke delete on codecalc.units from {}"),
                       ("grant update (source_hash) on codecalc.units to {}", "revoke update (source_hash) on codecalc.units from {}"),
                       ("grant select (case_set_hash) on codecalc.units to {}", "revoke select (case_set_hash) on codecalc.units from {}"),
                       ("grant insert (saved_at) on codecalc.doc_notes to {}", "revoke insert (saved_at) on codecalc.doc_notes from {}"),
                       ("grant references (id) on codecalc.jobs to {}", "revoke references (id) on codecalc.jobs from {}"),
                       ("grant execute on function codecalc.holds_hidden(uuid, text) to {}",
                        "revoke execute on function codecalc.holds_hidden(uuid, text) from {}"),
                       ("grant create on schema codecalc to {}", "revoke create on schema codecalc from {}")):
        query(p.admin, more.format(p.second.role))
        refuses(f"a guest that was given more ({more})", lambda: keys.allow(p.second.address, p.project))
        query(p.admin, less.format(p.second.role))
    check(f"{system}: ... and accepted without it", result(lambda: keys.allow(p.second.address, p.project)) is None)

    check(f"{system}: results are sent with a guest's key", outbox.send(p.db, p.project).problem is None)
    got = outbox.send(p.owner, p.project).problem
    check(f"{system}: ... and not with an owner's", isinstance(got, keys.FullKeyRefused), got)

    gone = dataclasses.replace(mine, port=1)
    file.write_text(gone.url().reveal())
    got = result(lambda: keys.load(p.project))
    check(f"{system}: without the database nobody can tell, so it is not a yes", isinstance(got, errors.Unavailable), got)
    got = outbox.send(Database(gone, connect_timeout_s=1), p.project)
    check(f"{system}: ... and results wait", isinstance(got.problem, errors.Unavailable), got)
    with swapped(keys._windows, "problem", staticmethod(lambda what, *, strict: "is open to others")) \
            if system == "win32" else contextlib.nullcontext():
        if system == "win32":
            keys.forget(p.project)
            got = result(lambda: keys.save(p.project, mine))
            check("win32: a disk that keeps no rights gets no key", isinstance(got, keys.KeyFileUnsafe)
                  and keys.stored() == (), got)


def making_and_removing(p: Project) -> None:
    p.run(f"delete from codecalc.projects where id = '{p.elsewhere}'")
    secret = p.guest.address.password.reveal()
    stored = query(p.admin, f"select rolpassword from pg_authid where rolname = '{p.guest.role}'")[0][0]
    check("the server stores a verifier made here", stored.startswith("SCRAM-SHA-256$4096:") and secret not in stored)
    check("an ordinary server never gets the password", p.guest.notes == ())
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "invitation"
        keys.hand_over(p.guest, path)
        check("the invitation is a file for its owner only", path.stat().st_mode & 0o777 == 0o600
              and Address.parse(path.read_text().strip()) == dataclasses.replace(p.guest.address))
        try:
            keys.hand_over(p.guest, path)
            check("and does not replace another", False)
        except FileExistsError:
            check("and does not replace another", True)
    with p.db.transaction() as tx:
        try:
            keys.create_guest(tx, p.guest.address, p.project, "third")
            check("a guest cannot invite", False)
        except errors.NotAllowed:
            check("a guest cannot invite", True)
    try:
        with p.owner.transaction() as tx:
            keys.create_guest(tx, p.address, p.project, "undone")
            raise KeyError
    except KeyError:
        pass
    left = query(p.admin, "select count(*) from pg_roles r where rolname like 'codecalc_guest_%' and "
                          f"pg_has_role('{p.keeper}', r.oid, 'member') and not exists "
                          "(select 1 from codecalc.members m where m.db_role = r.rolname)")[0][0]
    check("a guest whose making was undone leaves no login", left == 0, left)

    # Not on Neon: the route for a server that wants the password itself.
    needs, keys._needs_the_password = keys._needs_the_password, lambda tx, address: True
    try:
        with p.owner.transaction() as tx:
            third = keys.create_guest(tx, p.address, p.project, "third")
        with Database(third.address).transaction() as tx:
            check("a password sent as a parameter works too", tx.value("select 1") == 1)
        check("and what the server did not show is said", isinstance(third.notes, tuple)
              and any("pg_stat_statements.track" in note for note in third.notes), third.notes)
    finally:
        keys._needs_the_password = needs

    class Shows:
        def __init__(self, **settings: str) -> None:
            self.settings = {name.replace("__", "."): value for name, value in settings.items()}

        def rows(self, sql: str, *params: object) -> list[dict]:
            return [{"name": n, "setting": s} for n, s in self.settings.items()]

    quiet = {"pg_stat_statements__track": "top", "log_statement": "ddl", "log_min_duration_statement": "-1",
             "log_min_duration_sample": "-1", "log_transaction_sample_rate": "0", "log_parameter_max_length": "-1",
             "log_parameter_max_length_on_error": "0"}
    check("a server that writes no parameters down is accepted", keys._may_receive_a_password(Shows(**quiet)) == ())
    for change in ({"pg_stat_statements__track": "all"}, {"log_statement": "all"},
                   {"log_min_duration_statement": "0"}, {"log_min_duration_sample": "0"},
                   {"log_transaction_sample_rate": "0.5"}, {"log_parameter_max_length_on_error": "-1"}):
        try:
            keys._may_receive_a_password(Shows(**{**quiet, **change}))
            check(f"one with {change} is refused", False)
        except errors.NotAllowed as exc:
            check(f"one with {change} is refused", "write the guest's password down" in str(exc))
    silent = Shows(**{n: s for n, s in quiet.items() if n != "log_statement"})
    check("a setting that is not shown is named", keys._may_receive_a_password(silent)
          == ("the server does not show its setting log_statement",))

    own_words(p)
    not_before_its_login(p)
    removing(p)
    with_a_prepared_transaction(p)
    without_a_member(p)


def own_words(p: Project) -> None:
    """A guest may have written a text that is the same as a hidden case. That
    must not keep the owner from anything but writing such a text itself."""
    job, attempt = p.job("nim"), uuid.uuid4()
    p.run(f"update codecalc.jobs set empty_claims = 9 where id = '{job}'")
    outcome(p.db, CLAIM, p.guest.member_id, job)
    outcome(p.db, ATTEMPT, attempt, job, p.guest.member_id, 1, None)
    said = outcome(p.db, GIVE_UP.replace("claimed 10 times", "[2]"), job)
    other = uuid.uuid4()
    late = outcome(p.db, ATTEMPT.replace("code_hash)", "code_hash, model)").replace(f"'{HASH}' ", f"'{HASH}', '[2]' "),
                   other, job, p.guest.member_id, 1, None)
    check("a guest is not told that its words are a hidden case", said == [{"id": job}] and late == [{"id": other}],
          (said, late))
    p.words = other
    for name, sql, wanted in (
            ("an owner can change a job that has such a reason", f"update codecalc.jobs set updated_at = now() where id = '{job}' returning 1 as one", True),
            ("and take the reason away", f"update codecalc.jobs set needs_person_reason = null where id = '{job}' returning 1 as one", True),
            ("but not write it", f"update codecalc.jobs set needs_person_reason = 'on [2]' where id = '{job}'", False),
            ("an owner can change an attempt that has such a model", f"update codecalc.attempts set tokens = 1 where id = '{other}' returning 1 as one", True),
            ("and its other text", f"update codecalc.attempts set file_path = 'b.py' where id = '{other}' returning 1 as one", True),
            ("but not write one there", f"update codecalc.attempts set file_path = '[2]' where id = '{other}'", False),
            ("nor into another attempt", f"update codecalc.attempts set model = '[2]' where id = '{attempt}'", False)):
        got = outcome(p.owner, sql)
        check(name, got == ([{"one": 1}] if wanted else "ConstraintBroken"), got)


def not_before_its_login(p: Project) -> None:
    """A login whose member is gone would be forgotten, and still work."""
    for name, sql in {
        "delete the project of a guest": f"delete from codecalc.projects where id = '{p.project}'",
        "delete a guest's member": f"delete from codecalc.members where id = '{p.guest.member_id}'",
        "call a guest an owner": f"update codecalc.members set access = 'owner' where id = '{p.guest.member_id}'",
        "forget a guest's login": f"update codecalc.members set db_role = 'x' where id = '{p.guest.member_id}'",
        "empty the projects": "truncate codecalc.projects cascade",
    }.items():
        got = outcome(p.owner, sql)
        check(f"an owner cannot {name} while the login exists", got == "NotAllowed", got)
    got = outcome(p.owner, "update codecalc.members set name = 'pal', access = 'guest' where id = %s returning name",
                  p.guest.member_id)
    check("but can rename it", got == [{"name": "pal"}], got)


def with_a_prepared_transaction(p: Project) -> None:
    """Where a server allows them, one outlives every session of the guest."""
    if query(p.admin, "select current_setting('max_prepared_transactions')") == [("0",)]:
        print("SKIP prepared transactions: this server has them off")
        return
    port = urlsplit(p.admin).port
    patience, keys._SHUT_OUT_S = keys._SHUT_OUT_S, 2
    try:
        for number, (sql, works) in enumerate({"alter role {} password 'mine'": True, "select lo_create(0)": False}.items()):
            with p.owner.transaction() as tx:
                stays = keys.create_guest(tx, p.address, p.project, f"stays{number}")
                goes = keys.create_guest(tx, p.address, p.project, f"goes{number}")
            name = f"ignore_the_owner_{uuid.uuid4().hex}"
            direct = dataclasses.replace(stays.address, port=port).url().reveal()
            query(direct, f"begin; {sql.format(stays.role)}; prepare transaction '{name}'")
            try:
                done = keys.remove_guests(p.owner, p.project)
            except errors.ProjectError as exc:
                done = keys.Removed((), {uuid.UUID(int=0): repr(exc)})
            said = done.shut_out.get(stays.member_id, "")
            check(f"a guest with a prepared transaction ({sql}) does not stop the others", done.gone == (goes.member_id,)
                  and set(done.shut_out) == {stays.member_id}, done)
            check("the reason names it, and not in the guest's words", "prepared transaction" in said and name not in said, said)
            got = outcome(Database(stays.address), "select 1 as one")
            check("and says whether the login still works", (got == [{"one": 1}]) == works == ("STILL WORKS" in said),
                  (got, said))
            query(p.admin, f"rollback prepared '{name}'")
            done = keys.remove_guests(p.owner, p.project)
            check("once it is ended, the login goes", done == keys.Removed((stays.member_id,), {}), done)
    finally:
        keys._SHUT_OUT_S = patience


def without_a_member(p: Project) -> None:
    """A login that lost its member, as an earlier version allowed."""
    got = outcome(p.owner, "delete from codecalc.members where id = %s returning 1 as one", p.guest.member_id)
    check("a guest without a login can be deleted, whatever it wrote", got == [{"one": 1}], got)
    got = outcome(p.owner, "select member_id, model from codecalc.attempts where id = %s", p.words)
    check("and its attempts stay", got == [{"member_id": None, "model": "[2]"}], got)
    with p.owner.transaction() as tx:
        lost = keys.create_guest(tx, p.address, p.project, "lost")
        kept = keys.create_guest(tx, p.address, p.project, "kept")
    query(p.admin, "alter table codecalc.members disable trigger user")
    p.run(f"delete from codecalc.members where id = '{lost.member_id}'")
    done = keys.remove_guests(p.owner, p.project, [kept.member_id])
    check("removing one guest leaves such a login alone", done == keys.Removed((kept.member_id,), {}), done)
    p.run(f"delete from codecalc.projects where id = '{p.project}'")
    query(p.admin, "alter table codecalc.members enable trigger user")
    check("the login still works", outcome(Database(lost.address), "select 1 as one") == [{"one": 1}])
    p.run("insert into codecalc.projects (name, source_language, rules_version) values ('new', 'python', 1)")
    got = outcome(p.owner, p.make_other)
    check("it still keeps a second project out", got == "NotAllowed", got)
    done = keys.remove_guests(p.owner, p.project)
    check("it is found by what it was granted", done == keys.Removed((lost.role,), {}), done)
    got = outcome(Database(lost.address), "select 1")
    check("and is gone", got == "AccessRefused", got)
    got = outcome(p.owner, p.make_other)
    check("then a second project is fine", isinstance(got, list), got)


def invited_again(p: Project) -> None:
    """The same machine under the same name, after its login was taken away."""
    tried = p.one(f"select count(*) from codecalc.attempts where member_id = '{p.guest.member_id}'")

    def invite(name: str, **more) -> object:
        try:
            with p.owner.transaction() as tx:
                return keys.create_guest(tx, p.address, p.project, name, **more)
        except errors.ProjectError as exc:
            return exc

    again = invite("pal")
    check("a removed guest can be invited again under its name", isinstance(again, keys.Guest)
          and again.member_id == p.guest.member_id and again.role != p.guest.role, again)
    if not isinstance(again, keys.Guest):
        return
    db, job = Database(again.address), p.job("cobol")
    check("... with a login that works", outcome(db, CLAIM, again.member_id, job) == [{"id": job}])
    check("... as the member it was, with what it did and its languages", p.one(
        f"select count(*) from codecalc.attempts where member_id = '{again.member_id}'") == tried > 0
        and p.one(f"select languages ->> 'go' from codecalc.members where id = '{again.member_id}'") == "1", (
        tried, p.one(f"select languages::text from codecalc.members where id = '{again.member_id}'")))
    got = outcome(Database(p.guest.address), "select 1")
    check("... and the old key stays useless", got == "AccessRefused", got)
    logins = "select count(*) from pg_roles where rolname ~ '^codecalc_guest_'"
    before = query(p.admin, logins)
    for name, said in (("pal", "remove_guests"), ("own", "not a guest")):
        got = invite(name)
        check(f"a name that is in use is refused, and why: {name}", isinstance(got, errors.ConstraintBroken)
              and said in str(got) and query(p.admin, logins) == before, got)
    done = keys.remove_guests(p.owner, p.project, [again.member_id])
    check("... and it can be removed again", done == keys.Removed((again.member_id,), {}), done)
    third = invite("pal", languages={"rust": "1.9"})
    check("... and invited for other languages", isinstance(third, keys.Guest) and p.one(
        f"select languages::text from codecalc.members where id = '{again.member_id}'") == '{"rust": "1.9"}', third)
    # Its login is dropped past codecalc, which frees none of its claims.
    job = p.job("forth")
    _set(p, job, f"status = 'claimed', holder = '{again.member_id}', claim_number = 1, "
                 "lease_until = clock_timestamp() + interval '9 min'")
    query(p.admin, f"drop owned by {third.role}")
    query(p.admin, f"drop role {third.role}")
    answers: list[object] = []
    crowd = [threading.Thread(target=lambda: answers.append(invite("pal"))) for _ in range(4)]
    for t in crowd:
        t.start()
    for t in crowd:
        t.join(60)
    won = [a for a in answers if isinstance(a, keys.Guest)]
    check("of several invitations at once one wins, and the others hear why", len(answers) == 4 and len(won) == 1
          and all(isinstance(a, errors.ConstraintBroken) and "remove_guests" in str(a) for a in answers if a not in won), answers)
    check("... and it does not get a claim that the old login had", p.state(job)["status"] == "open"
          and p.state(job)["holder"] is None, p.state(job))
    done = keys.remove_guests(p.owner, p.project, [again.member_id])
    check("... and removed", done.shut_out == {}, done)


def removing(p: Project) -> None:
    """The guest does what it can to stay: connected, with a claim, holding the
    row of its job and of its own login, owning something in this database and
    in another, and connecting again all the time."""
    job = p.job("zig")
    outcome(p.db, CLAIM, p.guest.member_id, job)
    with p.db.transaction() as tx:
        tx.value("select lo_create(0)")
    elsewhere = Database(dataclasses.replace(p.guest.address, database="postgres"))
    with elsewhere._transaction() as tx:
        tx.value("select lo_create(0)")
    stop = threading.Event()
    held = [threading.Event(), threading.Event()]

    def hold(which: int, sql: str) -> None:
        with contextlib.suppress(errors.ProjectError), Database(p.guest.address).transaction() as tx:
            tx.execute(sql)
            held[which].set()
            while not stop.is_set():
                tx.value("select pg_sleep(0.2)")

    def return_often() -> None:
        while not stop.is_set():
            db = Database(p.guest.address)
            outcome(db, "select id from codecalc.jobs for update")
            db.close()

    outcome(p.db, ATTEMPT, uuid.uuid4(), job, p.guest.member_id, 1, None)
    threads = [threading.Thread(target=hold, args=(0, f"select 1 from codecalc.jobs where id = '{job}' for update")),
               threading.Thread(target=hold, args=(1, f"alter role {p.guest.role} password 'mine'"))]
    for t in threads:
        t.start()
    check("the guest is in the way", all(h.wait(20) for h in held))
    threads += [threading.Thread(target=return_often) for _ in range(4)]
    for t in threads[2:]:
        t.start()
    began = time.monotonic()
    try:
        done = keys.remove_guests(p.owner, p.project, [p.guest.member_id])
    except errors.ProjectError as exc:
        done = exc
    took = time.monotonic() - began
    stop.set()
    for t in threads:
        t.join(20)
    check("one guest can be removed all the same", done == keys.Removed((p.guest.member_id,), {}), (done, took))
    check("its claim is free again", p.state(job)["status"] == "open")
    got = outcome(Database(p.guest.address), "select 1")
    check("its password no longer works", got == "AccessRefused", got)
    got = outcome(p.db, "select id from codecalc.projects")
    check("nor does a connection it had", got in ("AccessRefused", "Unavailable", "NotAllowed", "QueryFailed"), got)
    check("the other guest still works", outcome(p.db2, "select 1 as one") == [{"one": 1}])
    invited_again(p)

    # Something that stops the drop: the login must be unusable at once.
    other = f"codecalc_test_{uuid.uuid4().hex[:8]}"
    query(p.admin, f"create database {other}")
    there = Database(dataclasses.replace(p.second.address, database=other))
    with there._transaction() as tx:
        tx.value("select lo_create(0)")
    # What this login owns there is out of the owner's reach.
    query(p.admin, f"alter database {other} connection limit 0")
    done = keys.remove_guests(p.owner, p.project, [p.second.member_id])
    check("a guest that cannot be dropped is shut out", done.gone == ()
          and "too many connections" in done.shut_out.get(p.second.member_id, ""), done)
    got = outcome(Database(p.second.address), "select 1")
    check("and its password no longer works", got == "AccessRefused", got)
    query(p.admin, f"alter database {other} connection limit -1")
    # A pooler that could not connect does not try again for some seconds.
    gone, until = [], time.monotonic() + 40
    while p.second.member_id not in gone and time.monotonic() < until:
        done = keys.remove_guests(p.owner, p.project)
        gone += done.gone
        time.sleep(1)
    check("calling again finishes it, with all the others", len(gone) == 2 and p.second.member_id in gone
          and done.shut_out == {}, (gone, done))
    done = keys.remove_guests(p.owner, p.project)
    check("and then there is nothing to do", done == keys.Removed((), {}), done)
    query(p.admin, f"drop database {other} with (force)")
    check("what guests submitted stays", query(p.admin, "select count(*) from codecalc.attempts")[0][0] > 3)


for pooled in (False, True) if has_pooler() else (False,):
    print(f"--- {'through the pooler' if pooled else 'direct'}")
    project = Project(pooled)
    what_works(project)
    what_does_not(project)
    late_runs(project)
    one_project(project)
    if not pooled:      # the plans come from the same server either way
        nothing_shows_through(project)
    every_column_is_decided(project)
    owner_goes_first(project)
    migrations_go_first(project)
    one_kind_of_stored_key(project)
    making_and_removing(project)

print(f"=== {COUNT[0] - len(FAILS)} passed, {len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
