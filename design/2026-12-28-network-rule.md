---
title: "Decision: codecalc connects only when asked"
---
**Status:** decided, 2026-12-28. Replaces the decision of 2026-08-08 that
codecalc makes no network calls at all (recorded in `AUDIT.md`, feature notes
8 and 9).

## The rule

codecalc works fully offline, connects only when you ask it to, and never sends
anything you didn't turn on.

There is no exception. `analyze_complexity` used to be one: it downloaded a
grammar the first time it met a language. Since THE-2206 only
`codecalc-prefetch-grammars` and `codecalc setup --write` download grammars.
Until then the tool answers with a simpler method, and says so.

In practice:

1. Every basic tool works with no network, no account and no database.
2. A connection needs a deliberate act: a setting, a command, or a call to a
   tool whose job is to connect. Starting codecalc is not one.
3. What will be sent is stated before it is sent the first time.
4. There is still no telemetry, no model gateway and no API key of ours.

## Why the old rule went

On 2026-08-08 codecalc removed its model client and its documentation lookup.
Both duplicated what the caller, itself a language model, already does better.
"No network calls" was the simplest rule that described the result.

Shared projects do something the caller cannot do for itself: let several
machines keep one record of what a function does, who is porting it and which
ports matched. That record has to live somewhere they can all reach. The reason
for the old rule still holds, so its two removals stand: codecalc still calls no
model and still fetches no documentation.

The old rule was also broader than the code. The Piston and strict providers,
the OAuth issuer lookup and the grammar download all connected. The new rule
describes them correctly as well.

## How it is enforced

| Claim | Test |
|---|---|
| Only named files can import an HTTP client or a socket | `tests/test_offline.py`, every module in every folder |
| Only `codecalc/project/database.py` can import a Postgres driver | the same scan |
| An unconfigured install opens no socket while each basic tool runs, in the server process and the children it forks | `tests/test_default_no_sockets.py` |
| `analyze_complexity` asks for no grammar, with an empty cache or a warm one | `tests/test_default_no_sockets.py` |
| codecalc starts and runs without the driver installed | `tests/test_default_no_sockets.py` |

To let another place connect, add one line to `MAY_IMPORT` in
`tests/test_offline.py`. To add a tool, list it in
`tests/test_default_no_sockets.py` either with arguments to run or as one that
connects.

Neither test sees everything. A source scan misses a name put together at
runtime. The runtime test does not watch the separate processes codecalc starts,
such as the native executor, or a program the caller submits. A connection made
inside a compiled dependency is invisible to both, which is why the grammar
download has a check of its own.

## The driver is an opt-in extra

`pip install 'codecalc[projects]'` brings the Postgres driver. It is not a core
dependency, and it is not part of `codecalc[full]`: `full` is what everybody is
told to install, and most people will never share a project. `codecalc doctor`
shows whether it is present but does not list its absence as something to fix.

The driver is `pg8000`. It is pure Python under the BSD licence, so one package
serves every platform. Checked on 2026-12-28 against Postgres 17, directly and
through PgBouncer 1.24 in transaction mode: certificate and host-name checks,
SCRAM with channel binding (direct connection only), JSONB, `FOR UPDATE SKIP
LOCKED` with 50 workers, error codes, and timeouts all work.

It has one trap. Outside a transaction, a query with parameters takes several
round trips, and a transaction-mode pooler can answer the later ones from a
server connection that holds somebody else's query. With 20 threads, 2,952 of
3,000 answers belonged to another thread, and none raised an error. Inside a
transaction all 3,000 were right. So the driver is confined to one module, and
that module offers transactions only.

## Alternatives considered

- **Keep the old rule and put shared projects in a separate package.** The
  judging that decides whether a port matches is codecalc's own, so the second
  package would be a thin client that always needs the first, with two versions
  to keep in step.
- **`psycopg`.** Equally capable, under the LGPL. It needs a compiled wheel, and
  there is none for Windows on ARM.
- **Make the driver a core dependency.** Simpler to install, but every user
  would carry a database client for a feature that is off.
- **Say "offline by default".** Shorter, but it does not say what turns the
  network on, or that nothing is sent without being asked for.
