"""A throwaway Postgres for tests of shared projects.

    from _project_db import new_database, require_postgres
    require_postgres()                    # or skips the file, saying why
    url = new_database()                  # empty record, direct connection
    url = new_database(pooled=True)       # the same through PgBouncer

The first call starts one server (and one pooler, if it is installed) for this
process, on free loopback ports, and stops it at exit. Each new_database() is a
separate database with the project record in it, so tests cannot see each other.

WHERE THE SERVER COMES FROM, first match wins:
  1. CODECALC_TEST_POSTGRES_URL: a server ON THIS COMPUTER whose user may create
     databases and logins, as postgresql://user:password@127.0.0.1:5432/name?sslmode=disable,
     and CODECALC_TEST_POOLED_URL for its pooler, the same way. Any other host is
     refused: the tests make logins with weak passwords and break connections on
     purpose. What they make there is dropped at exit, databases first.
  2. `initdb` from PGBIN, PATH, or the usual install folders. Version 16+.
Neither is a skip. CODECALC_TEST_POSTGRES=required makes it a failure, which is
what CI sets: a skip there would be a green check covering nothing.

PgBouncer runs in transaction mode with prepared statements off and three server
connections, which is stricter than Neon's pooler. Something that keeps state on
a connection fails here quickly.
"""

from __future__ import annotations

import atexit
import contextlib
import faulthandler
import glob
import os
import pathlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from functools import cache
from urllib.parse import quote, unquote, urlsplit, urlunsplit

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: Characters that go wrong when a URL is built or masked carelessly.
OWNER_PASSWORD = "pä%ss w0rd/@:" + secrets.token_hex(4)
MINIMUM_MAJOR = 16


class NoPostgresError(Exception):
    pass


#: Called before a test file is ended from outside, when nothing at exit runs.
_LAST: list = []


def _end(code: int) -> None:
    for tidy in _LAST:
        with contextlib.suppress(Exception):
            tidy()
    sys.stdout.flush()
    os._exit(code)


def stop_after(minutes: float = 15) -> None:
    """No test file waits for ever: after this it says where it is and fails."""
    def give_up() -> None:
        print(f"FAIL {pathlib.Path(sys.argv[0]).name}: not done after {minutes} minutes; where it is, on stderr", flush=True)
        faulthandler.dump_traceback(all_threads=True)
        _end(1)
    timer = threading.Timer(minutes * 60, give_up)
    timer.daemon = True
    timer.start()


def require_postgres(*, pooler: bool = False) -> None:
    """Start the server, or end this test file: a skip, or a failure in CI."""
    stop_after()
    try:
        server = _server()
        if pooler and not server["pooled"]:
            raise NoPostgresError("pgbouncer is not installed")
    except NoPostgresError as exc:
        required = os.environ.get("CODECALC_TEST_POSTGRES") == "required"
        print(f"{'FAIL' if required else 'SKIP'} {pathlib.Path(sys.argv[0]).name}: {exc}")
        sys.exit(1 if required else 0)


def has_pooler() -> bool:
    return _server()["pooled"] is not None


def new_database(*, pooled: bool = False, migrated: bool = True) -> str:
    """The address of a new database, as its owner."""
    server = _server()
    if pooled and not server["pooled"]:
        raise NoPostgresError("pgbouncer is not installed")
    name = f"codecalc_test_{secrets.token_hex(6)}"
    _admin(server["direct"], f"create database {name}")
    server["made"].append(name)
    direct = _with_database(server["direct"], name)
    if migrated:
        from codecalc.project.migrations import all_migrations
        for ident, sql in all_migrations().items():
            _admin(direct, f"begin; {sql}; insert into codecalc.schema_migrations (id, applied_by) "  # noqa: S608
                           f"values ('{ident}', 'tests'); commit")
    return _with_database(server["pooled"], name) if pooled else direct


def drop_later(role: str) -> None:
    """Logins belong to the whole server. Say so BEFORE making one, so that it is
    dropped at exit whatever happens, after the databases."""
    _server()["roles"].append(role)


def password_of(url: str) -> str:
    return unquote(urlsplit(url).password or "")


def with_password(url: str, password: str | None) -> str:
    """The same address with another password, or with none."""
    parts = urlsplit(url)
    login, _, place = parts.netloc.rpartition("@")
    user = login.partition(":")[0]
    return urlunsplit(parts._replace(netloc=f"{user}{'' if password is None else ':' + quote(password, safe='')}@{place}"))


def tls_url(url: str, *, host: str = "localhost") -> str | None:
    """The same direct address over TLS. The certificate is for `localhost` and
    from a CA of this process, so 127.0.0.1 is a wrong host name. None on a
    server that this file did not start."""
    ca_file = _server().get("ca_file")
    if not ca_file:
        return None
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=parts.netloc.replace("127.0.0.1", host),
                                     query=f"sslmode=verify-full&sslrootcert={quote(ca_file, safe='')}"))


def tls_files() -> tuple[str, str, str] | None:
    """The CA file, the certificate for `localhost` and its key, for a test that
    plays the server itself. None like `tls_url`."""
    server = _server()
    return (server["ca_file"], server["cert_file"], server["key_file"]) if server.get("ca_file") else None


def query(url: str, sql: str) -> list[tuple]:
    """Look at a database past codecalc: one statement, no parameters."""
    return _admin(url, sql)


def cases_follow_source(url: str) -> None:
    """For tests about something else that change a function's source by hand:
    from now on its cases count as recorded from whatever its source is."""
    _admin(url, "create or replace function codecalc.test_recorded() returns trigger language plpgsql as "
                "$fn$ begin new.cases_source_hash := new.source_hash; return new; end $fn$; "
                "create or replace trigger test_recorded before insert or update on codecalc.units "
                "for each row execute function codecalc.test_recorded()")


def _admin(url: str, sql: str) -> list[tuple]:
    import pg8000.dbapi

    parts = urlsplit(url)
    con = pg8000.dbapi.connect(
        unquote(parts.username or ""), password=unquote(parts.password or ""), host=parts.hostname,
        port=parts.port or 5432, database=unquote(parts.path.lstrip("/")), timeout=60, ssl_context=False)
    try:
        con.autocommit = True
        cursor = con.cursor()
        cursor.execute(sql)
        return [tuple(row) for row in cursor.fetchall()] if cursor.description else []
    finally:
        con.close()


def _with_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{name}"))


@cache
def _server() -> dict:
    try:
        import pg8000  # noqa: F401
    except ImportError:
        raise NoPostgresError("the driver is not installed (codecalc[projects])") from None
    given = os.environ.get("CODECALC_TEST_POSTGRES_URL")
    if given:
        server = {"direct": _on_this_computer("CODECALC_TEST_POSTGRES_URL"),
                  "pooled": _on_this_computer("CODECALC_TEST_POOLED_URL"), "made": [], "roles": []}
        _tidy_up(lambda: _drop(server))
        return server
    return _start(_find_bin())


def _on_this_computer(name: str) -> str | None:
    url = os.environ.get(name)
    if not url:
        return None
    parts = urlsplit(url)
    if parts.hostname != "127.0.0.1" or not parts.port or "sslmode=disable" not in parts.query.split("&"):
        # Without the address, which holds a password.
        raise NoPostgresError(f"{name} must lead to a server on this computer, as "
                              "postgresql://user:password@127.0.0.1:port/database?sslmode=disable")
    return url


def _tidy_up(work) -> None:
    """Once, at exit, and also when `timeout` or `stop_after` ends this file."""
    once = cache(work)
    atexit.register(once)
    _LAST.append(once)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda number, frame: _end(128 + number))


def _drop(server: dict) -> None:
    def quietly(sql: str, url: str = server["direct"]) -> list[tuple]:
        try:
            return _admin(url, sql)
        except Exception as exc:
            print(f"note: not done: {sql} ({type(exc).__name__})")
            return []

    # Guests that a failed test left behind. Only those of our own databases:
    # the server may hold somebody's real project.
    guests = [row[0] for name in server["made"] for row in quietly(
        "select m.db_role from pg_tables t cross join lateral (select db_role from codecalc.members "
        "where access = 'guest' and db_role ~ '^codecalc_guest_') m where t.tablename = 'members' and t.schemaname = 'codecalc'"
        if quietly("select to_regclass('codecalc.members') is not null", _with_database(server["direct"], name)) == [(True,)]
        else "select 1 where false", _with_database(server["direct"], name))]
    for name in server["made"]:
        quietly(f"drop database if exists {name} with (force)")
    for role in dict.fromkeys([*guests, *reversed(server["roles"])]):
        quietly(f"drop role if exists {role}")


def _find_bin() -> pathlib.Path:
    places = [os.environ.get("PGBIN"), *filter(None, [shutil.which("initdb")])]
    folders = [pathlib.Path(p) if pathlib.Path(p).is_dir() else pathlib.Path(p).resolve().parent
               for p in places if p]
    for pattern in ("/usr/lib/postgresql/*/bin", "/usr/pgsql-*/bin", "/opt/homebrew/opt/postgresql@*/bin",
                    "/usr/local/opt/postgresql@*/bin", "C:/Program Files/PostgreSQL/*/bin"):
        folders += [pathlib.Path(p) for p in sorted(glob.glob(pattern), reverse=True)]  # noqa: PTH207
    exe = ".exe" if os.name == "nt" else ""
    old = []
    for folder in folders:
        if not (folder / f"initdb{exe}").is_file():
            continue
        said = subprocess.run([folder / f"initdb{exe}", "--version"], capture_output=True, text=True).stdout
        major = int((re.search(r"(\d+)", said) or [0, "0"])[1])
        if major >= MINIMUM_MAJOR:
            return folder
        old.append(major)
    raise NoPostgresError(f"Postgres {MINIMUM_MAJOR} or newer is not installed"
                          + (f" (found {old})" if old else ""))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _certificates(home: pathlib.Path) -> str:
    """A CA and a server certificate for `localhost`. The CA file's path."""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    now = dt.datetime.now(dt.UTC)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "codecalc test CA")])
    usage = dict.fromkeys(("digital_signature", "content_commitment", "key_encipherment", "data_encipherment",
                           "key_agreement", "key_cert_sign", "crl_sign", "encipher_only", "decipher_only"), False)

    def make(subject: x509.Name, public: object, *, ca: bool) -> x509.Certificate:
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name).public_key(public)
                   .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(hours=1))
                   .not_valid_after(now + dt.timedelta(days=2))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
                   .add_extension(x509.KeyUsage(**{**usage, "key_cert_sign" if ca else "digital_signature": True}),
                                  critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                                  critical=False))
        if not ca:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        return builder.sign(ca_key, hashes.SHA256())

    pem = serialization.Encoding.PEM
    server_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    (home / "ca.crt").write_bytes(make(ca_name, ca_key.public_key(), ca=True).public_bytes(pem))
    (home / "server.crt").write_bytes(make(server_name, key.public_key(), ca=False).public_bytes(pem))
    (home / "server.key").write_bytes(key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (home / "server.key").chmod(0o600)
    return str(home / "ca.crt")


def _start(folder: pathlib.Path) -> dict:
    home = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-pg-"))
    # Neither program runs as root, so root hands them to the account that the
    # Postgres package makes.
    as_user: dict = {}
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            import pwd
            pwd.getpwnam("postgres")
        except KeyError:
            raise NoPostgresError("running as root, and there is no `postgres` account to use") from None
        shutil.chown(home, "postgres", "postgres")
        as_user = {"user": "postgres", "group": "postgres", "extra_groups": []}

    def run(*argv: object) -> None:
        # To a file, not a pipe: the server it starts keeps a pipe open for ever.
        with (home / "setup.log").open("a") as log:
            done = subprocess.run([str(a) for a in argv], stdout=log, stderr=log, cwd=home, timeout=90, **as_user)
        if done.returncode:
            raise RuntimeError(f"{pathlib.Path(str(argv[0])).name} failed:\n"
                               + (home / "setup.log").read_text(encoding="utf-8", errors="replace")[-1500:])

    port = _free_port()
    data = home / "data"
    pwfile = home / "pw"
    pwfile.write_text(OWNER_PASSWORD, encoding="utf-8")
    run(folder / "initdb", "-D", data, "-U", "owner", "-A", "scram-sha-256", f"--pwfile={pwfile}",
        "-E", "UTF8", "--locale=C", "--no-sync")
    pwfile.unlink()
    ca_file = _certificates(home)
    if as_user:
        shutil.chown(home / "server.key", "postgres", "postgres")
    with (data / "postgresql.conf").open("a", encoding="utf-8") as conf:
        conf.write(f"\nssl=on\nssl_cert_file='{(home / 'server.crt').as_posix()}'\n"
                   f"ssl_key_file='{(home / 'server.key').as_posix()}'\n")
        conf.write(f"\nport={port}\nlisten_addresses='127.0.0.1'\nunix_socket_directories=''\n"
                   "max_connections=150\nmax_prepared_transactions=10\nfsync=off\nfull_page_writes=off\n")
    server: dict = {"made": [], "roles": [], "pooled": None, "ca_file": ca_file,
                    "cert_file": str(home / "server.crt"), "key_file": str(home / "server.key")}

    def stop() -> None:
        pid = home / "bouncer.pid"
        if pid.is_file():
            try:
                os.kill(int(pid.read_text()), signal.SIGTERM)
            except (OSError, ValueError):
                pass        # it has ended already
        try:
            run(folder / "pg_ctl", "-D", data, "-m", "immediate", "stop")
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"note: the test Postgres did not stop: {exc}")
        shutil.rmtree(home, ignore_errors=True)

    run(folder / "pg_ctl", "-D", data, "-l", home / "server.log", "-w", "-t", "60", "start")
    _tidy_up(stop)
    login = f"postgresql://owner:{quote(OWNER_PASSWORD, safe='')}@127.0.0.1"
    server["direct"] = f"{login}:{port}/postgres?sslmode=disable"

    bouncer = shutil.which("pgbouncer") or ("/usr/sbin/pgbouncer" if pathlib.Path("/usr/sbin/pgbouncer").is_file()
                                            else None)
    if bouncer:
        pooled_port = _free_port()
        # The owner's stored password, not the password: PgBouncer passes the
        # client's SCRAM proof on. Other logins are looked up with auth_query.
        stored = _admin(server["direct"], "select rolpassword from pg_authid where rolname = 'owner'")[0][0]
        (home / "users.txt").write_text(f'"owner" "{stored}"\n', encoding="utf-8")
        (home / "bouncer.ini").write_text(
            f"[databases]\n* = host=127.0.0.1 port={port} auth_user=owner\n[pgbouncer]\n"
            f"listen_addr=127.0.0.1\nlisten_port={pooled_port}\nunix_socket_dir=\n"
            f"auth_type=scram-sha-256\nauth_file={home}/users.txt\npool_mode=transaction\n"
            "max_prepared_statements=0\ndefault_pool_size=3\nmax_client_conn=500\nserver_idle_timeout=5\n"
            f"logfile={home}/bouncer.log\npidfile={home}/bouncer.pid\n", encoding="utf-8")
        run(bouncer, "-d", home / "bouncer.ini")
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", pooled_port), 1).close()
                break
            except OSError:
                time.sleep(0.1)
        server["pooled"] = f"{login}:{pooled_port}/postgres?sslmode=disable"
    return server
