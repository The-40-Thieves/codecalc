"""Provider-neutral execution lifecycle and crash-recovery journal."""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import contract, errors, executor
from .providers import (
    ComputationSpec,
    ExecutionProvider,
    ProviderOperationFailure,
    ProviderRegistry,
    UnknownProvider,
    UnsupportedCapability,
    attach_receipt,
)

#: Non-terminal states: a run in one of these may still produce a result, so
#: its journal must never be pruned and its future may still complete.
_ACTIVE_STATES = frozenset({"running", "cancelling"})
#: Terminal states: the future is done and `result` (if any) is final. Only
#: journals in one of these are eligible for pruning.
_TERMINAL_STATES = frozenset({"finished", "cleaned", "recovered"})
#: How long past its deadline a record with NO owner (written by a version
#: before ownership existed) must be before it counts as abandoned.
_UNOWNED_GRACE_S = 3600
#: Dead owners recovered at a time. Each costs an open file while it is locked,
#: and a common limit is 256 for the whole process.
_OWNER_BATCH = 32
#: How long one recovery goes on asking remote services. A call that has begun
#: is not cut short, so it can end a little later.
_SWEEP_LIMIT_S = 300.0
#: Finished remote runs kept beyond `max_completed` because their service has not
#: confirmed that they are cleaned up. Past this the oldest record is dropped.
_MAX_UNCLEANED = 256
#: How the name of every dependency folder begins, in the temporary directory.
_WORKDIR_PREFIX = "codecalc-deps-"
_WINDOWS = os.name == "nt"
#: The name `_write_record` writes a record under before renaming it.
_TEMPORARY = re.compile(r"(.+)\.[0-9a-f]{32}\.tmp")


def _try_lock(fd: int) -> bool:
    """Take an exclusive OS lock on `fd` without waiting; False if it is held.

    The lock belongs to this open file, not to the process: two supervisors in
    one process exclude each other exactly as two processes do. The system
    drops it when the last copy of the handle closes, however its holder died.
    Any error other than "held" is raised, never read as either answer.
    """
    try:
        if _WINDOWS:
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


#: Every lock file handle this process has open, and the guard that keeps a
#: fork from landing between opening one and listing it here.
_lock_fds: set[int] = set()
_fds_guard = threading.Lock()


def _close_lock(fd: int) -> None:
    with _fds_guard:
        _lock_fds.discard(fd)
        os.close(fd)


def _drop_in_child() -> None:
    """Close a forked child's copies of our lock handles.

    A lock lasts until its last copy closes, so a child still at work when
    this process is killed (guarded.py forks one per symbolic call) would make
    the dead look alive. Closing a copy does not unlock the parent's; an
    explicit unlock would.
    """
    for fd in _lock_fds:
        with contextlib.suppress(OSError):
            os.close(fd)
    _lock_fds.clear()
    _fds_guard.release()


if hasattr(os, "register_at_fork"):  # Windows has no fork
    os.register_at_fork(before=_fds_guard.acquire,
                        after_in_parent=_fds_guard.release,
                        after_in_child=_drop_in_child)


def _lock_file(path: Path, flags: int) -> int | None:
    """Open and lock `path`; None if it is held, or was deleted meanwhile.

    The last check matters: a lock on a file that is no longer at `path`
    excludes nobody, because everyone else opens whatever is there now.
    No child process can keep the lock alive after this one dies: `os.open`
    handles close when a child starts another program, and `_drop_in_child`
    closes them in one that was only forked.
    """
    with _fds_guard:
        fd = os.open(path, os.O_RDWR | flags, 0o600)
        _lock_fds.add(fd)
    try:
        # A umask can take the owner's rights away as well, and others open this
        # file later. Only then is it changed: it can be an older one, or shared.
        if os.name != "nt" and os.fstat(fd).st_mode & 0o600 != 0o600:
            with contextlib.suppress(PermissionError):
                os.fchmod(fd, 0o600)
        if _try_lock(fd) and os.path.samestat(os.fstat(fd), path.stat()):
            return fd
    except FileNotFoundError:
        pass  # deleted since we opened it: the same answer as "held", below
    except BaseException:
        _close_lock(fd)
        raise
    _close_lock(fd)
    return None


def _lock_dead_owner(path: Path) -> int | None:
    """Lock an owner's file, which proves the owner is dead; None if it is
    alive, or if this filesystem cannot say."""
    try:
        return _lock_file(path, 0)
    except OSError:
        return None


def _retry_denied(operation: Callable[[], object], wait: bool = True) -> None:
    """Run `operation`, trying again for about a quarter second if refused
    (once only without `wait`).

    Windows refuses to replace or delete a file while another process has it
    open, and another codecalc sharing the directory opens every record to read
    it. That is over in a moment; a real lack of permission is not, and is
    raised.
    """
    for pause in (0.01, 0.03, 0.07, 0.15) if wait else ():
        try:
            operation()
            return
        except PermissionError:
            time.sleep(pause)
    operation()


def _delete_lock_file(path: Path, fd: int) -> None:
    """Delete a lock file and release it, in that order where the OS allows.

    Deleting first leaves no moment in which someone else can lock a file that
    is about to go. Windows refuses to delete an open file, so there it goes
    after the close; if another process has opened it by then, that delete is
    refused too and the file is left for the next sweep.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _close_lock(fd)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # still open elsewhere, or not ours to delete
    else:
        _close_lock(fd)


def _owner_is_complete(fd: int, unread: set[str]) -> bool:
    """Whether none of the `unread` run ids can be this owner's.

    An owner lists each run in its lock file before writing the run's record,
    so the list is never short. An empty one proves nothing.
    """
    if not unread:
        return True
    runs = _listed_runs(fd)
    return bool(runs) and runs.isdisjoint(unread)


def _listed_runs(fd: int) -> set[str]:
    """The run ids in an owner's locked file; empty if it cannot be read."""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        with open(fd, encoding="utf-8", closefd=False) as lock:
            return set(lock.read().split())
    except (OSError, ValueError):
        return set()


def _provider_kind(provider: ExecutionProvider) -> str:
    return getattr(provider, "provider_kind", type(provider).__name__)


def _provider_service(provider: ExecutionProvider) -> str | None:
    """Which remote service the provider talks to; None if it has none."""
    return getattr(provider, "service_identity", None)


def _say_left(path: Path, why: str) -> None:
    """Tell the operator of a record that no later start will settle."""
    with contextlib.suppress(OSError, ValueError):  # nobody reads stderr
        print(f"codecalc: left run record {path.name}: {why}. The file can be "
              f"deleted once nothing of that run is running there any more.",
              file=sys.stderr)


def _is_uncleaned(record: dict) -> bool:
    """Whether a finished run may still have something at a remote service. Only
    those have a service; a local run is never cleaned and needs none of it."""
    return (record.get("state") == "finished" and not record.get("cleaned")
            and record.get("provider_service") is not None)


class _Remotes:
    """What one recovery has learned about the providers it asks."""

    def __init__(self) -> None:
        #: Those that cannot be asked: their other records wait for another
        #: start, so that each does not cost a timeout before the rest.
        self.left: set[str] = set()
        self._answered: set[str] = set()
        self._deadline = time.monotonic() + _SWEEP_LIMIT_S
        self._said_late = False

    def may_ask(self, provider: ExecutionProvider) -> bool:
        """Raises if the provider does not answer at all."""
        if provider.provider_id in self.left or self.late():
            return False
        if provider.provider_id not in self._answered:
            check = getattr(provider, "check_answers", None)
            if check is not None:
                check()
            self._answered.add(provider.provider_id)
        return not self.late()

    def late(self) -> bool:
        """Whether the time for asking is over. To be asked before every request."""
        if time.monotonic() < self._deadline:
            return False
        if not self._said_late:
            self._said_late = True
            with contextlib.suppress(OSError, ValueError):  # nobody reads stderr
                print("codecalc: recovering runs took too long, the remaining "
                      "remote ones are left for a later start", file=sys.stderr)
        return True

    def failed(self, provider: ExecutionProvider | None, exc: Exception) -> None:
        """Decide whether a failure concerns one run or all of the provider's."""
        if provider is None:
            return
        gone = getattr(exc, "unreachable", isinstance(exc, ConnectionError))
        if not gone and getattr(exc, "no_reply", False) and not self.late():
            # One slow call, or a service that hangs? Its health check tells.
            try:
                provider.check_answers()
            except Exception:
                gone = True
        if gone:
            self.left.add(provider.provider_id)


def _workdir_is_left(record: dict) -> bool:
    """Whether the record names a dependency folder that still needs cleaning."""
    if not record.get("workdir") or record.get("workdir_cleaned"):
        return False
    try:
        os.lstat(str(record["workdir"]))
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False  # gone, or never a path
    except OSError:
        return True  # cannot tell
    return True


def _release_workdir(workdir: str, identity: tuple[int, int] | None) -> bool:
    """Delete a run's dependency folder; True if nothing is left to do for it.

    That is so when it is gone, and when it is refused as not provably ours: a
    folder without an identity, or with another one, will never pass. It is
    NOT so when the delete itself failed (a file in it still open, say): the
    record must go on naming the folder, so that the next recovery tries again.
    """
    try:
        os.lstat(workdir)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return True  # gone, or never a path
    except OSError:
        return identity is None  # cannot tell now
    return (executor._rmtree_checked(workdir, identity) or identity is None
            or executor._dir_identity(workdir) != identity)


def _release_recorded_workdir(record: dict) -> bool:
    """Settle the dependency folder that a record names; True if the record changed.

    Recovery removes only the dependency folders that codecalc makes: a folder
    whose name begins with `_WORKDIR_PREFIX`, directly in this process's own
    temporary directory. That directory is compared as a directory, not as
    text, since one has several spellings (/var and /private/var on macOS,
    short names and letter case on Windows), and this process's own is used.

    Any other folder is left, and said once. One that another codecalc, with
    another temporary directory, may have made stays named in the record: a
    start with that directory removes it. `workdir_temp` helps to tell that
    case, and older records lack it.
    """
    workdir = Path(str(record["workdir"]))
    try:
        found = os.lstat(workdir)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        record["workdir_cleaned"] = True  # gone, or never a path
        return True
    waits = False
    # A Windows junction looks like a plain folder except for its reparse tag.
    if (workdir.is_absolute() and workdir.name.startswith(_WORKDIR_PREFIX)
            and stat.S_ISDIR(found.st_mode) and not getattr(found, "st_reparse_tag", 0)):
        temporary = Path(tempfile.gettempdir())
        if temporary.samefile(workdir.parent):
            identity = record.get("workdir_identity")
            if not _release_workdir(str(temporary / workdir.name),
                                    tuple(identity) if identity else None):
                return False
            record["workdir_cleaned"] = True
            return True
        waits = Path(str(record.get("workdir_temp") or workdir.parent)) == workdir.parent
    if waits and record.get("workdir_left"):
        return False  # said at an earlier start
    record["workdir_left" if waits else "workdir_cleaned"] = True
    with contextlib.suppress(OSError, ValueError):  # nobody reads stderr
        print(f"codecalc: left the folder {str(workdir)!r}, which a run record names: "
              + ("it is not in this process's temporary directory" if waits else
                 "it is not a dependency folder that codecalc makes"), file=sys.stderr)
    return True


def _unowned_is_abandoned(record: dict) -> bool:
    deadline = record.get("deadline")
    if deadline is None:
        return True
    try:
        return time.time() - float(deadline) > _UNOWNED_GRACE_S
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True, slots=True)
class RunHandle:
    """Stable identity returned immediately after a provider accepts a run."""

    run_id: str
    provider_id: str
    started_at: float
    deadline: float


@dataclass(slots=True)
class _Run:
    handle: RunHandle
    provider: ExecutionProvider
    spec: ComputationSpec
    #: None only in the brief window `start()` holds `self._lock` between
    #: inserting this record (so its journal names `workdir` on disk BEFORE
    #: the worker thread can possibly start) and the `self._pool.submit()`
    #: call that gives it a real future — see `start()`'s own comment.
    #: Every method that reads `.future` (`_collect`, `_reap_completed_locked`,
    #: `wait`, `cancel`) only ever runs after `start()` has returned, itself
    #: serialized on the same lock, so none of them ever observes None.
    future: Future[dict] | None = None
    state: str = "running"
    result: dict | None = None
    cleaned: bool = False
    #: the capability broker's decision for this run, threaded through
    #: so `_collect`'s receipt carries the same `capabilities` block a sync
    #: execute_code result does. In-memory only (not journalled): a recovered
    #: orphan is cancelled/cleaned, never re-collected into a receipt.
    capability_decision: object | None = None
    #: fix round 2: the ORIGINAL request spec, when the broker narrowed
    #: `spec` for execution (a denied network forces `no_net`). The receipt must
    #: name the request AS WRITTEN — same invariant the sync path holds in
    #: execution_service.execute, which re-attaches with the original spec — so
    #: `spec_hash`/`limits.requested` describe what was ASKED while `spec`
    #: (enforced) governs the run. None means "no narrowing"; `_collect` falls
    #: back to `spec`.
    receipt_spec: ComputationSpec | None = None
    #: A per-run temp directory a caller's `runner` callable used (today:
    #: run_submit's dependency-install step, which needs the workdir to
    #: exist BEFORE the provider runs) — owned by THIS run record, not by
    #: whoever called `start()`, so it is released exactly once no matter
    #: which of inspect/wait/the next submission's opportunistic reap is the
    #: one that actually collects this run. None means "no such directory",
    #: the overwhelming common case (no dependencies declared).
    workdir: str | None = None
    workdir_identity: tuple[int, int] | None = None
    #: Set True the moment `workdir` is actually removed (in `_collect`, or
    #: by a startup `recover_orphans` sweep after a crash) — journalled
    #: alongside `workdir` so a restart can tell "still needs releasing"
    #: from "already released", the same distinction `cleaned` already
    #: makes for the provider's own side of a run.
    workdir_cleaned: bool = False
    #: False while the record on disk is behind this one because writing it
    #: failed; whatever touches the run next tries again (`_save`).
    saved: bool = True
    #: Held during the provider's cleanup of this run, which can take as long
    #: as a remote service takes to answer. The supervisor's own lock is not.
    cleaning: threading.Lock = field(default_factory=threading.Lock)
    #: Set when a worker takes the run, which may be long after `start()`.
    started: threading.Event = field(default_factory=threading.Event)


class CodedRunFailure(Exception):
    """Raised by a caller-supplied `start(runner=...)` callable to report a
    PRE-EXECUTION failure — one that never reached the provider — as this
    run's own terminal, ALREADY-CODED result, rather than the generic
    `errors.INTERNAL` wrapping `_failed_result` gives every other raised
    exception.

    `result` is returned to the caller of `run_inspect`/`wait` AS-IS (already
    a stamped error dict: `ok`, `code`, `error`, `remedy`, `provider_error`,
    ...) with no execution receipt attached — mirroring every other
    pre-execution refusal in this codebase (a receipt claims "this ran",
    which a pre-execution failure did not). Today's one caller is
    `run_submit`'s dependency-install step: a refused/failed install never
    reaches `provider.execute`, and this is how that distinction survives
    being run on a background worker thread instead of returned directly.
    """

    def __init__(self, result: dict) -> None:
        self.result = result
        super().__init__(result.get("error", "runner failed before executing"))


class TooManyActiveRuns(RuntimeError):
    """The admission cap (`max_active_runs`) is already at capacity.

    A caller that never inspects/cancels its runs, or a burst of run_submit
    calls, would otherwise grow `_runs` and its background thread pool
    without bound — nothing else here rejects a submission. `active` and
    `limit` are carried so the message and any structured error built from
    them can both report the actual numbers rather than a generic refusal.
    """

    def __init__(self, active: int, limit: int) -> None:
        self.active = active
        self.limit = limit
        super().__init__(
            f"{active} runs are already active against a limit of {limit}"
        )


class RunStateUnavailable(RuntimeError):
    """This supervisor cannot lock, list or record a run in the state directory.

    Refused rather than run unprotected: without the lock another codecalc
    sharing the directory could not tell a live run from a dead one, and
    without the record nothing could clean up after a crash.
    """

    code = "run_state_unavailable"

    def __init__(self, state_dir: Path, reason: OSError) -> None:
        self.state_dir = state_dir
        super().__init__(
            f"cannot start a supervised run: recording it in the run state "
            f"directory {state_dir} failed ({reason}); that directory must be "
            "writable, have free space and support file locks, and "
            "CODECALC_RUN_STATE_DIR can name another one"
        )

    def as_result(self) -> dict:
        """The coded error both callers of `start()` return."""
        return errors.error_result(
            errors.INTERNAL, str(self), provider_error=self.code,
            remedy="fix what the message names, or set CODECALC_RUN_STATE_DIR to "
                   "another directory and restart codecalc",
        )


class RunSupervisor:
    """Own run identity, cancellation, collection, cleanup, and recovery.

    The journal intentionally contains metadata only: source, stdin, output and
    credentials never become crash-recovery state. A process that restarts
    cannot reattach to an arbitrary provider's in-memory handle, so recovery is
    conservative: ask the recorded provider to cancel and clean the orphan.
    """

    def __init__(self, registry: ProviderRegistry, *, state_dir: Path,
                 max_completed: int = 128, workers: int = 8,
                 max_active_runs: int = 64) -> None:
        if max_completed < 0:
            raise ValueError("max_completed must be non-negative")
        if max_active_runs < 1:
            raise ValueError("max_active_runs must be positive")
        self.registry = registry
        self.state_dir = state_dir
        self.max_completed = max_completed
        self.max_active_runs = max_active_runs
        # Not created here: `codecalc status` and every other importer build a
        # supervisor too, and an unusable directory must fail the run that needs
        # it (`_claim_run`), not the import.
        self._pool = ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="codecalc-run")
        self._lock = threading.RLock()
        self._runs: dict[str, _Run] = {}
        self._owners = state_dir / "owners"
        #: Names this supervisor in every record it writes; None until its
        #: first `start()`.
        self.owner_id: str | None = None
        #: The locked handle behind `owner_id`. Deliberately a bare descriptor
        #: that nothing closes: a run can outlive the last reference to this
        #: object, so only the end of the process may release it.
        self._owner_fd: int | None = None

    def _claim_run(self, run_id: str) -> None:
        """Make `run_id` this supervisor's: list it in our own locked file,
        taking one first if we have none. Called before the run's record is
        written, so a record never names an owner whose lock is not held, and
        the list is never missing a run that has a record
        (`_owner_is_complete`)."""
        moved: list[_Run] = []
        try:
            if self._owner_file_is_ours():
                self._list_runs(self._owner_fd, [run_id])
            else:
                # The first run, or someone deleted the file or the whole
                # directory. Then the runs whose record still matters move to
                # the new owner. The old handle stays open and locked: if the
                # directory was only renamed, its records still name that owner.
                moved = [r for r in self._runs.values()
                         if r.state in _ACTIVE_STATES or not r.saved
                         or (r.workdir is not None and not r.workdir_cleaned)]
                owner_id, fd = self._lock_new_file()
                try:
                    self._list_runs(fd, [*(r.handle.run_id for r in moved), run_id])
                except OSError:
                    _delete_lock_file(self._owners / f"{owner_id}.lock", fd)
                    raise
                self.owner_id, self._owner_fd = owner_id, fd
        except OSError as exc:
            raise RunStateUnavailable(self.state_dir, exc) from exc
        for run in moved:
            run.saved = False
        self._save_behind()

    def _owner_file_is_ours(self) -> bool:
        """Whether the file we locked is still the one at our owner's path."""
        if self._owner_fd is None:
            return False
        try:
            return os.path.samestat(os.fstat(self._owner_fd),
                                    (self._owners / f"{self.owner_id}.lock").stat())
        except OSError:
            return False

    @staticmethod
    def _list_runs(fd: int, run_ids: list[str]) -> None:
        entry = "".join(f"\n{run_id}" for run_id in run_ids).encode()
        if os.write(fd, entry) != len(entry):
            raise OSError("the lock file could not be written in full")

    def _lock_new_file(self) -> tuple[str, int]:
        """A sweep may lock or delete a new file in the instant before our own
        lock lands (no record names it yet, so it looks abandoned); then take
        another."""
        executor.make_private_dir(self._owners)
        for _ in range(10):
            owner_id = uuid.uuid4().hex
            path = self._owners / f"{owner_id}.lock"
            try:
                fd = _lock_file(path, os.O_CREAT | os.O_EXCL)
            except OSError:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
                raise
            if fd is not None:
                return owner_id, fd
        raise OSError(f"could not lock a new file in {self._owners}")

    def _path(self, run_id: str) -> Path:
        return self.state_dir / f"{run_id}.json"

    def _write(self, run: _Run, wait: bool = True) -> None:
        payload = {
            **asdict(run.handle),
            "owner": self.owner_id,
            "provider_kind": _provider_kind(run.provider),
            "state": run.state,
            "cleaned": run.cleaned,
            "updated_at": time.time(),
        }
        service = _provider_service(run.provider)
        if service is not None:
            payload["provider_service"] = service
        # Only when a run actually has one (the common case has none) — kept
        # OUT of the payload otherwise so an old journal record and a
        # dependency-free run's record stay byte-identical to before this
        # field existed. `workdir_identity` is a tuple; JSON has no tuple, so
        # it round-trips through `recover_orphans` as a 2-element list and is
        # re-tupled there before the identity check.
        if run.workdir is not None:
            payload["workdir"] = run.workdir
            payload["workdir_identity"] = run.workdir_identity
            payload["workdir_cleaned"] = run.workdir_cleaned
            payload["workdir_temp"] = tempfile.gettempdir()
        self._write_record(self._path(run.handle.run_id), payload, wait=wait)

    @staticmethod
    def _write_record(destination: Path, payload: dict, *, wait: bool = True) -> None:
        temporary = destination.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as record:
                if os.name != "nt":
                    os.fchmod(fd, 0o600)  # whatever the umask took away
                record.write(json.dumps(payload, sort_keys=True))
            _retry_denied(lambda: temporary.replace(destination), wait)
        except BaseException:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise

    def _save(self, run: _Run, wait: bool = True) -> bool:
        """Write the record of a run that has started; False if that failed.

        Not raised: the run and its result are fine, and the caller asked for
        those. `run.saved` remembers the debt. If this process dies before it
        is paid, the record still says "running" and is recovered as such.
        """
        try:
            self._write(run, wait=wait)
        except OSError as exc:
            first, run.saved = run.saved, False
            if first:
                with contextlib.suppress(OSError, ValueError):  # nobody reads stderr
                    print(f"codecalc: could not update the record of run "
                          f"{run.handle.run_id}, will retry: {exc}", file=sys.stderr)
        else:
            run.saved = True
        return run.saved

    def _save_behind(self) -> None:
        """Try again to write the records that are behind. Only the first
        failure is waited out: each wait takes a moment."""
        wait = True
        for run in self._runs.values():
            if not run.saved:
                wait = self._save(run, wait=wait) and wait

    def start(self, spec: ComputationSpec, *, provider_id: str | None = None,
              capability_decision: object | None = None,
              receipt_spec: ComputationSpec | None = None,
              runner: Callable[[], dict] | None = None,
              workdir: str | None = None,
              workdir_identity: tuple[int, int] | None = None) -> RunHandle:
        """Submit `spec` to a background worker; returns immediately.

        `runner`, when given, REPLACES the normal `provider.execute(spec)` /
        `provider.execute_managed(run_id, spec)` dispatch: it is called with
        no arguments on the SAME worker thread, and its return value (or a
        raised `CodedRunFailure`/any other exception) becomes this run's
        result exactly the way a provider's own return value/raise would.
        The one caller today (`run_submit`) uses this to run an
        install-dependencies-THEN-execute step entirely in the background,
        so "returns immediately" stays true even when the run declares
        dependencies. `workdir`/`workdir_identity` name a directory THIS
        run's own record now owns (created by the caller before this call,
        typically for that same `runner` to install into) — released
        exactly once, on this run's first collection (`_collect`), or by
        `recover_orphans` at the next startup if the process dies first.
        """
        provider = self.registry.select(provider_id, spec=spec)
        now = time.time()
        handle = RunHandle(
            run_id=uuid.uuid4().hex,
            provider_id=provider.provider_id,
            started_at=now,
            deadline=now + max(0, spec.timeout),
        )
        if runner is not None:
            operation, arguments = runner, ()
        else:
            managed = provider.describe()["capabilities"].get("managed_runs", False)
            operation = provider.execute_managed if managed else provider.execute
            arguments = (handle.run_id, spec) if managed else (spec,)
        # Admission cap (fix round, review Important #3a): nothing
        # else here rejects a submission, so an unbounded burst of
        # run_submit calls — or a caller that never inspects/cancels —
        # grows `_runs` and the thread pool without limit. Counted and
        # inserted under the SAME lock acquisition as a single atomic step,
        # not "check, then insert": two concurrent start() calls each
        # passing the check before either inserts would otherwise let the
        # active count exceed `max_active_runs` by more than one.
        # `self._pool.submit()` only enqueues and returns immediately, so
        # doing it here does not hold the lock through any real work.
        with self._lock:
            # F5 (cross-vendor): reap done futures BEFORE counting, so a run
            # that finished with nobody polling it stops occupying a slot.
            # Admission counts `_ACTIVE_STATES`, and a completed-but-uncollected
            # future sits in "running" until inspect()/wait() transitions it —
            # so a fast finished run made the next submit spuriously
            # RESOURCE_EXHAUSTED, contradicting the error's own "wait for one to
            # finish, then retry". Aligned with the state-aware prune: the state
            # a run RECORDS decides whether it is active, not the label it was
            # last left at.
            self._reap_completed_locked()
            active = sum(1 for r in self._runs.values() if r.state in _ACTIVE_STATES)
            if active >= self.max_active_runs:
                raise TooManyActiveRuns(active, self.max_active_runs)
            self._claim_run(handle.run_id)
            # Journal FIRST, submit SECOND (cross-vendor review): the run
            # record — `future=None` for this brief instant, see `_Run`'s own
            # comment — is built, inserted into `self._runs`, and WRITTEN TO
            # DISK before `self._pool.submit()` ever gives the worker thread a
            # chance to run. The previous order submitted first and journalled
            # after; a kill in that window left a workdir the worker had
            # already started installing into, or would start into the
            # instant it got scheduled, with NO on-disk record naming it —
            # `recover_orphans()`'s sweep has nothing to find. Writing the
            # journal before the worker can possibly start closes that
            # window entirely, at the cost of one extra disk write for a
            # run that gets admission-rejected between the two steps, which
            # cannot happen: both now happen inside the SAME lock, and either
            # one failing undoes the insertion below.
            run = _Run(handle=handle, provider=provider, spec=spec,
                       capability_decision=capability_decision,
                       receipt_spec=receipt_spec, workdir=workdir,
                       workdir_identity=workdir_identity)
            self._runs[handle.run_id] = run
            try:
                try:
                    self._write(run)
                except OSError as exc:
                    raise RunStateUnavailable(self.state_dir, exc) from exc

                def work() -> dict:
                    run.started.set()
                    return operation(*arguments)

                run.future = self._pool.submit(work)
            except Exception as failure:
                # cross-vendor review: `self._pool.submit()` CAN raise —
                # ThreadPoolExecutor spawns worker threads lazily, and "cannot
                # start new thread" under OS thread exhaustion is a real,
                # reproduced failure, not a hypothetical. By this point the
                # run is ALREADY in `self._runs` and journalled, with
                # `future` still None. Left there, it would sit "running"
                # forever (nothing will ever complete its future), and EVERY
                # later `start()`/`inspect()` call would crash dereferencing
                # None in `_reap_completed_locked()`'s/`inspect()`'s own
                # `run.future.done()` — a process-wide denial of service
                # until restart. Undo the insertion entirely: remove it from
                # `self._runs` (it never became a real run), release any
                # workdir it owned (nothing else ever will now), and
                # journal it TERMINAL with `workdir_cleaned` already true so
                # a later `recover_orphans()` sweep does not try to re-clean
                # an already-released path. A run whose FIRST write failed has
                # no record to close. If closing one fails, delete it instead;
                # failing that too, recovery closes it once this process ends.
                del self._runs[handle.run_id]
                run.workdir_cleaned = (workdir is None
                                       or _release_workdir(workdir, workdir_identity))
                run.state = "finished"
                if not isinstance(failure, RunStateUnavailable):
                    try:
                        self._write(run)
                    except OSError:
                        if not run.workdir_cleaned:
                            raise failure from None  # the record names that folder: keep it
                        with contextlib.suppress(OSError):
                            self._path(handle.run_id).unlink(missing_ok=True)
                raise
        return handle

    def _get(self, run_id: str) -> _Run:
        try:
            return self._runs[run_id]
        except KeyError:
            raise KeyError(f"unknown run {run_id!r}") from None

    def known_run_ids(self) -> list[str]:
        """Every run_id this process still holds a record for (any state).

        Snapshotted under the lock, same as `descriptors()`'s own pattern
        elsewhere in this package — `dict.keys()` is a live view and
        `run_inspect`'s own `cleanup()` call can mutate `self._runs` from
        another thread while a caller (server.py's completion handler) is
        iterating it. Exists for completion/complete's `run_id` argument:
        the alternative was server.py reaching into `_run_supervisor._runs`
        directly, a private attribute this module owns.
        """
        with self._lock:
            return list(self._runs)

    def inspect(self, run_id: str) -> dict:
        with self._lock:
            run = self._get(run_id)
            # BOTH active states, not just "running" (fix round,
            # review Critical #1). A run that was asked to cancel — whether
            # the attempt succeeded, failed, or was never actually made
            # because the provider does not support it — sits in
            # "cancelling" until something collects its future. Checking
            # only "running" here meant that state was a one-way door: once
            # entered, inspect() could never again see `future.done()` and
            # transition it onward, so a run whose own work simply finished
            # normally after a failed/unsupported cancel attempt polled
            # "cancelling" forever, even though wait() would have returned
            # the finished result immediately. The fix is symmetric with
            # cancel()'s own reasoning below: cancelling is a REQUEST, not a
            # promise, and the future's own completion is what actually
            # decides the outcome.
            #
            # `run.future is not None` (defence in depth, cross-vendor
            # review): `start()` itself never leaves a None future in
            # `self._runs` on a `self._pool.submit()` failure (it pops the
            # record entirely, under the same lock, before this could ever
            # run) — but dereferencing `.done()` on a hypothetically-None
            # future would crash EVERY future inspect() call, not just this
            # one, so this skips rather than assumes the invariant holds.
            if (run.state in _ACTIVE_STATES and run.future is not None
                    and run.future.done()):
                self._collect(run)
            elif not run.saved:
                self._save(run)
            return {
                **asdict(run.handle),
                "state": run.state,
                "cleaned": run.cleaned,
            }

    def _collect(self, run: _Run) -> dict:
        if run.result is None:
            self._settle(run)
        elif not run.saved:
            self._save(run)
        return run.result

    def _settle(self, run: _Run, wait: bool = True) -> bool:
        """Turn a completed future into this run's result, release what the run
        held and record it. Never raises. False if the run folder refused a
        write or a delete; without `wait` such a refusal is not waited out, and
        pruning is left to a later call."""
        try:
            result = dict(run.future.result())
            # Same receipt execute_code always carries (fix round,
            # review Important #2): start() bypasses ExecutionService.execute(),
            # which is the only other place this gets attached, so without
            # this a run_inspect terminal result was missing `provider`
            # entirely — the one field a caller uses to see which limits the
            # provider actually enforced.
            # The receipt names the REQUEST as written (receipt_spec), not
            # the enforced spec the broker narrowed for execution — the same
            # invariant execution_service.execute holds on the sync path. So
            # spec_hash/limits.requested reconcile to the request, while the
            # `capabilities` block discloses what was denied/enforced.
            run.result = attach_receipt(
                run.receipt_spec or run.spec, run.provider, result,
                capability_decision=run.capability_decision)
        except Exception as exc:  # ANY failure must terminalize the run
            # F1 (cross-vendor): a provider whose future RAISES —
            # UnsupportedCapability, a transport error, or a failure while
            # attach_receipt() builds the provenance block — must not
            # strand the run in "running" forever with its admission slot
            # held and its result unreachable via inspect(). Turn ANY
            # exception into a TERMINAL, coded failure: inspectable exactly
            # once, freeing the slot, and returning the same error contract
            # every other failure does rather than re-raising inside a poll.
            # Same class as the cancel-stranding fix above, different
            # trigger (the future's own body raised).
            run.result = self._failed_result(run, exc)
        # Release a per-run dependency workdir HERE, unconditionally, on
        # this run's first collection — whichever of inspect/wait/the
        # next submission's opportunistic reap that turns out to be, and
        # regardless of whether the run above succeeded or raised. This
        # is what makes a fire-and-forget run_submit caller (one that
        # never calls run_inspect at all) not leak: the workdir is owned
        # by the RUN, not by the original caller's own stack frame, so
        # the NEXT run_submit's `_reap_completed_locked()` call collects
        # and releases it even if nobody ever asks about this run again.
        if run.workdir is not None and not run.workdir_cleaned:
            run.workdir_cleaned = _release_workdir(run.workdir, run.workdir_identity)
        run.state = "finished"
        saved = self._save(run, wait=wait)
        # fix round, review Important #3b: pruning on every
        # terminal collection, not only from cleanup()/recover_orphans().
        # A caller that only ever calls run_submit + run_inspect (never
        # cleanup() directly) previously left the on-disk journal
        # growing without the max_completed bound ever being applied at
        # all until something ELSE happened to call cleanup().
        return saved and (not wait or self._prune())

    def _failed_result(self, run: _Run, exc: Exception) -> dict:
        """A terminal, coded failure for a run whose future raised (F1).

        Stamped and coded so run_inspect returns the same error contract every
        other failure does. `provider_error` carries the exception's own stable
        `code` where it has one (UnsupportedCapability, ProviderOperationFailure)
        and its type name otherwise.

        `CodedRunFailure` is the one exception type this does NOT wrap: its
        `result` IS already a stamped, coded failure (a refused/failed
        dependency install, say) — returning it verbatim is what keeps that
        failure exactly as specific as `execute_code`'s own equivalent
        refusal, rather than flattening it into a generic
        `background run failed: ...` INTERNAL message and losing which
        ceiling fired.
        """
        if isinstance(exc, CodedRunFailure):
            return contract.stamp(dict(exc.result))
        return contract.stamp(errors.error_result(
            errors.INTERNAL,
            f"background run failed: {exc}",
            provider_error=getattr(exc, "code", None) or type(exc).__name__,
            requested_provider=run.handle.provider_id,
            run_id=run.handle.run_id,
        ))

    def _reap_completed_locked(self) -> None:
        """Collect any run whose future is already done (F5). Caller holds
        `_lock`. `_collect` is lock-safe — inspect() already calls it under the
        same lock — and, post-F1, cannot raise even if the future's body did.

        `run.future is not None` (defence in depth, cross-vendor review): a
        record with no future yet is one `start()` is still in the middle of
        creating (impossible to observe here — same lock — but skipped
        rather than assumed) or, before the `self._pool.submit()` failure
        handling in `start()` existed, one that would sit that way forever;
        either way this SKIPS it rather than crashing every future
        `start()`/`inspect()` call on `.done()` of a bare None.
        """
        # Every completed run is collected, which frees its slot, but only the
        # first refusal by the run folder is waited out: the caller holds the
        # lock, and a lasting refusal would otherwise cost that wait per run.
        wait = True
        for run in list(self._runs.values()):
            if run.state in _ACTIVE_STATES and run.future is not None and run.future.done():
                wait = self._settle(run, wait=wait) and wait
        if wait:
            self._save_behind()

    def wait(self, run_id: str, *, timeout: float | None = None,
             queue_timeout: float | None = None) -> dict:
        """The run's result. `timeout` counts from this call; with
        `queue_timeout`, from when a worker takes the run, for which it waits
        that long at most. Raises TimeoutError."""
        with self._lock:
            run = self._get(run_id)
        if queue_timeout is not None and not run.started.wait(queue_timeout):
            raise TimeoutError(f"run {run_id!r} had no free worker within {queue_timeout} seconds")
        try:
            run.future.result(timeout=timeout)
        except TimeoutError:
            raise TimeoutError(f"run {run_id!r} did not finish before wait timeout") from None
        except Exception:
            # F1 (cross-vendor): block until the future settles, but do NOT
            # re-raise its body's exception here — `_collect()` below (under the
            # lock) is the single place that turns a raised future into a
            # TERMINAL failed result. Letting `future.result()` re-raise would
            # strand the caller with the provider's exception before that
            # normalization ever runs.
            pass
        with self._lock:
            return dict(self._collect(run))

    def cancel(self, run_id: str) -> dict:
        with self._lock:
            run = self._get(run_id)
            if run.state not in _ACTIVE_STATES:
                return {"run_id": run_id, "cancelled": False, "state": run.state}
            # Capability-checked BEFORE any state mutation (fix
            # round, review Critical #1). A provider that does not
            # advertise `cancel` — LocalExecutionProvider among them — has
            # nothing to signal in the first place: raising here, with the
            # run untouched, leaves it exactly as if cancel() had never
            # been called, so its own work keeps running and reaches a
            # terminal state normally through inspect()/wait() as usual.
            # The alternative (transition to "cancelling" and let the
            # exception unwind) is what stranded the run in the bug this
            # fixes — even with inspect()'s widened condition above, a run
            # that is genuinely never going to be cancelled has no reason
            # to carry a "cancelling" label (on this object OR in the
            # on-disk journal) that nothing ever requested successfully.
            if not run.provider.describe()["capabilities"].get("cancel"):
                raise UnsupportedCapability(run.provider.provider_id, "cancel")
            run.state = "cancelling"
            self._save(run)
        try:
            run.provider.cancel(run_id)
        except Exception:
            # The provider DOES advertise cancel=True (checked above) but
            # this particular call still failed — a transport error on a
            # remote provider, say. Revert the state so the run can still
            # reach a terminal state normally, UNLESS a genuinely
            # concurrent collect() already moved it past "cancelling" (read
            # fresh, under the lock, not assumed from the local `run`
            # reference) — reverting a run that finished in the meantime
            # back to "running" would be the same class of data loss this
            # whole fix exists to prevent, in the other direction.
            with self._lock:
                if run.state == "cancelling":
                    run.state = "running"
                    self._save(run)
            raise
        return {"run_id": run_id, "cancelled": True, "state": "cancelling"}

    def cleanup(self, run_id: str) -> dict:
        with self._lock:
            run = self._get(run_id)
        with run.cleaning:
            with self._lock:
                if run.cleaned:
                    if not run.saved:
                        self._save(run)
                    return {"run_id": run_id, "cleaned": True, "already_cleaned": True}
            # Capability-gated, mirroring recover_orphans() below — which has
            # always checked this before calling provider.cleanup(). This site
            # did not, and every provider that does not advertise `cleanup`
            # (LocalExecutionProvider among them: capabilities={"cleanup":
            # False, ...}) raises UnsupportedCapability unconditionally, so
            # calling this against anything but a managed remote provider
            # crashed. Latent rather than caught earlier: cleanup() was only
            # ever reached from ExecutionService.execute()'s managed-provider
            # branch, where managed_runs=True happened to always pair with
            # cleanup=True for the one provider that implements it. The
            # run_submit/run_inspect/run_cancel tools call this for ANY
            # provider a caller selects, which is what surfaced it.
            if run.provider.describe()["capabilities"].get("cleanup"):
                run.provider.cleanup(run_id)
            with self._lock:
                run.cleaned = True
                run.state = "cleaned"
                self._save(run)
                self._prune()
            return {"run_id": run_id, "cleaned": True, "already_cleaned": False}

    def _is_of_a_configured_service(self, record: dict) -> bool:
        try:
            provider = self.registry.select(str(record.get("provider_id")))
        except UnknownProvider:
            return False
        return record.get("provider_service") == _provider_service(provider)

    def _prune(self) -> bool:
        """Delete the oldest journal files beyond `max_completed` — but ONLY
        ones recorded as terminal (fix round, review Important #3b).

        Before this, every `*.json` in `state_dir` was sorted by mtime and
        anything past `max_completed` was deleted, with no read of what
        state it actually recorded. A journal is written once at `start()`
        and not touched again until its run finishes — so a long-running
        job's journal can be its OLDEST file by mtime while its run is very
        much still active, and a burst of shorter runs completing around it
        could prune it out from under a still-running job. The practical
        cost lands on `recover_orphans()`: if the process crashes before
        that run finishes, its journal is already gone, and there is
        nothing left to recover it from. Reading each candidate's own
        recorded `state` and excluding anything not in `_TERMINAL_STATES`
        makes a still-active run's journal ineligible for pruning no matter
        how old it is. False if a delete was refused.

        Nor is one whose dependency folder is still there and not marked
        cleaned, whoever wrote it: recovery may have to leave that folder for
        now, and the record is all that names it. Such records cannot pile up
        beyond the folders themselves.

        Nor is one that a remote service has not confirmed as cleaned, up to
        `_MAX_UNCLEANED` of them. Past that the oldest are dropped and named: a
        container of theirs stays until the service itself restarts. Only runs of
        the service configured now count and are dropped. Another's cannot be
        cleaned now, and no new ones of it are added.
        """
        candidates: list[tuple[float, Path]] = []
        uncleaned: list[tuple[float, Path]] = []
        for path in self.state_dir.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                # Read here, not in the sort: another codecalc sharing this
                # directory may prune the same file in between.
                modified = path.stat().st_mtime
            except (OSError, ValueError, json.JSONDecodeError):
                # Unreadable state is preserved, same policy
                # recover_orphans() already follows: deleting it would turn
                # an unreadable journal into a silently discarded one.
                continue
            if not isinstance(record, dict) or record.get("state") not in _TERMINAL_STATES:
                continue
            if _workdir_is_left(record):
                continue
            if not _is_uncleaned(record):
                candidates.append((modified, path))
            elif self._is_of_a_configured_service(record):
                uncleaned.append((modified, path))
        candidates.sort(reverse=True)
        uncleaned.sort(reverse=True)
        excess = {path for _, path in uncleaned[_MAX_UNCLEANED:]}
        given_up: list[Path] = []
        wait = True
        for path in [path for _, path in candidates[self.max_completed:]] + sorted(excess):
            try:
                _retry_denied(lambda path=path: path.unlink(missing_ok=True), wait)
            except OSError:
                wait = False  # only the first refusal is waited out
            else:
                if path in excess:
                    given_up.append(path)
        if given_up:
            with contextlib.suppress(OSError, ValueError):  # nobody reads stderr
                print(f"codecalc: gave up on cleaning {len(given_up)} finished remote "
                      f"run(s), as more than {_MAX_UNCLEANED} wait for it: "
                      f"{', '.join(path.stem for path in given_up)}", file=sys.stderr)
        return wait

    def recover_orphans(self) -> list[str]:
        """Recover every journal entry left behind by a crashed process.

        Only a dead owner's. Every record names the supervisor that wrote it,
        and that supervisor holds an OS lock on `owners/<owner>.lock` for as
        long as its process lives, so getting the lock here proves it is gone:

        - lock held: the owner is alive, the record and its folder are left;
        - lock free: recovered, holding the lock throughout so that a second
          server starting now skips them, then the lock file is deleted;
        - lock file missing: nothing can be proved, so it is left alone;
        - no owner (an older version wrote it): recovered if it has no
          deadline or is over an hour past it, one server at a time.

        A run is recovered only by the kind of provider that ran it, at the
        service that ran it, and the temporary files that dead writers left are
        deleted (`_delete_temporaries`).

        A dead owner keeps its lock file while a record of its own could not be
        recovered, or could not be read: with the file gone, the next start
        would find it missing and never retry. An unreadable record does not
        say whose it is, but each lock file lists its owner's runs, so one
        that is corrupt for good holds back only its own owner's file.

        A run that finished but was never confirmed cleaned by its remote
        service gets that cleanup again, and is not among the ids returned.

        Two INDEPENDENT sweeps per journal file, not one: an ACTIVE run
        (running/cancelling when the process died) needs its PROVIDER side
        recovered (cancel/cleanup, below); a run that declared per-run
        dependencies needs its WORKDIR released regardless of whether it was
        active or already terminal when the process died — a run that
        finished and was journalled `workdir_cleaned: false` an instant
        before a crash has no provider-side work left to do, but its workdir
        is exactly as orphaned as an active run's. Both sweeps are gated on
        the SAME "is this journal record readable/sane" try/except, but
        neither's failure skips the other: a provider no longer registered
        this boot (see the `UnknownProvider` handling below) says nothing
        about whether the workdir path it also named is still safe to
        remove, and vice versa.
        """
        recovered: list[str] = []
        try:
            next(self.state_dir.iterdir(), None)
        except OSError:
            # Absent (nothing ever ran here), not a directory, or unreadable.
            # No record can be read, so there is nothing to recover and nothing
            # to create; an unusable directory is reported by the first run.
            return recovered
        try:
            locks = [p for p in self._owners.iterdir() if p.suffix == ".lock"]
        except OSError:
            locks = []  # no run has an owner yet, or nothing can be proved
        unowned: int | None = None
        remotes = _Remotes()
        try:
            executor.make_private_dir(self._owners)
            unowned = _lock_file(self._owners / "unowned", os.O_CREAT)
        except OSError:
            pass  # cannot exclude another server: leave those records
        try:
            for start in range(0, len(locks), _OWNER_BATCH):
                self._recover_owners(locks[start:start + _OWNER_BATCH], recovered,
                                     remotes)
            if unowned is not None:
                self._sweep({}, True, recovered, remotes)
        finally:
            if unowned is not None:
                _close_lock(unowned)
        self._delete_temporaries()
        self._prune()
        return recovered

    def _delete_temporaries(self, dead_runs: frozenset[str] = frozenset()) -> None:
        """Delete the temporary files of record writes that never finished.

        Those of `dead_runs` (listed by owners whose locks the caller holds) go
        now: nobody else writes them. Any other goes only when it is an hour
        old, far longer than a write takes, and its record does not name an
        owner that has a lock file, which may be alive.
        """
        try:
            paths = list(self.state_dir.glob("*.tmp"))
        except OSError:
            return
        for path in paths:
            name = _TEMPORARY.fullmatch(path.name)
            if name is None:
                continue  # not one of ours
            run_id = name[1]
            try:
                if run_id not in dead_runs:
                    if time.time() - path.stat().st_mtime <= _UNOWNED_GRACE_S:
                        continue
                    try:
                        record = json.loads(self._path(run_id).read_text(encoding="utf-8"))
                    except FileNotFoundError:
                        record = {}
                    owner = record.get("owner") if isinstance(record, dict) else None
                    if owner is not None and (self._owners / f"{owner}.lock").exists():
                        continue
                path.unlink(missing_ok=True)
            except (OSError, ValueError):
                continue  # cannot tell, or cannot delete: a later start will

    def _recover_owners(self, locks: list[Path], recovered: list[str],
                        remotes: _Remotes) -> None:
        """Recover the runs of those `locks` whose owner is dead."""
        dead: dict[str, int] = {}
        try:
            for lock in locks:
                fd = _lock_dead_owner(lock)
                if fd is not None:
                    dead[lock.stem] = fd
            if not dead:
                return
            # Read the records only now, with the locks held: a sweep that
            # just finished has already rewritten the ones it recovered.
            unfinished, unread = self._sweep(dead, False, recovered, remotes)
            self._delete_temporaries(frozenset().union(*map(_listed_runs, dead.values())))
            for owner in dead.keys() - unfinished:
                if _owner_is_complete(dead[owner], unread):
                    _delete_lock_file(self._owners / f"{owner}.lock", dead.pop(owner))
        finally:
            for fd in dead.values():
                _close_lock(fd)

    def _sweep(self, dead: dict[str, int], unowned: bool, recovered: list[str],
               remotes: _Remotes) -> tuple[set[str], set[str]]:
        """Recover the records of `dead` owners and, if `unowned`, abandoned
        records without one. Appends run ids to `recovered`; returns the
        owners that still have a record left to recover, and the run ids whose
        record could not be read."""
        unfinished: set[str] = set()
        unread: set[str] = set()
        try:
            # Not glob(): that hides a failure to list the directory, which
            # would read as "no records left".
            paths = sorted(p for p in self.state_dir.iterdir() if p.suffix == ".json")
        except OSError:
            return set(dead), unread
        wait = True
        for path in paths:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(record, dict):
                    raise ValueError("not a run record")
                owner = record.get("owner")
                if owner is not None and not isinstance(owner, str):
                    raise ValueError("not an owner")
            except FileNotFoundError:
                continue  # another codecalc pruned it: it was finished
            except (OSError, ValueError, json.JSONDecodeError):
                # Preserve unreadable state for operator inspection. Deleting
                # it would turn a failed recovery into a false cleanup claim.
                unread.add(path.stem)
                continue
            if owner is None:
                if not unowned or not _unowned_is_abandoned(record):
                    continue
            elif owner not in dead:
                continue
            changed = False
            recovered_id: str | None = None
            active = record.get("state") in _ACTIVE_STATES
            if active or _is_uncleaned(record):
                provider: ExecutionProvider | None = None
                try:
                    provider_id = str(record["provider_id"])
                    provider = self.registry.select(provider_id)
                    # Another kind can hold this id: without its URL the native
                    # strict provider takes the remote one's, has nothing to
                    # cancel, and would call a remote run recovered. A record
                    # from before the mark is taken as remote where the id is a
                    # strict one, as the native provider never ran anything.
                    kind = record.get("provider_kind")
                    if kind is None and provider_id.endswith("-strict"):
                        kind = "remote-strict"
                    # Nor can another service speak for it: that one says "no
                    # such run", and the run goes on at the first.
                    service = record.get("provider_service")
                    if (kind not in (None, _provider_kind(provider))
                            or service not in (None, _provider_service(provider))):
                        _say_left(path, "its run belongs to a provider or service "
                                        "other than the one configured now")
                        raise UnknownProvider(provider_id, ())
                    run_id = str(record["run_id"])
                    capabilities = provider.describe()["capabilities"]
                    if ((capabilities.get("cancel") or capabilities.get("cleanup"))
                            and not remotes.may_ask(provider)):
                        raise UnknownProvider(provider_id, ())  # left for another start
                    # Capability-gated: a provider that does not advertise
                    # `cancel` (LocalExecutionProvider among them) raises
                    # UnsupportedCapability unconditionally. There is also
                    # nothing to signal: a `local` run is a subprocess of the
                    # now-dead PARENT process, already gone with it, so recovery
                    # here is "nothing to do", not "failed to do it".
                    # `stopped`: an earlier sweep cancelled it, but its cleanup
                    # did not succeed. An older service refuses a second cancel.
                    asked = (active and capabilities.get("cancel")
                             and not record.get("stopped"))
                    if asked:
                        try:
                            provider.cancel(run_id)
                        except ProviderOperationFailure as exc:
                            # Finished and gone, as its owner is dead and will
                            # not send it any more. An older record that names
                            # no service may be another one's: that one stays.
                            if not exc.no_such_run:
                                raise
                            if service is None:
                                _say_left(path, "the service configured now has no such "
                                                "run, and the record does not say which "
                                                "service ran it")
                                raise UnknownProvider(provider_id, ()) from None
                        record["stopped"] = changed = True
                        # Now known also for an older record: this service had it.
                        asked_service = _provider_service(provider)
                        if asked_service is not None:
                            record["provider_kind"] = _provider_kind(provider)
                            record["provider_service"] = asked_service
                    if capabilities.get("cleanup"):
                        if asked and remotes.late():
                            raise UnknownProvider(provider_id, ())  # the next start does it
                        provider.cleanup(run_id)
                    record["state"] = "recovered" if active else "cleaned"
                    record["cleaned"] = True
                    changed = True
                    if active:
                        recovered_id = run_id
                except UnknownProvider:
                    # Not registered THIS boot (a config change, a plugin not
                    # loaded yet), not as this kind or service, or not known to
                    # have run it. The record stays, as that may be different at
                    # the next one.
                    pass
                except Exception as exc:
                    remotes.failed(provider, exc)
                    # ANY failure costs this record only. A remote that is down
                    # or a missing credential raises ProviderOperationFailure,
                    # which ended server startup on every restart until the
                    # remote came back. The record stays active and its owner's
                    # lock file stays, so a later sweep tries again.
                    with contextlib.suppress(OSError, ValueError):  # nobody reads stderr
                        # Not the text, which may carry a credential.
                        reason = getattr(exc, "reason", None)
                        print(f"codecalc: could not {'recover' if active else 'clean up'} "
                              f"run {path.stem}, will retry at a later start: "
                              f"{getattr(exc, 'code', None) or type(exc).__name__}"
                              + (f" ({reason})" if isinstance(exc, ProviderOperationFailure)
                                 and reason else ""),
                              file=sys.stderr)
            # The workdir sweep: independent of the branch above (see the
            # method docstring). `run_submit`'s in-memory `_Run` — the only
            # OTHER place that would ever release this — died with the old
            # process, so a journal entry naming a workdir that was never
            # marked cleaned is exactly as orphaned as an active run's
            # provider-side state. Only a folder that codecalc makes is
            # removed (`_release_recorded_workdir`), after the SAME identity
            # check `_collect()` uses.
            try:
                if record.get("workdir") and not record.get("workdir_cleaned"):
                    changed = _release_recorded_workdir(record) or changed
            except (KeyError, OSError, ValueError, TypeError):
                # Best-effort orphaned workdir removal; never fail startup on stale paths.
                pass
            done = (record.get("state") not in _ACTIVE_STATES
                    and not _is_uncleaned(record)
                    and (not record.get("workdir") or record.get("workdir_cleaned")))
            if changed:
                try:
                    self._write_record(path, record, wait=wait)
                except OSError:
                    # Journal state update is best-effort if the file is locked or unwritable.
                    done = wait = False  # and wait for no other in this sweep
                else:
                    if recovered_id is not None:
                        recovered.append(recovered_id)
            if owner is not None and not done:
                unfinished.add(owner)
        return unfinished, unread
