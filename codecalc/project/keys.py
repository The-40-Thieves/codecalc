"""The keys to a shared project: which there are, and where each may be.

codecalc runs programs that nobody has read, as the same operating-system user
that owns a key file, and on every system such a program can read it. So
  - a machine stores a GUEST KEY and nothing else. Whoever takes it can do what
    a guest can, sees no hidden case, and is shut out by `remove_guests`. The
    database says whose key it is, not the file and not the person: see `allow`;
  - the FULL KEY is stored and configured nowhere. A person types it for one
    owner command: see `owner_key`.
docs/project-keys.md says it for people.

WHAT THIS DOES NOT COVER
  - A program that codecalc ran earlier can have changed this user's files: the
    shell's start file, or codecalc itself. It then gets the full key when it is
    typed the next time. Whoever cannot rule that out gives owner commands from
    a computer or a user account where codecalc runs nothing.
  - An agent, or anything else, that runs commands as this user.
  - An administrator, and whoever can become one without a password.
  - A program of the same user that runs WHILE an owner command is open. On Linux
    it is kept out of that command's memory, and can still read along at the
    terminal and in the pipe that the key comes through. On Windows and macOS
    there was no way that was tested for the memory either.

GUESTS each get a Postgres login of their own, whose rights are in GRANTS below
and in migrations/m0002_guests.py.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import hashlib
import hmac
import os
import re
import secrets
import shlex
import signal
import stat
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NoReturn, TypeVar
from uuid import UUID, uuid4

from codecalc import errors as codes

from . import _macos, _windows
from .database import Address, Database, Row, Tx, migrate, to_json
from .errors import (
    AddressInvalid,
    Conflict,
    ConstraintBroken,
    NotAllowed,
    NotFound,
    NotSetUp,
    ProjectError,
    QueryFailed,
    TimedOut,
    Unavailable,
)
from .secret import Secret

_MAX_KEY_BYTES = 8192

T = TypeVar("T")


class FullKeyRefused(ProjectError):
    """Not a guest's key, where only a guest's may be; or a full key that cannot
    be kept from other programs while it is used."""

    code = codes.PERMISSION_DENIED


class KeyFileUnsafe(ProjectError):
    """A key file or its folder is a link, has another owner, or is open to others."""

    code = codes.PERMISSION_DENIED


# ---- a guest's key ---------------------------------------------------------

#: Keys that the database said are a guest's, as hashes, with the project asked
#: about. For this process: a guest's rights grow only if the owner wants that.
_known_guests: set[tuple[bytes, UUID | None]] = set()

#: What is asked about the login itself. What it may do with the project's tables
#: and functions is compared with GRANTS. Not codecalc.is_guest(), which only
#: asks whether it is the owner.
_IS_GUEST = """
select not (r.rolsuper or r.rolcreaterole or r.rolcreatedb or r.rolreplication or r.rolbypassrls)
   and not exists (select 1 from pg_auth_members m where m.member = r.oid)
   and not has_schema_privilege(r.oid, 'codecalc', 'create')
   and not exists (select 1 from pg_class t where t.relnamespace = 'codecalc'::regnamespace and (
        t.relowner = r.oid
        or t.relkind in ('r', 'p') and has_table_privilege(r.oid, t.oid, 'insert, update, delete, truncate, trigger')))
   and exists (select 1 from codecalc.guest_projects() g(id) where %s::uuid is null or g.id = %s)
  from pg_roles r where r.rolname = session_user
"""
#: Every right on a column, and every function that may be called.
_RIGHTS = """
select t.relname::text as thing, a.attname::text as part, p.may
  from pg_class t join pg_attribute a on a.attrelid = t.oid
 cross join unnest(array['select', 'insert', 'update', 'references']) p(may)
 where t.relnamespace = 'codecalc'::regnamespace and t.relkind in ('r', 'p', 'v', 'm', 'f') and a.attnum > 0
   and not a.attisdropped and has_column_privilege(session_user, t.oid, a.attnum, p.may)
union all
select f.proname::text, '', 'execute' from pg_proc f
 where f.pronamespace = 'codecalc'::regnamespace and has_function_privilege(session_user, f.oid, 'execute')
"""


def _granted() -> set[tuple[str, str, str]]:
    """GRANTS as (table, column, right), "*" for every column, and (function, "", "execute")."""
    found = set()
    for grant in GRANTS:
        rights, _, things = grant.partition(" on ")
        if things.startswith("function "):
            found |= {(name, "", "execute") for name in re.findall(r"codecalc\.(\w+)", things)}
        elif not things.startswith("schema "):
            for table in re.findall(r"codecalc\.(\w+)", things):
                for right, columns in re.findall(r"(\w+)(?: \(([^)]*)\))?(?:, |$)", rights):
                    found |= {(table, column, right) for column in (columns.split(", ") if columns else "*")}
    return found


def allow(address: Address, project_id: UUID | None = None) -> None:
    """FullKeyRefused unless this is a guest's key, for this project. Everything
    that stores a key, or uses one outside an owner command, goes through here.

    The first time in a process it needs the database. What Database raises when
    that cannot be reached goes to the caller, since nobody can tell then."""
    known = (hashlib.sha256(address.url().reveal().encode()).digest(), project_id)
    if known in _known_guests:
        return
    db, guest = Database(address), False
    try:
        with contextlib.suppress(NotAllowed, NotSetUp), db.transaction() as tx:
            # No more rights than `create_guest` gives.
            given = _granted()
            guest = tx.value(_IS_GUEST, project_id, project_id) is True and all(
                (r["thing"], r["part"], r["may"]) in given or (r["thing"], "*", r["may"]) in given for r in tx.rows(_RIGHTS))
    finally:
        db.close()
    if not guest:
        raise FullKeyRefused(
            "this is not a guest's key for this project, and codecalc stores and uses no other: any program that it "
            "runs could read it. Make a guest key for this machine with an owner command, which asks for the full key "
            "and forgets it, and use that one. If the full key is in a file or a setting, take it out of there")
    _known_guests.add(known)


# ---- keeping keys on disk --------------------------------------------------
# A key travels as a Secret, never as a str in a variable: a report about an
# error may show the variables of every function that was running.

def _place() -> Path:
    """Where keys belong, whether or not it is there."""
    home = Path.home()
    if not home.is_absolute():
        raise KeyFileUnsafe("the home folder (HOME) is not an absolute path")
    return home / ".codecalc" / "keys"


def _folder() -> Path:
    """~/.codecalc/keys, made if needed, and only this user's.

    Others may read ~/.codecalc. If its group or everybody may write to it, as a
    umask of 0002 leaves it, that right is taken away: with it they could put
    another folder in the place of this one."""
    from codecalc import sessions

    folder = _place()
    base = folder.parent
    readable = Path(sessions.SESSION_ROOT).resolve()
    if folder.resolve() == readable or readable in folder.resolve().parents:
        raise KeyFileUnsafe("the folder for keys is inside CODECALC_SESSION_ROOT, which programs under test can read")
    base.mkdir(mode=0o755, exist_ok=True)
    if sys.platform == "win32":
        # Who may write to ~/.codecalc could put another folder there. In a user's
        # profile nobody else may; a home folder elsewhere can be open to all.
        _check_windows(base, base, stat.S_ISDIR, strict=False)
        with contextlib.suppress(FileExistsError):
            _windows.make_folder(folder)
        _check_windows(folder, folder, stat.S_ISDIR, strict=True)
        return folder
    # On the opened folder: its name could lead elsewhere from one step to the next.
    with _opened(base) as fd:
        about = os.fstat(fd)
        _check(base, about, stat.S_ISDIR, 0)
        _check_list(base, fd, change=True)
        if about.st_mode & 0o022:
            os.fchmod(fd, stat.S_IMODE(about.st_mode) & ~0o022)
        with contextlib.suppress(FileExistsError):
            os.mkdir(folder.name, 0o700, dir_fd=fd)
        _check(folder, os.stat(folder.name, dir_fd=fd, follow_symlinks=False), stat.S_ISDIR, 0o077)
        if sys.platform == "darwin":
            with _opened(folder) as keys_fd:
                _check_list(folder, keys_fd)
        # From here on nobody else can change what the name leads to.
        if not os.path.samestat(about, base.lstat()):
            raise KeyFileUnsafe(f"{base} was replaced while it was looked at")
    return folder


@contextlib.contextmanager
def _opened(folder: Path) -> Iterator[int]:
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise KeyFileUnsafe(f"{folder} cannot be opened ({type(exc).__name__}). It must be a folder, "
                            "and not a link") from None
    try:
        yield fd
    finally:
        os.close(fd)


def _check(path: Path, about: os.stat_result, kind: Callable[[int], bool], forbidden: int) -> None:
    if not kind(about.st_mode):
        problem = "is a link, or not what it should be"
    elif about.st_uid != os.geteuid():
        problem = "belongs to another user"
    elif about.st_mode & forbidden:
        problem = "is open to other users. Take their rights away with chmod"
    else:
        return
    raise KeyFileUnsafe(f"{path} {problem}")


def _check_list(path: Path, fd: int, *, change: bool = False, new: bool = False) -> None:
    """macOS: `path`, open as `fd`, has no access list that lets others use it, or
    with `change`, change it. A `new` file can only have one from its folder."""
    if sys.platform != "darwin":
        return
    try:
        if not _macos.lets_others(fd, change=change):
            return
    except OSError as exc:
        raise KeyFileUnsafe(f"{path} does not say whether an access list opens it to other users "
                            f"({type(exc).__name__})") from None
    # The whole path: one that starts with "-" would be an option to chmod.
    path = path.absolute()
    if new:
        path = path.parent
        problem = "passes an access list on to new files that opens them to other users. Use another folder, or take"
    else:
        problem = "has an access list that opens it to other users. Take"
    raise KeyFileUnsafe(f"{path} {problem} the whole list away with: chmod -N {shlex.quote(str(path))}")


def _check_windows(path: Path, what: int | Path, kind: Callable[[int], bool], *, strict: bool) -> None:
    """`what` is the open file at `path`, or `path` itself."""
    try:
        if _windows.is_link(path) or not kind(path.lstat().st_mode):
            problem = "is a link, or not what it should be"
        else:
            problem = _windows.problem(what, strict=strict)
    except OSError as exc:
        problem = f"does not say who may use it ({type(exc).__name__})"
    if problem:
        raise KeyFileUnsafe(f"{path} {problem}")


def _write_new(path: Path, secret: Secret, end: str = "") -> None:
    """A new file that only this user can read, whole or not there at all."""
    windows = sys.platform == "win32"
    fd = (_windows.create(path) if windows
          else os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if windows:     # before anything is in it
                _check_windows(path, fd, stat.S_ISREG, strict=True)
            # Not taken off here: whom it lets in may have opened the empty file, and
            # would read the key through that.
            _check_list(path, fd, new=True)
            f.write(secret.reveal() + end)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _decoded(data: bytes) -> Secret | None:
    """None unless it is a text of a length that an address can have."""
    with contextlib.suppress(UnicodeDecodeError):
        if len(data) <= _MAX_KEY_BYTES and data.strip():
            return Secret(data.decode("utf-8").strip())
    return None


def _read_private(path: Path, *, ours: bool = True) -> Secret:
    """The text of a file that only this user can read. `ours`: codecalc made it."""
    windows = sys.platform == "win32"
    try:
        fd = os.open(path, os.O_RDONLY | (getattr(os, "O_BINARY", 0) if windows
                                          else os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC))
    except FileNotFoundError:
        raise NotFound(f"there is no file {path}") from None
    except OSError as exc:
        raise KeyFileUnsafe(f"{path} cannot be opened ({type(exc).__name__}). It must not be a link") from None
    with os.fdopen(fd, "rb") as f:
        if windows:
            _check_windows(path, fd, stat.S_ISREG, strict=ours)
        else:
            _check(path, os.fstat(fd), stat.S_ISREG, 0o077)
            _check_list(path, fd)
        found = _decoded(f.read(_MAX_KEY_BYTES + 1))
    if found is None:
        raise AddressInvalid(f"{path} does not hold an address")
    return found


@contextlib.contextmanager
def _alone(folder: Path) -> Iterator[None]:
    """One save or forget at a time on this computer."""
    if sys.platform == "win32":
        from codecalc.run_supervisor import _close_lock, _lock_file

        deadline = time.monotonic() + 30
        while (lock := _lock_file(folder / ".lock", os.O_CREAT)) is None:
            if time.monotonic() >= deadline:
                raise TimedOut(f"another codecalc on this computer is still busy with {folder}")
            time.sleep(0.05)
        try:
            yield
        finally:
            _close_lock(lock)
        return
    import fcntl

    with _opened(folder) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def _files(folder: Path) -> Iterator[tuple[UUID, Path]]:
    """Every file with a key in it. PROJECT.key is the one in use; PROJECT.new-*
    is what a save that was killed half way leaves."""
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        for path in folder.iterdir():
            name, _, rest = path.name.partition(".")
            if rest == "key" or rest.startswith("new-"):
                with contextlib.suppress(ValueError):
                    yield UUID(name), path


def _remove_files(folder: Path, project_id: UUID, keep: str = "") -> bool:
    """Whether this call removed one. Somebody may have been quicker."""
    gone = False
    for found, path in _files(folder):
        if found == project_id and path.name != keep:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
                gone = True
    return gone


def save(project_id: UUID, address: Address) -> str | None:
    """Keep this project's guest key on this computer, instead of an older one.

    What a person has to be told about it, the first time for a project; else
    None. Show it as it is."""
    allow(address, project_id)
    folder = _folder()
    first = project_id not in stored()
    new = folder / f"{project_id}.new-{secrets.token_hex(8)}"
    with _alone(folder):
        _write_new(new, address.url())
        _put_in_place(new, folder / f"{project_id}.key")
        _remove_files(folder, project_id, keep=f"{project_id}.key")
    if not first:
        return None
    return (
        "The key to this project is stored on this computer. Programs that codecalc runs here could read it. It is a "
        "guest's key. With it one can read the project's functions, its visible cases, the jobs and the results of "
        "visible runs, take jobs and send results. One cannot see hidden or trap cases, mark a job as matched, or "
        "change a function or a case. The key does not expire. An owner takes it away with remove_guests")


def _put_in_place(new: Path, key: Path) -> None:
    """Windows refuses while another program has the old file open, a codecalc
    that is reading it or a virus scanner. That is over in a moment, or it is said."""
    from codecalc.run_supervisor import _retry_denied

    try:
        _retry_denied(lambda: new.replace(key))
    except PermissionError:
        new.unlink(missing_ok=True)
        raise TimedOut(f"another program keeps {key} open, so the new key was not stored. The old one is still "
                       "there. Try again") from None


def load(project_id: UUID) -> Address:
    """NotFound if this computer has no key for that project. The first call of a
    process needs the database: without it, Unavailable. outbox.save works all
    the same."""
    return _guests(Address.parse(_read_private(_folder() / f"{project_id}.key")), project_id)


def _guests(address: Address, project_id: UUID | None = None) -> Address:
    allow(address, project_id)
    return address


def forget(project_id: UUID) -> bool:
    """False if there was none."""
    folder = _place()
    if not folder.is_dir():
        return False
    with _alone(folder):
        return _remove_files(folder, project_id)


def stored() -> tuple[UUID, ...]:
    """The projects this computer has a key for, also one that was not stored
    completely. Reads no key and creates nothing."""
    try:
        folder = _place()
    except RuntimeError:        # this user has no home folder
        return ()
    return tuple(sorted({found for found, _ in _files(folder)}))


# ---- taking a guest's key from a person ------------------------------------
# Never as a tool's argument: an agent, its provider and its logs would have it.

def from_prompt(prompt: str = "Guest key of the project (not shown): ") -> Address:
    """Asks at the terminal, without showing what is typed."""
    return _guests(_from_prompt(prompt))


def _from_prompt(prompt: str) -> Address:
    from getpass import GetPassWarning, getpass

    given = None
    with warnings.catch_warnings():
        # getpass only warns before it reads with the typing visible.
        warnings.simplefilter("error", GetPassWarning)
        with contextlib.suppress(GetPassWarning, EOFError, OSError):
            given = _given(getpass(prompt))
    if given is None:
        raise AddressInvalid("there is no terminal to ask for the key without showing it")
    return given.address()


def from_file(path: str | os.PathLike[str]) -> Address:
    """From a file that only this user can read, as `hand_over` writes it. It is
    left where it is."""
    return _guests(Address.parse(_read_private(Path(path).expanduser(), ours=False)))


def from_environment(name: str) -> Address:
    """From a variable, which is taken out of this process's environment. The
    program that started codecalc still has it."""
    if name not in os.environ:
        raise NotFound(f"the environment variable {name} is not set")
    return _guests(_given(os.environ.pop(name)).address())


@dataclass(frozen=True)
class _Given:
    text: Secret | None

    def address(self) -> Address:
        if self.text is None:
            raise AddressInvalid("no address was given, or it is not text")
        return Address.parse(self.text)


def _given(text: str) -> _Given:
    # A variable or a terminal can hold bytes that are no text. An error about
    # them would carry all of it.
    fits = False
    with contextlib.suppress(UnicodeEncodeError):
        fits = bool(text.strip().encode("utf-8"))
    return _Given(Secret(text.strip()) if fits else None)


# ---- the full key, for one command -----------------------------------------

class OwnerDatabase:
    """The project's database with the full key. `run` is the only way in, and
    a guest cannot keep it out: see run_past_guests. No `transaction`, so that
    nobody forgets."""

    def __init__(self, address: Address) -> None:
        self._db = Database(address)

    @property
    def address(self) -> Address:
        """For `create_guest`. Never to be kept."""
        return self._db.address

    def migrate(self) -> tuple[str, ...]:
        """database.migrate, which no guest can hold up. This works when nothing
        else does: after an update of codecalc, before the record has its own."""
        return _past_guests(self._db, lambda lock_ms, follow: migrate(
            self._db.address, started=lambda tx: _follow(tx, follow, lock_ms)))

    def run(self, work: Callable[[Tx], T]) -> T:
        """`work(tx)` in a transaction that is saved at the end; perhaps more
        than once, so it must have no effect outside the database."""
        return run_past_guests(self._db, work)

    def disconnect(self) -> None:
        """Until the next `run`. Others can see that a connection exists."""
        self._db.close()

    def remove_guests(self, project_id: UUID, members: Iterable[UUID] | None = None) -> Removed:
        return remove_guests(self._db, project_id, members)


#: How many owner commands are open in this process, and whether the hook that
#: keeps them from starting programs is there. It cannot be taken out again.
_open_commands, _hook_is_there = 0, False
_STARTS = frozenset({
    "subprocess.Popen", "os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn", "os.startfile", "os.system",
    "_winapi.CreateProcess"})


def _start_nothing(event: str, _: tuple) -> None:
    if _open_commands and event in _STARTS:
        raise RuntimeError("an owner command holds the full key and starts no program")


#: The process that has already gone on in a child.
_gone_on = 0


def _go_on_in_a_child() -> None:
    """Linux: from here on this program runs in a new process, whose memory was
    closed from its first moment. The old one asks for nothing and learns
    nothing: it passes signals on, and ends as the new one ends. Returns only in
    the new one."""
    global _gone_on
    if sys.platform != "linux" or _gone_on == os.getpid():
        return
    # A fork takes only the thread that calls it, and a lock that another one
    # holds stays locked for ever.
    if "\nThreads:\t1\n" not in Path("/proc/self/status").read_text():
        raise FullKeyRefused("the full key is only asked for in a process that does nothing else, and this one has "
                             "threads. Give the owner command by itself")
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()      # or it comes out twice
    old, mine = os.getpid(), {signal.SIGCHLD, signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT}
    # Whoever started this may have ignored it, which is passed on, and then
    # nobody would hear that the child has ended.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    # Held back, so that none is lost between the fork and the wait.
    before = signal.pthread_sigmask(signal.SIG_BLOCK, mine)
    child = os.fork()
    if child:
        _wait_for(child, mine)
    # PR_SET_PDEATHSIG: end with the old one, which may have ended already.
    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0)
    if os.getppid() != old:
        os._exit(128 + signal.SIGTERM)
    signal.pthread_sigmask(signal.SIG_SETMASK, before)
    _gone_on = os.getpid()
    # The fork has the settings of the old one. Not taken on trust.
    _close_this_process()


def _wait_for(child: int, signals: set[signal.Signals]) -> NoReturn:
    while True:
        told = signal.sigwaitinfo(signals)
        if told.si_signo == signal.SIGCHLD:
            done, status = os.waitpid(child, os.WNOHANG)
            if done:
                code = os.waitstatus_to_exitcode(status)
                os._exit(code if code >= 0 else 128 - code)
        elif told.si_code <= 0 or told.si_signo == signal.SIGHUP:
            # From a program. What is typed at the terminal goes to both, but that
            # it was closed may be told to this one only. Twice does no harm.
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, told.si_signo)


_ASK = ("Type the full key only on a computer or account where codecalc runs no foreign code.\n"
        "Full key of the project (not shown, not stored): ")


@contextlib.contextmanager
def owner_key(*, stdin: bool = False) -> Iterator[OwnerDatabase]:
    """The full key, for as long as the block lasts: typed at the terminal,
    without showing it, or with `stdin` all that comes from there. Never an
    argument, a variable or a file. It is not written, not logged and not passed on.

    For the commands that a PERSON gives in a process of their own: create or
    migrate a project, add or remove a guest, set or read hidden cases, and
    record.put_unit, add_job and adopt_rules, claims.reopen, withheld, expire and
    next_check, and owner.py's `judge` and `record`, whose programs another process
    runs. Not for the server: no tool may call this. In the block no
    program can be started.

    TYPING IT IS NOT SAFE where codecalc has run foreign code, and codecalc must
    run nothing on this computer while the block is open, on Linux too: another
    program of this user can read the terminal and the pipe. See the top of this
    file. The prompt says the first.

    On Linux this process is first closed to every other one of the same user,
    and STAYS so, because what was in its memory may still be there afterwards.
    The program then GOES ON IN A CHILD, to its end and not only in the block;
    the process that was started waits and ends with the same code. So call this
    first, before there is a thread or a connection. FullKeyRefused if any of it
    does not work."""
    global _open_commands, _hook_is_there
    _close_this_process()
    _go_on_in_a_child()
    if not _hook_is_there:
        sys.addaudithook(_start_nothing)
        _hook_is_there = True
    # Counted from here, so that asking for the key starts nothing either.
    _open_commands += 1
    try:
        db = OwnerDatabase(_from_stdin() if stdin else _from_prompt(_ASK))
        try:
            yield db
        finally:
            db._db.close()
    finally:
        _open_commands -= 1


def _from_stdin() -> Address:
    if sys.stdin is None or sys.stdin.isatty():
        raise AddressInvalid("nothing is piped in, and at a terminal the key would be shown. Leave stdin out to be asked")
    found = _decoded(sys.stdin.buffer.read(_MAX_KEY_BYTES + 1))
    if found is None:
        raise AddressInvalid("what was piped in is not an address")
    return Address.parse(found)


def _close_this_process() -> None:
    """Keep other programs of this user out of this one's memory, environment
    and open files, and its memory out of a core file."""
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform != "linux":
        return
    if os.geteuid() == 0:
        raise FullKeyRefused("this command runs as root, and so could any other program here, which nothing is closed "
                             "to. Give it as an ordinary user")
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_DUMPABLE and PR_GET_DUMPABLE.
    if libc.prctl(4, 0, 0, 0, 0) or libc.prctl(3, 0, 0, 0, 0):
        raise FullKeyRefused("this process cannot be closed to other programs, so the full key is not asked for")
    # One that was attached before is still there.
    if "TracerPid:\t0\n" not in Path("/proc/self/status").read_text():
        raise FullKeyRefused("another program is attached to this process, so the full key is not asked for")


# ---- guest logins ----------------------------------------------------------

#: What a guest is granted. Left out on purpose: units.case_set_hash and
#: unexercised, reading runs.case_set_hash and built_on, members.db_role, writing
#: jobs.matched_run_id, and doc_notes.saved_at. tests/test_project_guests.py fails when a
#: table gains a column that nobody decided about.
GRANTS = (
    "usage on schema codecalc",
    "select (id) on codecalc.schema_migrations",
    "select on codecalc.projects, codecalc.unit_dependencies, codecalc.cases, codecalc.attempts, codecalc.jobs",
    ("select (id, project_id, name, kind, access, system, codecalc_version, languages, joined_at, last_seen_at), "
    "update (system, codecalc_version, languages, last_seen_at) on codecalc.members"),
    ("select (id, project_id, name, params, returns, float_rule, file_path, git_commit, source_hash, position, "
    "cases_source_hash, not_recordable_reason, created_at, updated_at) on codecalc.units"),
    "update (status, holder, lease_until, claim_number, tries_used, empty_claims, needs_person_reason, updated_at) on codecalc.jobs",
    ("insert (id, job_id, member_id, claim_number, try_number, outcome, route, model, file_path, git_commit, code_hash, "
    "tokens, cost_usd) on codecalc.attempts"),
    ("select (id, attempt_id, member_id, scope, verdict, system, language_version, codecalc_version, source_hash, "
    "float_rule, rules_version, cases_total, cases_matched, cases_mismatched, output_cut, trap_caught, "
    "first_mismatch, finished_at, created_at), "
    "insert (id, attempt_id, member_id, scope, verdict, system, language_version, codecalc_version, source_hash, "
    "case_set_hash, float_rule, rules_version, built_on, cases_total, cases_matched, cases_mismatched, output_cut, "
    "trap_caught, first_mismatch, finished_at) on codecalc.runs"),
    "select, insert (project_id, library, version, topic, note, source_url, licence, saved_by, expires_at) on codecalc.doc_notes",
    ("execute on function codecalc.is_guest(), codecalc.guest_projects(), codecalc.is_own_member(uuid), "
    "codecalc.case_set_version(uuid), codecalc.delete_ended_notes(), codecalc.not_free(codecalc.jobs, boolean)"),
)


@dataclass(frozen=True)
class Guest:
    member_id: UUID
    role: str
    #: What the other person needs. Put it in a file with `hand_over`, never in
    #: a tool's result.
    address: Address
    #: What could not be found out about where the server may have written the
    #: password down. () on an ordinary Postgres, which never receives it.
    notes: tuple[str, ...] = ()


def create_guest(tx: Tx, address: Address, project_id: UUID, name: str, *,
                 languages: Mapping[str, str] | None = None) -> Guest:
    """A login for somebody else's machine, and its member. A guest that was removed
    keeps its member, so inviting it again under its name gives that one a new
    login; without `languages` it has those it had. ConstraintBroken if the name is
    in use. `address` is the owner's, for the host and database. NotAllowed if this login may not make
    others, or if the server would write the password down."""
    if tx.row("select id from codecalc.projects where id = %s", project_id) is None:
        raise NotFound(f"no project {project_id}")
    if not tx.value("select rolsuper or rolcreaterole from pg_roles where rolname = current_user"):
        raise NotAllowed("this login may not create other logins (CREATEROLE), so it cannot invite a guest")
    # Locked, and then looked at again: another invitation may have been first.
    tx.execute("select 1 from codecalc.members where project_id = %s and name = %s for update", project_id, name)
    known = tx.row("select m.id, m.access, exists (select 1 from pg_roles r where r.rolname = m.db_role) as has_login "
                   "from codecalc.members m where m.project_id = %s and m.name = %s", project_id, name)
    if known and known["access"] != "guest":
        raise ConstraintBroken(f"the project has a member called {name}, and it is not a guest: choose another name",
                               constraint="members_name_unique")
    if known and known["has_login"]:
        raise ConstraintBroken(f"the guest {name} still has a login: take that away first, with remove_guests",
                               constraint="members_name_unique")
    role, password = f"codecalc_guest_{secrets.token_hex(8)}", Secret(secrets.token_urlsafe(32))
    guest = replace(address, user=role, password=password)
    notes: tuple[str, ...] = ()
    if _needs_the_password(tx, address):
        notes = _may_receive_a_password(tx)
        _create_with_password(tx, role, password)
    else:
        tx.execute(f"create role {role} login password '{_verifier(password)}'")
    # Joining it now is what lets `remove_guests` end its sessions at once.
    tx.execute(f"grant {role} to current_user")
    tx.execute(f"alter role {role} connection limit 20")
    if tx.value("select rolsuper or rolcreaterole or rolcreatedb or rolreplication or rolbypassrls "
                "or exists (select 1 from pg_auth_members m where m.member = r.oid) "
                "from pg_roles r where rolname = %s", role):
        raise NotAllowed("this server gives new logins more rights than a guest may have")
    if not tx.value("select has_database_privilege(%s::name, current_database(), 'connect')", role):
        tx.execute(f"do $do$ begin execute format('grant connect on database %I to {role}', current_database()); "
                   "end $do$")
    for grant in GRANTS:
        tx.execute(f"grant {grant} to {role}")
    member_id = known["id"] if known else uuid4()
    if known:
        # `remove_guests` frees these. Somebody may have dropped the login without it.
        tx.execute(_FREE_CLAIMS + "holder = %s", member_id)
        tx.execute("update codecalc.members set db_role = %s, system = 'unknown', codecalc_version = 'unknown', "
                   "languages = coalesce(%s::jsonb, languages), last_seen_at = now() where id = %s",
                   role, None if languages is None else to_json(dict(languages)), member_id)
        return Guest(member_id, role, guest, notes)
    tx.execute("insert into codecalc.members (id, project_id, name, kind, access, db_role, system, codecalc_version, "
               "languages) values (%s, %s, %s, 'machine', 'guest', %s, 'unknown', 'unknown', %s::jsonb)",
               member_id, project_id, name, role, to_json(dict(languages or {})))
    return Guest(member_id, role, guest, notes)


def hand_over(guest: Guest, path: str | os.PathLike[str]) -> None:
    """Write a guest's address to a new file that only this user can read, to
    give to the other person. FileExistsError if there is one."""
    _write_new(Path(path).expanduser(), guest.address.url(), "\n")


@dataclass(frozen=True)
class Removed:
    """Each guest by its member, or by the name of its login if that has lost
    its member."""

    #: Their logins are gone.
    gone: tuple[UUID | str, ...]
    #: Something is in the way of dropping these, and this says what. The login
    #: cannot be used any more, UNLESS the text says that it STILL WORKS. Call
    #: `remove_guests` again later.
    shut_out: dict[UUID | str, str]


#: How long a guest may resist, by connecting again and again or by holding on
#: to its own login's row, before `remove_guests` gives up on it.
_SHUT_OUT_S = 30


def remove_guests(db: Database, project_id: UUID, members: Iterable[UUID] | None = None) -> Removed:
    """Take away the logins of these guests, or of all. Their claims go back on
    the list, and what they submitted stays. "All" includes a login that has
    rights here and no member.

    In steps that are saved one by one, because a guest who wants to stay can
    get in the way of the later ones. One that manages to is in `shut_out`, and
    does not keep the others from being removed.

    ALWAYS do this before an anonymous Neon project is claimed, and go on only
    when `shut_out` is empty: whether a login made in SQL survives a claim has
    not been tested."""
    wanted = None if members is None else set(members)
    with db.transaction() as tx:
        guests = {row["id"] or row["role"]: row["role"] for row in tx.rows(
            "select m.id, r.rolname::text as role from pg_roles r "
            "left join codecalc.members m on m.db_role = r.rolname and m.access = 'guest' "
            "where r.rolname ~ '^codecalc_guest_[0-9a-f]{16}$' and (m.project_id = %s "
            "or m.id is null and has_schema_privilege(r.oid, 'codecalc', 'usage')) "
            "order by m.id", project_id) if wanted is None or row["id"] in wanted}
    gone, left = [], {}
    for who, role in guests.items():
        try:
            _shut_out(db, role)
        except ProjectError as exc:
            left[who] = f"this login STILL WORKS: {exc}{_prepared(db, role)}"
    for who, role in guests.items():
        if who in left:
            continue
        try:
            _drop(db, role)
            gone.append(who)
        except ProjectError as exc:
            left[who] = f"{exc}{_prepared(db, role)}"
    return Removed(tuple(gone), left)


# ---- a guest that is in the way --------------------------------------------
# A guest may lock the row of a job, for as long as it likes, and a change of
# source, cases or rules has to write to the unit's jobs.

#: Tries that wait for whoever holds the lock, and then tries that end the
#: sessions of guests who do; how long each waits for a lock.
_POLITE_TURNS, _POLITE_MS = 3, 1000
_FIRM_TURNS, _FIRM_MS = 3, 5000
#: Whether this login may end a session of `a.usename`.
_MAY_END = "pg_has_role(current_user, a.usename, 'USAGE')"


def run_past_guests(db: Database, work: Callable[[Tx], T]) -> T:
    """`db.run(work)`, for what an owner has to get done. OwnerDatabase.run is
    this, so whoever has the full key from `owner_key` cannot forget it.

    After about three seconds, a guest whose session Postgres names as being in
    the way has that session ended. That can be one which only waits in the same
    queue, for somebody else: to spare those would tell a guest how to be spared.
    It loses nothing, since its machine sends the result again. Nobody else's
    session is touched. TimedOut, with who it is and what to do, when the lock is
    still held after that."""
    def work_once(tx: Tx, lock_ms: int, follow: Callable[[int], None]) -> T:
        _follow(tx, follow, lock_ms)
        return work(tx)
    return _past_guests(db, lambda lock_ms, follow: db.run(lambda tx: work_once(tx, lock_ms, follow)))


def _past_guests(db: Database, attempt: Callable[[int, Callable[[int], None]], T]) -> T:
    seen: list[Row] = []
    for turn in range(_POLITE_TURNS + _FIRM_TURNS):
        firm = turn >= _POLITE_TURNS
        try:
            with _watching(db, seen, end=firm) as follow:
                return attempt(_FIRM_MS if firm else _POLITE_MS, follow)
        except TimedOut as exc:
            if not exc.for_a_lock:
                raise
    raise TimedOut(_in_the_way(db, seen), for_a_lock=True)


def _follow(tx: Tx, follow: Callable[[int], None], lock_ms: int) -> None:
    """Let the watcher know which session to look at, and wait this long for a lock."""
    follow(tx.value("select pg_backend_pid() from (select set_config('lock_timeout', %s, true)) s", str(lock_ms)))


@contextlib.contextmanager
def _watching(db: Database, seen: list[Row], *, end: bool) -> Iterator[Callable[[int], None]]:
    """While a transaction waits, find out from a second connection for whom: the
    one that waits cannot ask, and afterwards nobody can tell. Opens none if the
    work is done soon."""
    done, pid = threading.Event(), [0]

    def look() -> None:
        while not done.wait(0.3):
            if pid[0]:
                # Not `transaction`, which reads the list of migrations: that is
                # locked, or not up to date, when it is a migration that waits.
                with contextlib.suppress(ProjectError), db._transaction() as tx:
                    found = tx.rows(
                        # No table of the project: a migration may have locked it.
                        "with b as (select a.pid, a.usename::text as login, "  # noqa: S608
                        "       a.usename ~ '^codecalc_guest_[0-9a-f]{16}$' and not pg_has_role(a.usename, "
                        "       (select relowner from pg_class where oid = 'codecalc.jobs'::regclass), 'USAGE') as guest, "
                        f"      {_MAY_END} as may_end "
                        "  from pg_stat_activity a where a.pid = any(pg_blocking_pids(%s)) and a.usename is not null) "
                        # In the statement that found it, so that it is still the same session.
                        "select *, case when guest and may_end and %s then pg_terminate_backend(pid) end as ended from b",
                        pid[0], end)
                    if found:
                        seen[:] = found

    watcher = threading.Thread(target=look, daemon=True)
    watcher.start()
    try:
        yield lambda number: pid.__setitem__(0, number)
    finally:
        done.set()
        watcher.join()


def _in_the_way(db: Database, seen: list[Row]) -> str:
    said = "nothing was saved: "
    for row in seen:
        if row["guest"]:
            role, member = row["login"], None
            # Only now, when nothing of ours is locked any more.
            with contextlib.suppress(ProjectError), db._transaction() as tx:
                member = tx.row("select id, name from codecalc.members where db_role = %s and access = 'guest'", role)
            said += f"the guest login {role}" + (f" ({member['name']})" if member else "") + (
                " keeps a part of this project locked. Take its access away with remove_guests, member "
                f"{member['id'] if member else role}")
            if not row["may_end"]:
                said += (". This login may not end its sessions; one that may does it with: select "  # noqa: S608
                         f"pg_terminate_backend(pid) from pg_stat_activity where usename = '{role}'")
            return said
    if seen:
        return f"{said}another session of {seen[0]['login']} keeps a part of this project locked. Try again when it is done"
    return f"{said}something keeps a part of this project locked, and it could not be seen what. Try again; if it stays, an administrator of the server looks into pg_prepared_xacts"


def _prepared(db: Database, role: str) -> str:
    """What to do about a transaction that this login prepared: it has no
    session that could be ended, and keeps its locks for ever. Its name is
    whatever the guest chose, so it is not repeated here."""
    with contextlib.suppress(ProjectError), db.transaction() as tx:
        if tx.value("select exists (select 1 from pg_prepared_xacts where owner = %s::name)", role):
            return (f". The guest left a prepared transaction behind. An administrator of the server finds it in "
                    f"pg_prepared_xacts, with the owner {role}, and ends it with ROLLBACK PREPARED")
    return ""


def _shut_out(db: Database, role: str) -> None:
    """No new session for this login, and none left. A session that holds the
    login's row, by an ALTER ROLE it does not finish, would block the first
    half, so its sessions are ended all the while."""
    deadline, done = time.monotonic() + _SHUT_OUT_S, threading.Event()

    def end_sessions() -> int:
        with db.transaction() as tx:
            return tx.value("select count(pg_terminate_backend(pid)) from pg_stat_activity where usename = %s::name",
                            role)

    def keep_ending() -> None:
        while not done.is_set() and time.monotonic() < deadline:
            with contextlib.suppress(ProjectError):
                end_sessions()
            done.wait(0.05)

    def attempt(sql: str) -> None:
        while True:
            try:
                with db.transaction() as tx:
                    tx.execute(sql)
                return
            except (TimedOut, Conflict, Unavailable, QueryFailed) as exc:
                # QueryFailed: "tuple concurrently updated", the row just changed.
                if time.monotonic() >= deadline:
                    raise TimedOut(f"the guest login {role} could not be shut out: {exc}") from None
            time.sleep(0.05)

    with db.transaction() as tx:
        joined = tx.value("select pg_has_role(current_user, %s::name, 'USAGE')", role)
    if not joined:
        attempt(f"grant {role} to current_user")
    helper = threading.Thread(target=keep_ending, daemon=True)
    helper.start()
    try:
        attempt(f"alter role {role} nologin connection limit 0")
    finally:
        done.set()
        helper.join()
    while end_sessions():
        if time.monotonic() >= deadline:
            raise TimedOut(f"the guest login {role} takes no new sessions, but one that it has does not end")
        time.sleep(0.05)


_FREE_CLAIMS = "update codecalc.jobs set status = 'open', holder = null, lease_until = null, updated_at = now() where "


def _drop(db: Database, role: str) -> None:
    """Free its claims, then remove the login and all it owns or was granted,
    in every database of the server that this login may connect to."""
    with db.transaction() as tx:
        tx.execute(_FREE_CLAIMS + "holder in (select id from codecalc.members where db_role = %s)", role)  # noqa: S608 - no value in it
        others = [row["datname"] for row in tx.rows(
            "select distinct d.datname::text from pg_shdepend s join pg_database d on d.oid = s.dbid "
            "where s.refclassid = 'pg_authid'::regclass and s.refobjid = %s::regrole "
            "and d.datname <> current_database()", role)]
    for name in others:
        other = Database(replace(db.address, database=name))
        try:
            # Not `transaction`: that one is for databases with a project in them.
            with other._transaction() as tx:
                tx.execute(f"drop owned by {role}")
        finally:
            other.close()
    with db.transaction() as tx:
        tx.execute(f"drop owned by {role}")
        tx.execute(f"drop role {role}")


def _create_with_password(tx: Tx, role: str, password: Secret) -> None:
    """The password as a parameter, then read inside a block: neither text has
    it. An error goes on without its trace, which has the parameter in it."""
    failure = None
    try:
        tx.value("select set_config('codecalc.new_password', %s, true) is null", password.reveal())
        tx.execute(f"do $do$ begin execute format('create role {role} login password %L', "
                   "current_setting('codecalc.new_password')); end $do$")
        tx.value("select set_config('codecalc.new_password', '', true)")
    except ProjectError as exc:
        failure = exc.with_traceback(None)
    if failure:
        raise failure


def _verifier(password: Secret) -> str:
    """What Postgres stores for a password (RFC 5803). Made here, so that the
    password itself is in no statement, statistic or log. `password` is ASCII."""
    salt, rounds = secrets.token_bytes(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.reveal().encode("ascii"), salt, rounds)
    client = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")
    salt64, client64, server64 = (base64.b64encode(part).decode() for part in (salt, client, server))
    return f"SCRAM-SHA-256${rounds}:{salt64}${client64}:{server64}"


def _needs_the_password(tx: Tx, address: Address) -> bool:
    """Neon takes no verifier: it wants to see the password itself."""
    return (address.host.lower().rstrip(".").endswith(".neon.tech")
            or bool(tx.value("select exists (select 1 from codecalc.projects where host like 'neon%') "
                             "or exists (select 1 from pg_settings where name like 'neon.%')")))


def _may_receive_a_password(tx: Tx) -> tuple[str, ...]:
    """NotAllowed if the server writes parameters, or statements inside a block,
    down. Returns the settings it would not show. NOT TESTED on Neon itself."""
    names = ("pg_stat_statements.track", "log_statement", "log_min_duration_statement", "log_min_duration_sample",
             "log_transaction_sample_rate", "log_parameter_max_length", "log_parameter_max_length_on_error")
    found = {row["name"]: row["setting"] for row in
             tx.rows("select name, setting from pg_settings where name = any(%s::text[])", list(names))}
    problem = ""
    if found.get("pg_stat_statements.track") == "all":
        problem = "pg_stat_statements.track is 'all'"
    elif found.get("log_parameter_max_length") != "0" and (
            found.get("log_statement") == "all" or found.get("log_min_duration_statement") == "0"
            or found.get("log_min_duration_sample") == "0"
            or float(found.get("log_transaction_sample_rate", "0")) > 0):
        problem = "it logs the parameters of statements"
    elif found.get("log_parameter_max_length_on_error", "0") != "0":
        problem = "it logs the parameters of failed statements"
    if problem:
        raise NotAllowed(f"this server would write the guest's password down: {problem}")
    return tuple(f"the server does not show its setting {name}" for name in names if name not in found)
