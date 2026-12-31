"""The connection to a project's Postgres database, against a real one.

Everything that touches data runs twice when PgBouncer is installed: directly,
and through it in transaction mode, which is how Neon's pooled address behaves.
"""

from __future__ import annotations

import collections
import datetime as dt
import decimal
import functools
import hashlib
import pathlib
import re
import select
import socket
import ssl
import struct
import sys
import threading
import time
import traceback
import uuid
from base64 import b64encode
from urllib.parse import quote, urlsplit, urlunsplit

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _frames import in_frames
from _project_db import (
    has_pooler,
    new_database,
    password_of,
    query,
    require_postgres,
    tls_files,
    tls_url,
    with_password,
)

require_postgres()

from codecalc.project import database, errors, migrations
from codecalc.project.database import Address, Database, migrate, to_json
from codecalc.project.secret import Secret

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def raised(kind, work, *args) -> BaseException | None:
    """What `work(*args)` raised if it is a `kind`; None, and a note, if not."""
    try:
        work(*args)
    except kind as exc:
        return exc
    except Exception as exc:
        print(f"     (raised {type(exc).__name__}: {exc})")
    return None


def ask(db: Database, sql: str, *params):
    with db.transaction() as tx:
        return tx.rows(sql, *params)


NEW_PROJECT = ("insert into codecalc.projects (name, source_language, rules_version) "
               "values (%s, 'python3', 1) returning id")


class Proxy:
    """Passes bytes to the server until told to `cut` or to stall. With
    `cut_on`, it cuts the moment those bytes come from the client, before
    (`forward=False`) or after passing them on."""

    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        self.target = (parts.hostname, parts.port)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = urlunsplit(parts._replace(
            netloc=parts.netloc.replace(f":{parts.port}", f":{self.listener.getsockname()[1]}")))
        self.opened = 0
        self.cut_on: bytes | None = None
        self.forward = False
        self.stalled = False
        self.pairs: list[tuple[socket.socket, socket.socket]] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            self.opened += 1
            server = socket.create_connection(self.target)
            self.pairs.append((client, server))
            threading.Thread(target=self._pass, args=(client, server), daemon=True).start()

    def _pass(self, client: socket.socket, server: socket.socket) -> None:
        try:
            while True:
                for s in select.select([client, server], [], [])[0]:
                    data = s.recv(65536)
                    if not data:
                        raise OSError
                    while self.stalled:
                        time.sleep(0.05)
                    if s is client and self.cut_on and self.cut_on in data:
                        self.cut_on = None
                        if self.forward:
                            server.sendall(data)
                            time.sleep(0.3)
                        raise OSError
                    (server if s is client else client).sendall(data)
        except (OSError, ValueError):
            client.close()
            server.close()

    def cut(self) -> None:
        for pair in self.pairs:
            for s in pair:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.pairs.clear()


class MineError(Exception):
    pass


def transactions(label: str, url: str) -> None:
    db = Database(Address.parse(url))
    with db.transaction() as tx:
        first = tx.value(NEW_PROJECT, "kept")
        check(f"{label}: a transaction sees its own work", tx.value("select count(*) from codecalc.projects") == 1)
        check(f"{label}: nobody else does yet", query(url, "select count(*) from codecalc.projects") == [(0,)])
    check(f"{label}: leaving the block commits", query(url, "select name from codecalc.projects") == [("kept",)])

    def fail():
        with db.transaction() as tx:
            tx.execute(NEW_PROJECT, "lost")
            raise MineError
    check(f"{label}: an exception rolls back and is raised unchanged", raised(MineError, fail) is not None
          and query(url, "select count(*) from codecalc.projects") == [(1,)])

    def swallowed():
        with db.transaction() as tx:
            tx.execute(NEW_PROJECT, "half")
            try:
                tx.execute("select 1/0")
            except errors.QueryFailed:
                pass
    exc = raised(errors.QueryFailed, swallowed)
    check(f"{label}: a swallowed error is raised at commit, not lost", exc is not None and exc.sqlstate == "22012"
          and query(url, "select count(*) from codecalc.projects") == [(1,)], f"-> {exc!r}")

    with db.transaction() as tx:
        try:
            with tx.savepoint():
                tx.execute(NEW_PROJECT, "undone")
                tx.execute("select 1/0")
        except errors.QueryFailed:
            pass
        with tx.savepoint():
            tx.execute(NEW_PROJECT, "second")
    check(f"{label}: a savepoint undoes only its own part",
          query(url, "select name from codecalc.projects order by created_at") == [("kept",), ("second",)])
    for sql in ("commit", " COMMIT; ", "rollback", "begin", "end", "abort", "start transaction", "select 1; commit",
                "-- why\ncommit", "/* a */ commit and chain", "prepare transaction 'x'", "select ';'; rollback"):
        with db.transaction() as tx:
            check(f"{label}: ending or starting a transaction by hand is refused: {sql!r}",
                  raised(ValueError, tx.execute, sql) is not None and tx.value("select 1") == 1)
    with db.transaction() as tx:
        for sql in ("do $$ begin perform 1; end $$", "do $x$ begin perform 1; begin perform 2; end; end $x$",
                    "select 'a; commit'", 'select 1 as "x; commit"', "select 1 as begin_at -- ; commit",
                    "select 'it''s; commit'"):
            check(f"{label}: ...and this is not that: {sql!r}", tx.execute(sql) >= 0)
    with db.transaction() as tx:
        pass
    check(f"{label}: a finished transaction cannot be used", raised(RuntimeError, tx.execute, "select 1") is not None)

    quick = Database(Address.parse(url), statement_timeout_s=0.3, lock_timeout_s=0.2)
    began = time.monotonic()
    check(f"{label}: a slow statement is TimedOut", raised(errors.TimedOut, ask, quick, "select pg_sleep(5)") is not None
          and time.monotonic() - began < 2)
    with db.transaction() as tx:
        tx.execute("update codecalc.projects set name = 'locked' where id = %s", first)
        check(f"{label}: waiting too long for a lock is TimedOut", raised(
            errors.TimedOut, ask, quick, "update codecalc.projects set name = 'other' where id = %s returning id",
            first) is not None)


def values(label: str, url: str) -> None:
    db = Database(Address.parse(url))
    zone = dt.timezone(dt.timedelta(hours=-5))
    given = {"int8": 2**63 - 1, "text": "é\u2028'\"\\%s", "bytea": b"\0\xff", "bool": False, "uuid": uuid.uuid4(),
             "numeric": decimal.Decimal("0.10"), "float8": 0.1,
             "timestamptz": dt.datetime(2026, 12, 28, 23, 59, 59, 123456, tzinfo=zone),
             "text[]": ["a", 'b"\\', "null", "", "{x,y}", " é", None], "bool[]": [True, False],
             "int[]": [[1, 2], [3, 4]], "bytea[]": [b"\0\\"], "uuid[]": [uuid.uuid4()]}
    with db.transaction() as tx:
        for kind, value in given.items():
            got = tx.value(f"select %s::{kind}", value)
            check(f"{label}: {kind} round trip", got == value and type(got) is type(value), f"-> {got!r}")
        check(f"{label}: null", tx.value("select %s::text", None) is None)
        check(f"{label}: now() is aware and is the transaction's",
              tx.now().tzinfo is not None and tx.now() == tx.value("select now()"))
        nested = {"big": 2**70, "f": 0.1, "s": "é\\u0000", "n": None, "l": [1, {"a": True}]}
        check(f"{label}: jsonb round trip", tx.value("select %s::jsonb", to_json(nested)) == nested)
        check(f"{label}: rows are dictionaries",
              tx.rows("select 1 as a, %s::text as b union all select 2, 'z' order by a", "y")
              == [{"a": 1, "b": "y"}, {"a": 2, "b": "z"}])
        check(f"{label}: a literal percent, with and without parameters",
              tx.value("select 'a%%b' || %s::text", "c") == "a%bc" and tx.value("select 'a%b'") == "a%b")
        check(f"{label}: execute counts rows", tx.execute(NEW_PROJECT, "one") == 1
              and tx.execute("update codecalc.projects set name = %s where id = %s", "x", uuid.uuid4()) == 0
              and tx.execute("create table codecalc.scratch (a int)") == 0)
        check(f"{label}: row() and value() are None for no row",
              tx.row("select 1 as a where false") is None and tx.value("select 1 where false") is None)
        check(f"{label}: row() refuses two", raised(ValueError, tx.row, "select generate_series(1, 2)") is not None)
        check(f"{label}: two columns of one name are refused",
              raised(ValueError, tx.rows, "select 1 as a, 2 as a") is not None)
        # A value the driver cannot send would leave half a conversation on the
        # connection, so these are refused before anything is sent.
        for name, bad in {"a dict": {}, "a lone surrogate": "\ud800", "U+0000": "a\0b", "a Secret": Secret("k-e-y"),
                          "a naive datetime": dt.datetime(2026, 1, 1),
                          "U+0000 in a list": ["\0"], "an integer Python will not print": 10**5000,
                          "a list of one": [10**5000], "an object": object()}.items():
            check(f"{label}: {name} is refused as a parameter",
                  raised((TypeError, ValueError), tx.execute, "select %s::text", bad) is not None)
        check(f"{label}: a wrong number of parameters is refused",
              raised(ValueError, tx.execute, "select %s::text, %s::text", "a") is not None
              and raised(ValueError, tx.execute, "select %s::text", "a", "b") is not None
              and raised(ValueError, tx.execute, "select %s::text like 'a%'", "a") is not None)
    check(f"{label}: settings are the transaction's own", (settings := ask(
        db, "select current_setting('statement_timeout') as s, current_setting('TimeZone') as z, "
            "current_setting('search_path') as p, current_setting('transaction_isolation') as i")[0])
        == {"s": "15s", "z": "UTC", "p": "pg_catalog, pg_temp", "i": "read committed"}, f"-> {settings}")


def too_long(label: str, url: str) -> None:
    """A number that Python will not turn into text or back. Anybody who may
    write jsonb can store one."""
    db = Database(Address.parse(url))
    for sql in ("""select '{"node": 1e6000}'::jsonb as v""", "select '[1, [-1e5000]]'::jsonb as v", "select ('1' || repeat('0', 5000))::json as v"):
        exc = raised(errors.Unreadable, ask, db, sql)
        check(f"{label}: a number that is too long is refused, with a code", exc is not None and exc.code == "validation"
              and "0000" not in str(exc), f"-> {exc!r}")
    check(f"{label}: ...and the next question gets its own answer", ask(db, "select '{\"n\": 1e300}'::jsonb as v") == [{"v": {"n": 10**300}}])


def failures(label: str, url: str) -> None:
    db = Database(Address.parse(url))
    say = "do $$ begin raise exception 'x' using errcode = '{}'; end $$"
    for sql, kind, attr, want in (
            ("select 1/0", errors.QueryFailed, "sqlstate", "22012"),
            ("insert into codecalc.projects (name, source_language, rules_version) values ('', 'x', 1)",
             errors.ConstraintBroken, "constraint", "projects_name_length"),
            ("insert into codecalc.projects (source_language, rules_version) values ('x', 1)",
             errors.ConstraintBroken, "constraint", ""),
            (say.format("40001"), errors.Conflict, "retryable", True),
            (say.format("CC001"), errors.NotCurrent, "retryable", False),
            (say.format("CC002"), errors.ConstraintBroken, "retryable", False),
            (say.format("53100"), errors.RecordFull, "retryable", False),
            (say.format("42501"), errors.NotAllowed, "retryable", False),
            (say.format("57P01"), errors.Unavailable, "outcome_unknown", False)):
        exc = raised(kind, ask, db, sql)
        check(f"{label}: {kind.__name__}, {attr} {want!r}", exc is not None and getattr(exc, attr) == want, f"-> {exc!r}")
        check(f"{label}: ...with nothing of the driver behind it",
              exc is not None and exc.__cause__ is None and exc.__context__ is None)

    calls: list = []

    def conflicted(tx):
        calls.append(1)
        tx.execute(NEW_PROJECT, "again")
        if len(calls) < 3:
            tx.execute(say.format("40P01"))
        return "done"
    check(f"{label}: run() repeats after a conflict, and saves once", db.run(conflicted) == "done" and len(calls) == 3
          and query(url, "select count(*) from codecalc.projects where name = 'again'") == [(1,)])
    calls.clear()
    check(f"{label}: ...but not more often than asked",
          raised(errors.Conflict, functools.partial(db.run, conflicted, attempts=2)) is not None and len(calls) == 2)
    calls.clear()

    def broken(tx):
        calls.append(1)
        tx.execute("select 1/0")
    check(f"{label}: ...and not after any other error",
          raised(errors.QueryFailed, db.run, broken) is not None and len(calls) == 1)


def threads_share(label: str, url: str) -> None:
    """The trap that database.py exists for. Outside a transaction this gives
    other threads' answers through a pooler; here none may."""
    db = Database(Address.parse(url))
    tally: collections.Counter = collections.Counter()

    def work(me: int) -> None:
        for n in range(60):
            try:
                with db.transaction() as tx:
                    tally[tx.row(f"select {me} as me, %s::int as n", n) == {"me": me, "n": n}] += 1
            except errors.ProjectError as exc:
                tally[type(exc).__name__] += 1
    threads = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    check(f"{label}: 20 threads share one Database and get their own answers", tally == {True: 1200}, f"-> {dict(tally)}")
    check(f"{label}: no prepared statement is left behind",
          ask(db, "select count(*) as n from pg_prepared_statements") == [{"n": 0}])
    db.close()
    check(f"{label}: a closed Database can be used again", ask(db, "select 1 as a") == [{"a": 1}])


def drops(label: str, url: str) -> None:
    proxy = Proxy(url)
    db = Database(Address.parse(proxy.url))
    count = "select count(*) from codecalc.projects where name = '{}'"
    ask(db, "select 1")
    ask(db, "select 1")
    check(f"{label}: an idle connection is used again", proxy.opened == 1, f"-> {proxy.opened}")
    proxy.cut()
    check(f"{label}: ...and replaced when it died meanwhile", ask(db, "select 1 as a") == [{"a": 1}]
          and proxy.opened == 2, f"-> {proxy.opened}")

    def cut_inside():
        with db.transaction() as tx:
            tx.execute(NEW_PROJECT, "cut")
            proxy.cut()
            tx.execute("select 1")
    exc = raised(errors.Unavailable, cut_inside)
    check(f"{label}: a drop inside a transaction is Unavailable, may be tried again, and saved nothing",
          exc is not None and exc.retryable and not exc.outcome_unknown
          and query(url, count.format("cut")) == [(0,)], f"-> {exc!r}")

    calls: list = []

    def cut_commit(tx, name, forward):
        calls.append(1)
        tx.execute(NEW_PROJECT, name)
        proxy.forward, proxy.cut_on = forward, b"commit"
    for forward, name in ((False, "not-saved"), (True, "saved")):
        calls.clear()
        exc = raised(errors.Unavailable, db.run, functools.partial(cut_commit, name=name, forward=forward))
        saved = query(url, count.format(name))[0][0]
        check(f"{label}: a drop while committing says the outcome is unknown (this one was {name.replace('-', ' ')})",
              exc is not None and exc.outcome_unknown and not exc.retryable and saved == forward, f"-> {exc!r} {saved}")
        check(f"{label}: ...and run() does not repeat it", len(calls) == 1, f"-> {len(calls)}")

    slow = Database(Address.parse(proxy.url), connect_timeout_s=1, statement_timeout_s=0.5)
    waited: list[float] = []

    def silence():
        with slow.transaction() as tx:
            proxy.stalled = True
            began = time.monotonic()
            first = raised(errors.Unavailable, tx.execute, "select 1")
            waited.append(time.monotonic() - began if first else 99)
            proxy.stalled = False
            second = raised(errors.Unavailable, tx.execute, "select 1")
            waited.append(0 if second else 99)
    exc = raised(errors.Unavailable, silence)
    check(f"{label}: a network that goes silent does not hang", waited[0] < 8, f"-> {waited[0]:.1f} s")
    check(f"{label}: ...the dead transaction refuses more work", waited[1] == 0)
    check(f"{label}: ...and cannot be mistaken for saved", exc is not None and not exc.outcome_unknown, f"-> {exc!r}")


HALVES = [("direct", False), *([("pooled", True)] if has_pooler() else [])]
for label, pooled in HALVES:
    for part in (transactions, values, too_long, failures, threads_share, drops):
        print(f"\n── {label}: {part.__name__} " + "─" * 30)
        part(label, new_database(pooled=pooled))
if len(HALVES) == 1:
    print("SKIP the pooled half: pgbouncer is not installed")

# ═══ who is at the other end ═══════════════════════════════════════════════
print("\n── connecting " + "─" * 40)
url = new_database()
OWNER_PASSWORD = password_of(url)       # also on a server that these tests did not start
key = quote(OWNER_PASSWORD, safe="")
for label, pooled in HALVES:
    exc = raised(errors.AccessRefused, ask, Database(Address.parse(
        with_password(new_database(pooled=pooled), "SECRETwrong"))), "select 1")
    shown = "".join(traceback.format_exception(exc)) if exc else ""
    check(f"{label}: a wrong password is AccessRefused", exc is not None, f"-> {exc!r}")
    check(f"{label}: ...and no key is in the traceback", exc is not None
          and not any(k in shown for k in ("SECRETwrong", OWNER_PASSWORD, key)))
    check(f"{label}: ...nor in a frame of it", exc is not None and not in_frames(exc, "SECRETwrong", __file__),
          f"-> {in_frames(exc, 'SECRETwrong', __file__)}")
    exc = raised(errors.QueryFailed, ask, Database(Address.parse(new_database(pooled=pooled))), "select 1/0")
    check(f"{label}: nor in a frame of a later error, which holds the connection",
          exc is not None and not in_frames(exc, OWNER_PASSWORD, __file__), f"-> {in_frames(exc, OWNER_PASSWORD, __file__)}")
check("no password at all is AccessRefused",
      raised(errors.AccessRefused, ask, Database(Address.parse(with_password(url, None))), "select 1") is not None)
check("a database that does not exist is AddressInvalid", raised(
    errors.AddressInvalid, ask, Database(Address.parse(url.replace("codecalc_test_", "nope_"))), "select 1") is not None)
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    closed = s.getsockname()[1]
exc = raised(errors.Unavailable, ask, Database(Address.parse(f"postgresql://u:SECRETpw@127.0.0.1:{closed}/d")), "select 1")
check("a closed port is Unavailable, without the key", exc is not None and "SECRET" not in repr(exc), f"-> {exc!r}")
silent = socket.create_server(("127.0.0.1", 0))
began = time.monotonic()
check("a server that says nothing is Unavailable within the connect timeout", raised(errors.Unavailable, ask, Database(
    Address.parse(f"postgresql://u:p1@127.0.0.1:{silent.getsockname()[1]}/d"), connect_timeout_s=0.5), "select 1")
    is not None and time.monotonic() - began < 3)
check("making a Database connects to nothing", Database(Address.parse(url)).address.port == urlsplit(url).port)

good = tls_url(url)
if good is None:
    print("SKIP TLS: the server is not one this process started")
else:
    check("TLS with a checked certificate works", ask(Database(Address.parse(good)),
          "select ssl from pg_stat_ssl where pid = pg_backend_pid()") == [{"ssl": True}])
    check("channel binding, when the address asks for it",
          ask(Database(Address.parse(good + "&channel_binding=require")), "select 1 as a") == [{"a": 1}])
    other_name = tls_url(url, host="127.0.0.1")
    for name, bad in {"a certificate for another name": other_name,
                      "...also with sslmode=require": other_name.replace("verify-full", "require"),
                      "a CA the system does not know": good.split("&")[0]}.items():
        exc = raised(errors.UntrustedServer, ask, Database(Address.parse(bad)), "select 1")
        check(f"UntrustedServer: {name}", exc is not None)
        check("...and no key in a frame", exc is not None and not in_frames(exc, OWNER_PASSWORD, __file__),
              f"-> {in_frames(exc, OWNER_PASSWORD, __file__)}")
check("a CA file that is not there is AddressInvalid", raised(errors.AddressInvalid, ask, Database(Address.parse(
    "postgresql://u@localhost/d?sslmode=verify-full&sslrootcert=/no/such/file")), "select 1") is not None)
if has_pooler() and tls_files():      # ours has no TLS; another one may
    check("UntrustedServer: no TLS, though the address wants it", raised(errors.UntrustedServer, ask, Database(
        Address.parse(new_database(pooled=True).replace("sslmode=disable", "sslmode=require"))), "select 1") is not None)


def fake_server(answer: bytes) -> tuple[int, list[bytes]]:
    """Speaks just enough Postgres to ask for a password. What it was sent."""
    listener = socket.create_server(("127.0.0.1", 0))
    got: list[bytes] = []

    def serve() -> None:
        client, _ = listener.accept()
        with client:
            client.settimeout(2)
            client.recv(4096)
            client.sendall(answer)
            try:
                got.append(client.recv(4096))
            except OSError:
                pass
    threading.Thread(target=serve, daemon=True).start()
    return listener.getsockname()[1], got


is_loopback = database._is_loopback
for name, ask_for in (("in clear text", b"R\0\0\0\x08\0\0\0\x03"), ("as MD5", b"R\0\0\0\x0c\0\0\0\x05salt")):
    port, got = fake_server(ask_for)
    far = Address(host="127.0.0.1", port=port, database="d", user="u", password=Secret("SECRETpw"), tls=False)
    try:
        # As if it were a far host: on this machine any login method is fine.
        database._is_loopback = lambda host: False
        exc = raised(errors.UntrustedServer, ask, Database(far, connect_timeout_s=2), "select 1")
    finally:
        database._is_loopback = is_loopback
    time.sleep(0.2)
    check(f"without TLS, a password asked for {name} is not sent",
          exc is not None and not any(b"SECRET" in g or g.startswith(b"p") for g in got), f"-> {exc!r} {got}")
    check("...and is in no frame", exc is not None and not in_frames(exc, "SECRET", __file__),
          f"-> {in_frames(exc, 'SECRET', __file__)}")


# ═══ a server with a good certificate that does not know the password ═══════
def says(kind: bytes, code: int, data: bytes = b"") -> bytes:
    return kind + struct.pack("!ii", len(data) + 8, code) + data


OFFER = says(b"R", 10, b"SCRAM-SHA-256-PLUS\0SCRAM-SHA-256\0\0")
WELCOME = says(b"R", 0) + b"Z\0\0\0\x05I"


def impostor(how: str) -> tuple[int, list[bytes]]:
    """Everything it was sent after the start of the login."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*tls_files()[1:])
    listener = socket.create_server(("127.0.0.1", 0))
    got: list[bytes] = []

    def serve() -> None:
        client, _ = listener.accept()
        client.settimeout(3)
        client.recv(8)
        client.sendall(b"S")
        try:
            with context.wrap_socket(client, server_side=True) as s:
                s.recv(4096)
                if how == "asks for nothing":
                    s.sendall(WELCOME)
                else:
                    s.sendall(OFFER)
                    first = s.recv(4096)
                    if how == "skips the proof":
                        s.sendall(WELCOME)
                    else:
                        nonce = re.search(rb"r=([^,]+)", first)[1]
                        s.sendall(says(b"R", 11, b"r=" + nonce + b"more,s=" + b64encode(b"0" * 16) + b",i=4096"))
                        s.recv(4096)
                        s.sendall((says(b"R", 12, b"v=" + b64encode(b"1" * 32)) if how == "proves it wrongly" else b"")
                                  + WELCOME)
                while data := s.recv(4096):
                    got.append(data)
        except OSError:
            pass
    threading.Thread(target=serve, daemon=True).start()
    return listener.getsockname()[1], got


if tls_files():
    for binding in ("&channel_binding=require", ""):
        for how in ("skips the proof", "leaves the proof out", "proves it wrongly", *(["asks for nothing"] if binding else [])):
            port, got = impostor(how)
            exc = raised(errors.UntrustedServer, ask, Database(Address.parse(
                f"postgresql://u:SECRETpw@localhost:{port}/d?sslmode=verify-full&sslrootcert={quote(tls_files()[0], safe='')}"
                + binding), connect_timeout_s=3), "select 1")
            time.sleep(0.1)
            check(f"UntrustedServer: it {how}{', with channel binding asked for' if binding else ''}",
                  exc is not None and not any(b"begin" in g or b"select" in g for g in got), f"-> {exc!r} {got}")
            check("...and no key in a frame", exc is not None and not in_frames(exc, "SECRET", __file__),
                  f"-> {in_frames(exc, 'SECRET', __file__)}")

# ═══ the schema, and other versions of codecalc ════════════════════════════
real = migrations.all_migrations


def pretend(**extra: str) -> None:
    """This codecalc has these migrations as well."""
    migrations.all_migrations = lambda: {**real(), **extra}


def schema(label: str, url: str) -> None:
    address = Address.parse(url)
    db = Database(address)
    check(f"{label}: an empty database is NotSetUp", raised(errors.NotSetUp, ask, db, "select 1") is not None)
    enough = database.MINIMUM_SERVER
    database.MINIMUM_SERVER = 990000
    exc = raised(errors.ServerTooOld, migrate, address)
    database.MINIMUM_SERVER = enough
    check(f"{label}: a server that is too old is refused, before anything is made", exc is not None and "Postgres 99" in str(exc)
          and query(url, "select to_regnamespace('codecalc')::text") == [(None,)], f"-> {exc}")
    results: list = []

    def one() -> None:
        try:
            results.append(migrate(address))
        except errors.ProjectError as exc:
            results.append(exc)
    threads = [threading.Thread(target=one) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    every = tuple(real())
    check(f"{label}: six machines migrate at once; one does it and the others find it done",
          sorted(map(str, results)) == sorted(map(str, [every] + [()] * 5)), f"-> {results}")
    check(f"{label}: ...and it is recorded once",
          [r[0] for r in query(url, "select id from codecalc.schema_migrations order by id")] == list(every))
    check(f"{label}: now it works", ask(db, "select count(*) as n from codecalc.jobs") == [{"n": 0}])

    # A newer codecalc has changed the record. Even an open Database notices.
    query(url, "insert into codecalc.schema_migrations (id, applied_by) values ('m9_future', 'codecalc 9.9')")
    for name, work, args in (("a transaction", ask, (db, NEW_PROJECT, "old")), ("migrate", migrate, (address,))):
        exc = raised(errors.SchemaTooNew, work, *args)
        check(f"{label}: a newer schema stops {name}, and says what to do",
              exc is not None and "m9_future" in str(exc) and "Update codecalc" in str(exc), f"-> {exc}")
    check(f"{label}: ...and nothing was written", query(url, "select count(*) from codecalc.projects") == [(0,)])
    query(url, "delete from codecalc.schema_migrations where id = 'm9_future'")

    try:
        pretend(x1="create table codecalc.extra (a int); insert into codecalc.extra values (1); "
                   "comment on table codecalc.extra is '100%'")
        exc = raised(errors.SchemaTooOld, ask, db, "select 1")
        check(f"{label}: an older schema is SchemaTooOld", exc is not None and "x1" in str(exc), f"-> {exc}")
        check(f"{label}: migrate runs only what is missing",
              migrate(address) == ("x1",) and ask(db, "select a from codecalc.extra") == [{"a": 1}])
        pretend(x1="", x2="create table codecalc.half (a int); select 1/0")
        check(f"{label}: a migration that fails leaves nothing behind",
              raised(errors.QueryFailed, migrate, address) is not None
              and query(url, "select to_regclass('codecalc.half')::text") == [(None,)])
        pretend(x1="")
        late: list = []
        with db.transaction() as tx:
            tx.execute(NEW_PROJECT, "under way")
            pretend(x1="", x2="select 1")
            t = threading.Thread(target=lambda: late.append(migrate(address)))
            t.start()
            time.sleep(0.6)
            check(f"{label}: a migration waits for a writer that is under way", not late)
        t.join(20)
        check(f"{label}: ...and then runs", late == [("x2",)], f"-> {late}")
    finally:
        migrations.all_migrations = real


# Projects exist that were made with these. A change of one would never reach them.
MERGED = {
    "0001_project_record":
        "4e95fe5e3770d6f8192cb31d14e59241074bf7e56892bb663d8ff6cb50e80dd1",
    "0002_guests":
        "e39e186d97105d5f4f1366cfd7c416b43ca390780af9455ad5ec30716e7542c4",
    "0004_shown_inputs":
        "ece9c68b810a4a6ac9cb573b145a2ce40fdcc03bd0756396015445ab07cf9868",
    "0005_reopenings":
        "a23fa43e6ed762b94f35195fb817290323e85c3b2b2e08747d185944300f3097",
}
check("no merged migration was edited: write another one instead", {
    ident: hashlib.sha256(sql.encode()).hexdigest() for ident, sql in real().items() if ident in MERGED} == MERGED)

for label, pooled in HALVES:
    print(f"\n── {label}: schema " + "─" * 30)
    schema(label, new_database(pooled=pooled, migrated=False))

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== ONE TRANSACTION, ONE ANSWER, NO KEY IN SIGHT ===")
sys.exit(1 if FAILS else 0)
