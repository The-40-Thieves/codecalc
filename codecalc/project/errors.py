"""What can go wrong with a shared project, as types a caller can act on.

Nothing here carries the driver's own exception or its frames: `str()`, `repr()`
and the traceback of these are safe to show, with local variables too, as long
as the caller's own frames hold a `Secret` and not its text. Every message has
been through `secret.mask`. `code` is one of the result contract's codes (codecalc/errors.py).
"""

from __future__ import annotations

from codecalc import errors as codes

from .secret import mask


class ProjectError(Exception):
    """Base class. Catch this at a tool's edge."""

    code = codes.INTERNAL
    #: True when the same work may be tried again as it is. Database.run does.
    retryable = False

    def __init__(self, message: str) -> None:
        super().__init__(mask(message))


class AddressInvalid(ProjectError):
    """Not a Postgres address, or one that asks for something unsafe."""

    code = codes.VALIDATION


class Unavailable(ProjectError):
    """The database cannot be reached, or the connection dropped.

    `outcome_unknown` is True only when it dropped while committing: the work
    may have been saved. Send it again only if doing it twice is harmless,
    which is why attempts and runs carry ids made on the machine.
    """

    code = codes.RUNTIME_UNAVAILABLE

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown
        self.retryable = not outcome_unknown


class UntrustedServer(ProjectError):
    """The server's certificate, host name or channel binding did not check out."""

    code = codes.PERMISSION_DENIED


class AccessRefused(ProjectError):
    """The user name or password was refused. On an anonymous project this is
    what a claim looks like from every other machine."""

    code = codes.PERMISSION_DENIED


class NotAllowed(ProjectError):
    """Connected, but this key may not do that (a guest key, usually)."""

    code = codes.PERMISSION_DENIED


class NotSetUp(ProjectError):
    """The database holds no project record. `migrate` creates one."""

    code = codes.VALIDATION


class SchemaTooNew(ProjectError):
    """A newer codecalc changed the record. This one must be updated."""

    code = codes.VALIDATION


class SchemaTooOld(ProjectError):
    """The record needs a migration that this codecalc has. `migrate` runs it."""

    code = codes.VALIDATION


class TimedOut(ProjectError):
    """A statement or a wait for a lock took too long. Nothing was saved.
    `for_a_lock`: somebody else held a row, which says nothing about others."""

    code = codes.TIMEOUT

    def __init__(self, message: str, *, for_a_lock: bool = False) -> None:
        super().__init__(message)
        self.for_a_lock = for_a_lock


class Conflict(ProjectError):
    """Postgres ended this transaction because of another one. Nothing was saved."""

    code = codes.INTERNAL
    retryable = True


class ConstraintBroken(ProjectError):
    """A rule of the schema refused the row. `constraint` is its name, such as
    "jobs_one_per_language"; "" when Postgres gives none."""

    code = codes.VALIDATION

    def __init__(self, message: str, *, constraint: str = "") -> None:
        super().__init__(message)
        self.constraint = constraint


class NotCurrent(ProjectError):
    """The run did not judge what the record holds now, so it cannot mark the
    job as matched. Judge again. (SQLSTATE CC001)"""

    code = codes.VALIDATION


class Unreadable(ProjectError):
    """The project holds a value that this program cannot read, such as a number
    of many thousand digits. Whoever may write JSON can store one, a guest too,
    so it is bad data and not a defect. Leave that row out, or the column."""

    code = codes.VALIDATION


class ServerTooOld(ProjectError):
    """This Postgres is older than the record needs. Nothing was made."""

    code = codes.VALIDATION


class RecordFull(ProjectError):
    """The database is out of space."""

    code = codes.RESOURCE_EXHAUSTED


class NotFound(ProjectError):
    """No such project, unit, job or member."""

    code = codes.VALIDATION


class QueryFailed(ProjectError):
    """Anything else Postgres refused: a defect in codecalc."""

    def __init__(self, message: str, *, sqlstate: str = "") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
