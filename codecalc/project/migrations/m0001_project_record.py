"""The project record: the tables every machine reads and writes.

Plain Postgres, 16 or newer. Every name is written with its schema, because a
search_path set on a connection does not survive a transaction-mode pooler.

Source code is not stored, only where it is: commit, path and hash.
"""

from __future__ import annotations

SQL = """
create schema codecalc;

create table codecalc.schema_migrations (
    id          text primary key,
    applied_at  timestamptz not null default now(),
    applied_by  text not null
);

create table codecalc.projects (
    id              uuid primary key default gen_random_uuid(),
    name            text not null constraint projects_name_length check (length(name) between 1 and 200),
    source_language text not null,
    rules_version   integer not null constraint projects_rules_positive check (rules_version > 0),
    tries_per_job   integer not null default 5 constraint projects_tries_range check (tries_per_job between 1 and 100),
    cost_cap_usd    numeric(12, 2) constraint projects_cap_positive check (cost_cap_usd > 0),
    host            text not null default 'postgres'
                    constraint projects_host_known check (host in ('postgres', 'neon_anonymous', 'neon_claimed')),
    expires_at      timestamptz,
    created_at      timestamptz not null default now(),
    constraint projects_anonymous_expires check (host <> 'neon_anonymous' or expires_at is not null)
);
comment on column codecalc.projects.cost_cap_usd is 'null means no cap, the default';
comment on column codecalc.projects.expires_at is 'when the host deletes an unclaimed project; null means never';

create table codecalc.members (
    id               uuid primary key default gen_random_uuid(),
    project_id       uuid not null references codecalc.projects on delete cascade,
    name             text not null constraint members_name_length check (length(name) between 1 and 200),
    kind             text not null constraint members_kind_known check (kind in ('machine', 'agent')),
    access           text not null default 'owner' constraint members_access_known check (access in ('owner', 'guest')),
    db_role          text not null default current_user,
    system           text not null,
    codecalc_version text not null,
    languages        jsonb not null default '{}' constraint members_languages_object
                     check (jsonb_typeof(languages) = 'object'),
    joined_at        timestamptz not null default now(),
    last_seen_at     timestamptz not null default now(),
    constraint members_name_unique unique (project_id, name)
);
comment on column codecalc.members.languages is '{"node": "22.3.0"}: installed languages and their versions';

create table codecalc.units (
    id                    uuid primary key default gen_random_uuid(),
    project_id            uuid not null references codecalc.projects on delete cascade,
    name                  text not null,
    params                jsonb not null constraint units_params_array check (jsonb_typeof(params) = 'array'),
    returns               text not null,
    float_rule            jsonb not null constraint units_float_rule_object check (jsonb_typeof(float_rule) = 'object'),
    file_path             text not null,
    git_commit            text not null constraint units_commit_hex check (git_commit ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    source_hash           text not null constraint units_source_hash_form check (source_hash ~ '^sha256:[0-9a-f]{64}$'),
    cases_source_hash     text constraint units_cases_source_hash_form check (cases_source_hash ~ '^sha256:[0-9a-f]{64}$'),
    position              integer not null default 0,
    not_recordable_reason text,
    unexercised           jsonb constraint units_unexercised_array check (jsonb_typeof(unexercised) = 'array'),
    case_set_hash         text not null default 'sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
                          constraint units_case_set_hash_form check (case_set_hash ~ '^sha256:[0-9a-f]{64}$'),
    created_at            timestamptz not null default now(),
    updated_at            timestamptz not null default now(),
    constraint units_place_unique unique (project_id, file_path, name),
    constraint units_in_project unique (project_id, id)
);
comment on column codecalc.units.params is 'type names in the words of function_check.FunctionSpec, e.g. ["int", "list[str]"]';
comment on column codecalc.units.float_rule is 'how close two floats must be: asdict(function_check.FloatRule()), e.g. {"ulps": 0}';
comment on column codecalc.units.cases_source_hash is
    'the source whose answers the cases are; null when none were recorded. Another one than source_hash: record them again';
comment on column codecalc.units.position is 'dependencies have a lower one';
comment on column codecalc.units.not_recordable_reason is 'why it cannot be recorded (time, randomness, network); null means it can';
comment on column codecalc.units.unexercised is 'line ranges no case reaches, [[12, 14]]; null means not measured';
comment on column codecalc.units.case_set_hash is 'kept by a trigger on cases; never written by hand';

create table codecalc.unit_dependencies (
    unit_id    uuid not null references codecalc.units on delete cascade,
    depends_on uuid not null references codecalc.units on delete cascade,
    primary key (unit_id, depends_on),
    constraint unit_dependencies_not_itself check (unit_id <> depends_on)
);
create index unit_dependencies_reverse on codecalc.unit_dependencies (depends_on);

-- Two tables, because row security would not be enough. A guest may read
-- `cases`, and Postgres looks at rows before a policy hides them: counts in
-- EXPLAIN ANALYZE, and estimates made from statistics, gave hidden cases away.
-- Guests get no right at all on `hidden_cases`, and nothing that they can read,
-- or cause an error in, may depend on it.

create table codecalc.cases (
    id         uuid primary key default gen_random_uuid(),
    unit_id    uuid not null references codecalc.units on delete cascade,
    input      text not null,
    expected   text not null,
    origin     text not null constraint cases_origin_known check (origin in ('real', 'generated', 'edge')),
    hash       text not null constraint cases_hash_form check (hash ~ '^sha256:[0-9a-f]{64}$'),
    created_at timestamptz not null default now(),
    constraint cases_hash_unique unique (unit_id, hash)
);
comment on column codecalc.cases.input is 'the arguments as one list, in the text format of codecalc/values.py';
comment on column codecalc.cases.expected is 'the result or error, same format';
alter table codecalc.cases enable row level security;

create table codecalc.hidden_cases (
    id         uuid primary key default gen_random_uuid(),
    unit_id    uuid not null references codecalc.units on delete cascade,
    input      text not null,
    expected   text not null,
    origin     text not null constraint hidden_cases_origin_known
               check (origin in ('real', 'generated', 'edge', 'trap')),
    hash       text not null constraint hidden_cases_hash_form check (hash ~ '^sha256:[0-9a-f]{64}$'),
    created_at timestamptz not null default now(),
    constraint hidden_cases_hash_unique unique (unit_id, hash)
);
comment on table codecalc.hidden_cases is 'held-back cases, and traps; never granted to a guest';
comment on column codecalc.hidden_cases.expected is 'for a trap, a deliberately wrong one';
alter table codecalc.hidden_cases enable row level security;

create table codecalc.jobs (
    id                  uuid primary key default gen_random_uuid(),
    project_id          uuid not null references codecalc.projects on delete cascade,
    unit_id             uuid not null,
    language            text not null,
    status              text not null default 'open' constraint jobs_status_known
                        check (status in ('open', 'claimed', 'checking', 'matched', 'stale', 'differs', 'needs_person')),
    holder              uuid references codecalc.members on delete set null,
    lease_until         timestamptz,
    claim_number        bigint not null default 0,
    tries_used          integer not null default 0 constraint jobs_tries_not_negative check (tries_used >= 0),
    empty_claims        integer not null default 0 constraint jobs_empty_claims_not_negative check (empty_claims >= 0),
    tries_at_claim      integer not null default 0,
    matched_run_id      uuid,
    reopened_at         timestamptz,
    needs_person_reason text,
    created_at          timestamptz not null default now(),
    updated_at          timestamptz not null default now(),
    constraint jobs_unit_in_project foreign key (project_id, unit_id)
        references codecalc.units (project_id, id) on delete cascade,
    constraint jobs_one_per_language unique (unit_id, language),
    constraint jobs_lease_when_claimed check ((status = 'claimed') = (lease_until is not null)),
    constraint jobs_holder_only_when_claimed check (holder is null or status = 'claimed'),
    constraint jobs_run_when_matched check (status <> 'matched' or matched_run_id is not null)
);
comment on column codecalc.jobs.empty_claims is
    'claims in a row that ended without a stored result; from 10 on the job needs a person (not_free)';
comment on column codecalc.jobs.reopened_at is
    'when an owner last reopened it because full runs disagreed, or said that they are to be forgotten; '
    'full runs from before contradict no later one';
comment on column codecalc.jobs.tries_at_claim is
    'tries_used less the numbered attempts of the present claim; below 0 when the tries started again during it';
create index jobs_to_hand_out on codecalc.jobs (project_id, status, language);
create index jobs_held on codecalc.jobs (holder) where holder is not null;

create table codecalc.attempts (
    id           uuid primary key,
    job_id       uuid not null references codecalc.jobs on delete cascade,
    member_id    uuid references codecalc.members on delete set null,
    claim_number bigint not null,
    try_number   integer constraint attempts_try_positive check (try_number > 0),
    outcome      text not null constraint attempts_outcome_known
                 check (outcome in ('counted', 'judge_again', 'claim_lost')),
    route        text not null constraint attempts_route_known
                 check (route in ('direct', 'description', 'middle_language', 'team')),
    model        text,
    file_path    text,
    git_commit   text constraint attempts_commit_hex check (git_commit ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    code_hash    text not null constraint attempts_code_hash_form check (code_hash ~ '^sha256:[0-9a-f]{64}$'),
    tokens       bigint constraint attempts_tokens_not_negative check (tokens >= 0),
    cost_usd     numeric(12, 6) constraint attempts_cost_not_negative check (cost_usd >= 0),
    created_at   timestamptz not null default now(),
    made_in      xid8 not null default pg_current_xact_id(),
    constraint attempts_try_unique unique (job_id, try_number),
    constraint attempts_counted_is_a_try check ((outcome = 'counted') = (try_number is not null))
);
comment on column codecalc.attempts.id is 'made on the machine, so that sending an attempt twice stores it once';
comment on column codecalc.attempts.try_number is 'null when it arrived under an old claim number: evidence, not a try';
comment on column codecalc.attempts.made_in is 'the transaction that stored it; no guest may write this';
comment on column codecalc.attempts.outcome is 'what its machine was told, and is told again when it asks again';
comment on column codecalc.attempts.cost_usd is 'as the agent reported it; null means unknown, not zero';

create table codecalc.runs (
    id               uuid primary key,
    attempt_id       uuid not null references codecalc.attempts on delete cascade,
    member_id        uuid references codecalc.members on delete set null,
    scope            text not null constraint runs_scope_known check (scope in ('visible', 'full')),
    verdict          text not null constraint runs_verdict_known check (verdict in ('passed', 'failed', 'inconclusive')),
    system           text not null,
    language_version text not null,
    codecalc_version text not null,
    source_hash      text not null,
    case_set_hash    text not null,
    float_rule       jsonb not null,
    rules_version    integer not null,
    built_on         text constraint runs_built_on_form check (built_on ~ '^sha256:[0-9a-f]{64}$'),
    cases_total      integer not null,
    cases_matched    integer not null,
    cases_mismatched integer not null,
    output_cut       boolean not null,
    trap_caught      boolean,
    first_mismatch   jsonb,
    finished_at      timestamptz,
    -- Not now(), which is when the transaction began: see jobs.reopened_at.
    created_at       timestamptz not null default clock_timestamp(),
    constraint runs_counts_add_up check (cases_matched >= 0 and cases_mismatched >= 0
                                         and cases_matched + cases_mismatched <= cases_total),
    constraint runs_pass_is_whole check (verdict <> 'passed'
                                         or (cases_total > 0 and cases_matched = cases_total and not output_cut)),
    constraint runs_full_says_on_what check ((scope = 'full') = (built_on is not null)),
    constraint runs_full_keeps_no_detail check (scope <> 'full' or first_mismatch is null),
    constraint runs_full_pass_caught_the_trap check (verdict <> 'passed' or scope <> 'full'
                                                     or coalesce(trap_caught, false))
);
create index runs_by_attempt on codecalc.runs (attempt_id);
comment on column codecalc.runs.built_on is
    'the ports below it that a full run ran with: ports_below, as it was when they were fetched';
comment on column codecalc.runs.cases_total is 'without the trap cases, which trap_caught covers';
comment on column codecalc.runs.first_mismatch is
    'of a visible run; that of a full run goes into full_run_mismatches';
comment on column codecalc.runs.finished_at is 'the clock of the machine that ran it, for display only';

-- Apart from the run, because guests may be given `runs`. Never granted.
create table codecalc.full_run_mismatches (
    run_id         uuid primary key references codecalc.runs on delete cascade,
    first_mismatch jsonb not null constraint full_run_mismatches_object check (jsonb_typeof(first_mismatch) = 'object'),
    created_at     timestamptz not null default now()
);
comment on table codecalc.full_run_mismatches is 'the first case that a full run got wrong, hidden ones too; for owners';
alter table codecalc.full_run_mismatches enable row level security;

-- How often an attempt or a run came with a text that held a hidden case. Every
-- one by a login that may read those writes here, found or not, so that neither
-- the time nor the statistics tell which. Never granted.
create table codecalc.withheld_texts (
    unit_id uuid primary key references codecalc.units on delete cascade,
    times   integer not null default 0 constraint withheld_texts_not_negative check (times >= 0)
);
comment on table codecalc.withheld_texts is 'texts that held a hidden case and were not stored; for owners';
alter table codecalc.withheld_texts enable row level security;

alter table codecalc.jobs add constraint jobs_matched_run
    foreign key (matched_run_id) references codecalc.runs;

create table codecalc.doc_notes (
    id         uuid primary key default gen_random_uuid(),
    project_id uuid not null references codecalc.projects on delete cascade,
    library    text not null,
    version    text not null,
    topic      text not null default '',
    note       text not null,
    source_url text not null,
    licence    text,
    saved_by   uuid references codecalc.members on delete set null,
    saved_at   timestamptz not null default now(),
    expires_at timestamptz not null default now() + interval '7 days',
    constraint doc_notes_one_per_topic unique (project_id, library, version, topic),
    -- As in notes.py. Here too, because a guest may write one by hand.
    constraint doc_notes_expire_later check (expires_at > saved_at and expires_at <= saved_at + interval '7 days'),
    constraint doc_notes_size check (octet_length(note) <= 32000 and length(library) <= 200 and length(version) <= 200
                                     and length(topic) <= 200 and length(licence) <= 200 and length(source_url) <= 2000),
    constraint doc_notes_one_line check (concat(library, version, topic, licence, source_url) !~ '[[:cntrl:]]'),
    constraint doc_notes_from_the_web check (source_url ~ '^https?://[^[:space:]]+$')
);

-- What a run says it judged. One call for everybody: an owner gets the
-- case_set_hash, and migration 0002 replaces this so that a guest gets a
-- stand-in, because the hash covers cases that a guest may not know about.

create function codecalc.case_set_version(unit uuid) returns text
    language sql stable set search_path = pg_catalog, pg_temp as $fn$
    select case_set_hash from codecalc.units where id = unit
$fn$;

-- A matched job goes stale when its source, its cases, its float rule or the
-- comparison rules change.
-- In the database, so that no writer on any machine can forget it.

create function codecalc.cases_changed() returns trigger language plpgsql as $fn$
begin
    -- Wait here for anybody else who is changing this unit's cases. The next
    -- statement then sees theirs; without this it would hash only its own.
    -- Not "for update": that waits for the foreign key of the other's new cases
    -- while the other waits for ours.
    perform 1 from codecalc.units where id in (select unit_id from changed) order by id for no key update;
    update codecalc.units u
       set case_set_hash = 'sha256:' || encode(sha256(convert_to(coalesce(
               (select string_agg(c.hash, E'\\n' order by c.hash collate "C")
                  from (select hash, unit_id from codecalc.cases
                        union all select hash, unit_id from codecalc.hidden_cases) c
                 where c.unit_id = u.id), ''), 'UTF8')), 'hex'),
           updated_at = now()
     where u.id in (select unit_id from changed);
    -- Under that lock, so that two machines cannot each add one half. Only an
    -- owner can add cases, so only an owner can meet this error.
    if exists (select 1 from codecalc.cases c join codecalc.hidden_cases h using (unit_id, input, expected)
                where unit_id in (select unit_id from changed)) then
        raise exception 'the same case would be both visible and hidden; move it instead' using errcode = 'CC002';
    end if;
    return null;
end $fn$;
create trigger cases_added after insert on codecalc.cases
    referencing new table as changed for each statement execute function codecalc.cases_changed();
create trigger cases_removed after delete on codecalc.cases
    referencing old table as changed for each statement execute function codecalc.cases_changed();

create trigger hidden_cases_added after insert on codecalc.hidden_cases
    referencing new table as changed for each statement execute function codecalc.cases_changed();
create trigger hidden_cases_removed after delete on codecalc.hidden_cases
    referencing old table as changed for each statement execute function codecalc.cases_changed();

create function codecalc.case_is_fixed() returns trigger language plpgsql as $fn$
begin
    raise exception 'a recorded case is never edited; delete it and record another'
        using errcode = 'CC002';
end $fn$;
create trigger cases_fixed before update on codecalc.cases
    for each row execute function codecalc.case_is_fixed();
create trigger hidden_cases_fixed before update on codecalc.hidden_cases
    for each row execute function codecalc.case_is_fixed();

create function codecalc.run_is_fixed() returns trigger language plpgsql as $fn$
begin
    -- Only the member may go, when the machine leaves the project.
    if new.member_id is null and to_jsonb(new) - 'member_id' = to_jsonb(old) - 'member_id' then
        return new;
    end if;
    raise exception 'a saved run is never edited; save another' using errcode = 'CC002';
end $fn$;
create trigger runs_fixed before update on codecalc.runs
    for each row execute function codecalc.run_is_fixed();

-- No text that a guest may read can hold a hidden case. This finds a case in
-- the form it is stored in, not one that somebody describes in words.
--
-- The refusal is the last line, for a writer that forgot. It tells whoever sees
-- it that a guess was right, and an agent on an owner's machine chooses some of
-- these texts, so claims.py asks the two functions first and stores a fixed word
-- instead. They add up over all cases, and do not stop at the first one found,
-- so that the time says nothing either.
--
-- The triggers do not run for a login that may not read hidden_cases, and its
-- text goes through: an answer would tell a guest whether a guess was right.
-- So such a text can be there already. Only one that is being written is looked
-- at, or it would stop an owner's later change, or the delete of its member.

create function codecalc.holds_hidden(unit uuid, said text) returns boolean language sql stable as $fn$
    select coalesce(sum((strpos(said, h.id::text) > 0)::int + (strpos(said, h.hash) > 0)::int
                        + (strpos(said, h.input) > 0)::int + (strpos(said, h.expected) > 0)::int), 0) > 0
      from codecalc.hidden_cases h where h.unit_id = unit
$fn$;

-- What a visible run got wrong names a visible case and its answer. A hidden
-- case often has the same answer, and a trap the same input, so those do not
-- count here: a mismatch that holds only a hidden answer is stored. Looked at: every string and name inside, and the whole as compact
-- JSON.
create function codecalc.mismatch_holds_hidden(unit uuid, detail jsonb) returns boolean language sql stable as $fn$
    with said as (select concat_ws(E'\n', replace(detail::text, ' ', ''),
        (select string_agg(v #>> '{}', E'\n') from jsonb_path_query(detail, 'strict $.**') v
          where jsonb_typeof(v) = 'string'),
        (select string_agg(k, E'\n') from jsonb_path_query(detail, 'strict $.**') o
          cross join lateral jsonb_object_keys(case when jsonb_typeof(o) = 'object' then o else '{}' end) k)) as words)
    select coalesce(sum((strpos(words, h.id::text) > 0)::int + (strpos(words, h.hash) > 0)::int
                        + ((strpos(words, h.input) > 0 or strpos(words, replace(h.input, ' ', '')) > 0) and not exists (
                              select 1 from codecalc.cases c where c.unit_id = h.unit_id and c.input = h.input))::int), 0) > 0
      from codecalc.hidden_cases h cross join said where h.unit_id = unit
$fn$;

create function codecalc.refuse_hidden(unit uuid, said text) returns void language plpgsql as $fn$
begin
    if codecalc.holds_hidden(unit, said) then
        raise exception 'this text holds a hidden case, and guests can read it' using errcode = 'CC002';
    end if;
end $fn$;

create function codecalc.run_holds_no_hidden_case() returns trigger language plpgsql as $fn$
declare
    unit uuid := (select j.unit_id from codecalc.attempts a join codecalc.jobs j on j.id = a.job_id
                   where a.id = new.attempt_id);
begin
    perform codecalc.refuse_hidden(unit, concat_ws(E'\\n', new.system, new.language_version, new.codecalc_version,
                                                   new.source_hash, new.case_set_hash));
    if codecalc.mismatch_holds_hidden(unit, new.first_mismatch) then
        raise exception 'what this run got wrong names a hidden case, and guests can read it' using errcode = 'CC002';
    end if;
    return new;
end $fn$;
create trigger runs_hold_no_hidden_case before insert on codecalc.runs for each row
    when (has_table_privilege('codecalc.hidden_cases', 'select'))
    execute function codecalc.run_holds_no_hidden_case();

create function codecalc.attempt_holds_no_hidden_case() returns trigger language plpgsql as $fn$
begin
    -- On insert every old value is null.
    perform codecalc.refuse_hidden((select unit_id from codecalc.jobs where id = new.job_id), concat_ws(E'\\n',
        case when new.job_id is distinct from old.job_id or new.model is distinct from old.model
             then new.model end,
        case when new.job_id is distinct from old.job_id or new.file_path is distinct from old.file_path
             then new.file_path end));
    return new;
end $fn$;
create trigger attempts_hold_no_hidden_case before insert or update on codecalc.attempts
    for each row when (has_table_privilege('codecalc.hidden_cases', 'select'))
    execute function codecalc.attempt_holds_no_hidden_case();

create function codecalc.job_holds_no_hidden_case() returns trigger language plpgsql as $fn$
begin
    if new.unit_id is distinct from old.unit_id
       or new.needs_person_reason is distinct from old.needs_person_reason then
        perform codecalc.refuse_hidden(new.unit_id, new.needs_person_reason);
    end if;
    return new;
end $fn$;
create trigger jobs_hold_no_hidden_case before insert or update on codecalc.jobs for each row
    when (new.needs_person_reason is not null and has_table_privilege('codecalc.hidden_cases', 'select'))
    execute function codecalc.job_holds_no_hidden_case();

-- What was tried before it was tried on something else, so the tries start again:
-- a stale job's when it is claimed, the others' here. So do the claims that came
-- to nothing, but for the present one. A job in needs_person or differs waits for
-- a person, who gives it new ones.

create function codecalc.judge_afresh(units uuid[]) returns void language sql as $fn$
    update codecalc.jobs
       set status = case status when 'matched' then 'stale' else status end,
           matched_run_id = case when status <> 'matched' then matched_run_id end,
           tries_used = case status when 'matched' then tries_used else 0 end,
           tries_at_claim = case status when 'claimed' then tries_at_claim - tries_used else tries_at_claim end,
           empty_claims = case status when 'claimed' then least(empty_claims, 1) else 0 end,
           updated_at = now()
     where unit_id = any(units) and (status = 'matched' or (status in ('open', 'claimed', 'checking', 'stale')
           and (tries_used > 0 or empty_claims > case status when 'claimed' then 1 else 0 end)))
$fn$;

create function codecalc.unit_changed() returns trigger language plpgsql as $fn$
begin
    perform codecalc.judge_afresh(array[new.id]);
    return null;
end $fn$;
create trigger units_stale after update on codecalc.units for each row
    when (old.source_hash is distinct from new.source_hash
          or old.case_set_hash is distinct from new.case_set_hash
          or old.float_rule is distinct from new.float_rule)
    execute function codecalc.unit_changed();

create function codecalc.rules_changed() returns trigger language plpgsql as $fn$
begin
    -- All at once, or those above would only be sent back to be checked.
    perform codecalc.judge_afresh(array(select id from codecalc.units where project_id = new.id));
    return null;
end $fn$;
create trigger projects_stale after update on codecalc.projects for each row
    when (old.rules_version is distinct from new.rules_version)
    execute function codecalc.rules_changed();

-- The other half: a run that judged an older source, case set or rule
-- cannot mark a job as matched. The row locks make a change that is being
-- written at the same moment wait, or be seen.

-- What this job's function calls that is not matched in the same language; one
-- name, or null. Not a function that calls back to it: neither could be first.

create function codecalc.call_in_loop(caller uuid, called uuid) returns boolean language sql stable as $fn$
    with recursive below(id) as (
        select called union select x.depends_on from codecalc.unit_dependencies x join below b on x.unit_id = b.id)
    select exists (select 1 from below where id = caller)
$fn$;

create function codecalc.waits_for(job uuid) returns text language sql stable as $fn$
    select n.name
      from codecalc.jobs j
      join codecalc.unit_dependencies d on d.unit_id = j.unit_id
      join codecalc.units n on n.id = d.depends_on
     where j.id = job
       and not exists (select 1 from codecalc.jobs m
                        where m.unit_id = d.depends_on and m.language = j.language and m.status = 'matched')
       and not codecalc.call_in_loop(j.unit_id, d.depends_on)
     order by n.name limit 1
$fn$;

-- Which ports lie below one of this function in this language, however far down:
-- the code of the latest try of each. A full run counts only while this is what it
-- was when the ports were fetched for it.

create function codecalc.ports_below(unit uuid, lang text) returns text language sql stable as $fn$
    with recursive below(id) as (
        select depends_on from codecalc.unit_dependencies where unit_id = unit
        union select x.depends_on from codecalc.unit_dependencies x join below b on x.unit_id = b.id)
    select 'sha256:' || encode(sha256(convert_to(coalesce(string_agg(concat_ws(' ', b.id, (
               select a.code_hash from codecalc.jobs j join codecalc.attempts a on a.job_id = j.id
                where j.unit_id = b.id and j.language = lang and a.try_number is not null
                order by a.try_number desc limit 1)), ',' order by b.id), ''), 'UTF8')), 'hex')
      from below b where b.id <> unit
$fn$;

-- WHEN A JOB MAY BE HANDED OUT: when this returns no row. The only place that
-- says so. The claim, the guard on a guest that writes a claim by hand (migration
-- 0002), the outbox's advice, reopening, and the list of what is stuck all ask
-- here. Each row is one thing in the way:
--
--   held            somebody has it, it is done, or it waits for a person or an
--                   owner. Nothing more is said then, but of a job in `checking`
--   claims, tries   claimed too often for nothing; no try left. A stale job's
--                   tries do not count, they were for something else
--   not_recordable, no_cases, old_cases
--                   there is nothing to judge a port by, or only what an older
--                   source answered
--   calls           it calls `needs`, which has not passed the visible cases, as
--                   they are now, in the same language
--
-- An owner's check may be days away, so a call does not have to be matched. With
-- loops_too, one inside a loop does not count, since neither could be first.
--
-- With the owner's rights, because a guest cannot read which cases a run judged.

create function codecalc.not_free(j codecalc.jobs, loops_too boolean) returns table (why text, needs uuid)
    language plpgsql stable security definer set search_path = pg_catalog, pg_temp as $fn$
declare
    u codecalc.units;
    p codecalc.projects;
begin
    if j.status not in ('open', 'stale') and not (j.status = 'claimed' and j.lease_until <= clock_timestamp()) then
        why := 'held';
        return next;
        if j.status <> 'checking' then
            return;
        end if;
    end if;
    select * into u from codecalc.units where id = j.unit_id;
    select * into p from codecalc.projects where id = j.project_id;
    if j.empty_claims >= 10 then
        why := 'claims';
        return next;
    end if;
    if j.status <> 'stale' and j.tries_used >= p.tries_per_job then
        why := 'tries';
        return next;
    end if;
    why := case when u.not_recordable_reason is not null then 'not_recordable'
                when not exists (select 1 from codecalc.cases c where c.unit_id = u.id) then 'no_cases'
                when u.cases_source_hash is distinct from u.source_hash then 'old_cases' end;
    if why is not null then
        return next;
    end if;
    return query
        select 'calls'::text, d.depends_on
          from codecalc.unit_dependencies d join codecalc.units n on n.id = d.depends_on
         where d.unit_id = u.id
           and not exists (
               select 1 from codecalc.jobs m
                where m.unit_id = n.id and m.language = j.language
                  and (m.status = 'matched' or (m.status = 'checking' and n.cases_source_hash = n.source_hash and exists (
                       select 1 from codecalc.runs r
                        where r.attempt_id = (select a.id from codecalc.attempts a
                                               where a.job_id = m.id and a.try_number is not null
                                               order by a.try_number desc limit 1)
                          and r.verdict = 'passed' and r.source_hash = n.source_hash and r.case_set_hash = n.case_set_hash
                          and r.float_rule = n.float_rule and r.rules_version = p.rules_version))))
           and not (loops_too and codecalc.call_in_loop(u.id, n.id));
end $fn$;

-- A port is built on the ports of what it calls. When two systems disagree about
-- one of those, nothing above it stands, however far up, and whoever is working
-- on one of them is told so when the claim is gone. Their tries stay used. One
-- without a try left would never be offered again, so it goes to a person.

create function codecalc.take_back_callers() returns trigger language plpgsql as $fn$
declare
    built uuid[];
begin
    with recursive above(id) as (
        select d.unit_id from codecalc.unit_dependencies d where d.depends_on = new.unit_id
        union select d.unit_id from codecalc.unit_dependencies d join above a on d.depends_on = a.id)
    select array_agg(j.id) into built from codecalc.jobs j join above a on a.id = j.unit_id
     where j.language = new.language and j.id <> new.id;
    if built is null then
        return null;
    end if;
    -- All of them first, whatever their status: one may be changing right now.
    -- The next statement then sees what became of it.
    perform 1 from codecalc.jobs where id = any(built) order by id for update;
    update codecalc.jobs j
       set status = case when j.tries_used < p.tries_per_job then 'open' else 'needs_person' end,
           needs_person_reason = case when j.tries_used >= p.tries_per_job then format(
               'used %s of %s tries, and it is built on %s, whose results differ', j.tries_used, p.tries_per_job, u.name) end,
           holder = null, lease_until = null, matched_run_id = null, updated_at = now(),
           -- The worker did not let go of it for nothing.
           empty_claims = case j.status when 'claimed' then greatest(j.empty_claims - 1, 0) else j.empty_claims end
      from codecalc.projects p, codecalc.units u
     where j.id = any(built) and j.status in ('claimed', 'checking', 'matched') and p.id = j.project_id and u.id = new.unit_id;
    return null;
end $fn$;
create trigger jobs_callers_go_back after update on codecalc.jobs for each row
    when (new.status = 'differs' and old.status <> 'differs') execute function codecalc.take_back_callers();

-- WHAT IS TRUE OF EVERY MATCHED JOB: what it calls is matched, but for a call
-- inside a loop, and its run was made with the ports that lie below it now. (One
-- in a loop may still be worked on while its caller is matched. Its new port
-- counts from the moment that it matches, not from every try.)
-- match_is_current sees to it that this is so at the start. Afterwards:
--   - when a match ends, those above it go back to `checking`, however far up,
--     with their tries: their own code may be right, and has to be judged again.
--     After take_back_callers there is none left to send;
--   - when a job matches, or a call is added or taken away, those above it whose
--     run is outdated go back (send_outdated_to_check). In a loop only those: the
--     job that has just matched is above itself, and sending all of them back would
--     never end. This ends: a check does not change a port, so nobody whose check
--     was made with the present ones goes back again.
--
-- ONE AT A TIME IN A PROJECT: whoever matches a job or changes calls holds the row
-- of the project (claims._lock, record.put_unit). Two matches in one loop would
-- otherwise not see each other, or wait for each other. A guest cannot lock it.

create function codecalc.send_to_check(called uuid[], languages text[]) returns void language plpgsql as $fn$
declare
    built uuid[];
begin
    with recursive above(id, language) as (
        select d.unit_id, l.language from unnest(called, languages) l(unit_id, language)
          join codecalc.unit_dependencies d on d.depends_on = l.unit_id
        union select d.unit_id, a.language from codecalc.unit_dependencies d join above a on d.depends_on = a.id)
    select array_agg(j.id) into built from codecalc.jobs j join above a on a.id = j.unit_id and a.language = j.language;
    if built is null then
        return;
    end if;
    -- As in take_back_callers: one may be becoming matched right now.
    perform 1 from codecalc.jobs where id = any(built) order by id for update;
    update codecalc.jobs set status = 'checking', matched_run_id = null, updated_at = now()
     where id = any(built) and status = 'matched';
end $fn$;

create function codecalc.send_outdated_to_check(changed uuid[], languages text[]) returns void language plpgsql as $fn$
declare
    built uuid[];
    ring  uuid[];
begin
    -- In two steps, or Postgres looks through all jobs for each one above.
    with recursive above(id, language) as (
        select l.unit_id, l.language from unnest(changed, languages) l(unit_id, language)
        union select d.unit_id, a.language from codecalc.unit_dependencies d join above a on d.depends_on = a.id)
    select array_agg(a.id) into built from above a
     where exists (select 1 from codecalc.jobs j where j.unit_id = a.id and j.language = a.language and j.status = 'matched');
    if built is null then
        return;
    end if;
    -- To compare means going through all that lies below, for each one: with 1,000
    -- in one chain that took half a minute. So where many are matched they go back
    -- without it. That is seldom a check too many, since something below them did
    -- change, and never one too few. But those in a loop with what changed are
    -- always compared, or a loop would never settle.
    if cardinality(built) > 20 then
        with recursive below(id) as (
            select unnest(changed) union select x.depends_on from codecalc.unit_dependencies x join below b on x.unit_id = b.id)
        select coalesce(array_agg(below.id), '{}') into ring from below where below.id = any(built);
        update codecalc.jobs j set status = 'checking', matched_run_id = null, updated_at = now()
         where j.unit_id = any(built) and j.unit_id <> all(ring) and j.language = any(languages) and j.status = 'matched';
        built := ring;
    end if;
    update codecalc.jobs j set status = 'checking', matched_run_id = null, updated_at = now()
     where j.unit_id = any(built) and j.language = any(languages) and j.status = 'matched'
       and ((select r.built_on from codecalc.runs r where r.id = j.matched_run_id)
            is distinct from codecalc.ports_below(j.unit_id, j.language) or codecalc.waits_for(j.id) is not null);
end $fn$;

create function codecalc.matches_changed() returns trigger language plpgsql as $fn$
declare
    called    uuid[];
    languages text[];
begin
    -- Every claim and renewal comes by here, a guest's too, who may not call the others.
    select array_agg(was.unit_id), array_agg(was.language) into called, languages
      from was left join codecalc.jobs j on j.id = was.id
     where was.status = 'matched' and (j.id is null or j.status not in ('matched', 'checking'));
    if called is not null then
        perform codecalc.send_to_check(called, languages);
    end if;
    -- Matched just now; or sent back by one of these two, which does not end the
    -- match of another one in the same loop.
    select array_agg(was.unit_id), array_agg(was.language) into called, languages
      from was join codecalc.jobs j on j.id = was.id
     where (was.status = 'matched' and j.status = 'checking')
        or (j.status = 'matched' and was.matched_run_id is distinct from j.matched_run_id);
    if called is not null then
        perform codecalc.send_outdated_to_check(called, languages);
    end if;
    return null;
end $fn$;
create trigger jobs_matches_changed after update on codecalc.jobs
    referencing old table as was for each statement execute function codecalc.matches_changed();
create trigger jobs_match_deleted after delete on codecalc.jobs
    referencing old table as was for each statement execute function codecalc.matches_changed();

create function codecalc.calls_changed() returns trigger language plpgsql as $fn$
declare
    callers   uuid[];
    languages text[];
begin
    -- Wait for a match below that is ending right now, and let none end before
    -- this call can be seen. What is called first, then what calls it, which is
    -- the order of send_to_check and take_back_callers. record.put_unit takes
    -- the first of these locks before it touches the unit, for the same reason.
    perform 1 from codecalc.jobs where unit_id in (select depends_on from changed) order by id for share;
    perform 1 from codecalc.jobs where unit_id in (select unit_id from changed) order by id for no key update;
    -- Statements of their own, so that they see what the locks waited for.
    select array_agg(j.unit_id), array_agg(j.language) into callers, languages
      from codecalc.jobs j where j.unit_id in (select unit_id from changed);
    if callers is not null then
        perform codecalc.send_outdated_to_check(callers, languages);
    end if;
    return null;
end $fn$;
create trigger unit_dependencies_added after insert on codecalc.unit_dependencies
    referencing new table as changed for each statement execute function codecalc.calls_changed();
create trigger unit_dependencies_removed after delete on codecalc.unit_dependencies
    referencing old table as changed for each statement execute function codecalc.calls_changed();

create function codecalc.match_is_current() returns trigger language plpgsql as $fn$
declare
    u codecalc.units;
    p codecalc.projects;
    r record;
begin
    -- One match at a time: see above send_to_check.
    select * into p from codecalc.projects where id = new.project_id for no key update;
    select * into u from codecalc.units where id = new.unit_id for share;
    select runs.*, attempts.job_id into r
      from codecalc.runs join codecalc.attempts on attempts.id = runs.attempt_id
     where runs.id = new.matched_run_id;
    if r.id is null or r.job_id <> new.id or r.verdict <> 'passed' or r.scope <> 'full' then
        raise exception 'only a full, passed run of this job can mark it as matched' using errcode = 'CC001';
    end if;
    if u.cases_source_hash is distinct from u.source_hash then
        raise exception 'the cases are those of an older source; record them again' using errcode = 'CC001';
    end if;
    if r.source_hash <> u.source_hash or r.case_set_hash <> u.case_set_hash
       or r.float_rule <> u.float_rule or r.rules_version <> p.rules_version then
        raise exception 'the source, the cases or the rules changed since this run' using errcode = 'CC001';
    end if;
    if r.built_on <> codecalc.ports_below(new.unit_id, new.language) then
        raise exception 'a port that this one is built on changed since this run' using errcode = 'CC001';
    end if;
    if r.cases_total <> (select count(*) from codecalc.cases c where c.unit_id = u.id)
                      + (select count(*) from codecalc.hidden_cases h where h.unit_id = u.id and h.origin <> 'trap')
       or not exists (select 1 from codecalc.hidden_cases h where h.unit_id = u.id and h.origin = 'trap') then
        -- One text for both, and no number in it.
        raise exception 'the run did not cover the recorded cases, or they have no trap among them'
            using errcode = 'CC001';
    end if;
    if codecalc.waits_for(new.id) is not null then
        raise exception 'a function that this one calls is not matched yet' using errcode = 'CC001';
    end if;
    return new;
end $fn$;
create trigger jobs_match_is_current before insert or update on codecalc.jobs for each row
    when (new.status = 'matched') execute function codecalc.match_is_current();
"""
