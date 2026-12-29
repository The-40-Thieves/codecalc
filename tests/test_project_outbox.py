"""A finished result survives whatever happens between this machine and the project.

First the local file alone, which needs no database: what is on disk when `save`
returns, who can read it, and what a changed file can do. Then, against a real
Postgres, the "Done when" list of THE-2156 as it would happen:

  - the server is stopped in the middle of the work, connections are killed, and
    a proxy drops them at COMMIT, on either side of it;
  - processes that share one file are killed with SIGKILL at random moments;
  - three machines (processes with a home folder each) lose their password at the
    same moment, keep working, and come back with the new one.

After each, the results that `save` accepted are compared with what the project
holds: all of them, once, each counted once, in the order they were made.

The second half needs Postgres 16+ and the driver, else it skips.
"""

# ruff: noqa: S311, S608 - chance picks the moment of a failure; `query` takes no parameters

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import random
import re
import select
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import quote, unquote, urlsplit, urlunsplit

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import _project_db
from _project_db import has_pooler, new_database, query, require_postgres

from codecalc.project import claims, errors, keys, outbox, record
from codecalc.project.claims import Attempt, Run
from codecalc.project.database import Address, Database
from codecalc.project.outbox import Result
from codecalc.values import FloatRule

# The gate itself is tested in test_project_keys.py; here, that it is used.
GATE: list[int] = []
keys.allow = lambda *_: GATE.append(1)

FAILS: list[str] = []
COUNT = [0]


def check(name: str, cond: object, detail: object = "") -> None:
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else detail}", flush=True)
    if not cond:
        FAILS.append(name)


def raised(kind: type[BaseException], work, *args) -> BaseException | None:
    try:
        work(*args)
    except kind as exc:
        return exc
    return None


SHA = "sha256:" + "a" * 64


def a_result(job: uuid.UUID, member: uuid.UUID, number: int = 1, state: dict | None = None, *,
             verdict: str = "failed", scope: str = "visible", **attempt) -> Result:
    total = 3 if scope == "full" else 2     # as many as World records
    good = total if verdict == "passed" else 1
    state = state or {"source_hash": SHA, "case_set_hash": SHA, "float_rule": {"ulps": 0}}
    return Result(member, job, number,
                  Attempt(id=uuid.uuid4(), **{"route": "direct", "code_hash": SHA, **attempt}),
                  Run(id=uuid.uuid4(), scope=scope, verdict=verdict, system="linux", language_version="22",
                      codecalc_version="0", rules_version=record.RULES_VERSION, cases_total=total, cases_matched=good,
                      cases_mismatched=total - good, output_cut=False, trap_caught=scope == "full" or None,
                      finished_at=datetime.now(UTC), **state))


def new_home() -> pathlib.Path:
    home = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-home-"))
    os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
    return home


def file_of(home: pathlib.Path, project: uuid.UUID) -> pathlib.Path:
    return home / ".codecalc" / "outbox" / f"{project}.db"


def edit(path: pathlib.Path, sql: str, *values: object) -> None:
    """What another program of this user could do."""
    con = sqlite3.connect(path)
    with contextlib.closing(con), con:
        con.execute(sql, values)


def saved_ids(path: pathlib.Path) -> list[uuid.UUID]:
    con = sqlite3.connect(path)
    with contextlib.closing(con):
        return [uuid.UUID(row[0]) for row in con.execute("select attempt_id from results order by seq")]


# ---- a process of its own: saves results, tells its parent, sends them -----

def worker(url: str, project: str, member: str, job: str, number: str, state: str, pause_s: str) -> None:
    """Prints an id only when `save` has returned: from then on it must not get
    lost. `address ...` on stdin replaces the key, `stop` ends the work."""
    db = Database(Address.parse(url), connect_timeout_s=3)
    ids = uuid.UUID(project), uuid.UUID(job), uuid.UUID(member)
    moment = os.environ.get("CODECALC_TEST_DIE")
    if moment:      # at the moments that a kill from outside seldom hits
        place = {"_settle": outbox, "submit": claims}[moment]
        real, countdown = getattr(place, moment), [random.randint(1, 5)]

        def die(*args, **more):
            countdown[0] -= 1
            if countdown[0] and moment == "_settle":
                return real(*args, **more)
            answer = real(*args, **more) if moment == "submit" else None
            if not countdown[0]:
                os.kill(os.getpid(), signal.SIGKILL)
            return answer
        setattr(place, moment, die)
    seen = set()
    stopping = False
    made = 0
    while not stopping or outbox.waiting(ids[0]):
        while select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline().strip()
            if line.startswith("address "):
                db = Database(Address.parse(line.removeprefix("address ")), connect_timeout_s=3)
            elif line in ("stop", ""):
                stopping = True
                break
        if not stopping and made < 90:      # a job has 100 tries
            result = a_result(ids[1], ids[2], int(number), json.loads(state))
            outbox.save(ids[0], result)
            made += 1
            print("saved", result.attempt.id, flush=True)
            time.sleep(float(pause_s))
        else:
            time.sleep(0.02)
        problem = outbox.send(db, ids[0]).problem
        if problem and type(problem).__name__ not in seen:
            seen.add(type(problem).__name__)
            print("problem", type(problem).__name__, str(problem).replace("\n", " "), flush=True)
    print("done", flush=True)


def start(home: pathlib.Path, *args: object, die: str = "") -> subprocess.Popen:
    return subprocess.Popen([sys.executable, __file__, "worker", *map(str, args)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, env={**os.environ, "HOME": str(home), "CODECALC_TEST_DIE": die})


if len(sys.argv) > 1 and sys.argv[1] == "worker":
    worker(*sys.argv[2:])
    sys.exit(0)


# ---- the file alone --------------------------------------------------------

home = new_home()
project, job, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
path = file_of(home, project)
check("looking for results makes no file", outbox.waiting(project) == 0 and outbox.refused(project) == []
      and not (home / ".codecalc").exists())
full = a_result(job, member, model="m", file_path="ä.js", git_commit="b" * 40, tokens=5, cost_usd=Decimal("0.120000"))
full = replace(full, run=replace(full.run, first_mismatch={"expected": "ü", "got": [1.5, None]}))
bare = a_result(job, member)
first, second = outbox.save(project, full), outbox.save(project, bare)
check("results are in the order they were saved", first < second and saved_ids(path) == [full.attempt.id, bare.attempt.id])
check("the same result again is the same one", outbox.save(project, full) == first and outbox.waiting(project) == 2)
check("the same id for another result is refused", raised(ValueError, outbox.save, project, replace(full, claim_number=2)))
con = sqlite3.connect(path)
body = con.execute("select body from results order by seq").fetchone()[0]
con.close()
check("a result comes back as it was", outbox._read(str(full.attempt.id), body) == full)
if os.name != "nt":
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("begin immediate")
    con.execute("insert into about values ('x', 'y')")
    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in path.parent.iterdir()}
    con.execute("rollback")
    con.close()
    check("only the owner can read the file, its journal and the folder",
          stat.S_IMODE(path.parent.stat().st_mode) == 0o700 and len(modes) == 2 and set(modes.values()) == {0o600}, modes)

con = outbox._connect(path)
settings = [con.execute(f"pragma {name}").fetchone()[0] for name in ("journal_mode", "synchronous", "fullfsync")]
con.close()
# What this does was measured by hand (THE-2156): with it, 12 power cuts lost nothing; without, every one did.
check("a commit is on the disk when it returns", settings == ["delete", 3, 1], settings)

for name, bad in {"an unknown route": replace(full.attempt, route="x"), "a cost with no room": replace(full.attempt, cost_usd=Decimal(10) ** 9),
                  "a cost that is no number": replace(full.attempt, cost_usd=Decimal("nan")),
                  "tokens with no room": replace(full.attempt, tokens=2**63), "U+0000": replace(full.attempt, model="a\0"),
                  "a lone surrogate": replace(full.attempt, model="\ud800"), "a very long text": replace(full.attempt, model="x" * 5000)}.items():
    check(f"not saved, and said so: {name}", raised(ValueError, outbox.save, project, replace(full, attempt=replace(bad, id=uuid.uuid4()))))
for name, bad in {"git_commit": ("abc1234", "B" * 40, "b" * 41, "b" * 40 + "\n", ""),
                  "code_hash": ("a" * 64, "sha256:" + "a" * 63, "sha256:" + "A" * 64, "")}.items():
    for text in bad:
        exc = raised(ValueError, outbox.save, project, replace(full, attempt=replace(full.attempt, id=uuid.uuid4(), **{name: text})))
        check(f"not saved, and said which and why: {name} {text[:12]!r}", exc and name in str(exc) and "hex digits" in str(exc), exc)
check("a commit id of 64 digits is one", outbox.save(uuid.uuid4(), replace(full, attempt=replace(full.attempt, git_commit="b" * 64))))
check("not saved, and said so: infinity in JSON", raised(
    ValueError, outbox.save, project, replace(a_result(job, member), run=replace(full.run, first_mismatch={"a": float("inf")}))))

secret = a_result(job, member, scope="full")
secret = replace(secret, run=replace(secret.run, first_mismatch={"input": "a hidden case"}))
exc = raised(ValueError, outbox.save, project, secret)
check("a full run is not saved: it can hold a hidden case", exc and "full run" in str(exc)
      and b"a hidden case" not in path.read_bytes(), exc)

nowhere = Database(Address.parse("postgresql://a:no-such-key@127.0.0.1:1/x"), connect_timeout_s=1)


def closed(*_: object) -> None:
    raise errors.NotAllowed("not on this computer")


keys.allow, opened = closed, keys.allow
asked: list[int] = []
nowhere.run = lambda work, **more: asked.append(1)
got = outbox.deliver(nowhere, project, a_result(job, member))
check("with a key that may not be used nothing is sent, and the result is kept", got.state == "waiting"
      and "not on this computer" in str(got.problem) and not asked and outbox.waiting(project) == 3, got)
keys.allow = opened

for name, spoil in {
    "a trigger": "create trigger t after insert on results begin delete from results; end",
    "another table": "create table more (x)"}.items():
    other = uuid.uuid4()
    outbox.save(other, bare)
    edit(file_of(home, other), spoil)
    check(f"a file with {name} in it is not used", raised(outbox.OutboxUnusable, outbox.save, other, full))
other = uuid.uuid4()
outbox.save(other, bare)
whole = file_of(home, other).read_bytes()
file_of(home, other).write_bytes(b"\xff" * 4096 + whole[4096:])
failed = raised(outbox.OutboxUnusable, outbox.save, other, full)
check("a damaged file is reported by name and left alone", failed and str(other) in str(failed)
      and file_of(home, other).read_bytes()[:4096] == b"\xff" * 4096, failed)
if os.name != "nt":
    path.chmod(0o644)
    check("a file open to others is refused", raised(outbox.OutboxUnusable, outbox.save, project, full))
    path.chmod(0o600)
    link = uuid.uuid4()
    file_of(home, link).symlink_to(path)
    check("a link is refused", raised(outbox.OutboxUnusable, outbox.save, link, full))
    file_of(home, link).unlink()
    dangling = uuid.uuid4()
    file_of(home, dangling).symlink_to(home / "nothing")
    check("a link to nothing is refused, and nothing is made there", raised(outbox.OutboxUnusable, outbox.save, dangling, full)
          and not (home / "nothing").exists())
    file_of(home, dangling).unlink()

together = uuid.uuid4()
threads = [threading.Thread(target=lambda: [outbox.save(together, a_result(job, member)) for _ in range(5)]) for _ in range(8)]
for t in threads:
    t.start()
for t in threads:
    t.join(60)
check("eight at once make one file and lose nothing", outbox.waiting(together) == 40
      and not list(path.parent.glob(".new-*")), outbox.waiting(together))
check("a project id cannot name another file", raised(TypeError, outbox.waiting, "../x"))

if FAILS:
    print(f"\n=== {len(FAILS)} FAILURE(S) ===")
    sys.exit(1)
require_postgres()


# ---- a project to send to --------------------------------------------------

class World:
    """A project with one unit, and jobs that are already claimed."""

    def __init__(self, *, pooled: bool = False, host: str = "postgres", url: str | None = None) -> None:
        self.url = url or new_database(pooled=pooled)
        self.direct = self.url if not pooled else urlunsplit(urlsplit(_project_db._server()["direct"])._replace(
            path=urlsplit(self.url).path))
        self.db = Database(Address.parse(self.url))
        with self.db.transaction() as tx:
            self.project = record.create_project(
                tx, name="p", source_language="python", tries_per_job=100, host=host,
                expires_at=None if host == "postgres" else tx.value("select now() + interval '1 day'"))
            self.unit = record.put_unit(tx, self.project, name="u", params=["int"], returns="int", float_rule=FloatRule(),
                                        file_path="a.py", git_commit="a" * 40, source_hash=SHA)
            # Three to match, one of them hidden, and a trap.
            record._insert_cases(tx, self.unit, [
                record.NewCase([1], 1, "edge"), record.NewCase([2], 2, "edge"),
                record.NewCase([777], 3, "edge", held_back=True), record.NewCase([1], 9, "trap")])
            now = record.case_set(tx, self.unit, scope="full")
            self.hidden = next(c for c in now.cases if c["hidden"] and c["origin"] != "trap")
        self.look(self.db)
        self.languages: list[str] = []

    def look(self, db: Database) -> None:
        """What a run says it judged, as this key reads it: a guest gets a stand-in for the case set's hash."""
        with db.transaction() as tx:
            now = record.case_set(tx, self.unit, scope="visible")
        self.state = {name: getattr(now, name) for name in ("source_hash", "case_set_hash", "float_rule")}

    def member(self, name: str) -> uuid.UUID:
        with self.db.transaction() as tx:
            return record.join(tx, self.project, name=name, kind="agent", languages={}, access="owner")

    def guest(self, name: str) -> tuple[uuid.UUID, str]:
        """A member with a login of its own, and the address that it was given."""
        with self.db.transaction() as tx:
            made = keys.create_guest(tx, Address.parse(self.url), self.project, name)
        return made.member_id, made.address.url().reveal()

    def claimed(self, member: uuid.UUID) -> claims.Claim:
        """A new job, held by this member."""
        language = f"l{len(self.languages)}"
        self.languages.append(language)
        with self.db.transaction() as tx:
            record.add_job(tx, self.unit, language)
            tx.execute("update codecalc.members set languages = %s::jsonb where id = %s",
                       json.dumps({language: "1"}), member)
            return claims.claim(tx, member)

    def result(self, member: uuid.UUID, claim: claims.Claim, **more) -> Result:
        return a_result(claim.job_id, member, claim.claim_number, self.state, **more)

    def held(self) -> list[tuple]:
        """What the project has: id, job, number of the try. Oldest first."""
        return query(self.direct, "select id, job_id, try_number from codecalc.attempts order by created_at, try_number")

    def job(self, claim: claims.Claim) -> tuple:
        return query(self.direct, f"select status, tries_used from codecalc.jobs where id = '{claim.job_id}'")[0]


def whole(name: str, world: World, *files: tuple[pathlib.Path, list[uuid.UUID]]) -> None:
    """The promise. `files`: a machine's file, and the ids it was told are safe."""
    held = world.held()
    ids = [row[0] for row in held]
    told = [i for _, said in files for i in said]
    check(f"{name}: nothing lost ({len(told)} results)", told and set(told) <= set(ids), len(set(told) - set(ids)))
    runs = query(world.direct, "select count(*), count(distinct attempt_id) from codecalc.runs")[0]
    used = dict(query(world.direct, "select id, tries_used from codecalc.jobs"))
    counted = {j: sorted(n for _, job_id, n in held if job_id == j) for j in {row[1] for row in held}}
    check(f"{name}: nothing doubled, and each counted once", len(ids) == len(set(ids)) and runs == (len(ids), len(ids))
          and all(numbers == list(range(1, used[j] + 1)) for j, numbers in counted.items()), (runs, len(ids)))
    for path, _ in files:
        order = saved_ids(path)
        mine = set(order)
        check(f"{name}: sent in the order they were made", [i for i in ids if i in mine] == order)


# ---- one by one ------------------------------------------------------------

home = new_home()
w = World()
ann = w.member("ann")
one = w.claimed(ann)
before = len(GATE)
got = outbox.deliver(w.db, w.project, w.result(ann, one))
check("a result is delivered, and the answer is the project's", got.state == "sent" and got.answer.submission.outcome == "counted"
      and got.answer.submission.tries_used == 1 and got.answer.advice is None and w.job(one) == ("claimed", 1), got)
check("... through the gate for keys", len(GATE) > before)
nowhere = Database(Address.parse("postgresql://a:no-such-key@127.0.0.1:1/x"), connect_timeout_s=1)
offline = [w.result(ann, one) for _ in range(3)]
got = [outbox.deliver(nowhere, w.project, r) for r in offline]
check("without a network they wait", {g.state for g in got} == {"waiting"}
      and all(isinstance(g.problem, errors.Unavailable) for g in got) and outbox.waiting(w.project) == 3, got)
got = outbox.deliver(w.db, w.project, passed := w.result(ann, one, verdict="passed"))
check("... and go first when it is back", [r[0] for r in w.held()][1:] == [*(r.attempt.id for r in offline), passed.attempt.id]
      and got.answer.submission.job_status == "checking" and w.job(one) == ("checking", 5), got)
again = outbox.deliver(w.db, w.project, passed)
check("delivering the same result again changes nothing", again.answer == got.answer and w.job(one) == ("checking", 5), again)

# After a crash between the project's commit and ours.
edit(file_of(home, w.project), "update results set state = 'waiting', answer = null")
sent = outbox.send(w.db, w.project)
check("results the project has already are found, not stored twice", len(sent.answers) == 5 and sent.waiting == 0
      and all(a.submission.already_saved for a in sent.answers.values()) and len(w.held()) == 5
      and w.job(one) == ("checking", 5), sent)
edit(file_of(home, w.project), "update results set settled_at = 1 where seq = 1")
outbox.deliver(w.db, w.project, w.result(ann, one))
check("an answer is forgotten after a week", len(saved_ids(file_of(home, w.project))) == 5)

late = w.claimed(ann)
query(w.url, f"update codecalc.jobs set lease_until = clock_timestamp() where id = '{late.job_id}'")
got = outbox.deliver(w.db, w.project, w.result(ann, late, verdict="passed"))
check("a claim that ended: kept as evidence, the job untouched, and the way to use the work",
      got.state == "sent" and got.answer.submission.outcome == "claim_lost" and w.job(late) == ("claimed", 0)
      and "claim it again and submit the same code" in (got.answer.advice or ""), got)
bob = w.member("bob")
with w.db.transaction() as tx:
    tx.execute("update codecalc.members set languages = %s::jsonb where id = %s", json.dumps({late.language: "1"}), bob)
    theirs = claims.claim(tx, bob)
got = outbox.deliver(w.db, w.project, w.result(ann, late, verdict="passed"))
check("... and when somebody else has the job, no such advice", theirs and theirs.job_id == late.job_id
      and got.answer.submission.outcome == "claim_lost" and "claim it again" not in got.answer.advice, got)

def details(world: World, r: Result) -> list[tuple]:
    """What the run's own row says it got wrong, and what the owners' table says."""
    return [tuple(row) for row in query(
        world.url, "select r.first_mismatch, m.first_mismatch from codecalc.runs r left join codecalc.full_run_mismatches m "
                   f"on m.run_id = r.id where r.id = '{r.run.id}'")]


wrong_job = w.claimed(ann)
forged = w.result(ann, wrong_job, scope="full")
outbox.save(w.project, plain := w.result(ann, wrong_job))
edit(file_of(home, w.project), "insert into results (attempt_id, body, state, saved_at) values (?, ?, 'waiting', 0)",
     str(forged.attempt.id), outbox._encode(forged))
sent = outbox.send(w.db, w.project)
check("one that is in the file all the same is not sent, and blocks nobody", list(sent.answers) == [plain.attempt.id]
      and "full run" in sent.refused[str(forged.attempt.id)] and details(w, forged) == [], sent)
edit(file_of(home, w.project), "delete from results where state = 'refused'")
for what, scope, text in (("a visible run", "visible", "something else"),):
    r = w.result(ann, wrong_job, scope=scope)
    r = replace(r, run=replace(r.run, first_mismatch={"input": text, "expected": "x"}))
    got = outbox.deliver(w.db, w.project, r)
    edit(file_of(home, w.project), "update results set state = 'waiting', answer = null where attempt_id = ?", str(r.attempt.id))
    again = outbox.deliver(w.db, w.project, r)
    want = (None, r.run.first_mismatch) if scope == "full" else (r.run.first_mismatch, None)
    check(f"{what} counts, and what it got wrong is kept {'for owners only' if scope == 'full' else 'in the run'}, "
          "also when sent again", got.state == again.state == "sent" and got.answer.submission.outcome == "counted"
          and again.answer.submission.already_saved and details(w, r) == [want], (got, again, details(w, r)))
untrapped = World()
with untrapped.db.transaction() as tx:
    tx.execute("delete from codecalc.hidden_cases where origin = 'trap'")
    untrapped.state["case_set_hash"] = claims.unit_state(tx, untrapped.unit)["case_set_hash"]
eve = untrapped.member("eve")
short = untrapped.result(eve, untrapped.claimed(eve), verdict="passed")
short = replace(short, run=replace(short.run, cases_total=1, cases_matched=1))
got = outbox.deliver(untrapped.db, untrapped.project, short)
check("a pass that the project cannot accept is refused with the reason", got.state == "refused" and "did not cover" in got.reason, got)

# Refused for good, in front of good ones.
two = w.claimed(ann)
gone = w.result(ann, two)
broken = w.result(ann, two)
wrong = [replace(gone, job_id=uuid.uuid4()), replace(gone, claim_number=99, attempt=replace(gone.attempt, id=uuid.uuid4())),
         replace(broken, run=replace(broken.run, cases_matched=3)),
         replace(w.result(ann, two), attempt=replace(broken.attempt, id=w.held()[0][0]))]
good = w.result(ann, two)
for r in (*wrong, good):
    outbox.save(w.project, r)
edit(file_of(home, w.project), "insert into results (attempt_id, body, state, saved_at) values ('x', '{}', 'waiting', 0)")
sent = outbox.send(w.db, w.project)
check("a job that is gone, an unknown claim, broken counts, a used id and rubbish block nobody",
      list(sent.answers) == [good.attempt.id] and len(sent.refused) == 5 and sent.waiting == 0 and not sent.problem, sent)
left = outbox.refused(w.project)
check("... and are kept with the reason", [r.result for r in left] == [*wrong, None] and all(r.reason for r in left), left)
check("... until a person says to try again", outbox.retry(w.project, wrong[0].attempt.id) and outbox.waiting(w.project) == 1
      and not outbox.retry(w.project, good.attempt.id) and list(outbox.send(w.db, w.project).refused) == [str(wrong[0].attempt.id)])

elsewhere = World()
outbox.save(w.project, good2 := w.result(ann, two))
sent = outbox.send(elsewhere.db, w.project)
check("an address that leads elsewhere uses up nothing", isinstance(sent.problem, outbox.WrongDatabase) and sent.waiting == 1
      and not sent.refused, sent)

real = claims.submit


def defect(tx, *args):
    if args[3].id == good2.attempt.id:
        tx.execute("select no_such_function()")
    return real(tx, *args)


outbox.save(w.project, good3 := w.result(ann, two))
claims.submit = defect
sent = outbox.send(w.db, w.project)
check("a defect of codecalc stops the sending and gives up nothing", isinstance(sent.problem, errors.QueryFailed)
      and sent.waiting == 2 and not sent.refused, sent)


def slip(tx, *args):
    raise ValueError("a mistake in codecalc")


claims.submit = slip
sent = outbox.send(w.db, w.project)
check("... whatever kind of error it is", isinstance(sent.problem, ValueError) and sent.waiting == 2 and not sent.refused, sent)
claims.submit = real
check("... and the repaired one sends them", list(outbox.send(w.db, w.project).answers) == [good2.attempt.id, good3.attempt.id])


partial, behind_it = w.result(ann, two), w.result(ann, two)
partial = replace(partial, run=replace(partial.run, cases_total=1, cases_mismatched=0, cases_matched=1, verdict="passed"))
named = w.result(ann, two, file_path=f"{w.hidden['input']}.js")
named = replace(named, run=replace(named.run, first_mismatch={"input": "seen"}))
tried: list[uuid.UUID] = []


def counting(tx, *args):
    tried.append(args[3].id)
    return real(tx, *args)


claims.submit = counting
for r in (partial, named, behind_it):
    outbox.save(w.project, r)
sent = outbox.send(w.db, w.project)
claims.submit = real
check("a run that left out cases is refused, and blocks nobody", set(sent.refused) == {str(partial.attempt.id)}
      and "did not cover" in sent.refused[str(partial.attempt.id)], sent)
check("... and a file name that holds a hidden case gets the answer of any other",
      list(sent.answers) == [named.attempt.id, behind_it.attempt.id]
      and replace(sent.answers[named.attempt.id].submission, try_number=0, tries_used=0)
      == replace(sent.answers[behind_it.attempt.id].submission, try_number=0, tries_used=0), sent)
check("... each asked once", tried == [r.attempt.id for r in (partial, named, behind_it)], tried)
check("... but the name is not stored, and what the run got wrong is", details(w, named) == [(named.run.first_mismatch, None)]
      and query(w.url, f"select file_path from codecalc.attempts where id = '{named.attempt.id}'") == [("withheld",)])

# Somebody holds one job's row, as a guest may.
held_job, free_job = w.claimed(ann), w.claimed(bob)
stuck = [w.result(ann, held_job) for _ in range(2)]
passing = w.result(bob, free_job)
for r in (*stuck, passing):
    outbox.save(w.project, r)
with Database(Address.parse(w.url)).transaction() as tx:
    tx.execute("select 1 from codecalc.jobs where id = %s for update", held_job.job_id)
    began = time.monotonic()
    sent = outbox.send(w.db, w.project)
    took = time.monotonic() - began
check("a job that somebody else holds locked does not stop the others", list(sent.answers) == [passing.attempt.id]
      and sent.waiting == 2 and not sent.refused and isinstance(sent.problem, errors.TimedOut), sent)
check("... and is waited for only briefly, and once", took < 4, took)
sent = outbox.send(w.db, w.project)
check("... its results go up in order later", list(sent.answers) == [r.attempt.id for r in stuck] and sent.waiting == 0
      and not sent.problem, sent)

# Two senders at once.
calls: list[uuid.UUID] = []


entered, go_on = threading.Event(), threading.Event()


def slowly(tx, *args):
    calls.append(args[3].id)
    entered.set()
    go_on.wait(60)
    return real(tx, *args)


claims.submit = slowly
backlog = [w.result(ann, two) for _ in range(6)]
for r in backlog:
    outbox.save(w.project, r)
both: list[outbox.Sent] = []
senders = [threading.Thread(target=lambda: both.append(outbox.send(w.db, w.project))) for _ in range(3)]
for t in senders:
    t.start()
check("a sender is at work", entered.wait(60), both)
# It cannot finish before this one has been turned away.
impatient = outbox.send(w.db, w.project, wait_s=0)
go_on.set()
last = outbox.deliver(w.db, w.project, w.result(ann, two))
for t in senders:
    t.join(60)
check("several senders at once: each result goes up once, in order", calls[:6] == [r.attempt.id for r in backlog]
      and len(calls) == 7 and not any(s.problem for s in both) and outbox.waiting(w.project) == 0, (len(calls), both))
check("... one that will not wait is told why", isinstance(impatient.problem, errors.TimedOut) and impatient.waiting, impatient)
check("... one that waits gets its own answer, whoever sent it", last.state == "sent" and last.answer, last)
claims.submit = real

# NotAllowed: the rights of the moment, or this result?
denied: set[uuid.UUID] = set()


def strict(tx, *args):
    if args[3].id in denied:
        raise errors.NotAllowed("no")
    return real(tx, *args)


claims.submit = strict
three = w.claimed(ann)
a, b, c = (w.result(ann, three) for _ in range(3))
theirs_too = w.result(bob, theirs)
for r in (a, b):
    outbox.save(w.project, r)
denied |= {a.attempt.id, b.attempt.id}
sent = outbox.send(w.db, w.project)
check("not allowed, and nothing says otherwise: all wait", isinstance(sent.problem, errors.NotAllowed) and sent.waiting == 2
      and not sent.refused, sent)
outbox.save(w.project, theirs_too)
sent = outbox.send(w.db, w.project)
check("... another member's success does not decide it", list(sent.answers) == [theirs_too.attempt.id] and sent.waiting == 2
      and not sent.refused, sent)
outbox.save(w.project, c)
sent = outbox.send(w.db, w.project)
check("... one of the same member does: refused, and out of the way", list(sent.answers) == [c.attempt.id]
      and set(sent.refused) == {str(a.attempt.id), str(b.attempt.id)} and sent.waiting == 0 and not sent.problem, sent)
d, e = w.result(ann, three), w.result(ann, three)
for r in (d, e):
    outbox.save(w.project, r)
denied.add(d.attempt.id)


def back_soon(tx, *args):
    answer = strict(tx, *args)
    denied.discard(d.attempt.id)      # the rights came back just now
    return answer


claims.submit = back_soon
sent = outbox.send(w.db, w.project)
check("... and rights that came back in between lose nothing", set(sent.answers) == {d.attempt.id, e.attempt.id}
      and not sent.refused, sent)
claims.submit = real

guest, address = w.guest("guest")
by_guest = Database(Address.parse(address))
g1 = w.claimed(guest)
w.look(by_guest)
got = outbox.deliver(by_guest, w.project, w.result(guest, g1, scope="visible"))
check("a guest's run of the visible cases goes through", got.state == "sent" and outbox.waiting(w.project) == 0
      and len(outbox.refused(w.project)) == 8, (got, outbox.refused(w.project)))
by_guest.close()
keys.remove_guests(w.db, w.project)


# ---- the connection drops during the commit --------------------------------

class Cutter:
    """A proxy that ends the connection when the client commits: before the server
    hears of it, or after the server did it and before the client is told. Or, by
    `chance`, at any message at all."""

    def __init__(self, target: str, chance: float = 0) -> None:
        parts = urlsplit(target)
        self.to = (parts.hostname, parts.port)
        self.server = socket.create_server(("127.0.0.1", 0))
        login = parts.netloc.rpartition("@")[0]
        self.url = urlunsplit(parts._replace(netloc=f"{login}@127.0.0.1:{self.server.getsockname()[1]}"))
        self.cut: list[str] = []
        self.chance = chance
        self.cuts = 0
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            client, _ = self.server.accept()
            threading.Thread(target=self.carry, args=(client,), daemon=True).start()

    def carry(self, client: socket.socket) -> None:
        server = None
        try:
            server = socket.create_connection(self.to)
            for side in (client, server):       # or each small message waits 40 ms
                side.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            while True:
                for side in select.select([client, server], [], [])[0]:
                    data = side.recv(65536)
                    if not data:
                        return
                    how = None
                    if side is client and re.search(rb"(?i)(?<![a-z_])commit(?![a-z_])", data) and self.cut:
                        how = self.cut.pop(0)
                    elif random.random() < self.chance:
                        how = random.choice(["before", "after"])
                    if how:
                        self.cuts += 1
                        if how == "after" and side is client:
                            server.sendall(data)
                            server.settimeout(1)     # half a message gets no answer
                            server.recv(65536)
                        return
                    (server if side is client else client).sendall(data)
        except OSError:
            pass
        finally:
            client.close()
            if server:
                server.close()


for when in ("before", "after"):
    w, home = World(), new_home()
    ann = w.member("ann")
    one = w.claimed(ann)
    cutter = Cutter(w.url)
    through = Database(Address.parse(cutter.url))
    cutter.cut = [when]
    got = outbox.deliver(through, w.project, w.result(ann, one))
    check(f"cut {when} the commit: settled with the same ids", cutter.cuts == 1 and got.state == "sent"
          and got.answer.submission.already_saved == (when == "after") and len(w.held()) == 1 and w.job(one) == ("claimed", 1), got)
    cutter.cut = [when] * 4
    outbox.save(w.project, stuck := w.result(ann, one))
    got = outbox.deliver(through, w.project, behind := w.result(ann, one))
    asked = cutter.cuts
    check(f"cut {when} it every time: it waits, and so does the one behind it", got.state == "waiting"
          and asked == 5 and outbox.waiting(w.project) == 2, (got, asked))
    cutter.cut = []
    outbox.send(through, w.project)
    whole(f"cut {when}", w, (file_of(home, w.project), [stuck.attempt.id, behind.attempt.id]))


# ---- the same with an owner's key and a guest's ----------------------------

def told(kind: str) -> list[tuple]:
    """Every way a result can end, each one sent, and sent again as after a crash
    between the project's commit and ours: with the same key, and then, if the
    project has it, with the owner's. (One that it does not have yet is another
    matter: the owner's key reads another hash of the case set than the guest's
    run says, so the answer is `judge_again`.) What came of it each time, without
    the ids."""
    world, home = World(pooled=has_pooler()), new_home()
    ann = world.member("ann")
    me, address = world.guest("gus") if kind == "guest" else (world.member("me"), world.url)
    cutter = Cutter(address)
    db = Database(Address.parse(cutter.url))
    one, late = world.claimed(me), world.claimed(me)
    theirs = world.result(ann, hers := world.claimed(ann))
    with world.db.transaction() as tx:
        claims.submit(tx, ann, hers.job_id, hers.claim_number, theirs.attempt, theirs.run)
    world.look(db)
    query(world.direct, f"update codecalc.jobs set lease_until = clock_timestamp() where id = '{late.job_id}'")

    def mine(claim: claims.Claim = one, verdict: str = "failed", **run) -> Result:
        r = world.result(me, claim, scope="visible", verdict=verdict)
        return replace(r, run=replace(r.run, **run))

    used = mine()
    story = []
    for name, claim, r, cut in (
            ("not passed", one, mine(first_mismatch={"input": "1"}), ""), ("cut before the commit", one, mine(), "before"),
            ("cut after the commit", one, mine(), "after"), ("an older source", one, mine(source_hash=SHA[:-1] + "b"), ""),
            ("too late", late, mine(late), ""), ("no such job", one, replace(mine(), job_id=uuid.uuid4()), ""),
            ("no such claim", one, replace(mine(), claim_number=99), ""), ("broken counts", one, mine(cases_matched=2), ""),
            ("cases left out", one, mine(cases_total=1, cases_mismatched=0), ""),
            ("an id used by somebody else", one, replace(used, attempt=replace(used.attempt, id=theirs.attempt.id)), ""),
            ("passed", one, mine(verdict="passed"), ""), ("after it passed", one, mine(), "")):
        outbox.save(world.project, r)
        cutter.cut = [cut] if cut else []
        answer = None
        for turn in range(3):
            edit(file_of(home, world.project), "update results set state = 'waiting', answer = null, reason = null "
                                               "where attempt_id = ?", str(r.attempt.id))
            sent = outbox.send(world.db if turn == 2 and answer else db, world.project)
            answer = sent.answers.get(r.attempt.id)
            tries = [row[2] for row in world.held() if row[1] == claim.job_id]
            story.append((name, answer and answer.submission, answer and answer.can_claim_again,
                          [re.sub(r"[0-9a-f-]{36}", "ID", reason) for reason in sent.refused.values()],
                          sent.waiting, repr(sent.problem), sorted(tries, key=str), world.job(claim)))
    db.close()
    if kind == "guest":
        keys.remove_guests(world.db, world.project)
    return story


stories = {kind: told(kind) for kind in ("owner", "guest")}
ends = {name: answer.outcome if answer else "refused" for name, answer, *_ in stories["owner"]}
check("every end that a result can have was reached", ends == {
    "not passed": "counted", "cut before the commit": "counted", "cut after the commit": "counted",
    "an older source": "judge_again", "too late": "claim_lost", "no such job": "refused", "no such claim": "refused",
    "broken counts": "refused", "cases left out": "refused", "an id used by somebody else": "refused",
    "passed": "counted", "after it passed": "claim_lost"} and not any(row[4] for row in stories["owner"]), stories["owner"])
for mine_, theirs_ in zip(stories["owner"], stories["guest"], strict=True):
    if mine_ != theirs_:
        print("     owner:", mine_, "\n     guest:", theirs_)
check("a guest's key gives the same answers as an owner's, the first time and again", stories["owner"] == stories["guest"])
check("... and sending again changes nothing", all(
    replace(second, already_saved=False) == replace(first, already_saved=False) and second.already_saved
    for story in stories.values() for i in range(0, len(story), 3) if (first := story[i][1])
    for second in (story[i + 1][1], story[i + 2][1])) and all(
        story[i][3:] == story[i + 1][3:] == story[i + 2][3:] for story in stories.values() for i in range(0, len(story), 3)))


# ---- a claimed project -----------------------------------------------------

def with_login(url: str, user: str, password: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=f"{user}:{quote(password, safe='')}@{parts.hostname}:{parts.port}"))


for host, kind in (("postgres", errors.AccessRefused), ("neon_anonymous", outbox.ProjectClaimed)):
    w, home = World(host=host), new_home()
    ann = w.member("ann")
    one = w.claimed(ann)
    outbox.deliver(w.db, w.project, w.result(ann, one))     # learns the host
    out = Database(Address.parse(with_login(w.url, "owner", "an old password")))
    got = outbox.deliver(out, w.project, w.result(ann, one))
    check(f"a refused password, {host}: {kind.__name__}", type(got.problem) is kind and got.state == "waiting"
          and ("this project was claimed, reconnect" in str(got.problem)) == (host != "postgres"), got)
    check("... for other uses of the project too", type(outbox.explain(w.project, errors.AccessRefused("x"))) is kind)
fresh = uuid.uuid4()
outbox.remember_host(fresh, "neon_anonymous")
check("... and before the first result, if the host was remembered",
      isinstance(outbox.explain(fresh, errors.AccessRefused("x")), outbox.ProjectClaimed))
password = unquote(urlsplit(w.url).password or "").encode()
check("no key is in the files", all(password not in p.read_bytes() and b"an old password" not in p.read_bytes()
                                    for p in home.rglob("*") if p.is_file()))

if os.name == "nt":
    print("SKIP the rest: no SIGKILL on Windows")
    sys.exit(1 if FAILS else 0)


# ---- processes -------------------------------------------------------------

def told_by(process: subprocess.Popen, into: list, problems: dict) -> threading.Thread:
    def read() -> None:
        for line in process.stdout:
            what, *rest = line.split(" ", 2)
            if what == "saved" and len(rest) == 1 and len(rest[0].strip()) == 36:
                into.append(uuid.UUID(rest[0].strip()))
            elif what == "problem":
                problems.setdefault(rest[0], rest[1].strip())
            elif what.strip() == "done":
                problems["done"] = ""
    reader = threading.Thread(target=read)
    reader.start()
    return reader


def tell(process: subprocess.Popen, line: str) -> None:
    process.stdin.write(line + "\n")
    process.stdin.flush()


# kill -9, at random moments, two processes with one file, through a proxy that
# also drops connections at random.
ROUNDS = int(os.environ.get("CODECALC_TEST_KILLS", "40"))
w, home = World(pooled=has_pooler()), new_home()
rough = Cutter(w.url, chance=0.003)
people = [w.member(f"m{i}") for i in range(2)]
said: list[uuid.UUID] = []
waited = arrived = unknown = 0
for n in range(ROUNDS):
    pair = []
    # `_settle`: the project has it and the file does not say so. `submit`: before the commit.
    die = ("", "_settle", "", "submit")[n % 4]
    for person in people:
        claim = w.claimed(person)
        pair.append(start(home, rough.url, w.project, person, claim.job_id, claim.claim_number, json.dumps(w.state), 0,
                          die=die))
    readers = [told_by(p, said, {}) for p in pair]
    enough = len(said) + random.randint(1, 30)
    until = time.monotonic() + 60
    while time.monotonic() < until and len(said) < enough and all(p.poll() is None for p in pair):
        time.sleep(0.001)
    for p in pair:
        time.sleep(random.uniform(0, 0.03))
        p.send_signal(signal.SIGKILL)
    for p, reader in zip(pair, readers, strict=True):
        p.wait(60)
        reader.join(60)
    # A commit that was on its way when its client died may still land.
    time.sleep(0.05)
    con = sqlite3.connect(file_of(home, w.project))
    with contextlib.closing(con):
        left = {uuid.UUID(row[0]) for row in con.execute("select attempt_id from results where state = 'waiting'")}
    there = {row[0] for row in w.held()}
    waited, arrived, unknown = waited + len(left - there), len(there), unknown + len(left & there)
sent = outbox.send(w.db, w.project)
check(f"{ROUNDS} rounds of kill -9: some were sent, some not, some without knowing, and the rest go up",
      waited and unknown and arrived > ROUNDS and not sent.problem and sent.waiting == 0 and not outbox.refused(w.project),
      (waited, arrived, sent))
print(f"     ({len(said)} results; {arrived} sent between kills; at a kill, {waited} were waiting and {unknown} were "
      f"in the project without this machine knowing; {rough.cuts} connections dropped)")
whole("kill -9", w, (file_of(home, w.project), said))

# The server goes away and comes back while two processes work.
w, home = World(), new_home()
data = query(w.url, "show data_directory")[0][0]
control = [*(("runuser", "-u", "postgres", "--") if os.geteuid() == 0 else ()),
           str(_project_db._find_bin() / "pg_ctl"), "-D", data]
people = [w.member(f"m{i}") for i in range(2)]
held = [w.claimed(p) for p in people]
said, problems = [], {}
pair = [start(home, w.url, w.project, p, c.job_id, c.claim_number, json.dumps(w.state), 0.05) for p, c in zip(people, held, strict=True)]
readers = [told_by(p, said, problems) for p in pair]
if os.environ.get("CODECALC_TEST_POSTGRES_URL"):
    print("SKIP stopping the server: it is not ours")
else:
    time.sleep(1)
    for how in ("immediate", "fast"):
        subprocess.run([*control, "-m", how, "stop"], check=True, capture_output=True, cwd="/")
        time.sleep(0.7)
        subprocess.run([*control, "-l", "/dev/null", "-w", "start"], check=True, stdout=subprocess.DEVNULL, cwd="/")
        time.sleep(0.7)
    check("while the server was stopped, sending said so", "Unavailable" in problems, problems)
for _ in range(5):
    query(w.url, "select pg_terminate_backend(pid) from pg_stat_activity where application_name = 'codecalc'")
    time.sleep(0.1)
for p in pair:
    tell(p, "stop")
for p, reader in zip(pair, readers, strict=True):
    p.wait(60)
    reader.join(60)
whole("server stopped, connections killed", w, (file_of(home, w.project), said))

# Three machines, and the project is claimed under them.
w = World(host="neon_anonymous")
old, new = "old pass/word", "new pass/word"
login = "claimed_" + uuid.uuid4().hex[:8]
_project_db.drop_later(login)
query(w.url, f"create role {login} superuser login password '{old}'")
machines = []
for i in range(3):
    machine = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-home-"))
    person = w.member(f"machine{i}")
    claim = w.claimed(person)
    process = start(machine, with_login(w.url, login, old), w.project, person, claim.job_id, claim.claim_number,
                    json.dumps(w.state), 0.05)
    ids: list[uuid.UUID] = []
    problems = {}
    machines.append((machine, process, ids, problems, told_by(process, ids, problems)))
until = time.monotonic() + 60
while time.monotonic() < until and not all(len(m[2]) >= 3 for m in machines) and all(m[1].poll() is None for m in machines):
    time.sleep(0.01)
if not all(len(m[2]) >= 3 for m in machines):
    for m in machines:
        m[1].kill()
        m[1].wait(60)
    check("three machines: each saved results before the project was claimed", False,
          [(len(m[2]), m[1].returncode, m[3]) for m in machines])
    print(f"\n=== {len(FAILS)} FAILURE(S) ===")
    sys.exit(1)
query(w.url, f"alter role {login} password '{new}'")
query(w.url, f"select pg_terminate_backend(pid) from pg_stat_activity where usename = '{login}'")
at_the_claim = [len(m[2]) for m in machines]
until = time.monotonic() + 30
while time.monotonic() < until and not all("ProjectClaimed" in m[3] and len(m[2]) > n + 2
                                           for m, n in zip(machines, at_the_claim, strict=True)):
    time.sleep(0.01)
check("three machines: each is told that the project was claimed, and goes on working", all(
    "this project was claimed, reconnect" in m[3].get("ProjectClaimed", "") and len(m[2]) > n + 2
    for m, n in zip(machines, at_the_claim, strict=True)), [(m[3], len(m[2])) for m in machines])
query(w.url, "update codecalc.projects set host = 'neon_claimed', expires_at = null")
stuck = [len([i for i in m[2] if i not in {row[0] for row in w.held()}]) for m in machines]
for m in machines:
    tell(m[1], "address " + with_login(w.url, login, new))
time.sleep(0.5)
for m in machines:
    tell(m[1], "stop")
for m in machines:
    m[1].wait(60)
    m[4].join(60)
check("... and after reconnecting, all three are back with nothing waiting", all(stuck) and all(
    "done" in m[3] for m in machines), (stuck, [m[3] for m in machines]))
whole("three machines", w, *((file_of(m[0], w.project), m[2]) for m in machines))
check("... and neither password is in their files", not any(
    secret in p.read_bytes() for m in machines for p in m[0].rglob("*") if p.is_file() for secret in (old.encode(), new.encode())))
query(w.url, f"drop role {login}")

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else f"\n=== NO FINISHED RESULT IS LOST ({COUNT[0]} checks) ===")
sys.exit(1 if FAILS else 0)
