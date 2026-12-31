"""Reading and writing the project record: the parts every other module needs.

Every function takes the open transaction first and never commits, so a caller
can put several in one. Rows come back as `Row` dictionaries whose keys are the
column names in migrations/m0001_project_record.py.

LOCK ORDER, to avoid deadlocks: projects, units, jobs, then the rest.
"""

from __future__ import annotations

import hashlib
import json
import platform
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any, Literal
from uuid import UUID, uuid4

from codecalc import __version__
from codecalc.values import FloatRule, encode

from .database import Row, Tx, to_json
from .errors import NotFound, SchemaTooNew

#: Raise this when values.same or the judge starts to answer differently for
#: the same outputs. Every matched job of a project goes stale when it adopts it.
RULES_VERSION = 1

#: What an unclaimed Neon project may hold, in bytes.
ANONYMOUS_LIMIT_BYTES = 100 * 1000 * 1000

Origin = Literal["real", "generated", "edge", "trap"]


@dataclass(frozen=True)
class NewCase:
    """A case to record. `args` and `expected` are Python values that
    codecalc/values.py can encode; an error is a values.ErrorValue.

    A held-back case and every trap are hidden: they go into hidden_cases, which
    a guest's key cannot read."""

    args: list[Any]
    expected: Any
    origin: Origin
    held_back: bool = False


@dataclass(frozen=True)
class CaseSet:
    #: id, input, expected, origin, hash and hidden, in a fixed order. `hidden` is
    #: true for held-back cases and traps: nothing about them goes to an agent.
    cases: list[Row]
    #: These four go into the run under the same names.
    case_set_hash: str
    source_hash: str
    float_rule: dict[str, Any]
    rules_version: int


@dataclass(frozen=True)
class ProjectSize:
    #: Table name to bytes of this project's rows, without indexes.
    tables: dict[str, int]
    #: The whole database, indexes and other projects included. This is what a
    #: host's limit counts.
    database_bytes: int
    #: ANONYMOUS_LIMIT_BYTES for an anonymous project, else None.
    limit_bytes: int | None


def _sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def source_hash(text: str) -> str:
    """`sha256:...` of source text, with line endings made the same first."""
    return _sha256(text.replace("\r\n", "\n").replace("\r", "\n"))


def case_hash(input_text: str, expected_text: str, origin: Origin, held_back: bool) -> str:
    return _sha256(json.dumps([input_text, expected_text, origin, held_back]))


def create_project(tx: Tx, *, name: str, source_language: str, tries_per_job: int = 5,
                   cost_cap_usd: Decimal | None = None,
                   host: Literal["postgres", "neon_anonymous", "neon_claimed"] = "postgres",
                   expires_at: datetime | None = None) -> UUID:
    return tx.value("insert into codecalc.projects (name, source_language, rules_version, tries_per_job, "
                    "cost_cap_usd, host, expires_at) values (%s, %s, %s, %s, %s, %s, %s) returning id",
                    name, source_language, RULES_VERSION, tries_per_job, cost_cap_usd, host, expires_at)


def project(tx: Tx, project_id: UUID | None = None) -> Row:
    """That project; with None, the only one in the database. NotFound if there
    is none, or if there are several and none was named."""
    if project_id is not None:
        found = tx.row("select * from codecalc.projects where id = %s", project_id)
        if found is None:
            raise NotFound(f"there is no project {project_id} in this database")
        return found
    rows = tx.rows("select * from codecalc.projects order by created_at limit 2")
    if len(rows) != 1:
        raise NotFound("this database holds several projects; name one" if rows else "this database holds no project")
    return rows[0]


def adopt_rules(tx: Tx, project_id: UUID) -> bool:
    """Move the project to this codecalc's RULES_VERSION. True if it changed,
    which made matched jobs stale. Through OwnerDatabase.run, as put_unit. SchemaTooNew if the project is already on a
    newer one: this codecalc must not judge for it."""
    have = tx.value("select rules_version from codecalc.projects where id = %s for no key update", project_id)
    if have is None:
        raise NotFound(f"there is no project {project_id} in this database")
    if have > RULES_VERSION:
        raise SchemaTooNew(f"this project compares results by newer rules ({have}) than codecalc {__version__} has "
                           f"({RULES_VERSION}). Update codecalc on this machine")
    if have == RULES_VERSION:
        return False
    tx.execute("update codecalc.projects set rules_version = %s where id = %s", RULES_VERSION, project_id)
    return True


def join(tx: Tx, project_id: UUID, *, name: str, kind: Literal["machine", "agent"],
         languages: dict[str, str], access: Literal["owner", "guest"] = "owner", quietly: bool = False) -> UUID:
    """Add a member, or refresh the one with this name. System and codecalc
    version are filled in here. `quietly` leaves last_seen_at of one that is
    there as it was: every member can read it."""
    uname = platform.uname()
    return tx.value(
        "insert into codecalc.members as m (project_id, name, kind, access, system, codecalc_version, languages) "
        "values (%s, %s, %s, %s, %s, %s, %s::jsonb) on conflict on constraint members_name_unique do update set "
        "kind = excluded.kind, access = excluded.access, db_role = excluded.db_role, system = excluded.system, "
        "codecalc_version = excluded.codecalc_version, languages = excluded.languages, "
        "last_seen_at = case when %s then m.last_seen_at else now() end "
        "returning id", project_id, name, kind, access, f"{uname.system} {uname.machine}", __version__,
        to_json(languages), quietly)


def seen(tx: Tx, member_id: UUID) -> None:
    """Set last_seen_at to the database's time. NotFound if it is gone."""
    if not tx.execute("update codecalc.members set last_seen_at = now() where id = %s", member_id):
        raise NotFound("this machine is no longer a member of the project; join again")


def tidy_path(path: str) -> str:
    """The one spelling of a path that `put_unit` takes: ./a//b.py is a/b.py."""
    return str(PurePosixPath(path)) if path else path


def put_unit(tx: Tx, project_id: UUID, *, name: str, params: Iterable[str], returns: str,
             float_rule: FloatRule, file_path: str, git_commit: str, source_hash: str, position: int = 0,
             depends_on: Iterable[UUID] = ()) -> UUID:
    """Add a unit, or update the one at this path and name. A changed
    `source_hash` or `float_rule` makes its matched jobs stale. `depends_on`
    replaces the list. For an owner, through OwnerDatabase.run: it writes to the
    unit's jobs, and a guest may hold one of them locked. A changed source also clears not_recordable_reason and
    unexercised, which were measured on the old one. Its cases stay, but nothing
    of the unit is handed out or matched until they are recorded again.

    The path is part of what a unit is known by, so there is one spelling for each:
    ValueError for any that is not `tidy_path`, or not a path from the repository's folder on."""
    if file_path in ("", ".") or file_path.startswith("/") or ".." in PurePosixPath(file_path).parts:
        raise ValueError(f"file_path has to lead from the repository's folder to a file, without ..: not {file_path!r:.200}")
    if file_path != (tidy := tidy_path(file_path)):
        raise ValueError(f"file_path has to be written {tidy!r:.200}, not {file_path!r:.200}")
    wanted = list(dict.fromkeys(depends_on))
    # The project first, as in claims._lock: one match or change of calls at a time.
    tx.execute("select 1 from codecalc.projects where id = %s for no key update", project_id)
    if wanted:
        # Before the unit's own jobs, which a changed source locks: whatever ends
        # the match of a called job locks from there upwards, too.
        tx.execute("select 1 from codecalc.jobs where unit_id = any(%s::uuid[]) order by id for share", wanted)
        # Before anything is written: the caller may catch this and commit.
        if tx.value("select count(*) from codecalc.units where project_id = %s and id = any(%s::uuid[])",
                    project_id, wanted) != len(wanted):
            raise NotFound(f"{name} depends on a unit that this project does not have")
    unit_id = tx.value(
        "insert into codecalc.units as u (project_id, name, params, returns, float_rule, file_path, git_commit, "
        "source_hash, position) values (%s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s, %s) "
        "on conflict on constraint units_place_unique do update set params = excluded.params, "
        "returns = excluded.returns, float_rule = excluded.float_rule, git_commit = excluded.git_commit, "
        "source_hash = excluded.source_hash, position = excluded.position, updated_at = now(), "
        "not_recordable_reason = case when u.source_hash = excluded.source_hash then u.not_recordable_reason end, "
        "unexercised = case when u.source_hash = excluded.source_hash then u.unexercised end returning id",
        project_id, name, to_json(list(params)), returns, to_json(asdict(float_rule)), file_path, git_commit,
        source_hash, position)
    tx.execute("delete from codecalc.unit_dependencies where unit_id = %s and depends_on <> all(%s::uuid[])",
               unit_id, wanted)
    tx.execute("insert into codecalc.unit_dependencies (unit_id, depends_on) select %s::uuid, unnest(%s::uuid[]) "
               "on conflict do nothing", unit_id, wanted)
    return unit_id


def _insert_cases(tx: Tx, unit_id: UUID, cases: Iterable[NewCase]) -> int:
    """ONLY recording.save may call this, after the user has seen what will be
    sent and confirmed it: this is where inputs leave the machine. Tests may use
    it for fixtures.

    From now on all of the unit's cases count as answers of its present source, so
    delete the others first if that has changed.

    How many were new; one that is already there is skipped. New cases make the
    unit's matched jobs stale. ConstraintBroken if a case is visible already and
    now to be hidden, or the other way round: that is _move_cases."""
    rows = [(encode(c.args), encode(c.expected), c.origin, c.held_back) for c in cases]
    _need_unit(tx, unit_id)
    added = 0
    for hidden in (False, True):
        # One statement for each table, so that the hash is worked out once.
        some = [row for row in rows if (row[3] or row[2] == "trap") is hidden]
        if some:
            added += _put_cases(tx, unit_id, hidden, [(uuid4(), *row[:3], case_hash(*row)) for row in some])
    tx.execute("update codecalc.units set cases_source_hash = source_hash where id = %s "
               "and cases_source_hash is distinct from source_hash", unit_id)
    return added


def _put_cases(tx: Tx, unit_id: UUID, hidden: bool, rows: list[tuple]) -> int:
    ids, inputs, expected, origins, hashes = (list(column) for column in zip(*rows))
    table = _table(hidden)
    return tx.execute(
        f"insert into codecalc.{table} (unit_id, id, input, expected, origin, hash) "  # noqa: S608
        "select %s::uuid, * from unnest(%s::uuid[], %s::text[], %s::text[], %s::text[], %s::text[]) "
        f"on conflict on constraint {table}_hash_unique do nothing",
        unit_id, ids, inputs, expected, origins, hashes)


def _table(hidden: bool) -> str:
    return "hidden_cases" if hidden else "cases"


def cases_besides(tx: Tx, unit_id: UUID, hashes: Iterable[str]) -> int:
    """How many cases the unit has, visible and hidden, that are not these. For
    an owner."""
    return tx.value("select count(*) from (select unit_id, hash from codecalc.cases union all "
                    "select unit_id, hash from codecalc.hidden_cases) c "
                    "where unit_id = %s and hash <> all(%s::text[])", unit_id, list(hashes))


def _delete_cases_besides(tx: Tx, unit_id: UUID, hashes: Iterable[str]) -> int:
    """Delete those. How many there were."""
    keep = list(hashes)
    return sum(tx.execute(f"delete from codecalc.{_table(hidden)} where unit_id = %s and hash <> all(%s::text[])",  # noqa: S608
                          unit_id, keep) for hidden in (False, True))


def _move_cases(tx: Tx, unit_id: UUID, hashes: Iterable[str], *, hidden: bool) -> int:
    """Hide these visible cases, or show these hidden ones. A trap is never
    shown. How many moved. They keep their ids and get new hashes, and the
    unit's matched jobs go stale."""
    moved = tx.rows(f"delete from codecalc.{_table(not hidden)} where unit_id = %s and hash = any(%s::text[]) "  # noqa: S608
                    "and origin <> 'trap' returning id, input, expected, origin", unit_id, list(hashes))
    if not moved:
        return 0
    return _put_cases(tx, unit_id, hidden, [
        (m["id"], m["input"], m["expected"], m["origin"],
         case_hash(m["input"], m["expected"], m["origin"], hidden)) for m in moved])


def _need_unit(tx: Tx, unit_id: UUID) -> UUID:
    """The project of this unit."""
    project_id = tx.value("select project_id from codecalc.units where id = %s", unit_id)
    if project_id is None:
        raise NotFound(f"there is no unit {unit_id} in this project")
    return project_id


def _read_cases(hidden: bool) -> str:
    return (f"select id, unit_id, input, expected, origin, hash, {str(hidden).lower()} as hidden "  # noqa: S608
            f"from codecalc.{_table(hidden)}")


def case_set(tx: Tx, unit_id: UUID, *, scope: Literal["visible", "full"]) -> CaseSet:
    """The cases to run, and everything the run has to state about them, all of
    one moment. Fill the run from this and from nothing read separately: a case
    that another machine adds in between would count as judged.

    "visible" is what an agent may see, and reads nothing else. "full" adds the
    held-back cases and the traps, for the judge; with a guest's key it raises
    NotAllowed. For a guest, case_set_hash is a stand-in that only its own runs
    can use. source_hash is that of the source whose answers the cases are, so
    after a change that was not recorded yet no run of them counts."""
    if scope not in ("visible", "full"):
        raise ValueError(f"unknown scope {scope!r}")
    source = _read_cases(False) + (" union all " + _read_cases(True) if scope == "full" else "")
    # One statement, so one snapshot. The cases come as JSON inside it, which
    # keeps their text exactly.
    found = tx.row(
        "select coalesce(u.cases_source_hash, u.source_hash) as source_hash, codecalc.case_set_version(u.id) as case_set_hash, u.float_rule, p.rules_version, "  # noqa: S608
        "coalesce((select json_agg(json_build_object('id', c.id, 'input', c.input, 'expected', c.expected, "
        "'origin', c.origin, 'hash', c.hash, 'hidden', c.hidden) order by c.hash collate \"C\") "
        f"from ({source}) c where c.unit_id = u.id), '[]') as cases "
        "from codecalc.units u join codecalc.projects p on p.id = u.project_id where u.id = %s", unit_id)
    if found is None:
        raise NotFound(f"there is no unit {unit_id} in this project")
    for case in found["cases"]:
        case["id"] = UUID(case["id"])
    return CaseSet(**found)


def put_full_mismatch(tx: Tx, run_id: UUID, first_mismatch: dict[str, Any]) -> None:
    """Keep the first case that a full run got wrong. For an owner; a guest
    cannot read it. A full run's own `first_mismatch` stays null, and nothing of
    this goes into a job's needs_person_reason. Saving it again changes nothing."""
    tx.execute("insert into codecalc.full_run_mismatches (run_id, first_mismatch) values (%s, %s::jsonb) "
               "on conflict (run_id) do nothing", run_id, to_json(first_mismatch))


def add_job(tx: Tx, unit_id: UUID, language: str) -> UUID:
    """The job for this unit in this language, made if needed."""
    tx.execute("insert into codecalc.jobs (project_id, unit_id, language) values (%s, %s, %s) "
               "on conflict on constraint jobs_one_per_language do nothing", _need_unit(tx, unit_id), unit_id, language)
    return tx.value("select id from codecalc.jobs where unit_id = %s and language = %s", unit_id, language)


#: Which rows of each table are a project's. %s is the project. Every table is here
#: but schema_migrations and case_set_key, which are the whole database's.
_ROWS = {
    "projects": "id = %s",
    "members": "project_id = %s",
    "units": "project_id = %s",
    "unit_dependencies": "unit_id in (select id from codecalc.units where project_id = %s)",
    "cases": "unit_id in (select id from codecalc.units where project_id = %s)",
    "hidden_cases": "unit_id in (select id from codecalc.units where project_id = %s)",
    "shown_inputs": "unit_id in (select id from codecalc.units where project_id = %s)",
    "held_inputs": "unit_id in (select id from codecalc.units where project_id = %s)",
    "jobs": "project_id = %s",
    "attempts": "job_id in (select id from codecalc.jobs where project_id = %s)",
    "runs": "attempt_id in (select a.id from codecalc.attempts a join codecalc.jobs j on j.id = a.job_id "
            "where j.project_id = %s)",
    "withheld_texts": "unit_id in (select id from codecalc.units where project_id = %s)",
    "full_run_mismatches": "run_id in (select r.id from codecalc.runs r join codecalc.attempts a on a.id = "
                           "r.attempt_id join codecalc.jobs j on j.id = a.job_id where j.project_id = %s)",
    "doc_notes": "project_id = %s",
}


def size(tx: Tx, project_id: UUID) -> ProjectSize:
    host = project(tx, project_id)["host"]
    selected = ", ".join(
        f"(select coalesce(sum(pg_column_size(t.*)), 0)::bigint from codecalc.{table} t where {where}) as {table}"  # noqa: S608
        for table, where in _ROWS.items())
    tables = tx.row(f"select {selected}", *[project_id] * len(_ROWS))
    return ProjectSize(tables=tables, database_bytes=tx.value("select pg_database_size(current_database())"),
                       limit_bytes=ANONYMOUS_LIMIT_BYTES if host == "neon_anonymous" else None)
