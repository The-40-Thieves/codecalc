"""The project record: its rules hold in the database itself, and record.py
reads and writes it. Direct and, when PgBouncer is installed, pooled.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import hashlib
import pathlib
import re
import sys
import threading
import time
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _project_db import has_pooler, new_database, query, require_postgres

require_postgres()

from codecalc import values
from codecalc.project import errors, record
from codecalc.project.database import Address, Database, to_json
from codecalc.project.record import NewCase

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def raised(kind, work, *args, **kwargs) -> BaseException | None:
    try:
        work(*args, **kwargs)
    except kind as exc:
        return exc
    except Exception as exc:
        print(f"     (raised {type(exc).__name__}: {exc})")
    return None


COMMIT = "a" * 40
SOURCE = "def f(a):\n    return a\n"
RULE = values.FloatRule()
EMPTY = "sha256:" + hashlib.sha256(b"").hexdigest()
CASES = [NewCase([1], 1, "real"), NewCase([float("nan")], float("nan"), "edge"),
         NewCase(["\0é"], values.ErrorValue("type"), "generated"),
         NewCase([2**80, b"\xff"], {"k": [None, -0.0]}, "edge", held_back=True), NewCase([3], 4, "trap")]


class World:
    """One project with one unit, its cases, a job, and a way to judge it."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.db = Database(Address.parse(url))
        with self.db.transaction() as tx:
            self.project = record.create_project(tx, name="p", source_language="python3")
            self.member = record.join(tx, self.project, name="m", kind="machine", languages={"node": "22.3.0"})
            self.unit = self.put(tx)
            record._insert_cases(tx, self.unit, CASES)
            self.job = record.add_job(tx, self.unit, "node")
            self.attempt = uuid.uuid4()
            tx.execute("insert into codecalc.attempts (id, job_id, member_id, claim_number, try_number, outcome, route, code_hash) "
                       "values (%s, %s, %s, 1, 1, 'counted', 'direct', %s)", self.attempt, self.job, self.member,
                       record.source_hash("x"))

    def put(self, tx, **changed) -> uuid.UUID:
        given = {"name": "f", "params": ["int"], "returns": "int", "float_rule": RULE, "file_path": "a.py",
                 "git_commit": COMMIT, "source_hash": record.source_hash(SOURCE)}
        return record.put_unit(tx, self.project, **{**given, **changed})

    def judge(self, **changed) -> uuid.UUID:
        """Save a run that passes on what the record holds now, but for `changed`."""
        with self.db.transaction() as tx:
            on = record.case_set(tx, self.unit, scope="full")
            total = sum(c["origin"] != "trap" for c in on.cases)
            full = changed.get("scope", "full") == "full"
            run = {"id": uuid.uuid4(), "attempt_id": self.attempt, "member_id": self.member, "scope": "full",
                   "verdict": "passed", "system": "s", "language_version": "1", "codecalc_version": "0",
                   "source_hash": on.source_hash, "case_set_hash": on.case_set_hash,
                   "float_rule": to_json(on.float_rule), "rules_version": on.rules_version, "cases_total": total,
                   "built_on": tx.value("select codecalc.ports_below(%s, 'node')", self.unit) if full else None,
                   "cases_matched": changed.get("cases_total", total), "cases_mismatched": 0, "output_cut": False, "trap_caught": True, **changed}
            tx.execute(f"insert into codecalc.runs ({', '.join(run)}) values "  # noqa: S608
                       f"({', '.join('%s::jsonb' if k in ('float_rule', 'first_mismatch') else '%s' for k in run)})", *run.values())
            return run["id"]

    def match(self, run: uuid.UUID) -> None:
        with self.db.transaction() as tx:
            tx.execute("update codecalc.jobs set status = 'matched', matched_run_id = %s where id = %s", run, self.job)

    def status(self) -> tuple:
        return query(self.url, "select status, matched_run_id is null from codecalc.jobs")[0]


def units(label: str, url: str) -> None:
    w = World(url)
    with w.db.transaction() as tx:
        row = record.project(tx)
        check(f"{label}: a project has the design's defaults", (row["name"], row["tries_per_job"], row["cost_cap_usd"],
              row["host"], row["expires_at"], row["rules_version"]) == ("p", 5, None, "postgres", None,
              record.RULES_VERSION), f"-> {row}")
        for path, said in (("./src/a.py", "'src/a.py'"), ("src//a.py", "'src/a.py'"), ("src/./a.py", "'src/a.py'"), ("src/a.py/", "'src/a.py'"),
                           ("/src/a.py", "folder"), ("src/../a.py", "folder"), ("", "folder"), (".", "folder")):
            exc = raised(ValueError, record.put_unit, tx, w.project, name="spelled", params=[], returns="int", float_rule=RULE,
                         file_path=path, git_commit="a" * 40, source_hash="sha256:" + "0" * 64)
            check(f"{label}: a unit has one spelling of its path, and not {path!r}", exc is not None and said in str(exc), f"-> {exc}")
        check(f"{label}: ... and none of them was written", tx.value("select count(*) from codecalc.units where name = 'spelled'") == 0)
        check(f"{label}: an unknown project is NotFound",
              raised(errors.NotFound, record.project, tx, uuid.uuid4()) is not None)
        member = tx.row("select * from codecalc.members")
        check(f"{label}: a member says what it runs on", member["languages"] == {"node": "22.3.0"}
              and member["system"] and member["codecalc_version"] and member["access"] == "owner")
        again = record.join(tx, w.project, name="m", kind="machine", languages={})
        check(f"{label}: joining again under the same name is the same member", again == w.member
              and tx.value("select languages from codecalc.members") == {})
        tx.execute("update codecalc.members set last_seen_at = '2000-01-01Z'")
        record.seen(tx, w.member)
        check(f"{label}: seen() uses the database's time",
              tx.value("select last_seen_at from codecalc.members") == tx.now())
        check(f"{label}: seen() of nobody is NotFound", raised(errors.NotFound, record.seen, tx, uuid.uuid4()) is not None)

        base = w.put(tx, name="base", position=0)
        check(f"{label}: putting a unit again is the same unit", w.put(tx, depends_on=[base], position=1) == w.unit)
        needs = "select depends_on from codecalc.unit_dependencies where unit_id = %s"
        check(f"{label}: ...and depends_on replaces the list", [r["depends_on"] for r in tx.rows(needs, w.unit)] == [base]
              and w.put(tx) == w.unit and tx.rows(needs, w.unit) == [])
        check(f"{label}: a dependency has to be in the project",
              raised(errors.NotFound, w.put, tx, depends_on=[uuid.uuid4()]) is not None)
        tx.execute("update codecalc.units set not_recordable_reason = 'time', unexercised = '[[1, 2]]'")
        w.put(tx)
        row = tx.row("select not_recordable_reason as n, unexercised as u from codecalc.units where id = %s", w.unit)
        w.put(tx, source_hash=record.source_hash("other"))
        new = tx.row("select not_recordable_reason as n, unexercised as u from codecalc.units where id = %s", w.unit)
        check(f"{label}: what was measured on the old source is forgotten with it",
              row == {"n": "time", "u": [[1, 2]]} and new == {"n": None, "u": None}, f"-> {row} {new}")
        check(f"{label}: a job is made once per language", record.add_job(tx, w.unit, "node") == w.job
              and record.add_job(tx, w.unit, "go") != w.job)
        check(f"{label}: a job for no unit is NotFound",
              raised(errors.NotFound, record.add_job, tx, uuid.uuid4(), "go") is not None)
    # A caller that catches the error and commits all the same.
    with w.db.transaction() as tx:
        was = tx.row("select * from codecalc.units where id = %s", w.unit)
        calls = tx.rows("select depends_on from codecalc.unit_dependencies where unit_id = %s", w.unit)
        said = [raised(errors.NotFound, w.put, tx, depends_on=[uuid.uuid4()], **new) is not None
                for new in ({"source_hash": record.source_hash("other")}, {"name": "never"})]
    with w.db.transaction() as tx:
        check(f"{label}: ...and then nothing of the unit was written", said == [True, True]
              and tx.row("select * from codecalc.units where id = %s", w.unit) == was
              and tx.rows("select depends_on from codecalc.unit_dependencies where unit_id = %s", w.unit) == calls
              and tx.value("select count(*) from codecalc.units where name = 'never'") == 0)
        end = tx.now() + dt.timedelta(hours=72)
        second = record.create_project(tx, name="anonymous", source_language="python3", tries_per_job=3,
                                       cost_cap_usd=decimal.Decimal("9.50"), host="neon_anonymous", expires_at=end)
        row = record.project(tx, second)
        check(f"{label}: a project keeps what it was given", (row["tries_per_job"], row["cost_cap_usd"], row["expires_at"])
              == (3, decimal.Decimal("9.50"), end))
        check(f"{label}: with two projects, one has to be named", raised(errors.NotFound, record.project, tx) is not None)
        size, other = record.size(tx, w.project), record.size(tx, second)
        check(f"{label}: size() counts this project's rows only", size.tables["cases"] > 100 and size.tables["runs"] == 0
              and other.tables["cases"] == 0 and other.tables["projects"] > 0, f"-> {size}")
        tables = {row["relname"] for row in tx.rows(
            "select relname from pg_class where relnamespace = 'codecalc'::regnamespace and relkind in ('r', 'p')")}
        # These two belong to the whole database, whatever projects it holds.
        check(f"{label}: ...of every table there is", tables - size.tables.keys() == {"schema_migrations", "case_set_key"}
              and size.tables.keys() <= tables and size.tables.get("shown_inputs", 0) > 0 and size.tables.get("held_inputs", 0) > 0
              and other.tables.get("shown_inputs") == 0, tables ^ size.tables.keys())
        check(f"{label}: ...the whole database, and the limit of an anonymous one", size.database_bytes > 5_000_000
              and size.limit_bytes is None and other.limit_bytes == 100_000_000)


def recorded(label: str, url: str) -> None:
    w = World(url)
    with w.db.transaction() as tx:
        judged = record.case_set(tx, w.unit, scope="full")
        full, visible = judged.cases, record.case_set(tx, w.unit, scope="visible").cases
        back = {(c["input"], c["expected"], c["origin"], c["hidden"]) for c in full}
        check(f"{label}: cases come back exactly as they were encoded", back == {
            (values.encode(c.args), values.encode(c.expected), c.origin, c.held_back or c.origin == "trap") for c in CASES}, f"-> {back}")
        check(f"{label}: an agent sees neither the held-back case nor the trap", len(full) == 5 and len(visible) == 3
              and not any(c["hidden"] for c in visible) and sum(c["hidden"] for c in full) == 2)
        check(f"{label}: the order is fixed", full == record.case_set(tx, w.unit, scope="full").cases
              and [c["hash"] for c in full] == sorted(c["hash"] for c in full))
        want = "sha256:" + hashlib.sha256("\n".join(c["hash"] for c in full).encode()).hexdigest()
        have = "select case_set_hash from codecalc.units where id = %s"
        check(f"{label}: the case-set hash is the hash of the sorted case hashes", tx.value(have, w.unit) == want)
        unit = tx.row("select * from codecalc.units where id = %s", w.unit)
        check(f"{label}: what a run has to state comes with the cases",
              (judged.case_set_hash, judged.source_hash, judged.float_rule, judged.rules_version)
              == (want, unit["source_hash"], unit["float_rule"], record.RULES_VERSION)
              and record.case_set(tx, w.unit, scope="visible").case_set_hash == want, f"-> {judged!r:.300}")
        empty = record.case_set(tx, w.put(tx, name="no cases"), scope="full")
        check(f"{label}: a unit without cases has an empty set", empty.cases == [] and empty.case_set_hash == EMPTY)
        check(f"{label}: no such unit is NotFound",
              raised(errors.NotFound, record.case_set, tx, uuid.uuid4(), scope="full") is not None)
        check(f"{label}: adding the same cases again adds none", record._insert_cases(tx, w.unit, CASES) == 0
              and tx.value(have, w.unit) == want)
        before = {c["hash"]: c["id"] for c in full}
        [shown] = [c["hash"] for c in full if c["input"] == values.encode([1])]
        [trap] = [c["hash"] for c in full if c["origin"] == "trap"]
        check(f"{label}: a case moves between visible and hidden, with its id",
              record._move_cases(tx, w.unit, [shown], hidden=True) == 1
              and len(record.case_set(tx, w.unit, scope="visible").cases) == 2
              and {c["id"] for c in record.case_set(tx, w.unit, scope="full").cases} == set(before.values())
              and tx.value(have, w.unit) != want)
        [away] = [c["hash"] for c in record.case_set(tx, w.unit, scope="full").cases if c["id"] == before[shown]]
        check(f"{label}: ...and back, and then it is the same set again",
              record._move_cases(tx, w.unit, [away], hidden=False) == 1 and tx.value(have, w.unit) == want)
        # The record refuses a case that is on both sides, so the twin is put there past that rule.
        text = values.encode([1]), values.encode(1), "real"
        tx.execute("alter table codecalc.hidden_cases disable trigger hidden_cases_added")
        tx.execute("insert into codecalc.hidden_cases (unit_id, input, expected, origin, hash) values (%s, %s, %s, %s, %s)",
                   w.unit, *text, record.case_hash(*text, True))
        tx.execute("alter table codecalc.hidden_cases enable trigger hidden_cases_added")
        record._move_cases(tx, w.unit, [shown], hidden=True)
        left = [(c["hash"], c["hidden"]) for c in record.case_set(tx, w.unit, scope="full").cases if c["input"] == text[0]
                and c["origin"] == "real"]
        check(f"{label}: moving a case whose twin is there already leaves exactly one", left == [(record.case_hash(*text, True), True)]
              and record._move_cases(tx, w.unit, [left[0][0]], hidden=False) == 1 and tx.value(have, w.unit) == want, left)
        check(f"{label}: a trap is never shown", record._move_cases(tx, w.unit, [trap], hidden=False) == 0
              and tx.value(have, w.unit) == want)
        few = [c["hash"] for c in full if c["origin"] == "edge"]
        check(f"{label}: the cases besides some, in both tables, are counted and deleted",
              record.cases_besides(tx, w.unit, few) == 3 and record._delete_cases_besides(tx, w.unit, few) == 3
              and record.cases_besides(tx, w.unit, few) == 0 and record._insert_cases(tx, w.unit, CASES) == 3
              and tx.value(have, w.unit) == want)
        check(f"{label}: no cases is no work", record._insert_cases(tx, w.unit, []) == 0)
        check(f"{label}: cases for no unit is NotFound",
              raised(errors.NotFound, record._insert_cases, tx, uuid.uuid4(), CASES) is not None)
        check(f"{label}: a value the format does not have is refused before anything is sent",
              raised(TypeError, record._insert_cases, tx, w.unit, [NewCase([{1, 2}], 1, "real")]) is not None
              and tx.value("select 1") == 1)
    for table in ("cases", "hidden_cases"):
        edit = f"update codecalc.{table} set expected = 'x'"  # noqa: S608
        exc = raised(errors.ConstraintBroken, w.db.run, lambda tx, edit=edit: tx.execute(edit))
        check(f"{label}: a recorded case cannot be edited, in {table}", exc is not None and "never edited" in str(exc),
              f"-> {exc!r}")
    for name, case in {"a visible case cannot be hidden as well": dataclasses.replace(CASES[0], held_back=True),
                       "...nor under another origin": dataclasses.replace(CASES[0], held_back=True, origin="edge"),
                       "a hidden case cannot be visible as well": dataclasses.replace(CASES[3], held_back=False)}.items():
        exc = raised(errors.ConstraintBroken, w.db.run, lambda tx, case=case: record._insert_cases(tx, w.unit, [case]))
        check(f"{label}: {name}", exc is not None and "both visible and hidden" in str(exc), f"-> {exc!r}")

    # Exact text, with more digits than Python will print or a float can hold.
    digits = 10**4299
    with w.db.transaction() as tx:
        other = w.put(tx, name="long")
        record._insert_cases(tx, other, [NewCase([digits, "1.00000000000000000001"], digits, "real")])
        [case] = record.case_set(tx, other, scope="full").cases
        check(f"{label}: a long integer and a fine decimal come back exactly", case["expected"] == values.encode(digits)
              and '"1.00000000000000000001"' in case["input"])
        check(f"{label}: ...and one past Python's limit is refused before anything is sent", raised(
            ValueError, record._insert_cases, tx, other, [NewCase([10**4400], 1, "real")]) is not None
            and tx.value("select 1") == 1)

    # A writer that never stops, and a reader that must never see the cases of
    # one moment with the hash of another.
    with w.db.transaction() as tx:
        busy = w.put(tx, name="busy")
    stop, torn, reads = threading.Event(), [], 0

    def write() -> None:
        n = 0
        while not stop.is_set():
            n += 1
            w.db.run(lambda tx, n=n: record._insert_cases(tx, busy, [NewCase([n], n, "real")]))
    writer = threading.Thread(target=write)
    writer.start()
    end = time.monotonic() + 2
    while time.monotonic() < end:
        seen = w.db.run(lambda tx: record.case_set(tx, busy, scope="full"))
        reads += 1
        if seen.case_set_hash != "sha256:" + hashlib.sha256("\n".join(c["hash"] for c in seen.cases).encode()).hexdigest():
            torn.append(len(seen.cases))
    stop.set()
    writer.join(60)
    check(f"{label}: cases and hash are of one moment, while another machine adds cases", not torn and reads > 20
          and len(seen.cases) > 5, f"-> {reads} reads, {len(seen.cases)} cases, {len(torn)} torn")
    query(url, "delete from codecalc.units where name <> 'f'")

    # Two machines add cases to one unit at the same moment, one of them hidden.
    # The second must not compute the hash without the first one's cases.
    for n in range(5):
        with w.db.transaction() as tx:
            record._insert_cases(tx, w.unit, [NewCase([f"one {n}"], n, "real")])
            t = threading.Thread(target=w.db.run, args=(
                lambda tx, n=n: record._insert_cases(tx, w.unit, [NewCase([f"two {n}"], n, "real", held_back=True)]),))
            t.start()
            time.sleep(0.15)
        t.join(20)
    # ...and the same case as visible and as hidden, at the same moment.
    late: list = []
    with w.db.transaction() as tx:
        record._insert_cases(tx, w.unit, [NewCase(["both"], 1, "real")])
        t = threading.Thread(target=lambda: late.append(raised(errors.ConstraintBroken, w.db.run, lambda tx:
            record._insert_cases(tx, w.unit, [NewCase(["both"], 1, "real", held_back=True)]))))
        t.start()
        time.sleep(0.15)
    t.join(20)
    check(f"{label}: ...the same case from two machines, visible and hidden, is refused", late and late[0] is not None)
    hashes = sorted(r[0] for table in ("cases", "hidden_cases") for r in query(
        url, f"select hash from codecalc.{table}"))  # noqa: S608
    check(f"{label}: cases added by two machines at once are both in the hash", len(hashes) == 16
          and query(url, "select case_set_hash from codecalc.units") ==
          [("sha256:" + hashlib.sha256("\n".join(hashes).encode()).hexdigest(),)], f"-> {len(hashes)} cases")


def hidden(label: str, url: str) -> None:
    """Nothing that a guest could be given names a hidden case."""
    w = World(url)
    run = w.judge(verdict="failed", cases_mismatched=1, cases_matched=3)
    secret = query(url, "select id::text, hash, input, expected from codecalc.hidden_cases")
    tables = [r[0] for r in query(url, "select relname::text from pg_class where relkind in ('r', 'v', 'm') and "
                                       "relnamespace = 'codecalc'::regnamespace and relname not in "
                                       "('hidden_cases', 'full_run_mismatches')")]
    found = []
    for table in tables:
        stored = "\n".join(r[0] for r in query(url, f"select t::text from codecalc.{table} t"))  # noqa: S608
        found += [(table, text) for ident, digest, given, _ in secret
                  for text in (ident, digest, *([given] if given != values.encode([3]) else [])) if text in stored]
    check(f"{label}: no other table holds a hidden case's id, hash or input", len(tables) >= 10 and not found, f"-> {found}")
    ident, digest, given, answer = next(r for r in secret if r[2] != values.encode([3]))
    for name, text in {"id": ident, "hash": digest, "input": given, "answer": answer}.items():
        words = f"it failed on {text}, sadly"
        for where, work in {
                "a full run": lambda words=words: w.judge(system=words),
                "a visible run": lambda words=words: w.judge(scope="visible", trap_caught=None, system=words),
                "a full run's version": lambda words=words: w.judge(language_version=words),
                "an attempt": lambda words=words: w.db.run(lambda tx: tx.execute(
                    "update codecalc.attempts set model = %s", words)),
                "a job's reason": lambda words=words: w.db.run(lambda tx: tx.execute(
                    "update codecalc.jobs set status = 'needs_person', needs_person_reason = %s", words))}.items():
            exc = raised(errors.ConstraintBroken, work)
            check(f"{label}: {where} cannot hold a hidden case's {name}", exc is not None and text not in str(exc), f"-> {exc!r}")
    for name, text in {"id": ident, "hash": digest, "input": given}.items():
        exc = raised(errors.ConstraintBroken, w.judge, scope="visible", trap_caught=None, verdict="failed",
                     first_mismatch=to_json({"input": "x", "got": [f"it was {text}"]}))
        check(f"{label}: nor can what a visible run got wrong hold its {name}", exc is not None and text not in str(exc),
              f"-> {exc!r}")
    exc = raised(errors.ConstraintBroken, w.judge, verdict="failed", first_mismatch=to_json({"input": "x"}))
    check(f"{label}: a full run keeps no first_mismatch of its own", exc is not None
          and exc.constraint == "runs_full_keeps_no_detail", f"-> {exc!r}")
    detail = {"input": given, "got": None}
    for _ in range(2):
        w.db.run(lambda tx: record.put_full_mismatch(tx, run, detail))
    check(f"{label}: ...it goes into a table of its own", w.db.run(lambda tx: tx.rows(
        "select run_id, first_mismatch from codecalc.full_run_mismatches")) == [{"run_id": run, "first_mismatch": detail}])
    w.db.run(lambda tx: tx.execute("update codecalc.jobs set status = 'needs_person', needs_person_reason = 'out of tries'"))
    check(f"{label}: an ordinary reason is fine", w.status()[0] == "needs_person")

    # What THE-2149 grants, as far as it matters here: everything but the two.
    guest = "codecalc_test_guest_" + uuid.uuid4().hex[:8]
    query(url, f"create role {guest}")
    # A later migration may hide more from a login that is no member, and its
    # policies call functions. Only the one that looks for a hidden case is
    # withheld here, to show that no write of a guest ever gets to it.
    query(url, "revoke execute on all functions in schema codecalc from public")
    query(url, f"grant execute on all functions in schema codecalc to {guest}")
    query(url, f"revoke execute on function codecalc.refuse_hidden(uuid, text) from {guest}")
    first_only = query(url, "select count(*) from codecalc.schema_migrations") == [(1,)]
    query(url, f"grant usage on schema codecalc to {guest}")
    query(url, f"grant select on codecalc.cases to {guest}")
    query(url, f"grant select (id, name, source_hash) on codecalc.units to {guest}")
    query(url, f"grant select, update (needs_person_reason) on codecalc.jobs to {guest}")
    query(url, f"grant select on codecalc.schema_migrations to {guest}")
    query(url, "create policy all_cases on codecalc.cases for select using (true)")
    query(url, "analyze")
    for name, sql in {"the hidden cases": "select 1 from codecalc.hidden_cases",
                      "...their number": "select count(*) from codecalc.hidden_cases",
                      "what a full run got wrong": "select 1 from codecalc.full_run_mismatches",
                      "...a plan for them": "explain select 1 from codecalc.hidden_cases where hash = 'x'",
                      "the stored hash that covers them": "select case_set_hash from codecalc.units",
                      "...a plan for it": "explain select 1 from codecalc.units where case_set_hash = 'x'"}.items():
        def look(tx, sql=sql):
            tx.execute(f"set local role {guest}")
            return tx.execute(sql)
        check(f"{label}: without a grant, a login cannot read {name}", raised(errors.NotAllowed, w.db.run, look) is not None)

    def guess(tx, text):
        tx.execute(f"set local role {guest}")
        return tx.execute("update codecalc.jobs set needs_person_reason = %s", text)
    right, wrong = (w.db.run(lambda tx, text=text: guess(tx, text)) for text in (digest, "sha256:" + "0" * 64))
    check(f"{label}: a guess that is right and one that is wrong get the same answer",
          right == wrong and (right == 1 or not first_only), f"-> {right} {wrong}")

    def statistics(tx):
        tx.execute(f"set local role {guest}")
        return tx.rows("select tablename::text as t, attname::text as a from pg_stats where schemaname = 'codecalc'")
    seen = {(r["t"], r["a"]) for r in w.db.run(statistics)}
    check(f"{label}: ...nor the statistics about them", not any(t in ("hidden_cases", "full_run_mismatches") or a == "case_set_hash" for t, a in seen),
          f"-> {sorted(seen)}")
    query(url, "drop policy all_cases on codecalc.cases")
    query(url, f"drop owned by {guest}")
    query(url, f"drop role {guest}")


def matched(label: str, url: str) -> None:
    w = World(url)
    other = "sha256:" + "9" * 64
    for name, changed in {"only the visible cases": {"scope": "visible", "trap_caught": None},
                          "a failed run": {"verdict": "failed"}, "another source": {"source_hash": other},
                          "another case set": {"case_set_hash": other}, "another float rule": {"float_rule": '{"ulps": 4}'},
                          "another rules version": {"rules_version": 99},
                          "a run of one of the four cases": {"cases_total": 1},
                          "a run that counted the trap": {"cases_total": 5}}.items():
        check(f"{label}: {name} cannot mark a job as matched",
              raised(errors.NotCurrent, w.match, w.judge(**changed)) is not None and w.status() == ("open", True))
    exc = raised(errors.NotCurrent, w.match, w.judge(cases_total=1))
    check(f"{label}: ...and the error gives no number away", exc is not None and not re.search(r"\d", str(exc)), f"-> {exc}")
    w.db.run(lambda tx: tx.execute("delete from codecalc.hidden_cases where origin = 'trap'"))
    check(f"{label}: nor can any run when there is no trap", raised(errors.NotCurrent, w.match, w.judge()) is not None)
    w.db.run(lambda tx: record._delete_cases_besides(tx, w.unit, []))
    check(f"{label}: nor one of a unit without cases",
          raised(errors.NotCurrent, w.match, w.judge(cases_total=1)) is not None and w.status() == ("open", True))
    w.db.run(lambda tx: record._insert_cases(tx, w.unit, CASES))
    check(f"{label}: nor can a run that is not there", raised(errors.NotCurrent, w.match, uuid.uuid4()) is not None)
    for name, changed in {"with the trap missed": {"trap_caught": False}, "without a trap": {"trap_caught": None},
                          "with a case missing": {"cases_total": 4, "cases_matched": 3}, "with no case": {"cases_total": 0, "cases_matched": 0},
                          "with output cut": {"output_cut": True}}.items():
        check(f"{label}: a full pass {name} cannot be saved",
              raised(errors.ConstraintBroken, w.judge, **changed) is not None)

    def again() -> None:
        """Its cases are recorded from whatever its source is now."""
        w.db.run(lambda tx: record._insert_cases(tx, w.unit, []))

    def change(work) -> None:
        again()
        w.match(w.judge())
        assert w.status() == ("matched", False)
        w.db.run(work)

    rules = record.RULES_VERSION
    try:
        for name, stale, work in (
                ("nothing new", False, lambda tx: w.put(tx)),
                ("another position", False, lambda tx: w.put(tx, position=7)),
                ("a changed source", True, lambda tx: w.put(tx, source_hash=record.source_hash("new"))),
                ("a changed float rule", True, lambda tx: w.put(tx, float_rule=values.FloatRule(2),
                                                                source_hash=record.source_hash("new"))),
                ("a new case", True, lambda tx: record._insert_cases(tx, w.unit, [NewCase([9], 9, "real")])),
                ("a deleted case", True, lambda tx: tx.execute("delete from codecalc.cases where origin = 'generated'"))):
            change(work)
            check(f"{label}: {name} {'makes a matched job stale' if stale else 'leaves it matched'}",
                  w.status() == (("stale", True) if stale else ("matched", False)), f"-> {w.status()}")
        w.db.run(lambda tx: w.put(tx, source_hash=record.source_hash("newer")))
        now = w.db.run(lambda tx: record.case_set(tx, w.unit, scope="full"))
        check(f"{label}: cases of an older source are handed to a judge as that", now.source_hash != record.source_hash("newer")
              and raised(errors.NotCurrent, w.match, w.judge(source_hash=record.source_hash("newer"))) is not None, now.source_hash)
        again()
        w.match(w.judge())
        check(f"{label}: the same rules change nothing", w.db.run(lambda tx: record.adopt_rules(tx, w.project)) is False
              and w.status() == ("matched", False))
        record.RULES_VERSION = rules + 1
        check(f"{label}: a new rules version makes matched jobs stale",
              w.db.run(lambda tx: record.adopt_rules(tx, w.project)) is True and w.status() == ("stale", True))
        record.RULES_VERSION = rules
        exc = raised(errors.SchemaTooNew, w.db.run, lambda tx: record.adopt_rules(tx, w.project))
        check(f"{label}: an older codecalc may not judge under newer rules", exc is not None
              and "Update codecalc" in str(exc), f"-> {exc}")
    finally:
        record.RULES_VERSION = rules

    w.match(run := w.judge())
    for name, sql in {"its verdict": "verdict = 'failed'", "its counts": "cases_mismatched = 0, cases_total = 9",
                      "its attempt": f"attempt_id = '{w.attempt}', system = 'x'"}.items():
        edited = f"update codecalc.runs set {sql} where id = %s"  # noqa: S608
        check(f"{label}: a saved run cannot be edited: {name}", raised(errors.ConstraintBroken, w.db.run,
              lambda tx, edited=edited: tx.execute(edited, run)) is not None
              and w.status() == ("matched", False))
    query(url, "delete from codecalc.members")
    check(f"{label}: ...though it outlives the machine that made it", w.status() == ("matched", False)
          and query(url, f"select member_id, verdict from codecalc.runs where id = '{run}'") == [(None, "passed")])  # noqa: S608
    w.member = None

    # The source changes while a run that judged the old one is being accepted.
    run = w.judge()
    with w.db.transaction() as tx:
        w.put(tx, source_hash=record.source_hash("while judging"))
        late: list = []
        t = threading.Thread(target=lambda: late.append(raised(errors.NotCurrent, w.match, run)))
        t.start()
        time.sleep(0.3)
    t.join(20)
    check(f"{label}: a change that is being written at that moment is not missed",
          late and late[0] is not None and w.status()[0] == "stale", f"-> {late} {w.status()}")
    again()

    for name, sql in {"claimed without a lease": "update codecalc.jobs set status = 'claimed'",
                      "a lease without a claim": "update codecalc.jobs set lease_until = now()",
                      "fewer than no empty claims": "update codecalc.jobs set empty_claims = -1",
                      "an unknown status": "update codecalc.jobs set status = 'done'",
                      "an anonymous project that never ends": "update codecalc.projects set host = 'neon_anonymous'",
                      "a cap of nothing": "update codecalc.projects set cost_cap_usd = 0"}.items():
        check(f"{label}: refused: {name}",
              raised(errors.ConstraintBroken, w.db.run, lambda tx, sql=sql: tx.execute(sql)) is not None)
    with w.db.transaction() as tx:
        elsewhere = record.create_project(tx, name="another", source_language="python3")
    exc = raised(errors.ConstraintBroken, w.db.run, lambda tx: tx.execute(
        "insert into codecalc.jobs (project_id, unit_id, language) values (%s, %s, 'elixir')", elsewhere, w.unit))
    check(f"{label}: a job cannot name another project than its unit", exc is not None
          and exc.constraint == "jobs_unit_in_project", f"-> {exc!r}")
    w.match(w.judge())
    w.db.run(lambda tx: tx.execute("delete from codecalc.projects"))
    left = query(url, "select (select count(*) from codecalc.units) + (select count(*) from codecalc.cases) + "
                      "(select count(*) from codecalc.hidden_cases) + (select count(*) from codecalc.jobs) + (select count(*) from codecalc.runs)")
    check(f"{label}: deleting a project leaves nothing of it", left == [(0,)], f"-> {left}")


check("source_hash does not depend on line endings", record.source_hash("a\r\nb\r") == record.source_hash("a\nb\n")
      == "sha256:" + hashlib.sha256(b"a\nb\n").hexdigest())
check("...but on everything else", record.source_hash("a ") != record.source_hash("a"))
HALVES = [("direct", False), *([("pooled", True)] if has_pooler() else [])]
for label, pooled in HALVES:
    for part in (units, recorded, hidden, matched):
        print(f"\n── {label}: {part.__name__} " + "─" * 30)
        part(label, new_database(pooled=pooled))
if len(HALVES) == 1:
    print("SKIP the pooled half: pgbouncer is not installed")

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== THE RECORD KEEPS ITS OWN RULES ===")
sys.exit(1 if FAILS else 0)
