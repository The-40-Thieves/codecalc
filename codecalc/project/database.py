"""The one connection to a project's Postgres database.

The only module that may load a driver (tests/test_offline.py), and it offers
transactions and nothing else. Both follow from one measurement: outside a
transaction, a transaction-mode pooler such as Neon's can answer a query with
parameters from another client's query, and no error is raised.

For the same reason nothing here, or in a caller, may use what lives on a
connection between transactions: SET without LOCAL, a session advisory lock,
LISTEN/NOTIFY, a temporary table, a named prepared statement.
"""

from __future__ import annotations

import ipaddress
import json
import os
import random
import re
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import cache
from typing import Any, TypeVar
from urllib.parse import parse_qsl, quote, unquote_to_bytes, urlencode, urlsplit
from uuid import UUID

from codecalc import __version__
from codecalc.optional import require

from . import errors, migrations
from .secret import Secret

T = TypeVar("T")

#: How long an unused connection is kept, and how many. A pooler or a sleeping
#: database closes idle ones sooner or later; a dead one is replaced unnoticed.
_IDLE_S = 30
_IDLE_MAX = 4
#: How much longer than the statement timeout to wait for the server's answer,
#: so that the server's own "timed out" normally comes first.
_ANSWER_MARGIN_S = 5
#: The advisory lock that lets one machine migrate at a time. Any fixed number.
_MIGRATE_LOCK = 0x636F6465
_SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
#: Accepted and not used: they tune a client, and none of them weakens a check.
_IGNORED_OPTIONS = frozenset({"application_name", "connect_timeout", "gssencmode", "target_session_attrs"})

#: One row: column name to value. uuid is uuid.UUID, timestamptz an aware
#: datetime, numeric a Decimal, jsonb the parsed value, text a str. Postgres
#: keeps every digit of a number in jsonb, but it is read back as a float:
#: 1.00000000000000000001 becomes 1.0. Keep a number whose digits matter as text.
Row = dict[str, Any]


@dataclass(frozen=True)
class Address:
    """Where a project's database is. Safe to print: the password is a Secret."""

    host: str
    port: int
    database: str
    user: str
    password: Secret | None
    #: False only for a loopback host, or when the address says sslmode=disable.
    #: With TLS the certificate and the host name are always checked, whatever
    #: weaker sslmode the address names.
    tls: bool = True
    #: The address says channel_binding=require, as Neon's do.
    require_channel_binding: bool = False
    #: sslrootcert: a CA file, for a private server. None uses the system's.
    ca_file: str | None = None

    @classmethod
    def parse(cls, text: str | Secret) -> Address:
        """From postgresql://user:password@host:port/database?sslmode=...

        AddressInvalid for anything else, without repeating the text."""
        problem = None
        try:
            return cls._parse(text.reveal() if isinstance(text, Secret) else text)
        except errors.AddressInvalid as exc:
            problem = str(exc)
        except ValueError:
            # urlsplit's own message quotes the part it could not read.
            problem = "it cannot be read as a URL"
        # Out here, so that no frame that holds the text hangs on to the error.
        del text
        raise errors.AddressInvalid(
            f"not a usable Postgres address: {problem}. It looks like postgresql://user:password@host/database; "
            "special characters in the password have to be percent-encoded")

    @classmethod
    def _parse(cls, text: str) -> Address:
        def refuse(why: str) -> errors.AddressInvalid:
            return errors.AddressInvalid(why)

        if not isinstance(text, str) or re.search(r"[\x00-\x20\x7f]", text):
            raise refuse("it is empty or has a space or a control character in it")
        parts = urlsplit(text)
        if parts.scheme not in ("postgresql", "postgres"):
            raise refuse("it does not start with postgresql://")
        if parts.fragment:
            raise refuse("it has a # in it")
        host, port = parts.hostname, parts.port
        if re.search(r"%(?![0-9A-Fa-f]{2})", text):
            raise refuse("it has a % that is not followed by two hexadecimal digits")

        def unquote(part: str) -> str:
            # Python would turn bytes that are not UTF-8 into U+FFFD, and the
            # server would then refuse a password that nobody typed.
            return unquote_to_bytes(part).decode()

        user, password = unquote(parts.username or ""), unquote(parts.password or "")
        database = unquote(parts.path.removeprefix("/")) or user
        if not host or "," in host:
            raise refuse("it has to name one host")
        if not user:
            raise refuse("it has no user name")
        if port == 0:
            raise refuse("the port is 0")
        if any("\0" in part for part in (user, password, database)):
            raise refuse("it has a control character in it")
        options: dict[str, str] = {}
        for name, value in parse_qsl(parts.query, keep_blank_values=True, strict_parsing=bool(parts.query),
                                      errors="strict"):
            if name in options:
                raise refuse("it gives an option twice")
            options[name] = value
        mode = options.pop("sslmode", None)
        binding = options.pop("channel_binding", "prefer")
        ca_file = options.pop("sslrootcert", None)
        if options.keys() - _IGNORED_OPTIONS:
            raise refuse("it has an option other than sslmode, sslrootcert and channel_binding")
        if mode not in (None, *_SSL_MODES):
            raise refuse("sslmode is not one that Postgres has")
        if binding not in ("disable", "prefer", "require"):
            raise refuse("channel_binding is not one that Postgres has")
        # Not libpq's defaults, which would send everything unencrypted to a
        # server that says it has no TLS, and check no certificate.
        tls = mode != "disable" and not (_is_loopback(host) and mode in (None, "allow", "prefer"))
        if binding == "require" and not tls:
            raise refuse("channel_binding=require needs TLS")
        return cls(host=host, port=port or 5432, database=database, user=user,
                   password=Secret(password) if password else None, tls=tls,
                   require_channel_binding=binding == "require",
                   ca_file=None if ca_file in (None, "", "system") else ca_file)

    def url(self) -> Secret:
        """The whole address again, as a Secret, for storing."""
        options = {"sslmode": "verify-full" if self.tls else "disable"}
        if self.ca_file:
            options["sslrootcert"] = self.ca_file
        if self.require_channel_binding:
            options["channel_binding"] = "require"
        key = f":{quote(self.password.reveal(), safe='')}" if self.password else ""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return Secret(f"postgresql://{quote(self.user, safe='')}{key}@{host}:{self.port}/"
                      f"{quote(self.database, safe='')}?{urlencode(options)}")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# ── the driver ──────────────────────────────────────────────────────────────

@cache
def _driver() -> Any:
    """pg8000's DB-API module. MissingExtra when it is not installed."""
    return require("pg8000.dbapi")


@cache
def _connection_class() -> type:
    class Connection(_driver().Connection):
        """Refuses what libpq would refuse, before the password is used."""

        def __init__(self, *, guarded: bool, need_binding: bool, **kwargs: Any) -> None:
            self._guarded = guarded
            self._need_binding = need_binding
            #: How far the login came: None, "asked", then "proved" once the
            #: server has shown that it knows the password as well.
            self._scram: str | None = None
            super().__init__(**kwargs)
            # Needed for the login only. Every later error holds this object.
            self.password = self.auth = None

        def handle_AUTHENTICATION_REQUEST(self, data: bytes, context: Any) -> None:
            code = int.from_bytes(data[:4], "big")
            if code in (3, 5) and (self._guarded or self._need_binding):
                raise errors.UntrustedServer("the server asked for the password itself, which is not sent to it")
            if self._need_binding and (
                    (code == 10 and b"SCRAM-SHA-256-PLUS" not in data[4:].split(b"\0"))
                    or (code == 0 and self._scram is None)):
                raise errors.UntrustedServer("the address asks for channel binding, and the server does not offer it")
            # "You are in", or the next step, from a server that has not done
            # the one before. The driver itself does not look.
            if (code == 0 and self._scram == "asked") or (code in (11, 12) and self._scram != "asked"):
                raise errors.UntrustedServer("the server did not prove that it knows the password")
            super().handle_AUTHENTICATION_REQUEST(data, context)
            if code == 10:
                self._scram = "asked"
            elif code == 12:
                self._scram = "proved"

    return Connection


def _open(address: Address, connect_timeout_s: float, answer_timeout_s: float) -> Any:
    tls: ssl.SSLContext | bool = False
    if address.tls:
        try:
            tls = ssl.create_default_context(cafile=address.ca_file)
        except OSError:
            raise errors.AddressInvalid("the file that sslrootcert names cannot be read as certificates") from None
    con = _connection_class()(
        guarded=not (address.tls or _is_loopback(address.host)), need_binding=address.require_channel_binding,
        user=address.user, password=address.password.reveal() if address.password else "", host=address.host,
        port=address.port, database=address.database, application_name="codecalc", timeout=connect_timeout_s,
        ssl_context=tls)
    # BEGIN and COMMIT are written out below, where they can be seen.
    con.autocommit = True
    con._usock.settimeout(answer_timeout_s)
    return con


def _close(con: Any) -> None:
    try:
        con.close()
    except Exception:
        pass        # it is given up anyway, and what went wrong before matters more


def _failure(exc: BaseException, *, connecting: bool = False) -> errors.ProjectError:
    """What `exc`, from the driver, means. The result holds no trace of it: the
    driver's frames have the password in their local variables."""
    if isinstance(exc, errors.ProjectError):
        exc.__cause__ = exc.__context__ = None
        return exc.with_traceback(None)
    if isinstance(exc, _driver().DatabaseError) and exc.args and isinstance(exc.args[0], dict):
        said = exc.args[0]
        return _refusal(said.get("C", ""), said.get("M", ""), said.get("n", ""), connecting=connecting)
    if isinstance(exc, ssl.SSLCertVerificationError):
        return errors.UntrustedServer(f"the server's certificate was refused: {exc.verify_message}")
    if type(exc).__module__.startswith("scramp"):
        return errors.UntrustedServer("the server could not prove that it knows the password")
    if str(exc) == "Server refuses SSL":
        return errors.UntrustedServer("the server does not offer TLS, which this address needs")
    if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError) \
            or str(exc) in ("network error", "connection is closed", "communication error"):
        cause = exc if isinstance(exc, OSError) else exc.__cause__
        what = "no answer in time" if isinstance(cause, TimeoutError) else "connection lost"
        return errors.Unavailable("the project's database cannot be reached" if connecting
                                  else f"the connection to the project's database failed: {what}")
    if isinstance(exc, ValueError) and "integer string conversion" in str(exc):
        return errors.Unreadable(f"the project holds a number of more than {sys.get_int_max_str_digits()} digits, "
                                 "which cannot be read")
    return errors.QueryFailed(f"{type(exc).__name__}: {exc}")


def _refusal(state: str, message: str, constraint: str, *, connecting: bool) -> errors.ProjectError:
    """What an SQLSTATE means."""
    # A pooler refuses a login as a protocol error, so there the text decides.
    if state in ("28P01", "28000") or (state == "08P01" and "authentication failed" in message.lower()):
        return errors.AccessRefused("the database refused the user name or password")
    if state == "3D000":
        return errors.AddressInvalid("the server has no database of that name")
    if state == "42501":
        return errors.NotAllowed(f"this key may not do that: {message}")
    if state == "CC001":
        return errors.NotCurrent(message)
    if state == "CC002" or state.startswith("23"):
        return errors.ConstraintBroken(message, constraint=constraint)
    if state in ("57014", "55P03", "25P03", "25P04"):
        return errors.TimedOut(f"the database gave up waiting: {message}", for_a_lock=state == "55P03")
    if state in ("40001", "40P01"):
        return errors.Conflict(message)
    if state == "53100" or state.startswith("54"):
        return errors.RecordFull(message)
    if connecting or state == "53300" or (state.startswith(("08", "57P")) and state != "08P01"):
        return errors.Unavailable(f"the database is not available: {message}")
    return errors.QueryFailed(f"{message} (SQLSTATE {state})", sqlstate=state)


def _array(items: list | tuple) -> str:
    """A Postgres array literal with every item in quotes. The driver leaves the
    text `null` out of them, and Postgres then stores a null."""
    texts = []
    for given in items:
        item = _sendable(given)
        if item is None:
            texts.append("NULL")
        elif isinstance(given, (list, tuple)):
            texts.append(item)
        else:
            text = {True: "true", False: "false"}[item] if isinstance(item, bool) else (
                f"\\x{item.hex()}" if isinstance(item, bytes) else (
                    item.isoformat() if isinstance(item, datetime) else str(item)))
            texts.append('"' + re.sub(r'(["\\])', r"\\\1", text) + '"')
    return "{" + ",".join(texts) + "}"


def _numbered(sql: str, count: int) -> str:
    """`%s` as $1, $2 and so on, and `%%` as %. Not the driver's own conversion:
    that one leaves `%%` alone inside quotes."""
    numbers = iter(range(1, count + 2))

    def one(match: re.Match) -> str:
        if match[0] == "%%":
            return "%"
        if match[0] != "%s":
            raise ValueError("with parameters, a literal % is written %%")
        return f"${next(numbers, 0)}"
    converted = re.sub(r"%(?:.|$)", one, sql, flags=re.DOTALL)
    if next(numbers, None) != count + 1:
        raise ValueError(f"the statement does not have {count} %s in it")
    return converted


def _sendable(value: Any) -> Any:
    """`value`, if the driver can send it. Checked first, because a failure half
    way leaves a connection with an unread answer on it, and whoever gets that
    connection next would read it."""
    if isinstance(value, Secret):
        raise TypeError("a Secret does not go to the database")
    if isinstance(value, str):
        if "\0" in value:
            raise ValueError("Postgres text cannot hold U+0000")
        value.encode()  # a lone surrogate raises UnicodeEncodeError, a ValueError
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("a datetime needs a time zone")
        return value
    if isinstance(value, (list, tuple)):
        return _array(value)
    if value is None or isinstance(value, (bool, int, float, Decimal, UUID, bytes)):
        str(value)  # an integer past Python's digit limit raises ValueError
        return value
    raise TypeError(f"cannot send a {type(value).__name__}" + ("; use to_json" if isinstance(value, dict) else ""))


#: Text in which a word is not a command: strings, names, bodies, comments.
_NOT_COMMANDS = re.compile(
    r"\$(\w*)\$.*?\$\1\$|'(?:[^']|'')*'|\"[^\"]*\"|--[^\n]*|/\*.*?\*/", re.DOTALL)
_ENDS_OR_STARTS = re.compile(
    r"(?:^|;)\s*(?:begin|start\s+transaction|commit|end|rollback|abort|prepare\s+transaction)\b", re.IGNORECASE)


def _refuse_control(sql: str) -> None:
    if _ENDS_OR_STARTS.search(_NOT_COMMANDS.sub(" ", sql)):
        raise ValueError("a transaction is not started or ended by hand: leaving its block commits, an exception "
                         "rolls back, and savepoint() undoes a part")


class Tx:
    """One open transaction. Only Database makes these.

    `%s` marks a parameter and is never quoted; a literal % is `%%` in a
    statement that has parameters and `%` in one that has none. Cast where
    Postgres cannot tell a type: `%s::uuid is null`. Pass JSON as
    `%s::jsonb` with `to_json(value)`. Name tables with their schema:
    `codecalc.jobs`.
    """

    def __init__(self, con: Any, now: datetime) -> None:
        self._con: Any = con
        self._now = now
        #: The first error the server raised that no savepoint undid.
        self._failed: errors.ProjectError | None = None
        #: The conversation broke off: nothing more can be said or read.
        self._dead: errors.ProjectError | None = None
        self._savepoints = 0

    def _run(self, sql: str, params: tuple, *, own: bool = False) -> Any:
        if self._con is None:
            raise RuntimeError("this transaction is over")
        if not own:
            _refuse_control(sql)
        if self._dead:
            raise self._dead
        values = tuple(_sendable(p) for p in params)
        if values:
            sql = _numbered(sql, len(values))
        failure = answer = None
        try:
            answer = self._con.execute_unnamed(sql, vals=values) if values else self._con.execute_simple(sql)
        except Exception as exc:
            failure = _failure(exc)
            if isinstance(exc, _driver().DatabaseError):
                self._failed = self._failed or failure
            else:
                self._dead = failure
        except BaseException:
            # Interrupted while reading: the rest of the answer is still coming.
            self._dead = errors.Unavailable("the transaction was interrupted")
            raise
        if failure:
            raise failure
        return answer

    def execute(self, sql: str, *params: Any) -> int:
        """Run it. How many rows it touched."""
        return max(self._run(sql, params).row_count, 0)

    def rows(self, sql: str, *params: Any) -> list[Row]:
        answer = self._run(sql, params)
        names = [column["name"] for column in answer.columns or ()]
        if len(set(names)) != len(names):
            raise ValueError(f"two columns have the same name: {names}")
        return [dict(zip(names, row)) for row in answer.rows] if names else []

    def row(self, sql: str, *params: Any) -> Row | None:
        """The only row, or None. ValueError if there are more."""
        found = self.rows(sql, *params)
        if len(found) > 1:
            raise ValueError(f"expected one row, got {len(found)}")
        return found[0] if found else None

    def value(self, sql: str, *params: Any) -> Any:
        """The first column of the only row; None if there is no row."""
        found = self.row(sql, *params)
        return next(iter(found.values())) if found else None

    def now(self) -> datetime:
        """The database's clock when this transaction began. Leases, expiry and
        "last seen" use this, or now() in SQL, and never the machine's clock."""
        return self._now

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """Undo only what is inside if it raises. Without one, any error ends
        the whole transaction."""
        self._savepoints += 1
        name = f"codecalc_{self._savepoints}"
        before = self._failed
        self._run(f"savepoint {name}", (), own=True)
        try:
            yield
        except BaseException:
            if not self._dead:
                self._run(f"rollback to savepoint {name}", (), own=True)
                self._failed = before
            raise
        self._run(f"release savepoint {name}", (), own=True)


class Database:
    """A project's database. Threads may share one; each transaction has a
    connection to itself. Making one connects to nothing."""

    def __init__(self, address: Address, *, connect_timeout_s: float = 10,
                 statement_timeout_s: float = 15, lock_timeout_s: float = 5) -> None:
        self._address = address
        self._connect_timeout_s = connect_timeout_s
        self._answer_timeout_s = statement_timeout_s + _ANSWER_MARGIN_S
        # One round trip, without parameters. Everything is LOCAL, so it ends
        # with the transaction and the next user of a pooled connection does
        # not inherit it. The fixed formats are the ones the driver reads; the
        # fixed search_path is so that no function in another schema can stand
        # in for a built-in one.
        self._begin_sql = (
            "begin isolation level read committed read write; "
            f"set local statement_timeout = {int(statement_timeout_s * 1000)}; "
            f"set local lock_timeout = {int(lock_timeout_s * 1000)}; "
            f"set local idle_in_transaction_session_timeout = {int(self._answer_timeout_s * 1000) + 60_000}; "
            "set local search_path = pg_catalog, pg_temp; set local timezone = 'UTC'; "
            "set local datestyle = 'ISO, MDY'; set local bytea_output = 'hex'; select now()")
        self._lock = threading.Lock()
        self._idle: list[tuple[Any, float]] = []
        self._pid = os.getpid()

    @property
    def address(self) -> Address:
        return self._address

    @contextmanager
    def transaction(self) -> Iterator[Tx]:
        """The only way in. Leaving the block commits; an exception rolls back
        and is raised again. Checks the schema first, in the same transaction, so
        a migration on another machine cannot slip in between.

        Raises MissingExtra without the driver, and from errors.py: Unavailable,
        UntrustedServer, AccessRefused, NotSetUp, SchemaTooNew, SchemaTooOld on
        entry; any of the others from a statement."""
        with self._transaction() as tx:
            _check_schema(tx)
            yield tx

    @contextmanager
    def _transaction(self) -> Iterator[Tx]:
        tx = self._begin()
        try:
            yield tx
        except BaseException:
            self._leave(tx, "rollback")
            raise
        # An error that the caller swallowed has undone everything. Committing
        # would answer ROLLBACK and look like a success.
        lost = tx._dead or tx._failed
        failure = self._leave(tx, "rollback" if lost else "commit")
        if lost or failure:
            raise lost or failure

    def run(self, work: Callable[[Tx], T], *, attempts: int = 3) -> T:
        """`work(tx)` in a transaction, again from the start when the error says
        `retryable`. `work` must have no effect outside the database."""
        for attempt in range(1, attempts + 1):
            try:
                with self.transaction() as tx:
                    return work(tx)
            except errors.ProjectError as exc:
                if not exc.retryable or attempt >= attempts:
                    raise
            # Uneven, so that two machines in conflict do not meet again.
            time.sleep(0.1 * 2**attempt * random.uniform(0.5, 1))  # noqa: S311 -- not a secret
        raise ValueError("attempts must be 1 or more")

    def close(self) -> None:
        """Close idle connections. The object can be used again."""
        with self._lock:
            idle, self._idle = self._idle, []
        for con, _ in idle:
            _close(con)

    def _begin(self) -> Tx:
        con = self._take()
        if con is not None:
            # It may have died since. Nothing was said on it yet, so a new one
            # takes its place without anybody having to know.
            try:
                return self._start(con)
            except errors.Unavailable:
                pass
        failure = None
        try:
            con = _open(self._address, self._connect_timeout_s, self._answer_timeout_s)
        except ImportError:
            raise
        except Exception as exc:
            failure = _failure(exc, connecting=True)
        except BaseException as exc:
            raise exc.with_traceback(None)  # noqa: B904 -- the same one, without the driver's frames
        if failure:
            raise failure
        return self._start(con)

    def _start(self, con: Any) -> Tx:
        failure = None
        try:
            return Tx(con, con.execute_simple(self._begin_sql).rows[0][0])
        except Exception as exc:
            failure = _failure(exc)
        except BaseException:
            _close(con)
            raise
        _close(con)
        raise failure

    def _leave(self, tx: Tx, how: str) -> errors.ProjectError | None:
        """End it with `commit` or `rollback`. What went wrong, if anything did
        that the caller has to know."""
        con, tx._con = tx._con, None
        if tx._dead:
            _close(con)
            return None
        failure = None
        try:
            con.execute_simple(how)
        except Exception as exc:
            if how == "commit":
                failure = _failure(exc)
                if isinstance(failure, errors.Unavailable):
                    failure = errors.Unavailable("the connection was lost while saving, so it is not known whether "
                                                 "this was saved", outcome_unknown=True)
            if not isinstance(exc, _driver().DatabaseError):
                _close(con)
                return failure
        except BaseException:
            _close(con)
            raise
        self._give_back(con)
        return failure

    def _take(self) -> Any:
        now = time.monotonic()
        with self._lock:
            if self._pid != os.getpid():
                # A forked child shares its parent's sockets. Using one would
                # mix two conversations, and closing one would end the parent's.
                self._idle, self._pid = [], os.getpid()
            stale = [con for con, since in self._idle if now - since > _IDLE_S]
            self._idle = [entry for entry in self._idle if now - entry[1] <= _IDLE_S]
            con = self._idle.pop()[0] if self._idle else None
        for old in stale:
            _close(old)
        return con

    def _give_back(self, con: Any) -> None:
        with self._lock:
            keep = not con._in_transaction and self._pid == os.getpid() and len(self._idle) < _IDLE_MAX
            if keep:
                self._idle.append((con, time.monotonic()))
        if not keep:
            _close(con)


def to_json(value: Any) -> str:
    """JSON text for a `%s::jsonb` parameter. ValueError for NaN, infinity and
    U+0000, which jsonb cannot hold. Recorded values do not go through here:
    they stay in the text format of codecalc/values.py, which is exact; a float
    in jsonb is not (see Row)."""
    text = json.dumps(value, allow_nan=False, ensure_ascii=False)
    # An even number of backslashes before it means it is an escape, not the
    # six characters themselves.
    if re.search(r"(?<!\\)(?:\\\\)*\\u0000", text):
        raise ValueError("jsonb cannot hold U+0000")
    text.encode()  # a lone surrogate raises UnicodeEncodeError, a ValueError
    return text


# ── the schema ──────────────────────────────────────────────────────────────

def _applied(tx: Tx) -> set[str]:
    return {row["id"] for row in tx.rows("select id from codecalc.schema_migrations")}


def _refuse_newer(applied: set[str]) -> None:
    unknown = sorted(applied - migrations.all_migrations().keys())
    if unknown:
        raise errors.SchemaTooNew(
            f"a newer codecalc has changed this project's database ({', '.join(unknown)}), and codecalc "
            f"{__version__} does not know how. Update codecalc on this machine")


def _check_schema(tx: Tx) -> None:
    """Holds a share lock on schema_migrations until the transaction ends, which
    is what makes `migrate` wait for it."""
    missing = False
    try:
        applied = _applied(tx)
    except errors.QueryFailed as exc:
        if exc.sqlstate not in ("42P01", "3F000"):
            raise
        missing = True
    if missing:
        raise errors.NotSetUp("this database holds no codecalc project yet")
    _refuse_newer(applied)
    behind = sorted(migrations.all_migrations().keys() - applied)
    if behind:
        raise errors.SchemaTooOld(f"this project's database needs an update first ({', '.join(behind)})")


#: The oldest Postgres, as server_version_num: before it, a login could hand out
#: membership in itself, and guests' rights would not hold.
MINIMUM_SERVER = 160000


def migrate(address: Address, *, started: Callable[[Tx], None] | None = None) -> tuple[str, ...]:
    """Bring the record up to this codecalc: every missing migration, in order,
    in one transaction. The ids it ran, () if there were none. Two machines may
    call it at once. SchemaTooNew if the record is newer than this codecalc,
    ServerTooOld if Postgres is older than 16.

    An owner command uses OwnerDatabase.migrate, which no guest can hold up.
    `started` is for that: it sees the transaction first."""
    # Longer than other work: it waits until everybody else's has finished.
    db = Database(address, statement_timeout_s=120, lock_timeout_s=60)
    try:
        with db._transaction() as tx:
            if started:
                started(tx)
            server = tx.value("select current_setting('server_version_num')::int")
            if server < MINIMUM_SERVER:
                raise errors.ServerTooOld(f"this server runs Postgres {server // 10000}, and a project needs Postgres "
                                          f"{MINIMUM_SERVER // 10000} or newer")
            tx.execute(f"select pg_advisory_xact_lock({_MIGRATE_LOCK})")
            applied: set[str] = set()
            if tx.value("select to_regclass('codecalc.schema_migrations') is not null"):
                tx.execute("lock table codecalc.schema_migrations in access exclusive mode")
                applied = _applied(tx)
            _refuse_newer(applied)
            pending = {ident: sql for ident, sql in migrations.all_migrations().items() if ident not in applied}
            for ident, sql in pending.items():
                if sql:
                    tx.execute(sql)
                tx.execute("insert into codecalc.schema_migrations (id, applied_by) values (%s, %s)",
                           ident, f"codecalc {__version__}")
            return tuple(pending)
    finally:
        db.close()
