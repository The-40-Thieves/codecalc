"""Which inputs an agent may have seen, so that they are never held back later,
and which were held back, so that they are not shown without the owner's word.

A case that is replaced is deleted, so `cases` alone forgets that its input was
visible, and `hidden_cases` that it was held back. Kept by triggers, so that no
writer can leave it out. Only a hash:
the input may have been removed because of what is in it. Guests get no right on
these tables; the unit's id in the hash keeps equal inputs of two units apart.
"""

from __future__ import annotations

SQL = """
create table codecalc.shown_inputs (
    unit_id uuid not null references codecalc.units on delete cascade,
    hash    text not null constraint shown_inputs_hash_form check (hash ~ '^[0-9a-f]{64}$'),
    primary key (unit_id, hash)
);
comment on column codecalc.shown_inputs.hash is 'sha256 of "<unit id>:<input>"';
alter table codecalc.shown_inputs enable row level security;

insert into codecalc.shown_inputs (unit_id, hash)
    select distinct unit_id, encode(sha256(convert_to(unit_id::text || ':' || input, 'UTF8')), 'hex')
      from codecalc.cases;

create function codecalc.input_was_shown() returns trigger language plpgsql as $fn$
begin
    insert into codecalc.shown_inputs (unit_id, hash)
        select distinct unit_id, encode(sha256(convert_to(unit_id::text || ':' || input, 'UTF8')), 'hex')
          from added
        on conflict do nothing;
    return null;
end $fn$;
revoke execute on function codecalc.input_was_shown() from public;
create trigger cases_were_shown after insert on codecalc.cases
    referencing new table as added for each statement execute function codecalc.input_was_shown();

create table codecalc.held_inputs (
    unit_id uuid not null references codecalc.units on delete cascade,
    hash    text not null constraint held_inputs_hash_form check (hash ~ '^[0-9a-f]{64}$'),
    primary key (unit_id, hash)
);
comment on column codecalc.held_inputs.hash is 'as in shown_inputs; an input that is in both was shown';
alter table codecalc.held_inputs enable row level security;

-- A trap's input is that of another case, which counts instead.
create function codecalc.input_was_held() returns trigger language plpgsql as $fn$
begin
    insert into codecalc.held_inputs (unit_id, hash)
        select distinct unit_id, encode(sha256(convert_to(unit_id::text || ':' || input, 'UTF8')), 'hex')
          from added where origin <> 'trap'
        on conflict do nothing;
    return null;
end $fn$;
revoke execute on function codecalc.input_was_held() from public;
insert into codecalc.held_inputs (unit_id, hash)
    select distinct unit_id, encode(sha256(convert_to(unit_id::text || ':' || input, 'UTF8')), 'hex')
      from codecalc.hidden_cases where origin <> 'trap';
create trigger hidden_cases_were_held after insert on codecalc.hidden_cases
    referencing new table as added for each statement execute function codecalc.input_was_held();
"""
