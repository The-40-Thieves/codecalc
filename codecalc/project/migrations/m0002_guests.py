"""What a guest login may see and do.

A guest is any login that does not have the rights of the tables' owner. Rights
come in three layers, and codecalc/project/keys.py hands out the first:
  1. grants: which tables and columns;
  2. row security: which rows, here only those of the guest's own project;
  3. the triggers below: which changes, because a grant to update a column
     allows every value in it.

The owner of the tables passes row security by itself, and the triggers let it
through, so nothing changes for a project without guests.

EVERY TABLE THAT A LATER MIGRATION ADDS is closed to guests until it gets a
grant and a policy. A later function is NOT: Postgres lets everyone execute a
new function, so revoke that in the migration that adds it.

ROW SECURITY DOES NOT KEEP CONTENT SECRET. Postgres looks at rows before a
policy hides them, and EXPLAIN tells how many and how many it expected, which
is enough to spell a value out. A policy here is for what a guest should not
be bothered with or may not change. What it must not learn is in a column or a
table that it has no right to: hidden_cases, units.case_set_hash and the like.
For the same reason a database with a guest holds one project only.

The functions that run with the owner's rights (security definer) read
session_user, which a login cannot change, and fix their search_path, so that a
temporary table or function of the caller cannot stand in for one of theirs.
"""

from __future__ import annotations

SQL = """
revoke execute on all functions in schema codecalc from public;

create function codecalc.is_guest() returns boolean
    language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select not pg_has_role(session_user, c.relowner, 'USAGE') from pg_class c where c.oid = 'codecalc.jobs'::regclass
$fn$;

create function codecalc.guest_projects() returns setof uuid
    language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select project_id from codecalc.members where db_role = session_user::text and access = 'guest'
$fn$;

create function codecalc.is_own_member(member uuid) returns boolean
    language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select exists (select 1 from codecalc.members
                    where id = member and db_role = session_user::text and access = 'guest')
$fn$;

-- units.case_set_hash covers the hidden cases too. A guest who had it could
-- check a guess at one without anybody noticing. It gets a keyed version
-- instead, which changes at the same moments and says nothing else.

create table codecalc.case_set_key (
    only_row boolean primary key default true constraint case_set_key_one_row check (only_row),
    key      text not null default gen_random_uuid()::text || gen_random_uuid()::text
);
insert into codecalc.case_set_key default values;
alter table codecalc.case_set_key enable row level security;

create or replace function codecalc.case_set_version(unit uuid) returns text
    language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select case when not codecalc.is_guest() then u.case_set_hash
                else 'sha256:' || encode(sha256(convert_to(k.key || u.id::text || u.case_set_hash, 'UTF8')), 'hex') end
      from codecalc.units u cross join codecalc.case_set_key k
     where u.id = unit and (not codecalc.is_guest() or u.project_id in (select codecalc.guest_projects()))
$fn$;
comment on function codecalc.case_set_version(uuid) is
    'what a run says it judged: the case_set_hash for an owner, a stand-in for it for a guest';

revoke execute on function codecalc.is_guest(), codecalc.guest_projects(), codecalc.is_own_member(uuid),
    codecalc.case_set_version(uuid) from public;

-- Rows.

create policy cases_guest on codecalc.cases for select
    using (exists (select 1 from codecalc.units u where u.id = cases.unit_id));

alter table codecalc.projects enable row level security;
create policy projects_guest on codecalc.projects for select
    using (id in (select codecalc.guest_projects()));

alter table codecalc.members enable row level security;
create policy members_guest on codecalc.members for select
    using (project_id in (select codecalc.guest_projects()));
create policy members_guest_self on codecalc.members for update
    using (codecalc.is_own_member(id)) with check (codecalc.is_own_member(id));

alter table codecalc.units enable row level security;
create policy units_guest on codecalc.units for select
    using (project_id in (select codecalc.guest_projects()));

alter table codecalc.unit_dependencies enable row level security;
create policy unit_dependencies_guest on codecalc.unit_dependencies for select
    using (exists (select 1 from codecalc.units u where u.id = unit_dependencies.unit_id));

alter table codecalc.jobs enable row level security;
create policy jobs_guest on codecalc.jobs for select
    using (project_id in (select codecalc.guest_projects()));
create policy jobs_guest_change on codecalc.jobs for update
    using (project_id in (select codecalc.guest_projects()))
    with check (project_id in (select codecalc.guest_projects()));

alter table codecalc.attempts enable row level security;
create policy attempts_guest on codecalc.attempts for select
    using (exists (select 1 from codecalc.jobs j where j.id = attempts.job_id));
create policy attempts_guest_add on codecalc.attempts for insert
    with check (codecalc.is_own_member(member_id));

-- Full runs are not for guests, but that is all this is: their number can be
-- found out. Nothing about a hidden case may be in one; 0001 checks the part
-- that could name it.
alter table codecalc.runs enable row level security;
create policy runs_guest on codecalc.runs for select
    using (scope = 'visible' and exists (select 1 from codecalc.attempts a where a.id = runs.attempt_id));
create policy runs_guest_add on codecalc.runs for insert
    with check (scope = 'visible' and codecalc.is_own_member(member_id));

-- Notes: read those of the project, and add one in one's own name. No policy to
-- change or delete, and no such right either; an ended one goes by itself.
alter table codecalc.doc_notes enable row level security;
create policy doc_notes_guest on codecalc.doc_notes for select
    using (project_id in (select codecalc.guest_projects()));
create policy doc_notes_guest_add on codecalc.doc_notes for insert
    with check (project_id in (select codecalc.guest_projects()) and codecalc.is_own_member(saved_by));

-- Where every machine has a guest's key, nobody else would delete them, and an
-- ended one would stand in the way of a new one. Only a guest needs this.
create function codecalc.delete_ended_notes() returns void
    language sql security definer set search_path = pg_catalog, pg_temp as $fn$
    delete from codecalc.doc_notes
     where expires_at <= clock_timestamp() and project_id in (select codecalc.guest_projects())
$fn$;
revoke execute on function codecalc.delete_ended_notes() from public;

-- One project, if there is a guest. See the top of this file.

create function codecalc.guests_are_alone() returns trigger
    language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
begin
    -- One at a time, or a project and a guest that are added at the same moment
    -- would not see each other.
    lock table codecalc.projects in share row exclusive mode;
    -- The second half finds a login that has lost its member.
    if (exists (select 1 from codecalc.members m join pg_roles r on r.rolname = m.db_role where m.access = 'guest')
        or exists (select 1 from pg_roles r where r.rolname ~ '^codecalc_guest_[0-9a-f]{16}$'
                                              and has_schema_privilege(r.oid, 'codecalc', 'usage')))
       and (select count(*) from codecalc.projects) > 1 then
        raise exception 'a guest could learn about the other projects in the same database; use one database for each project'
            using errcode = '42501';
    end if;
    return null;
end $fn$;
create trigger projects_guests_alone after insert on codecalc.projects
    for each statement execute function codecalc.guests_are_alone();
create trigger members_guests_alone after insert or update of access, db_role on codecalc.members
    for each statement execute function codecalc.guests_are_alone();

-- The member is how a guest's login is found again. Without it the login would
-- be forgotten and still work, so the login goes first: keys.remove_guests.

create function codecalc.guest_login_goes_first() returns trigger
    language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
begin
    if exists (select 1 from codecalc.members m join pg_roles r on r.rolname = m.db_role
                where m.access = 'guest' and (tg_op = 'TRUNCATE' or m.id = old.id)
                  -- Not a login with the owner's own rights, whatever its member says.
                  and not pg_has_role(r.oid, (select relowner from pg_class where oid = 'codecalc.jobs'::regclass), 'USAGE'))
    then
        raise exception 'this guest still has a login; take that away first (remove_guests)' using errcode = '42501';
    end if;
    return case tg_op when 'UPDATE' then new else old end;
end $fn$;
create trigger members_guest_deleted before delete on codecalc.members for each row
    when (old.access = 'guest') execute function codecalc.guest_login_goes_first();
create trigger members_guest_changed before update on codecalc.members for each row
    when (old.access = 'guest' and (new.id, new.project_id, new.access, new.db_role)
          is distinct from (old.id, old.project_id, old.access, old.db_role))
    execute function codecalc.guest_login_goes_first();
create trigger members_emptied before truncate on codecalc.members
    for each statement execute function codecalc.guest_login_goes_first();

-- Changes.

-- With tries_at_claim, the numbered attempts of a claim say what tries_used has
-- to be now.

create function codecalc.claim_starts() returns trigger
    language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
begin
    new.tries_at_claim := new.tries_used;
    return new;
end $fn$;
create trigger jobs_claim_starts before update on codecalc.jobs for each row
    when (new.claim_number is distinct from old.claim_number) execute function codecalc.claim_starts();

create function codecalc.counted_tries(job uuid, claim bigint) returns bigint
    language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select count(*) from codecalc.attempts a
     where a.job_id = job and a.claim_number = claim and a.try_number is not null
$fn$;

create function codecalc.guest_changes_job() returns trigger
    language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
declare
    allowed integer;
    fits    boolean;
begin
    if not codecalc.is_guest() then
        return new;
    end if;
    select tries_per_job into allowed from codecalc.projects where id = old.project_id;

    if new.status = 'claimed' and new.claim_number = old.claim_number + 1 then
        -- claim. jobs_claim_starts has already set tries_at_claim.
        fits := not exists (select 1 from codecalc.not_free(old, true))
            and new.tries_used = case when old.status = 'stale' then 0 else old.tries_used end
            and new.empty_claims = old.empty_claims + 1
            and new.needs_person_reason is not distinct from old.needs_person_reason
            and exists (select 1 from codecalc.members m
                         where m.id = new.holder and m.project_id = old.project_id
                           and codecalc.is_own_member(m.id));
    elsif old.status = 'claimed' and new.claim_number = old.claim_number and codecalc.is_own_member(old.holder)
          -- Every numbered attempt of this claim is a try, no more and no fewer.
          and new.tries_used = old.tries_at_claim + codecalc.counted_tries(old.id, old.claim_number) then
        if new.status = 'open' or (new.status = 'needs_person' and new.tries_used = old.tries_used) then
            -- release; also after the lease has ended, if nobody else has the
            -- job. After ten claims without a result it goes to a person.
            fits := new.tries_used = old.tries_used and new.empty_claims = old.empty_claims
                and case new.status
                    when 'open' then new.needs_person_reason is not distinct from old.needs_person_reason
                    else old.empty_claims >= 10 and length(new.needs_person_reason) <= 500 end;
        elsif new.tries_used = old.tries_used then
            -- renew. An attempt that does not count as a try is a result, too.
            -- The row is locked here, so this is the time that counts.
            fits := old.lease_until > clock_timestamp() and new.status = 'claimed' and new.holder = old.holder
                and new.needs_person_reason is not distinct from old.needs_person_reason
                and (new.empty_claims = old.empty_claims
                     or (new.empty_claims = 0
                         and exists (select 1 from codecalc.attempts a
                                      where a.job_id = old.id and a.claim_number = old.claim_number
                                        and a.member_id = old.holder)));
        else
            -- the end of a try. now() is when the transaction began: a lease
            -- that ends after the caller checked it must not fail here.
            fits := old.lease_until > now() and new.tries_used = old.tries_used + 1 and new.empty_claims = 0
                and case new.status
                    when 'claimed' then new.holder = old.holder
                        and new.needs_person_reason is not distinct from old.needs_person_reason
                    when 'needs_person' then new.tries_used >= allowed and length(new.needs_person_reason) <= 500
                    when 'checking' then new.needs_person_reason is null
                        and exists (
                            select 1 from codecalc.runs r
                              join codecalc.attempts a on a.id = r.attempt_id
                              join codecalc.units u on u.id = old.unit_id
                              join codecalc.projects p on p.id = old.project_id
                             where a.job_id = old.id and a.claim_number = old.claim_number
                               and a.member_id = old.holder and a.try_number is not null
                               and r.verdict = 'passed' and r.source_hash = u.source_hash
                               and u.cases_source_hash = u.source_hash
                               and r.case_set_hash = u.case_set_hash and r.float_rule = u.float_rule
                               and r.rules_version = p.rules_version)
                    else false end;
        end if;
    end if;
    if new.lease_until > clock_timestamp() + interval '10 minutes' then
        fits := false;
    end if;
    if fits is not true then
        raise exception 'a guest may only claim a free job, and renew, release or finish its own claim'
            using errcode = '42501';
    end if;
    return new;
end $fn$;
create trigger jobs_guest before update on codecalc.jobs
    for each row execute function codecalc.guest_changes_job();

create function codecalc.guest_adds_attempt() returns trigger
    language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
declare
    j codecalc.jobs;
begin
    if not codecalc.is_guest() then
        return new;
    end if;
    select jobs.* into j from codecalc.jobs join codecalc.members m on m.project_id = jobs.project_id
     where jobs.id = new.job_id and m.id = new.member_id and codecalc.is_own_member(m.id);
    if j.id is null or new.claim_number not between 1 and j.claim_number then
        raise exception 'a guest may only add an attempt of its own to a job that was handed out'
            using errcode = '42501';
    end if;
    if new.try_number is not null
       and (j.status <> 'claimed' or j.holder is distinct from new.member_id or j.claim_number <> new.claim_number
            or j.lease_until <= now()
            or new.try_number <> (select coalesce(max(a.try_number), 0) + 1 from codecalc.attempts a
                                   where a.job_id = new.job_id)) then
        raise exception 'an attempt only counts as the next try of a claim that its member holds'
            using errcode = '42501';
    end if;
    return new;
end $fn$;
create trigger attempts_guest before insert on codecalc.attempts
    for each row execute function codecalc.guest_adds_attempt();

-- At the end of the transaction, because the attempt comes before the job.
create function codecalc.guest_counts_attempt() returns trigger
    language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
begin
    if codecalc.is_guest() and not exists (
            select 1 from codecalc.jobs j
             where j.id = new.job_id and j.claim_number = new.claim_number
               and j.tries_used = j.tries_at_claim + codecalc.counted_tries(j.id, j.claim_number)) then
        raise exception 'an attempt with a try number has to raise the tries of its job' using errcode = '42501';
    end if;
    return null;
end $fn$;
create constraint trigger attempts_guest_counted after insert on codecalc.attempts
    deferrable initially deferred for each row
    when (new.try_number is not null) execute function codecalc.guest_counts_attempt();

create function codecalc.guest_adds_run() returns trigger
    language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
declare
    unit uuid;
begin
    if not codecalc.is_guest() then
        return new;
    end if;
    select j.unit_id into unit from codecalc.attempts a join codecalc.jobs j on j.id = a.job_id
     where a.id = new.attempt_id and a.member_id = new.member_id and codecalc.is_own_member(a.member_id);
    if unit is null or new.scope <> 'visible' or new.trap_caught is not null then
        raise exception 'a guest may only add a run of the visible cases to its own attempt' using errcode = '42501';
    end if;
    -- With its attempt, or while it still works on that. Later the callers of this
    -- function may wait for an owner's check, and a run would let them go on.
    -- An attempt's created_at is when its transaction began, and no guest sets it.
    if not exists (select 1 from codecalc.attempts a join codecalc.jobs j on j.id = a.job_id
                    where a.id = new.attempt_id and (a.created_at = now()
                          or (j.status = 'claimed' and j.holder = a.member_id and j.claim_number = a.claim_number
                              and j.lease_until > clock_timestamp()))) then
        raise exception 'a guest may only add a run together with its attempt, or while it holds that claim'
            using errcode = '42501';
    end if;
    -- Anything but the current version is stored as that, never as given: a
    -- guest that sent a real hash could otherwise learn whether it was right.
    if new.case_set_hash = codecalc.case_set_version(unit) then
        select u.case_set_hash into new.case_set_hash from codecalc.units u where u.id = unit;
    else
        new.case_set_hash := 'not current';
    end if;
    return new;
end $fn$;
create trigger runs_guest before insert on codecalc.runs
    for each row execute function codecalc.guest_adds_run();

revoke execute on function codecalc.claim_starts(), codecalc.counted_tries(uuid, bigint),
    codecalc.guest_changes_job(), codecalc.guest_adds_attempt(), codecalc.guest_counts_attempt(),
    codecalc.guest_adds_run(), codecalc.guests_are_alone(), codecalc.guest_login_goes_first() from public;
"""
