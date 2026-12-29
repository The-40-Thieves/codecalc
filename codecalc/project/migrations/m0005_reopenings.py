"""Which reopening of a job a full run belongs to.

An owner's check may take long. One that was handed out before the job was
reopened can be stored after it, so the time a run was stored does not say to
which side it belongs. The number does: it goes out with the check and comes back
with the run.

Runs from before this migration have no number. For those the time decides, as it
did then.
"""

from __future__ import annotations

SQL = """
alter table codecalc.jobs
    add column reopenings   integer not null default 0 constraint jobs_reopenings_not_negative check (reopenings >= 0),
    add column runs_forgotten_before integer not null default 0,
    add constraint jobs_forgets_the_past check (runs_forgotten_before between 0 and reopenings);
comment on column codecalc.jobs.reopenings is 'how often an owner reopened it';
comment on column codecalc.jobs.runs_forgotten_before is
    'full runs of an earlier reopening than this contradict no later one; as reopened_at, for runs with a number';

alter table codecalc.runs
    add column reopening integer constraint runs_reopening_not_negative check (reopening >= 0),
    add constraint runs_reopening_of_full_ones check (reopening is null or scope = 'full');
comment on column codecalc.runs.reopening is
    'jobs.reopenings when this full run was handed out; null for one stored before migration 0005';
"""
