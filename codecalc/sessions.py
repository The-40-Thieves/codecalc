"""Sessions: persistent workspaces + stateful interpreter workers.

A session is a directory under the session root that survives between calls.
Code executed with `session_id=` runs in that directory (via the Rust
executor's --workdir), so files/artifacts persist. For languages that support
it (python3, node), a long-lived REPL worker keeps interpreter state
(variables, imports, data) across calls — the "calculator that remembers"
primitive.

Security: session dirs live under a dedicated root owned by this process;
file tools (list/read/write) are strictly confined to that root.

Performance, measured (not re-derive this from memory — re-run the
`hyperfine` comparison in CHANGELOG.md's [Unreleased] "walked its own
workspace directory up to 6 times" entry if it matters again): a
session-scoped call (`execute()`/`execution_service.SessionService.run_file`)
walks its own workspace directory via `_workspace_scan` at most twice per
call (once before the run, once after) rather than up to 6 separate globs of
the same directory, because `quota_precheck`/`quota_postcheck`/
`_artifact_snapshot`/`_classify_new_artifacts`/`_artifact_count_refusal`/
`_disk_quota_refusal` all accept a pre-computed scan and share one instead of
each taking their own. See `_workspace_scan`'s own docstring for the walk
count this collapses and why computing the unfiltered disk-usage total costs
nothing extra once the filtered artifact listing is already being built.
"""

from __future__ import annotations

import collections
import contextlib
import errno
import json
import mimetypes
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePath

from . import capabilities, errors, executor, landlock, registry

SESSION_ROOT = Path(os.environ.get("CODECALC_SESSION_ROOT", "~/.codecalc/sessions")).expanduser()

#: languages that get a stateful REPL worker (interpreters with exec()):
_WORKER_LANGS = {"python3", "node"}

_SAFE_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

#: `_jail` resolves a CALLER-CONTROLLED path (session_write_file's
#: `path` arg, among others) via `Path.resolve()`, which is worse-than-linear
#: in segment count — measured on this host: ~1.3s server CPU for a ~10k-
#: segment path, ~3.4s for ~20k, growing faster than the segment count. `_jail`
#: runs in the SERVER process, not inside `guarded_call`, so nothing else
#: bounds it: a caller can burn seconds of server CPU per call with a string
#: that costs nothing to send. A legitimate session path is a handful of
#: segments (`plots/out.png`, `data/2024/q1.csv`) — both caps sit far above
#: any real use and are enforced BEFORE `.resolve()` ever runs, on the raw
#: string, so the cost of refusing is O(len(path)), not O(resolve).
_MAX_JAIL_PATH_LEN = 4096
_MAX_JAIL_PATH_SEGMENTS = 256

#: Spill capture ceiling, combined across stdout and stderr: bounded, not unbounded. When a
#: session-scoped execution would otherwise truncate and drop the tail, the
#: FULL stream is captured up to this cap (instead of the smaller default
#: truncation cap) and, if it is still larger than what stays inline, written
#: to a workspace file rather than discarded.
#:
#: This only ever REPLACES the DEFAULT truncation cap (`max_output_kb`
#: unset/0). A caller who passes an EXPLICIT `max_output_kb` gets exactly
#: that cap honoured, with no spill: #25 made `max_output_kb` a genuine
#: memory ceiling (`_BoundedDrain` — "a truncation applied after the fact,
#: not a ceiling"), and silently substituting a larger internal capture cap
#: for an explicit caller-chosen one would quietly undo that fix for session
#: calls specifically. Spilling on the UNSET default carries no such risk: a
#: caller who never asked for a tight ceiling had no memory expectation to
#: violate.
#:
#: A per-session total-disk quota now DOES exist (below) — this
#: paragraph used to say it did not, and grepping quota/disk_usage/statvfs/
#: FSIZE across codecalc/*.py, README.md, SECURITY.md and AUDIT.md found
#: none. The closest existing thing is executor.FSIZE_LIMIT_BYTES (256 MiB),
#: a PER-PROCESS single-file rlimit applied to the SANDBOXED CHILD via
#: preexec_fn — it does not bound the SERVER process writing a spill file, or
#: the SUM of everything a session accumulates over its lifetime. So this
#: constant, plus _SPILL_RETENTION below, remain their own bound on the spill
#: mechanism specifically, kept well under FSIZE_LIMIT_BYTES's ceiling; the
#: session-wide and cross-session totals are enforced separately, see
#: `_disk_quota_refusal` and the `CODECALC_*_DISK_QUOTA_MB` accessors below.
SPILL_CAPTURE_KB = 4096  # 4 MiB, stdout and stderr combined

#: Ceiling on a single session file served back as an MCP resource. Named
#: rather than repeated as a literal because the SPILL write path is now
#: bounded by the very same number: `resource_read` REFUSES an over-cap file
#: outright (returns None — not a short read), so a spill written above this
#: is a file the server advertises a URI for and can never serve. Two copies
#: of "4 MiB" in two files is exactly how those two caps drifted apart in the
#: first place.
RESOURCE_MAX_BYTES = 4 * 1024 * 1024

#: Spill files live in this subdirectory of a session workspace.
_SPILL_DIRNAME = ".codecalc-spill"

#: Spill files retained per session before the oldest is pruned — bounds the
#: total disk this feature can add over a session's lifetime, the same shape
#: of protection run_supervisor.RunSupervisor.max_completed gives its own
#: on-disk journal.
_SPILL_RETENTION = 20

# ── per-session and global disk quotas ─────────────────────────────────────
#: The gap SPILL_CAPTURE_KB's own docstring named above: nothing bounded the
#: TOTAL a session accumulates over its lifetime via session_write_file,
#: artifacts a running program creates, files EXECUTED CODE writes into the
#: workspace during session_run/execute, and packages `install_package`
#: fetches straight into it (packages.install — the LARGEST of the four:
#: MB to GB, where every other vector here writes one call's worth at a
#: time) — only the combined-output and per-file ceilings elsewhere in this
#: module. A session (or a caller opening many of them) could fill the
#: operator's disk one write at a time and nothing here would notice.
#:
#: Five independent knobs, not one: a per-session ceiling bounds any ONE
#: session; a global ceiling bounds the SUM across every session workspace on
#: disk right now (a caller could otherwise stay under the per-session cap by
#: opening many sessions); a per-artifact size/count pair bounds what a
#: single write can create, independent of the running total (a session
#: writing thousands of tiny files can sit under every byte ceiling here
#: while still exhausting inodes / directory-listing sanity); and the
#: host-free-space floor protects the disk even when every quota above is
#: generous — a shared host can be driven low by something that is not a
#: codecalc session at all. All five read their environment variable PER
#: CALL, never cached — same reasoning as `_idle_ttl_seconds`: an operator's
#: change should apply without a server restart.
SESSION_DISK_QUOTA_MB_ENV = "CODECALC_SESSION_DISK_QUOTA_MB"
TOTAL_DISK_QUOTA_MB_ENV = "CODECALC_TOTAL_DISK_QUOTA_MB"
MAX_ARTIFACT_BYTES_ENV = "CODECALC_MAX_ARTIFACT_BYTES"
MAX_ARTIFACT_COUNT_ENV = "CODECALC_MAX_ARTIFACT_COUNT"
MIN_HOST_FREE_MB_ENV = "CODECALC_MIN_HOST_FREE_MB"

#: Defaults are GENEROUS, not unlimited — "bounded by default" is the goal,
#: not "unlimited by default with a knob nobody turns". 512 MiB/session and
#: 8 GiB total are far above what a legitimate calculator session
#: accumulates (the existing per-file and combined-output ceilings above already sit
#: in the low single-digit MiB range) while still catching a runaway loop
#: long before it threatens a shared host. 16 MiB/artifact and 500
#: artifacts/session are deliberately generous relative to RESOURCE_MAX_BYTES
#: (4 MiB, the SERVED-file read cap) — this is a WRITE-time ceiling, not a
#: read one, and the two are allowed to differ, same as SPILL_CAPTURE_KB
#: already differs from a caller's own max_output_kb. 256 MiB free-host floor
#: is a small fraction of a typical disk, the same order-of-magnitude-
#: generous shape as FSIZE_LIMIT_BYTES.
_DEFAULT_SESSION_DISK_QUOTA_MB = 512.0
_DEFAULT_TOTAL_DISK_QUOTA_MB = 8192.0
_DEFAULT_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_ARTIFACT_COUNT = 500
_DEFAULT_MIN_HOST_FREE_MB = 256.0

# ── session_snapshot: archive/restore a workspace ───────────────────────────
#: Snapshots live OUTSIDE every jailed workspace, in their own subtree of the
#: sessions root — `.codecalc-snapshots/<session_id>/<snapshot_id>.{tar.gz,
#: json}` — specifically so a session's own sandboxed program (which shares
#: the WORKSPACE dir as its cwd, and on some hosts can reach arbitrary paths
#: this OS user owns beyond it — see `_session_unenforced`'s filesystem-
#: confinement caveat) cannot read, tamper with, or delete an archive of its
#: own past state via the ordinary workspace path. `_SNAPSHOT_DIRNAME` starts
#: with the module's usual leading dot (`.codecalc-spill`, `.codecalc-
#: session-lock`); `list_sessions()` excludes it by name so this bookkeeping
#: directory is never reported back as a phantom session.
_SNAPSHOT_DIRNAME = ".codecalc-snapshots"

#: A snapshot id is server-generated (`uuid.uuid4().hex`), never caller-
#: chosen at creation — but `action="restore"`/`"delete"` DO take one back
#: from a caller, so it is validated against this exact shape before it ever
#: reaches a path. 32 lowercase hex characters is deliberately narrower than
#: `_SAFE_NAME` (which also allows `-`/`_` and up to 64 chars, for a session
#: id a caller never chooses either but that is generated in a different
#: shape): a fixed-width hex string has no traversal characters to defend
#: against in the first place, rather than relying on a boundary check alone.
_SNAPSHOT_ID_RE = re.compile(r"^[0-9a-f]{32}$")

#: A snapshot's `label` is free text a caller supplies and this module stores
#: verbatim in the sidecar JSON — bounded so a caller cannot use it to write
#: an unbounded amount of data into a file this module writes with no other
#: size ceiling (the archive itself is capped by MAX_SNAPSHOT_BYTES_ENV below;
#: the label is a separate, much smaller field with no ceiling of its own
#: otherwise).
_MAX_LABEL_LEN = 200

#: A snapshot archive is written to disk OUTSIDE any session's own quota —
#: `_disk_quota_refusal`/`_max_artifact_bytes` bound what a WORKSPACE holds,
#: and say nothing about a tar.gz sitting next to it. Same "generous, not
#: unlimited" reasoning as the disk quotas above: large enough that a
#: legitimate multi-file workspace snapshot never trips it, small enough that
#: a caller cannot use `session_snapshot` to grow the sessions root without
#: bound merely by saving the same large workspace repeatedly.
MAX_SNAPSHOT_BYTES_ENV = "CODECALC_MAX_SNAPSHOT_BYTES"
_DEFAULT_MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024

#: Independent of the byte cap — a session that saves many SMALL snapshots
#: repeatedly (each one individually tiny) can still exhaust inodes / grow the
#: sessions root without bound, the same "count cap alongside the byte cap"
#: reasoning `_max_artifact_count` already applies to workspace files.
MAX_SNAPSHOTS_PER_SESSION_ENV = "CODECALC_MAX_SNAPSHOTS_PER_SESSION"
_DEFAULT_MAX_SNAPSHOTS_PER_SESSION = 10

#: Written by `_write_lock_file` (below) at the session root the moment a
#: stateful worker spawns — see that function's docstring for what it
#: proves. Defined here (rather than at that call site) because
#: `_workspace_scan`'s exclusion logic needs it below, and a name should be
#: defined once, at its first use, not duplicated.
_LOCK_FILE_NAME = ".codecalc-session-lock"


#: The runner's own scratch subdirectory, excluded (at any depth under it)
#: from what counts as a session's "artifacts" — same directory
#: `_workspace_scan` already excludes inline; named here so the disk-quota
#: artifact-count cap (below) and `artifacts()` share ONE definition instead
#: of two that can drift apart.
#:
#: This used to be a hand-maintained set of ROOT-LEVEL BASENAMES
#: (`_RUNNER_INTERNAL_NAMES`: `main.<ext>` per language, `a.out`/`a.exe`,
#: Kotlin's `out.jar`, and — on the Rust backend — `run.out`/`run.err`/
#: `run.in`/`compile.out`/`compile.err`/`compile.in`), matched ONLY at the
#: session root because that was where the runner actually wrote all of
#: them. Both backends now write every one of those files into
#: `registry.RUN_SCRATCH_DIRNAME` instead of the session root (see that
#: constant's docstring) specifically so a user's own file sharing one of
#: those names — most consequentially, a `main.<ext>` the user wrote via
#: `session_write_file` — can no longer collide with the runner's own copy
#: at all: the two no longer share a directory, let alone a path. One
#: directory-prefix exclusion accordingly replaces the entire hand-
#: maintained basename set; a language added to the registry needs nothing
#: added here to keep its own scratch files out of `session_artifacts`,
#: because it was never a basename match to begin with.
#:
#: `_LOCK_FILE_NAME` (`.codecalc-session-lock`) is excluded separately,
#: by name, at the session root — `_write_lock_file` writes it there
#: (not into the scratch subdirectory), since it must survive independently
#: of any one run's scratch and needs to exist before a worker's first run
#: ever creates the scratch directory at all.
_RUNNER_SCRATCH_DIRNAME = registry.RUN_SCRATCH_DIRNAME

#: Internal scratch temp directory created by `_worker_env()` for worker temp
#: files; excluded alongside `_SPILL_DIRNAME` and `_RUNNER_SCRATCH_DIRNAME`.
_TMP_DIRNAME = ".tmp"


#: A Windows 8.3 "short name" always carries a literal `~` immediately
#: followed by a digit (`CODECA~1`, `LOCKFI~2.TXT`) — the generated
#: disambiguator NTFS/FAT inserts when a long name needs shortening. No
#: ordinary long filename contains this shape by construction, so #325 fix
#: round 3 (grok verify-security, MEDIUM) refuses it OUTRIGHT at the session
#: root rather than trying to enumerate every possible short-name alias of
#: every reserved name — see `_reserved_root_name`'s docstring for why this
#: is checked unconditionally, not only on Windows.
_EIGHT_DOT_THREE_RE = re.compile(r"~\d")


def _normalized_component_matches(name: str, *targets: str) -> bool:
    """True if `name` — once casefolded and with a trailing `.`/` `
    stripped — equals any of `targets` (also casefolded), OR `name` is
    shaped like a Windows 8.3 short name (`_EIGHT_DOT_THREE_RE`) —
    refused unconditionally there too, regardless of `targets`, since a
    short name bears no stable textual relationship to whatever it
    aliases (see `_reserved_root_name`'s docstring, the first caller this
    was extracted from, for the full reasoning).

    #325 fix round 4 (grok verify-security, MEDIUM): `_is_runner_internal`'s
    prefix-directory check (`.codecalc-run`/`.codecalc-spill`) used to
    compare `rel_parts[0]` with a bare `in (...)` — exact-match only —
    while `_reserved_root_name` (the root-level FILE check right below,
    this function's other caller) already normalized this way. On a
    case-insensitive volume, `.CODECALC-RUN/main.py` or
    `.codecalc-run./main.py` named the SAME on-disk directory as
    `.codecalc-run` but read as a DIFFERENT string to the exact-match
    check, so a caller could reach past `session_artifacts`' listing by
    spelling the prefix directory differently — the same class of gap
    round 2/3 closed for the two reserved ROOT files, now shared by both
    call sites instead of drifting into two normalization rules that only
    happened to agree by coincidence.

    Deliberately `str.casefold()`, NOT `os.path.normcase()`: `normcase`
    only folds case on Windows (`ntpath.normcase`) — on POSIX it is a
    documented no-op (`posixpath.normcase` returns its argument
    unchanged), so a version of this function built on it would silently
    never catch a mangled spelling on Linux/macOS at all, which is exactly
    the gap this exists to close and the one a Linux CI run needs to be
    able to prove is closed. Checked UNCONDITIONALLY, not gated on this
    host's own case-sensitivity: the rule this enforces is "never act on
    anything that READS AS a reserved name", not "only when this specific
    filesystem would alias them" — over-refusing an oddly-cased or
    trailing-dot name that genuinely is not one of `targets` is a mild
    inconvenience through this one tool; under-refusing the real one is
    the CVE.
    """
    if _EIGHT_DOT_THREE_RE.search(name):
        return True
    stripped = name.rstrip(". ") or name  # never let stripping empty the name
    normalized_targets = {t.casefold() for t in targets}
    return any(candidate.casefold() in normalized_targets
               for candidate in (name, stripped))


def _reserved_root_name(name: str) -> bool:
    """True if `name` IS — or, once normalized, resolves to the SAME on-disk
    entry as — one of this module's own root-level reserved filenames: the
    session lock file (`_LOCK_FILE_NAME`) or the idle-expiry marker
    (`_EXPIRED_MARKER_NAME`, defined further down this file — referenced by
    name here, not value, since Python resolves a function body's globals at
    CALL time, and nothing calls this before module load completes). ALSO
    true for anything shaped like a Windows 8.3 short name at the root —
    see `_EIGHT_DOT_THREE_RE`.

    #325 fix round 2 (grok verify-security, MEDIUM): a plain `==` denylist
    lets `.CODECALC-SESSION-LOCK` through on a case-insensitive volume
    (default APFS, NTFS — `.CODECALC-SESSION-LOCK` and `.codecalc-session-
    lock` name the SAME file there) and lets `.codecalc-session-lock.` /
    `.codecalc-session-lock ` through on Windows, which strips a trailing
    `.`/` ` off a filename at the API boundary before ever reaching the
    filesystem.

    #325 fix round 3 (grok verify-security, MEDIUM): case/trailing-dot
    folding still compares against the CALLER-SUPPLIED spelling, which is
    never itself resolved (`_jail_nofollow`/`delete_file` deliberately never
    resolve the final path component — see their own docstrings). On NTFS
    with 8.3 names enabled, `CODECA~1` is a THIRD on-disk spelling of the
    lock file that casefold/strip alone cannot enumerate, since it bears no
    textual relationship to the long name at all. `delete_file` additionally
    resolves the final component to its long form before this check runs
    (see `_final_component_long_name`) when it cannot pin the parent by
    `dir_fd`; the blanket 8.3-SHAPE refusal here is the second, host-
    independent layer — belt and suspenders, and the only one a Linux CI
    run can prove on its own (the long-name resolution needs an actual
    Windows short-name filesystem to exercise for real).

    #325 fix round 4: the casefold/strip/8.3 logic itself moved into
    `_normalized_component_matches`, shared with `_is_runner_internal`'s
    prefix-directory check — this function is now a thin call into it with
    the two reserved root filenames as `targets`.
    """
    return _normalized_component_matches(name, _LOCK_FILE_NAME, _EXPIRED_MARKER_NAME)


def _is_runner_internal(rel_parts: tuple[str, ...]) -> bool:
    """True if `rel_parts` (a path's `.relative_to(d).parts`, workspace-
    relative) sits inside one of the runner's own directories, under a
    `__pycache__` at any depth or named `*.pyc`, or IS one of this module's
    root-level reserved files (the session lock, the idle-expiry marker) —
    every exclusion `_workspace_scan` applies when deciding what counts as
    an "artifact" a caller may see or act on.

    Factored out (GH #325) so `session_delete_file` refuses precisely what
    `session_artifacts`/`_workspace_scan` already hide, rather than a second,
    independently-drifting copy of the same rules: a caller told to "delete
    unneeded files" must never be able to reach past that listing and
    delete a file it was never shown in the first place.

    #325 fix round 2 (grok verify-security, MEDIUM): the idle-expiry marker
    used to be a plain regular file `_workspace_scan` never excluded — a
    caller could `session_delete_file` it, and the NEXT `execute()` would
    then miss `_is_expired_on_disk` and silently respawn a worker for a
    session `_get_worker_or_expired` had already reaped. `__pycache__`/
    `*.pyc` were excluded here too (LOW, in-workspace only, no host
    exposure): `_workspace_scan` already hid them from `session_artifacts`,
    so this closes the same "delete reaches past the listing" drift for
    them, not a security boundary the way the reserved root files are.

    #325 fix round 3 (grok verify-security, LOW): the `__pycache__`/`*.pyc`
    check above was still a byte-exact match, unlike the reserved-name
    check `_reserved_root_name` already casefolds — `.PYC`/`__PYCACHE__`
    (a real spelling on NTFS, which preserves but does not enforce case)
    slipped through. `.casefold()` on both sides brings this in line with
    the reserved-name check for the same reason: in-workspace-only, so not
    a host-escape risk, but a caller told "this is hidden the same way
    session_artifacts hides it" should not find a byte-case loophole.

    #325 fix round 4 (grok verify-security, MEDIUM): the prefix-directory
    check right below was STILL a bare `in (...)` exact match, unlike
    `_reserved_root_name`'s casefold/trailing-dot/8.3 normalization one
    call below it — `.CODECALC-RUN/main.py` or `.codecalc-run./main.py`
    name the SAME on-disk directory as `.codecalc-run` on a case-
    insensitive volume but read as a different STRING to a bare `in`
    check, reaching the runner scratch directory past what
    `session_artifacts` shows. Now goes through the same
    `_normalized_component_matches` the reserved-name check uses, so both
    prefix dirs and both reserved files are normalized identically instead
    of by two rules that only happened to agree by coincidence.
    """
    if not rel_parts:
        return False
    if _normalized_component_matches(
        rel_parts[0], _SPILL_DIRNAME, _RUNNER_SCRATCH_DIRNAME, _TMP_DIRNAME,
    ):
        return True
    if (any(part.casefold() == "__pycache__" for part in rel_parts)
            or rel_parts[-1].casefold().endswith(".pyc")):
        return True
    return len(rel_parts) == 1 and _reserved_root_name(rel_parts[0])


#: Guards the "measure usage, then write" critical section in every
#: disk-quota-checked write path (`write_file`, the spill write in
#: `spill_if_truncated`). Deliberately a SEPARATE lock from the module's
#: `_lock` (worker/idle-expiry bookkeeping) rather than reusing it: computing
#: usage walks the filesystem (`_session_dir_size`/`_global_disk_usage`),
#: which can take real time on a large workspace, and `_reap_then_note` —
#: called by every one of these write paths just before this lock is taken —
#: already acquires `_lock` itself. `threading.Lock` is not reentrant, so
#: nesting the quota check inside `_lock` would deadlock the very call that
#: reaps an idle worker before writing; a dedicated lock removes that
#: coupling entirely while still making "check current usage" and "perform
#: this write" one atomic step, which is what closes the check-then-write
#: race between two concurrent writes on the same (or different) session.
_disk_lock = threading.Lock()


def _env_positive_float(name: str, default: float) -> float:
    """A positive float read from `name`, or `default` if unset/invalid/
    non-positive. Same shape as `_idle_ttl_seconds`: one indirected read, no
    crash on a bad value. Unlike the idle TTL, unset here does NOT mean "off"
    — every quota this feeds is bounded-by-default, so an absent or
    malformed value falls back to the generous default, never to unlimited.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_positive_int(name: str, default: int) -> int:
    """Integer counterpart of `_env_positive_float`, for byte/count ceilings
    that are naturally whole numbers rather than a size in MB."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _session_disk_quota_bytes() -> int:
    return int(_env_positive_float(SESSION_DISK_QUOTA_MB_ENV,
                                   _DEFAULT_SESSION_DISK_QUOTA_MB) * 1024 * 1024)


def _total_disk_quota_bytes() -> int:
    return int(_env_positive_float(TOTAL_DISK_QUOTA_MB_ENV,
                                   _DEFAULT_TOTAL_DISK_QUOTA_MB) * 1024 * 1024)


def _max_artifact_bytes() -> int:
    return _env_positive_int(MAX_ARTIFACT_BYTES_ENV, _DEFAULT_MAX_ARTIFACT_BYTES)


def _max_artifact_count() -> int:
    return _env_positive_int(MAX_ARTIFACT_COUNT_ENV, _DEFAULT_MAX_ARTIFACT_COUNT)


def _min_host_free_bytes() -> int:
    return int(_env_positive_float(MIN_HOST_FREE_MB_ENV,
                                   _DEFAULT_MIN_HOST_FREE_MB) * 1024 * 1024)


def _max_snapshot_bytes() -> int:
    return _env_positive_int(MAX_SNAPSHOT_BYTES_ENV, _DEFAULT_MAX_SNAPSHOT_BYTES)


def _max_snapshots_per_session() -> int:
    return _env_positive_int(MAX_SNAPSHOTS_PER_SESSION_ENV,
                             _DEFAULT_MAX_SNAPSHOTS_PER_SESSION)


def _iter_regular_files(d: Path):
    """`(path, lstat_result)` for every REGULAR file under `d`, recursively.

    lstat, not stat — the same rule `artifacts()`/`_list()` already apply:
    stat() FOLLOWS a symlink, and a session can plant one pointing outside
    the workspace, which would make a size measurement either read an
    unrelated file's size (inflating/deflating the quota check) or leak
    whether some outside path exists at all. A symlink itself is not a
    regular file, so `S_ISREG` simply skips it here rather than reporting a
    bogus size for it.
    """
    for p in d.rglob("*"):
        try:
            st = p.lstat()
        except OSError:
            continue  # raced away between the listing and the lstat
        if stat.S_ISREG(st.st_mode):
            yield p, st


def _session_dir_size(session_id: str) -> int:
    """Total bytes `session_id`'s workspace occupies on disk right now.

    A missing/invalid/vanished session directory is 0 bytes, not an error —
    a quota check must never be the thing that raises for a caller who never
    checked existence first; `write_file`/`execute` already report "unknown
    session" on their own before this is ever consulted.
    """
    try:
        d = _session_dir(session_id)
    except ValueError:
        return 0
    if not d.is_dir():
        return 0
    return sum(st.st_size for _, st in _iter_regular_files(d))


def _global_disk_usage() -> int:
    """Sum of `_session_dir_size` across every session workspace ON DISK.

    Walks SESSION_ROOT directly rather than only the sessions this PROCESS
    remembers (`_workers`/`_SESSION_DIR_IDENTITY`): a workspace-only session
    holds no worker and is never in either dict, and `list_sessions()`
    already treats the on-disk directory listing as the ground truth this
    module trusts over its own bookkeeping — the global quota has to agree
    with that same ground truth, or a workspace-only session's disk usage
    would silently not count toward it.
    """
    root = SESSION_ROOT.resolve()
    if not root.is_dir():
        return 0
    total = 0
    for entry in root.iterdir():
        try:
            st = entry.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        total += sum(fst.st_size for _, fst in _iter_regular_files(entry))
    return total


def _workspace_scan(d: Path) -> tuple[list[tuple[Path, os.stat_result]], int]:
    """One `rglob` pass over `d`: `(entries, total_bytes)` — the filtered
    `(path, lstat)` artifact listing `_artifact_entries` returns, paired
    with the UNFILTERED total byte count `_iter_regular_files`/
    `_session_dir_size` measure (every regular file on disk, artifact or
    not — a disk-quota check cares about bytes actually occupied, not just
    what `session_artifacts` would show a caller). `total` accumulates
    every regular file's size BEFORE any artifact filter below runs, so it
    stays the exact same number `_session_dir_size` would compute
    independently — the two are the same walk, not two agreeing
    definitions.

    A single session-scoped call (`sessions.execute`/
    `execution_service.SessionService.run_file`) used to walk the same
    directory this many times: `quota_precheck`'s own disk-usage AND
    artifact-count checks (2 separate globs), the pre-run
    `_artifact_snapshot`, and `quota_postcheck`'s classify AND disk-usage
    AND artifact-count checks (3 more) — up to 6 re-globs of one directory
    per call, none of which could see the others already did the same
    work. Measured end-to-end (`docs`/CHANGELOG's [Unreleased] entry has
    the full table) on a 5000-file workspace (10x the 500-file default
    `CODECALC_MAX_ARTIFACT_COUNT` cap) that doubling cost several hundred
    ms of `session_run` latency — material even at the cap itself (500
    files), not just at 10x it. `quota_precheck`/`quota_postcheck`/
    `_artifact_snapshot` each accept an optional pre-computed scan (or
    `entries`/`total_bytes` piece of one) for exactly this reuse; every one
    of them still computes its own when called bare, so a caller that never
    heard of this function (every existing test, `write_file`'s per-write
    guard, anything added later) gets identical behaviour and cost to
    before this existed.

    Two directories a session can legitimately create are excluded from
    `entries` (not `total`), both by DIRECTORY PREFIX, never by basename
    anywhere in the tree (see `_RUNNER_SCRATCH_DIRNAME`'s docstring for why
    a tree-wide basename match used to hide a user's own files):

    - `_RUNNER_SCRATCH_DIRNAME` (any depth under it): the runner's own
      scratch subdirectory — the entry source copy, the compiled binary,
      the Rust backend's compile/run redirect files, all of it;
    - the `.codecalc-spill/` directory (any depth under it): a spill file is
      already surfaced via `stdout_spill`/`stderr_spill` and readable through
      `session_read_file`, so also listing it here would double-report the
      same bytes as a fresh "artifact" every time a run's output spills.

    The session lock file (`_LOCK_FILE_NAME`) and the idle-expiry marker
    (`_EXPIRED_MARKER_NAME`) are excluded too, by (normalized) exact name at
    the session root, along with any `__pycache__` subtree and `*.pyc` file
    at any depth — see `_is_runner_internal`, which every one of these
    exclusions now goes through in one place rather than being reimplemented
    inline here.
    """
    entries: list[tuple[Path, os.stat_result]] = []
    total = 0
    for p in sorted(d.rglob("*")):
        try:
            st = p.lstat()
        except OSError:
            continue  # raced away between the listing and the lstat
        if not stat.S_ISREG(st.st_mode):
            continue
        total += st.st_size
        rel_parts = p.relative_to(d).parts
        if _is_runner_internal(rel_parts):
            continue
        entries.append((p, st))
    return entries, total


def _artifact_entries(d: Path) -> list[tuple[Path, os.stat_result]]:
    """`(path, lstat)` for every file `artifacts()` would list.

    Factored out of `artifacts()` itself so the disk-quota artifact-count/
    size caps below count exactly what a caller can already SEE via
    `session_artifacts`, rather than a second, independently-drifting
    definition of "artifact". The full `stat_result` (not just `st_size`) is
    kept rather than unpacked here because `_artifact_snapshot` below needs
    `st_mtime_ns` too, to tell "unchanged" apart from "rewritten with the same
    byte count" when `session_run`/`execute_code(session_id=...)` diff a
    workspace before and after a run.

    A thin wrapper over `_workspace_scan` (see its docstring for the
    exclusion rules this applies and why the two byte totals it computes
    alongside `entries` are a single walk, not two): every caller here
    wants only the filtered listing, not the unfiltered disk-usage total
    `_workspace_scan` also computes in the same pass, so this simply
    discards that second element rather than duplicating the walk.
    """
    return _workspace_scan(d)[0]


def _artifact_snapshot(d: Path, *,
                       entries: list[tuple[Path, os.stat_result]] | None = None,
                       ) -> dict[str, tuple[int, int]]:
    """`{relpath: (size, mtime_ns)}` for every current artifact.

    Taken immediately before a session-scoped run (`sessions.execute` and
    `execution_service.SessionService.run_file`) so `quota_postcheck` can
    classify what a run created or modified afterwards without a second,
    independently-drifting walk — same `_artifact_entries` the artifact-count
    cap and `session_artifacts` already use.

    `entries` lets a caller that already ran `_workspace_scan(d)` a moment
    ago (`sessions.execute` does, right before this) hand over that same
    listing instead of making this take its own, redundant walk of the
    identical, unchanged-in-between directory — see `_workspace_scan`'s
    docstring for the walk count this is one piece of collapsing. Omitted
    (the default) walks `d` itself via `_artifact_entries`, unchanged from
    before this parameter existed — `execution_service.run_file` relies on
    exactly this default: it takes its own snapshot AFTER a dependency
    install that can happen between its own `quota_precheck` and this call,
    so the two are deliberately NOT the same instant and must not share one
    walk's result.
    """
    if entries is None:
        entries = _artifact_entries(d)
    return {p.relative_to(d).as_posix(): (st.st_size, st.st_mtime_ns)
            for p, st in entries}


def _artifact_mime(path: Path) -> str:
    """Best-effort MIME type by EXTENSION only — never opens the file to
    sniff content, since a session workspace can hold attacker-controlled
    bytes under any name. `application/octet-stream` when the extension is
    unknown, same fallback `resource_read` uses for a non-image file.
    """
    mime, _ = mimetypes.guess_type(path.name)
    return mime or "application/octet-stream"


def _classify_new_artifacts(session_id: str, d: Path,
                            before: dict[str, tuple[int, int]], *,
                            entries: list[tuple[Path, os.stat_result]] | None = None,
                            ) -> list[dict]:
    """Files a run just created or modified, relative to `before` (a prior
    `_artifact_snapshot`): `{path, size, mime, resource}` per file, in the
    same order `_artifact_entries` (and so `session_artifacts`) lists them.

    "Modified" means size OR mtime changed — a rewrite that lands back at the
    same byte count still bumps mtime, so this does not miss it.

    `entries` is the same reuse seam as `_artifact_snapshot`'s: a caller
    that already has a post-run `_workspace_scan(d)` (`quota_postcheck`
    does, when given one) hands its `entries` half over instead of this
    taking its own walk of the same, already-settled post-run directory.
    Omitted (the default) walks `d` itself via `_artifact_entries`,
    unchanged from before this parameter existed.
    """
    out = []
    for p, st in (entries if entries is not None else _artifact_entries(d)):
        rel = p.relative_to(d).as_posix()
        if before.get(rel) == (st.st_size, st.st_mtime_ns):
            continue
        out.append({
            "path": rel,
            "size": st.st_size,
            "mime": _artifact_mime(p),
            "resource": f"codecalc://session/{session_id}/files/{rel}",
        })
    return out


def _artifact_cap_refusal(session_id: str, d: Path, incoming_bytes: int, *,
                          is_new_file: bool) -> dict | None:
    """None if a write of `incoming_bytes` stays within the per-artifact
    size/count ceilings; otherwise the refusal to return verbatim.

    Independent of `_disk_quota_refusal` below: a single oversized write can
    sit comfortably under a generous session quota and still be one runaway
    file dominating the workspace, and a session writing one byte at a time
    into thousands of tiny files can stay under every byte ceiling here while
    exhausting inodes / directory-listing sanity — the count check is what
    catches that shape. `is_new_file` is supplied by the caller (rather than
    this function re-deriving it) because the two write paths that call this
    know it for free: `write_file` already resolved its jailed target path,
    and every spill file is unconditionally new (uuid4-named).
    """
    max_bytes = _max_artifact_bytes()
    if incoming_bytes > max_bytes:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"write of {incoming_bytes} bytes exceeds the per-artifact size "
            f"cap of {max_bytes} bytes ({MAX_ARTIFACT_BYTES_ENV})",
            remedy=f"write a smaller file, or raise {MAX_ARTIFACT_BYTES_ENV}",
            incoming_bytes=incoming_bytes, max_artifact_bytes=max_bytes,
        )
    if is_new_file:
        max_count = _max_artifact_count()
        count = len(_artifact_entries(d))
        if count >= max_count:
            return errors.error_result(
                errors.RESOURCE_EXHAUSTED,
                f"session '{session_id}' already has {count} artifact "
                f"file(s), at the {max_count}-file cap ({MAX_ARTIFACT_COUNT_ENV})",
                remedy=("delete unneeded files with session_delete_file "
                        "(session_files to see what's there), or raise "
                        f"{MAX_ARTIFACT_COUNT_ENV}"),
                artifact_count=count, max_artifact_count=max_count,
            )
    return None


#: Named once so the refusal message and `codecalc doctor`'s text (server.py)
#: cannot say two different things about the one in-band way out (
#: fix round 4): `execute()`/`run_file()` are themselves refused by
#: `quota_precheck` once a session is over quota, so executed code cannot
#: `rm` its way out, and `session_stop` (which destroys the whole session)
#: was the only recovery. A write whose NET effect on disk usage is <= 0 —
#: overwriting an existing file with a same-size-or-smaller one — is always
#: permitted regardless of current usage (see `write_file`'s `net_bytes`),
#: which is the missing in-band path.
_QUOTA_RECOVERY_HINT = (
    "free space by overwriting a large file with a smaller one (a "
    "same-size-or-shrinking write is always allowed, even over quota), "
    "or session_stop"
)


def _disk_quota_refusal(session_id: str, incoming_bytes: int, *,
                        total_bytes: int | None = None) -> dict | None:
    """None if `incoming_bytes` more may be written into `session_id`'s
    workspace right now under every disk ceiling except the per-artifact
    ones (`_artifact_cap_refusal` is separate — see its own docstring);
    otherwise the refusal to return verbatim.

    `incoming_bytes` is a NET delta, not a gross write size: `write_file`
    computes `new_size - existing_size` for an overwrite (fix round
    3 — `_session_dir_size` already counts the file being overwritten at
    its CURRENT size, so comparing against the full new size double-counted
    it and wrongly refused a same-size or SHRINKING overwrite near quota).
    `incoming_bytes=0` is therefore a valid, meaningful call on its own: it
    asks "is this session already over quota right now" with nothing being
    added or removed, which is exactly what `quota_precheck` uses before
    letting code start running at all — see its docstring for why that,
    rather than a separate sticky flag, is what makes "refused until freed"
    true. A net-non-positive write is NOT routed through this function at
    all — see `_write_guard`'s fix-round-4 recovery-path comment.

    `total_bytes` lets `quota_precheck` hand over a `_workspace_scan(d)` it
    already ran instead of this taking its own `_session_dir_size` walk —
    see `_workspace_scan`'s docstring. Omitted (the default, and always the
    case for `_write_guard`'s callers, which have no such scan to offer)
    measures `_session_dir_size` itself, unchanged from before this
    parameter existed.

    Checked smallest blast radius first: a session over its OWN quota should
    say so, not blame the shared global total it may not even be close to.
    The host-free-space floor runs last and unconditionally — it protects
    the host even when both quotas above are generous, because a shared host
    can be driven low by something that is not a codecalc session at all.
    """
    session_usage = _session_dir_size(session_id) if total_bytes is None else total_bytes
    session_quota = _session_disk_quota_bytes()
    if session_usage + incoming_bytes > session_quota:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"session '{session_id}' disk quota exceeded: "
            f"{session_usage + incoming_bytes} bytes would exceed the "
            f"{session_quota}-byte per-session limit ({SESSION_DISK_QUOTA_MB_ENV})",
            remedy=(f"delete files in this session's workspace (session_files "
                    f"to see what's there), raise {SESSION_DISK_QUOTA_MB_ENV}, "
                    f"or {_QUOTA_RECOVERY_HINT}"),
            usage_bytes=session_usage, quota_bytes=session_quota, scope="session",
        )
    global_usage = _global_disk_usage()
    global_quota = _total_disk_quota_bytes()
    if global_usage + incoming_bytes > global_quota:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"global session disk quota exceeded: {global_usage + incoming_bytes} "
            f"bytes across all sessions would exceed the {global_quota}-byte "
            f"total limit ({TOTAL_DISK_QUOTA_MB_ENV})",
            remedy=("stop idle sessions (session_stop) to free disk shared "
                    f"across every session, or raise {TOTAL_DISK_QUOTA_MB_ENV}"),
            usage_bytes=global_usage, quota_bytes=global_quota, scope="global",
        )
    try:
        executor.make_private_dir(SESSION_ROOT)
        free = shutil.disk_usage(SESSION_ROOT).free
    except OSError:
        # Cannot even measure the host — do not block on a check that could
        # not run; the quota checks above already ran and still apply.
        return None
    min_free = _min_host_free_bytes()
    if free < min_free:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"host free disk space ({free} bytes) is below the configured "
            f"floor ({min_free} bytes, {MIN_HOST_FREE_MB_ENV})",
            remedy=f"free disk space on the host, or lower {MIN_HOST_FREE_MB_ENV}",
            free_bytes=free, min_free_bytes=min_free, scope="host",
        )
    return None


def _artifact_count_refusal(session_id: str, *,
                            entries: list[tuple[Path, os.stat_result]] | None = None,
                            ) -> dict | None:
    """None unless `session_id` already has MORE artifact files than
    `CODECALC_MAX_ARTIFACT_COUNT` allows right now; otherwise the refusal.

    fix round 2: `_artifact_cap_refusal` above only runs from this
    module's OWN writes (`write_file`, the spill write), each of which adds
    at most one new file per call — checking there catches a caller creating
    files one at a time, which is all it was ever asked to catch. Code
    executed via `execute()`/`run_file()`, or a package `install_package`
    fetches, can create hundreds of files in ONE call, none of which go
    through `write_file` at all, and each one can individually sit under
    `CODECALC_MAX_ARTIFACT_BYTES` — so the byte-quota checks alone never
    notice a session with a cap of 5 ending up with 1005 tiny files. This is
    the count cap's own precheck/postcheck counterpart to
    `_disk_quota_refusal`, consulted by `quota_precheck`/`quota_postcheck`
    the same way and for the same reason.

    `entries` is the same `_workspace_scan(d)` reuse seam as
    `_disk_quota_refusal`'s `total_bytes` — `quota_precheck`/
    `quota_postcheck` each hand over one when they have it (see
    `_workspace_scan`'s docstring). Omitted (the default) resolves `d` and
    walks it via `_artifact_entries`, unchanged from before this parameter
    existed — note that path ALSO covers "unknown/vanished session" (a
    missing `d` is simply "no refusal", same as always), which a caller
    supplying `entries` has already necessarily resolved past.
    """
    if entries is None:
        try:
            d = _session_dir(session_id)
        except ValueError:
            return None
        if not d.is_dir():
            return None
        entries = _artifact_entries(d)
    max_count = _max_artifact_count()
    count = len(entries)
    if count > max_count:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"session '{session_id}' has {count} artifact file(s), over the "
            f"{max_count}-file cap ({MAX_ARTIFACT_COUNT_ENV})",
            remedy=("delete unneeded files with session_delete_file "
                    "(session_files to see what's there), or raise "
                    f"{MAX_ARTIFACT_COUNT_ENV}"),
            artifact_count=count, max_artifact_count=max_count,
        )
    return None


def _write_guard(session_id: str, d: Path, incoming_bytes: int, net_bytes: int, *,
                 is_new_file: bool) -> dict | None:
    """The combined gate every server-side write goes through.

    `incoming_bytes` is the GROSS size of what is being written — what the
    per-artifact size cap cares about, since that cap bounds the size of the
    resulting FILE, not how much bigger the workspace got. `net_bytes` is
    the workspace's actual size DELTA — what the disk-quota checks care
    about (see `_disk_quota_refusal`'s docstring for why the two differ on
    an overwrite). For a brand-new file the two are always equal.

    Caller holds `_disk_lock` across this AND the write that follows it —
    see the lock's own docstring for why.
    """
    refusal = _artifact_cap_refusal(session_id, d, incoming_bytes,
                                    is_new_file=is_new_file)
    if refusal is not None:
        return refusal
    if net_bytes <= 0:
        # fix round 4: the in-band recovery path. A write that can
        # only hold usage steady or SHRINK it must never be refused by the
        # byte-quota checks, even while the session is currently over
        # quota — otherwise, once execute()/run_file() are themselves
        # refused by quota_precheck, there is no way to free space from
        # inside a session short of session_stop destroying it outright.
        # The artifact-cap check above already ran and is UNAFFECTED by this
        # early return: overwriting an EXISTING file is never a "new" file
        # (the count cap cannot trip), and the per-artifact SIZE cap is
        # about the resulting file's size, not the delta, so a
        # still-oversized overwrite was already correctly refused above
        # rather than let through here.
        return None
    return _disk_quota_refusal(session_id, net_bytes)


def quota_precheck(session_id: str, *,
                   scan: tuple[list[tuple[Path, os.stat_result]], int] | None = None,
                   ) -> dict | None:
    """None if `session_id` may execute code / write right now; otherwise the
    refusal to return verbatim, before anything runs.

    Called before EXECUTING code (`execute()`'s both branches,
    `execution_service.SessionService.run_file`) rather than only before this
    module's OWN writes: code a session runs can write files straight into
    the workspace, which no pre-write check on a specific call can bound
    (point 4 — a stateful worker's `open("x", "w")` or a fresh
    process's own output files never go through `write_file` at all).

    Reusing `_disk_quota_refusal(..., incoming_bytes=0)` — "is this session
    already over quota" — is deliberate: it is the same measurement
    `quota_postcheck` takes after a run, so a session a run just pushed over
    stays refused on its NEXT call for exactly as long as it remains over,
    and starts working again the moment something frees enough space,
    without a separate sticky flag that could go stale relative to the disk
    it is supposed to describe. `_artifact_count_refusal` is the same shape
    for the count cap (fix round 2) — checked second, after the byte
    quotas, for the same "smallest blast radius first" reason
    `_disk_quota_refusal` orders its own two checks.

    `scan` is a `_workspace_scan(d)` the caller already ran, letting BOTH
    checks below share it instead of each re-globbing `d` on its own — see
    `_workspace_scan`'s docstring for why that matters (a session-scoped
    call used to walk the same directory up to 6 times; this is 2 of those
    6). Omitted (the default, and what every direct/test caller of this
    function gets) leaves each check to take its own walk exactly as
    before this parameter existed.
    """
    total_bytes = scan[1] if scan is not None else None
    refusal = _disk_quota_refusal(session_id, 0, total_bytes=total_bytes)
    if refusal is not None:
        return refusal
    entries = scan[0] if scan is not None else None
    return _artifact_count_refusal(session_id, entries=entries)


def quota_postcheck(session_id: str, result: dict, *, d: Path | None = None,
                    before: dict[str, tuple[int, int]] | None = None,
                    scan: tuple[list[tuple[Path, os.stat_result]], int] | None = None,
                    ) -> dict:
    """Disclose in `result` when a run just left `session_id` over its disk
    quota OR its artifact-count cap (point 4; count cap added in fix
    round 2), and — when `before` is given — what files the run just created
    or modified. Mutates and returns `result`.

    `before` is a `_artifact_snapshot(d)` taken by the caller right before the
    run (every session-scoped caller already resolves `d` there to run the
    code at all, so passing both avoids re-resolving `d` a second time here).
    Omitted (the default) for callers with no persistent workspace to diff —
    this stays optional rather than mandatory so it never becomes a second,
    silently-required precondition for a function every session-scoped path
    already calls unconditionally.

    `scan` is a POST-run `_workspace_scan(d)` the caller already ran — it
    feeds the classify step below AND the artifact-count check AND (via its
    byte total) the disk-usage check, so this function's own three globs of
    the same, already-settled post-run directory collapse into the one walk
    the caller made instead. Omitted (the default) has each of those three
    take its own walk, unchanged from before this parameter existed —
    passing `scan` without `before` is a caller error avoided in practice
    because every current caller that has one has the other too.

    Never refuses and never touches stdout/exit_code/verdict — the run
    already happened and produced a real result; the only thing added is
    visibility, plus the fact (silent otherwise) that `quota_precheck` will
    refuse the NEXT call on this session for as long as usage, measured
    fresh, stays over either line.
    """
    entries = scan[0] if scan is not None else None
    if before is not None:
        workspace = d if d is not None else _session_dir(session_id)
        result["artifacts_created"] = _classify_new_artifacts(
            session_id, workspace, before, entries=entries)
    usage = scan[1] if scan is not None else _session_dir_size(session_id)
    quota = _session_disk_quota_bytes()
    if usage > quota:
        result["disk_quota_exceeded"] = True
        result["disk_usage_bytes"] = usage
        result["disk_quota_bytes"] = quota
    global_usage = _global_disk_usage()
    global_quota = _total_disk_quota_bytes()
    if global_usage > global_quota:
        result["global_disk_quota_exceeded"] = True
        result["global_disk_usage_bytes"] = global_usage
        result["global_disk_quota_bytes"] = global_quota
    count_refusal = _artifact_count_refusal(session_id, entries=entries)
    if count_refusal is not None:
        result["artifact_count_exceeded"] = True
        result["artifact_count"] = count_refusal["artifact_count"]
        result["max_artifact_count"] = count_refusal["max_artifact_count"]
    return result


_lock = threading.Lock()
_workers: dict[str, Worker] = {}
#: Session workdir identity (device, inode), recorded the moment each session
#: directory is created and consulted by `stop()` before deleting it — mirrors
#: executor/src/main.rs's created_identity/remove_own_workdir. A session's
#: directory is the cwd of every call executed against it (via the Rust
#: executor's --workdir), so executed code can rename another directory into
#: its place; checking identity right before removal, instead of trusting that
#: the path still names what this process created, is what keeps `stop()` from
#: deleting whatever a swap left there. Entries for orphaned session dirs that
#: predate this process (found by `list_sessions()` but never `start()`-ed
#: here) are simply absent, which `stop()` treats as "no identity to compare".
_SESSION_DIR_IDENTITY: dict[str, tuple[int, int] | None] = {}

# ── residual: idle-expiry for abandoned stateful sessions ──────────
#: "the one operational gap: a leaked session holds a worker process
#: forever." UNSET (default) is unchanged behaviour: no expiry, ever, same
#: as before this existed. SET (seconds, float-parseable) makes an idle
#: worker session get reaped the next time anything touches it.
#:
#: Default OFF, not a conservative-but-nonzero number, and that is a
#: decision worth stating rather than leaving implicit: every other
#: behaviour-changing knob in this module (CODECALC_SESSION_ROOT aside, which
#: only relocates a path) and its neighbours default to preserving current
#: behaviour until an operator opts in — runtimes.ALLOW_ELEVATED_ENV,
#: executor.REQUIRE_NATIVE_ENV, packages.ALLOWLIST_ENV all do this. A session
#: is explicitly the "calculator that remembers" primitive (module
#: docstring); an agentic caller can legitimately go quiet for minutes
#: between turns (thinking time, a human in the loop) without that being
#: "abandoned". Picking any specific default TTL risks silently killing a
#: live, wanted session for someone whose pacing it did not anticipate — a
#: worse failure than a slow leak of processes an operator can already see
#: and reap manually via `session_stop`/`session_list`. Unset costs nothing
#: to anyone not already opting in.
IDLE_TTL_ENV = "CODECALC_SESSION_IDLE_TTL_SECONDS"

#: Last-activity clock per WORKER session, `time.monotonic()`. Only sessions
#: with a worker are tracked: a workspace-only session holds no long-lived
#: process, so it is not the leak this ticket names, and monotonic rather
#: than wall-clock so a host clock adjustment cannot resurrect or age out a
#: session early.
_LAST_ACTIVITY: dict[str, float] = {}

#: The idle clock's single source, indirected through one name so the two
#: sites that read it (`_touch` records last-activity, `_maybe_reap_locked`
#: compares against it) share one seam. Production is `time.monotonic`;
#: tests substitute a deterministic fake clock (test_session_idle_expiry)
#: so idle expiry is exercised without real sleeps — the flake-free way to
#: drive the under-TTL/over-TTL boundary. Only these two call sites use it,
#: so a fake clock controls ONLY the idle decision and leaves real
#: subprocess execution (and its own wall-clock timeouts) untouched.
_now = time.monotonic

#: Session ids reaped for idle timeout, kept distinct from "never existed" and
#: from "worker died for some other reason". Without this, `execute()` on a
#: reaped session_id would fall through to `_workers.get(session_id) is
#: None` and re-run as a fresh, unconfined workspace-only process — a SILENT
#: RESPAWN, which is exactly what the ticket says a subsequent call must not
#: do.
#:
#: BOUNDED (fix-round-1, IMPORTANT): "abandoned sessions are precisely the
#: ones that never get session_stop" — so nothing ever removes their entry
#: from this set on its own, and an idle-expiry-heavy deployment would grow
#: it without limit. `_EXPIRED` is therefore a fast-path CACHE, capped at
#: `_EXPIRED_CAP` with FIFO eviction (`_EXPIRED_ORDER`); the DURABLE record
#: is a marker file written into the session's own workspace on reap
#: (`_write_expired_marker`), which costs no unbounded process memory — one
#: file per already-existing session directory, removed for free when
#: `stop()` deletes that directory. A cache miss falls back to a stat() on
#: the marker (`_is_expired_on_disk`) rather than assuming "not in the set"
#: means "never expired", which would silently reopen the exact fall-through
#: bug this set exists to close, just via memory pressure instead of a race.
_EXPIRED: set[str] = set()
_EXPIRED_ORDER: collections.deque[str] = collections.deque()
_EXPIRED_CAP = 512

#: Filename for the durable per-session expiry marker. Leading dot to match
#: this module's other internal, non-artifact files (`.tmp` in
#: `_worker_env`); `artifacts()` already excludes only a fixed set of
#: runner-internal names, not dotfiles generally, so this can appear in
#: `session_list`/`session_files` output — informational, not a defect: a
#: caller inspecting an idle-expired session's files can see why the worker
#: is gone without a separate lookup.
_EXPIRED_MARKER_NAME = ".codecalc-session-expired"

# ── fix-round CRITICAL: a REAL liveness signal for `codecalc cleanup` ─
#: `cleanup` (codecalc/ops.py) is a SEPARATE CLI process with none of this
#: module's in-memory `_workers`/`_LAST_ACTIVITY` to consult — proven by an
#: adversarial review that had it delete a genuinely-live worker session's
#: workspace out from under it. Directory MTIME is not a liveness signal and
#: must never be trusted as one: a worker doing purely in-memory work
#: (`x = compute()`) touches no file at all, and even a call that DOES write
#: touches the workspace without necessarily aging it — `_write_nofollow`'s
#: O_CREAT|O_TRUNC on an EXISTING filename overwrites in place, which bumps
#: only that FILE's own mtime, not the parent DIRECTORY's (a directory's
#: mtime changes when entries are added/removed/renamed, not when one's
#: contents change). A worker that has run the same script against the same
#: output filename for days looks, by directory mtime alone, identical to
#: one nobody has touched since it started.
#:
#: The fix is a lockfile written BY the thing that actually knows: this
#: server process, at the moment it spawns a worker, naming its OWN pid.
#: `cleanup` treats a lockfile naming a still-live pid as proof a live
#: server owns this session's worker and refuses the directory outright,
#: independent of mtime, age threshold, or even the expiry marker.
#:
#: `_LOCK_FILE_NAME` itself is defined up near the disk-quota constants
#: (`_workspace_scan` needs it, to exclude this file from `session_artifacts`
#: — it is written at the session root, outside the runner's scratch
#: subdirectory), not here where it is used.


def _write_lock_file(d: Path) -> None:
    """Record this server process's pid as the live owner of a just-spawned
    worker's session directory. Best-effort: a write failure here must not
    fail session startup, same "best effort, never fatal" rule the audit
    log and the expiry marker already follow for their own on-disk
    bookkeeping — losing the lock only narrows `cleanup`'s liveness proof
    back to the mtime-based backstop it already has, it does not lose
    anything this session had before.

    Routed through `_write_nofollow` — already jailed and O_NOFOLLOW'd for
    every other write in this module — rather than a bespoke open(), so
    executed code cannot swap `.codecalc-session-lock` for a symlink and
    make this write land somewhere outside the workspace.
    """
    try:
        _write_nofollow(d / _LOCK_FILE_NAME, str(os.getpid()))
    except OSError:
        # Lockfile write is best-effort; liveness still falls back to worker tracking.
        pass


def _remove_lock_file(session_id: str) -> None:
    """Release the liveness lock once a worker is actually gone — reaped
    (idle-TTL) or stopped. Idempotent and best-effort.

    Matters most for the REAP path, which does NOT delete the session
    directory (only `stop()` does): a reaped session keeps its workspace —
    and its new expiry marker — on disk, and a STALE lock left pointing at
    this still-running server's own pid would make `cleanup` wrongly
    believe this server still owns a worker it already closed, permanently
    exempting an actually-idle-expired session from ever being reclaimed
    for as long as this server process happens to stay up.
    """
    try:
        d = _session_dir(session_id)
        (d / _LOCK_FILE_NAME).unlink(missing_ok=True)
    except (OSError, ValueError):
        # Lockfile removal on teardown/reap is best-effort if the workspace is already gone.
        pass


def _is_pid_alive(pid: int) -> bool:
    """Cross-platform "is this pid CURRENTLY a live process" check.

    Distinct from `Worker.alive()` (`executor.has_exited()`) on purpose: that
    only works on a handle THIS process itself spawned, and a lockfile's pid
    was written by a DIFFERENT process (a server that may or may not still
    be running) that the reader here never spawned and holds no handle for.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        # No POSIX-style os.kill(pid, 0) on Windows. OpenProcess succeeds
        # only while the pid still names a process (independent of whether
        # THIS caller could signal it — PROCESS_QUERY_LIMITED_INFORMATION
        # asks for nothing more than that), and GetExitCodeProcess's
        # STILL_ACTIVE sentinel is what distinguishes "still running" from
        # "exited, handle still valid" for the brief window a handle can
        # outlive the process it named.
        import ctypes

        _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        _STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
            _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(  # type: ignore[attr-defined]
                    handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists, just not ours to signal — still alive, which is the
        # question being asked. Same classification executor.py's own
        # kill-path except-clauses already give this errno elsewhere.
        return True
    except OSError:
        return False
    return True


def _lock_owner_alive(d: Path) -> bool:
    """True only if `d` (a session workspace) carries a liveness lockfile
    naming a pid that is a CURRENTLY live process. False for an absent
    lock, an unreadable/malformed one, or one naming a pid that is no
    longer running — all three read the same way to a caller: "no live
    owner PROVEN", never "definitely dead". That direction matters:
    treating a corrupted or unreadable lock as proof of liveness would make
    a session immortal by accident; treating it as proof of absence is the
    safe failure mode for a check whose only job is to REFUSE a removal.

    Read via `_read_nofollow` — the same symlink-safe, size-capped read
    every other session-controlled filename in this module goes through —
    so executed code cannot fool this by swapping the lock for a symlink to
    an arbitrary file elsewhere on disk.

    RESIDUAL, stated rather than hidden: pid REUSE. If the server that
    wrote this lock has since died and the OS has since handed the same pid
    to an unrelated process, this reports "alive" for a server that is
    actually gone — the same class of residual `_dir_identity`'s own
    (device, inode) comparison already carries for inode reuse (see
    executor._rmtree_checked's docstring). The failure direction is the
    safe one either way: a false "alive" only makes `cleanup` too
    conservative (skips something it could have reclaimed), never the
    reverse.
    """
    data = _read_nofollow(d / _LOCK_FILE_NAME, 64)  # a pid is a handful of digits
    if data is None:
        return False
    try:
        pid = int(data.decode("ascii").strip())
    except ValueError:
        return False
    return _is_pid_alive(pid)


def _idle_ttl_seconds() -> float | None:
    """The configured idle TTL, or None when unset/invalid/non-positive.

    Read per call, not cached at import — same reasoning as
    runtimes.elevated_apply_allowed(): an operator's change should apply
    without a server restart.
    """
    raw = os.environ.get(IDLE_TTL_ENV, "").strip()
    if not raw:
        return None
    try:
        ttl = float(raw)
    except ValueError:
        return None
    return ttl if ttl > 0 else None


def _touch(session_id: str) -> None:
    """Record activity, resetting the idle clock. Caller holds `_lock`."""
    _LAST_ACTIVITY[session_id] = _now()


def _note_activity(session_id: str) -> None:
    """Reset the idle clock from any session entry point. Takes `_lock`.

    "Idle" has to mean "nothing has called into this session", not "nothing
    has EXECUTED in it". The first version updated the clock only in
    `execute()`, so a session being actively used through
    `session_write_file` / `session_files` / `session_read_file` /
    `session_artifacts` — staging inputs, polling for an artifact a long
    background job is producing — aged out and had its worker reaped
    underneath a caller that had never stopped using it. The README already
    described the knob as reaping a session "untouched for longer than
    this", and that is the behaviour worth having, so the code moved to meet
    it rather than the sentence being narrowed to match the code.

    Only worker sessions are tracked (`_LAST_ACTIVITY`), so the membership
    test is what keeps a workspace-only session — which holds no long-lived
    process and is not the leak this exists for — out of the table entirely.
    """
    with _lock:
        if session_id in _workers:
            _touch(session_id)


def _reap_then_note(session_id: str) -> None:
    """Run the idle-expiry gate, THEN record activity (fix wave, F4).

    The non-execute entry points — write_file / list_files / resource_read /
    artifacts — recorded activity by calling `_note_activity` directly, which
    REFRESHES the idle clock. A worker already idle past the TTL was thereby
    revived by a bare workspace touch instead of reaped, and the next execute()
    then ran in the ORIGINAL worker rather than returning the documented expiry
    error — contradicting the README's "reaped on next access to ANY session".

    Reaping first (the same lazy check-on-access execute() runs) fixes it: an
    expired worker is torn down here, and `_note_activity`'s own
    `session_id in _workers` guard then declines to re-arm a clock for a worker
    that no longer exists. A still-live worker is NOT reaped (`_reap_if_idle`
    returns False) and its clock is refreshed exactly as before, so an in-use
    session is unaffected (test 8). These file paths never spawn a worker, so
    the two lock acquisitions here carry none of the silent-respawn risk that
    made execute() route through the single-critical-section
    `_get_worker_or_expired` instead: the worst a race can do is skip a clock
    refresh, which is the safe direction.
    """
    _reap_if_idle(session_id)
    _note_activity(session_id)


def _mark_expired_locked(session_id: str) -> None:
    """Add `session_id` to the bounded in-memory expired cache.

    Caller holds `_lock`. FIFO eviction once `_EXPIRED_CAP` is exceeded —
    the durable marker file (written by the caller, OUTSIDE the lock, right
    after this) is what an evicted lookup falls back to, so eviction here
    does not reopen the silent-respawn hole.
    """
    if session_id in _EXPIRED:
        return
    _EXPIRED.add(session_id)
    _EXPIRED_ORDER.append(session_id)
    while len(_EXPIRED_ORDER) > _EXPIRED_CAP:
        _EXPIRED.discard(_EXPIRED_ORDER.popleft())


def _discard_expired_locked(session_id: str) -> None:
    """Remove `session_id` from the bounded expired cache, if present.

    Caller holds `_lock`. Used by `start()` (a fresh id should never inherit
    a stale marker) and `stop()` (an explicitly torn-down session has
    nothing left to remember). `deque.remove` is O(n), which is fine here —
    neither caller is a hot path, unlike the per-call read in
    `_get_worker_or_expired`.
    """
    if session_id not in _EXPIRED:
        return
    _EXPIRED.discard(session_id)
    with contextlib.suppress(ValueError):
        _EXPIRED_ORDER.remove(session_id)


def _write_expired_marker(session_id: str) -> None:
    """Best-effort durable record that `session_id`'s worker was reaped.

    Best-effort deliberately: a failure to write it (a read-only mount, an
    already-deleted directory raced by something else) must not fail the
    reap itself. While the in-memory cache still holds the entry, callers
    get the right answer regardless; losing the marker only narrows, rather
    than removes, the protection an eviction later falls back on.
    """
    try:
        d = _session_dir(session_id)
        (d / _EXPIRED_MARKER_NAME).write_text(
            f"reaped {time.time():.3f} (idle-expiry, {IDLE_TTL_ENV})\n",
            encoding="utf-8")
    except (OSError, ValueError):
        # Expired marker write is best-effort; eviction still falls back to timestamp checks.
        pass


def _is_expired_on_disk(session_id: str) -> bool:
    """Durable fallback for a `session_id` evicted from the in-memory cache."""
    try:
        return (_session_dir(session_id) / _EXPIRED_MARKER_NAME).is_file()
    except (OSError, ValueError):
        return False


def _maybe_reap_locked(session_id: str) -> Worker | None:
    """If `session_id`'s worker is idle past the TTL, remove it from
    `_workers`/`_LAST_ACTIVITY`, mark it expired, and return the worker for
    the caller to `.close()` OUTSIDE the lock. None if there is nothing to
    reap (no TTL configured, no worker, or not yet idle).

    Caller holds `_lock`. Pure bookkeeping mutation only — no I/O, no
    process teardown — so this is safe to run inside the critical section.
    """
    ttl = _idle_ttl_seconds()
    if ttl is None:
        return None
    w = _workers.get(session_id)
    last = _LAST_ACTIVITY.get(session_id)
    if w is None or last is None:
        return None
    if _now() - last <= ttl:
        return None
    del _workers[session_id]
    del _LAST_ACTIVITY[session_id]
    _mark_expired_locked(session_id)
    return w


def _reap_if_idle(session_id: str) -> bool:
    """Kill `session_id`'s worker if it has been idle past the TTL.

    Lazy check-on-access: no timer, no thread, nothing that can outlive the
    process the way an un-unref()'d watcher does (this repo's own history on
    the Node side). The cost is that an idle worker is not reaped until
    SOMETHING calls this — `sweep_idle_sessions()` below is the explicit
    hook for a caller that wants to reap without waiting on a particular
    session's next call. `execute()` uses `_get_worker_or_expired` instead
    of this function directly — see its docstring for why.
    """
    with _lock:
        w = _maybe_reap_locked(session_id)
    if w is None:
        return False
    w.close()  # the existing teardown path — no new kill logic
    _write_expired_marker(session_id)
    # release the liveness lock in the SAME breath the worker is
    # actually closed — see _remove_lock_file's docstring for why a stale
    # lock here would make `cleanup` refuse a directory this server no
    # longer has any claim to.
    _remove_lock_file(session_id)
    return True


def _get_worker_or_expired(session_id: str) -> tuple[Worker | None, bool]:
    """(worker, is_expired) for `execute()` — ONE critical section.

    fix-round-1 CRITICAL: the previous shape called `_reap_if_idle()` (lock
    acquisition #1), then checked `if session_id in _EXPIRED` UNLOCKED, then
    separately did `with _lock: w = _workers.get(session_id)` (lock
    acquisition #2). A concurrent reap landing in the window between the
    unlocked `_EXPIRED` check and the second lock acquisition left a caller
    holding a STALE "not expired" answer from the first read alongside a
    FRESH "no worker" answer from the second — which fell through to the
    workspace-only branch and silently re-ran the call as a fresh,
    unconfined process. Reviewer reproduced it live: PID confirmed dead, yet
    ok=True from a fresh unconfined process.

    Collapsing the `_EXPIRED` check and the worker lookup/reap into ONE
    `with _lock:` block removes the window structurally: by mutual
    exclusion, nothing else can observe or mutate `_EXPIRED`/`_workers`
    between the two reads, because there is no longer a gap between them for
    anything to land in. `Worker.close()` still runs OUTSIDE the lock
    (unchanged reasoning: it waits up to 3s, and holding `_lock` across that
    would block every other session's calls) — but by the time it runs, the
    bookkeeping this function answers FROM is already fully committed.
    """
    to_close: Worker | None = None
    with _lock:
        if session_id in _EXPIRED:
            return None, True
        to_close = _maybe_reap_locked(session_id)
        if to_close is None:
            w = _workers.get(session_id)
    if to_close is not None:
        to_close.close()
        _write_expired_marker(session_id)
        _remove_lock_file(session_id)  # same reasoning as _reap_if_idle
        return None, True
    if w is None and _idle_ttl_seconds() is not None and _is_expired_on_disk(session_id):
        # No worker, and this call did not just reap one. Could be a
        # genuine workspace-only session — OR a stateful session whose
        # expired-cache entry was evicted (bounded `_EXPIRED`, see above).
        # The marker file is the durable answer eviction cannot lose.
        return None, True
    return w, False


def sweep_idle_sessions() -> list[str]:
    """Reap every worker session idle past the configured TTL right now.

    A sweep hook, not a background thread: nothing here runs unless a caller
    invokes it (an operator's health check, a periodic MCP tool, a test —
    this module does not schedule one itself), so it cannot leak a thread
    that keeps the process alive after every session is stopped.

    Returns the session ids reaped.
    """
    if _idle_ttl_seconds() is None:
        return []
    with _lock:
        candidates = list(_workers)
    return [sid for sid in candidates if _reap_if_idle(sid)]


def _session_dir(session_id: str) -> Path:
    # no length/segment cap needed here the way `_jail` needed one.
    # `_SAFE_NAME` already bounds `session_id` to <=64 chars and forbids '/'
    # and '\\' before this ever reaches `.resolve()`, so the resolved path
    # gains at most ONE extra segment over `root` — nowhere near the segment
    # count that makes `.resolve()`'s cost visible.
    if not _SAFE_NAME.match(session_id):
        raise ValueError("invalid session id")
    root = SESSION_ROOT.resolve()
    d = (root / session_id).resolve()
    # Defence in depth: _SAFE_NAME already forbids '/' and '.', so this cannot
    # currently fire. Component-wise rather than string-prefix for the same
    # reason as _jail — if the id charset is ever widened, the weaker check
    # would have silently become the hole.
    if not d.is_relative_to(root):
        raise ValueError("session path escapes session root")
    return d


def _guard_error(exc: ValueError) -> dict:
    """`_session_dir`/`_jail` refusals, converted to the result contract.

    Both raise rather than return `{"ok": False, ...}` — the ordinary Python
    idiom for a defensive check reused from many call sites — but every
    PUBLIC session function in this module returns a result dict like the
    rest of it, never an exception. Before this (#212), the raise crossed
    every layer above it — SessionService, the `@mcp.tool()` wrapper, the SDK
    itself — uncaught, so the caller got a bare protocol-level error instead
    of the `ok`/`code`/`remedy` shape every other refusal here carries.

    "invalid session id" is a malformed argument (VALIDATION, the same
    bucket a bad expression or an unknown language lands in); the
    traversal/escape guards (`_jail`'s "path escapes session workspace",
    `_session_dir`'s defence-in-depth "session path escapes session root")
    are jail refusals (PERMISSION_DENIED) — the two codes errors.py already
    documents for exactly these situations.

    `_jail`'s length/segment caps are a third case, and neither of
    the above fits. It is not malformed the way a bad session id is (any
    length is syntactically fine; it is only too much of it), and it is not a
    jail decision either — nothing about the path's target is being judged, it
    is refused before that question is ever asked. RESOURCE_EXHAUSTED is what
    every other "too long"/"too many" ceiling in this package reports
    (`linalg._screen_entry`, `exact`'s expression-length cap), so a path-shape
    refusal reads the same way here.
    """
    message = str(exc)
    if "invalid session id" in message:
        code = errors.VALIDATION
    elif "too long" in message or "too many segments" in message:
        code = errors.RESOURCE_EXHAUSTED
    else:
        code = errors.PERMISSION_DENIED
    return errors.error_result(code, message)


def start(language: str = "python3", name: str | None = None) -> dict:
    """Create a session: fresh workspace dir; REPL worker for supported langs."""
    name = registry.canonical(language) or "python3"
    if name not in _WORKER_LANGS:
        # workspace-only session (no stateful worker)
        session_id = f"{name}-{uuid.uuid4().hex[:8]}"
        d = _session_dir(session_id)
        executor.make_private_dir(d)
        # Recorded immediately after creation, before any code ever runs with
        # this directory as its cwd — see _SESSION_DIR_IDENTITY.
        with _lock:
            _SESSION_DIR_IDENTITY[session_id] = executor._dir_identity(d)
        return {
            "ok": True, "session_id": session_id, "language": name,
            "stateful": False, "workdir": str(d), "files": _list(d),
        }
    session_id = f"{name}-{uuid.uuid4().hex[:8]}"
    d = _session_dir(session_id)
    executor.make_private_dir(d)
    with _lock:
        _SESSION_DIR_IDENTITY[session_id] = executor._dir_identity(d)
    w, why = _spawn_worker(name, d)
    if w is None:
        return {"ok": False,
                "error": f"failed to start {name} REPL worker: {why or 'unknown cause'}"}
    # the liveness lockfile, written BEFORE this worker is published
    # to `_workers` — a caller (or `cleanup`, in a separate process) must
    # never be able to observe a worker session whose lock has not been
    # written yet. See _write_lock_file's docstring for what this closes.
    _write_lock_file(d)
    with _lock:
        _workers[session_id] = w
        _touch(session_id)
        # A fresh uuid4-derived id will not collide with a previously-expired
        # one in practice, but a hygienic start() should not leave a stale
        # _EXPIRED entry a future id could theoretically inherit.
        _discard_expired_locked(session_id)
    return {
        "ok": True, "session_id": session_id, "language": name,
        "stateful": True, "workdir": str(d), "files": _list(d),
        # Stated at creation as well as on every result: a caller deciding
        # whether to put untrusted code in a session needs this BEFORE it runs
        # any, not only in the output afterwards.
        "confined": w.confined,
        "unenforced": _session_unenforced(w),
    }


def stop(session_id: str, *, keep_snapshots: bool = False) -> dict:
    """Kill the worker (if any) and delete the workspace.

    Deletion is identity-checked (device, inode recorded at creation,
    re-checked here) — session code runs with this directory as its cwd, so
    it can rename another directory into this path before stop() is called.
    `deleted` reports whether removal actually happened rather than assuming
    it did.

    Snapshots (`session_snapshot`) die with their session: `keep_snapshots`
    unset/False (the default) also deletes every `session_snapshot` archive
    this session ever saved, once the workspace is gone. This is the
    simplest lifecycle that has no separate "orphaned snapshot" state to
    reason about later — a snapshot a caller actually wants to keep past its
    origin session's lifetime is one call away (`keep_snapshots=True`), and
    the default matches `session_stop`'s own existing framing: it destroys
    "a session", and a snapshot only ever exists because that session did.
    """
    with _lock:
        w = _workers.pop(session_id, None)
        created = _SESSION_DIR_IDENTITY.pop(session_id, None)
        _LAST_ACTIVITY.pop(session_id, None)
        # The marker file itself is removed for free below, when the whole
        # workspace directory is deleted — nothing left to fall back to on
        # disk, so the in-memory cache entry (if the eviction cap hasn't
        # already dropped it) has nothing left to duplicate either.
        _discard_expired_locked(session_id)
    if w is not None:
        w.close()
        # released here too, not just on the reap path. The whole
        # directory is normally deleted a few lines below (taking the lock
        # file with it for free) — but `_rmtree_checked` can REFUSE
        # (identity mismatch), in which case the directory survives while
        # this server has already forgotten the session in every other way.
        # Without this, a survived-refusal directory would keep a lock
        # naming this still-running server's own pid, making `cleanup`
        # wrongly treat it as live forever.
        _remove_lock_file(session_id)
    try:
        d = _session_dir(session_id)
    except ValueError as exc:
        return _guard_error(exc)
    deleted = executor._rmtree_checked(d, created)
    result = {"ok": True, "session_id": session_id, "deleted": deleted}
    if not keep_snapshots:
        result["snapshots_deleted"] = _delete_all_snapshots(session_id)
    return result


def list_sessions() -> dict:
    out = []
    with _lock:
        for sid, w in _workers.items():
            out.append({"session_id": sid, "language": w.language, "stateful": True,
                        "workdir": str(_session_dir(sid)), "alive": w.alive()})
    for d in SESSION_ROOT.iterdir() if SESSION_ROOT.is_dir() else []:
        # `.codecalc-snapshots` is this module's OWN bookkeeping directory
        # (session_snapshot's archive store — see its own constant's
        # docstring), a sibling of every real session workspace under
        # SESSION_ROOT, not a session itself; without this exclusion it would
        # be reported back as a phantom "session" named ".codecalc-snapshots".
        # A name starting with `_RESTORE_TMP_PREFIX` is the same shape of
        # non-session: a `session_snapshot(action="restore")` in flight (its
        # temp extraction directory, or — for replace=True — the old
        # workspace set aside for the moment between the two swap renames).
        if d.name == _SNAPSHOT_DIRNAME or d.name.startswith(_RESTORE_TMP_PREFIX):
            continue
        try:
            st = d.lstat()
        except OSError:
            continue
        if (
            not stat.S_ISLNK(st.st_mode)
            and stat.S_ISDIR(st.st_mode)
            and not any(s["session_id"] == d.name for s in out)
        ):
            out.append({"session_id": d.name, "language": "?", "stateful": False,
                        "workdir": str(d), "alive": False})
    return {"ok": True, "sessions": out}


#: ── session_snapshot: archive/restore a workspace ───────────────────────

def _utcnow_iso() -> str:
    """RFC 3339 / ISO 8601 UTC, seconds precision, `Z` suffix — a stable,
    sortable string a caller can compare or store without parsing a timezone
    offset."""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _snapshot_session_dir(session_id: str) -> Path:
    """The per-session snapshot directory, jailed under `SNAPSHOT_ROOT` the
    same way `_session_dir` jails a workspace under `SESSION_ROOT` — same
    `_SAFE_NAME` charset (a snapshot's OWN session_id is never caller-chosen
    at creation, but IS caller-supplied on every `action="restore"/"list"/
    "delete"` call, so it gets the identical validation the workspace path
    already applies to it elsewhere).
    """
    if not _SAFE_NAME.match(session_id):
        raise ValueError("invalid session id")
    root = (SESSION_ROOT / _SNAPSHOT_DIRNAME).resolve()
    d = (root / session_id).resolve()
    if not d.is_relative_to(root):
        raise ValueError("session path escapes snapshot root")
    return d


def _snapshot_paths(session_id: str, snapshot_id: str) -> tuple[Path, Path]:
    """(archive path, metadata path) for one snapshot. Raises ValueError for
    a malformed `session_id` (see `_snapshot_session_dir`) or a `snapshot_id`
    that does not match `_SNAPSHOT_ID_RE` — the same "refuse before ever
    building a path" shape `_jail`'s length/segment checks use, except here
    the whole id is checked at once rather than bounded, because a snapshot
    id has exactly one legitimate shape (a `uuid4().hex` this module itself
    generated), not a caller-composed relative path.
    """
    if not _SNAPSHOT_ID_RE.match(snapshot_id):
        raise ValueError("invalid snapshot id")
    d = _snapshot_session_dir(session_id)
    return d / f"{snapshot_id}.tar.gz", d / f"{snapshot_id}.json"


def _session_language(session_id: str) -> str:
    """The language a session was started with, for `snapshot_save` to record
    so `snapshot_restore` knows what kind of session to start.

    A live worker knows its own language directly. A workspace-only session
    (or a worker session whose worker has since died/reaped) has none to ask,
    so this falls back to parsing the SAME scheme `start()` uses to generate
    the id in the first place (`f"{canonical_name}-{uuid4().hex[:8]}"`) — safe
    because no entry in `registry.LANGUAGES` contains a hyphen (checked: 'c++'
    has a plus, not a hyphen) and a uuid4 hex suffix cannot form one of these
    names by coincidence. `registry.canonical` re-validates the guess rather
    than trusting the split blindly, so a session id that does not fit the
    pattern (or names something no longer registered) falls back to the same
    'python3' default `start()` itself uses for an unrecognised language.
    """
    with _lock:
        w = _workers.get(session_id)
    if w is not None:
        return w.language
    prefix = session_id.rsplit("-", 1)[0] if "-" in session_id else session_id
    return registry.canonical(prefix) or "python3"


def snapshot_save(session_id: str, *, label: str | None = None) -> dict:
    """Archive a session's current workspace files into a snapshot stored
    OUTSIDE the jailed workspace (see `_SNAPSHOT_DIRNAME`'s docstring).

    Applies the EXACT artifact rules `session_artifacts`/`_artifact_entries`
    use — `.codecalc-run/` and `.codecalc-spill/` excluded, a symlink never
    followed or archived (it is not `S_ISREG`, so `_workspace_scan` already
    drops it from `entries`) — plus one more this module's read paths do not
    need: a HARDLINK (`st_nlink != 1`) is excluded too, because a hardlink
    inside the workspace can alias a file OUTSIDE it that this OS user can
    otherwise reach (`ln existing-outside-file leaked-in`), and archiving that
    would smuggle its bytes into a snapshot a caller can later restore
    anywhere — the same class of leak a symlink is, one layer of indirection
    over.

    Identity-checked before anything is read: session code shares the
    workspace as its cwd (see `_SESSION_DIR_IDENTITY`'s module-level
    docstring) and can rename an unrelated directory into its place, and
    archiving THAT would read whatever the swap put there rather than this
    session's own files. `created is None` — no identity was ever recorded,
    including for a session this process did not itself `start()` — refuses
    for the same "cannot verify, so do not proceed" reason `_rmtree_checked`
    refuses a delete it cannot verify.
    """
    try:
        d = _session_dir(session_id)
    except ValueError as exc:
        return _guard_error(exc)
    if not d.is_dir():
        return {"ok": False, "error": f"unknown session '{session_id}'"}
    if label is not None and len(label) > _MAX_LABEL_LEN:
        return errors.error_result(
            errors.VALIDATION,
            f"label is {len(label)} chars, over the {_MAX_LABEL_LEN}-char cap",
            remedy=f"shorten the label to {_MAX_LABEL_LEN} characters or fewer")
    _reap_then_note(session_id)  # F4: reap an expired worker, never revive it
    with _lock:
        created = _SESSION_DIR_IDENTITY.get(session_id)
    if created is None or executor._dir_identity(d) != created:
        return errors.error_result(
            errors.PERMISSION_DENIED,
            f"session '{session_id}' workspace identity could not be verified "
            "(swapped since creation, or this server never recorded one for "
            "it) — refusing to snapshot",
            remedy="use a session this server process started")
    entries, _total = _workspace_scan(d)
    to_archive: list[tuple[Path, os.stat_result]] = []
    skipped_hardlinks = 0
    raw_bytes = 0
    for p, st in entries:
        if st.st_nlink != 1:
            skipped_hardlinks += 1
            continue
        to_archive.append((p, st))
        raw_bytes += st.st_size
    max_bytes = _max_snapshot_bytes()
    if raw_bytes > max_bytes:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"snapshot would be at least {raw_bytes} bytes, over the "
            f"{max_bytes}-byte cap ({MAX_SNAPSHOT_BYTES_ENV})",
            remedy=(f"delete files from the session first, or raise "
                    f"{MAX_SNAPSHOT_BYTES_ENV}"),
            raw_bytes=raw_bytes, max_snapshot_bytes=max_bytes)
    # The archive itself is written OUTSIDE the workspace `_disk_quota_
    # refusal` was written to bound, but it still lands on the SAME disk —
    # `write_file` never lets a write proceed without this same check, and a
    # multi-hundred-MB archive is exactly the kind of write that check exists
    # for. `_global_disk_usage()` already walks every directory directly
    # under SESSION_ROOT, `.codecalc-snapshots` included, so a PRIOR
    # snapshot's bytes already count toward the global ceiling here; this
    # call is what makes a NEW one actually gated by it — and by the
    # per-session ceiling and the host-free-space floor, the same three
    # checks in the same order `write_file` gets — rather than the total
    # snapshot cap above being the only thing standing between a save and a
    # full disk.
    language = _session_language(session_id)
    with _disk_lock:
        refusal = _disk_quota_refusal(session_id, raw_bytes)
        if refusal is not None:
            return refusal
        snap_dir = _snapshot_session_dir(session_id)
        existing = sorted(snap_dir.glob("*.json")) if snap_dir.is_dir() else []
        max_count = _max_snapshots_per_session()
        if len(existing) >= max_count:
            return errors.error_result(
                errors.RESOURCE_EXHAUSTED,
                f"session '{session_id}' already has {len(existing)} snapshot(s), "
                f"at the {max_count}-snapshot cap ({MAX_SNAPSHOTS_PER_SESSION_ENV})",
                remedy=("delete an old snapshot first (session_snapshot "
                        f"action=\"delete\"), or raise {MAX_SNAPSHOTS_PER_SESSION_ENV}"),
                snapshot_count=len(existing), max_snapshots=max_count)
        executor.make_private_dir(snap_dir)
        snapshot_id = uuid.uuid4().hex
        tar_path, meta_path = _snapshot_paths(session_id, snapshot_id)
        tmp_path = tar_path.with_suffix(tar_path.suffix + ".tmp")
        try:
            with tarfile.open(tmp_path, "w:gz") as tf:
                for p, _st in to_archive:
                    tf.add(p, arcname=p.relative_to(d).as_posix(), recursive=False)
            tmp_path.replace(tar_path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            return errors.error_result(errors.INTERNAL, f"failed to write snapshot: {exc}")
        actual_bytes = tar_path.stat().st_size
        created_at = _utcnow_iso()
        meta = {
            "snapshot_id": snapshot_id, "session_id": session_id, "label": label,
            "created_at": created_at, "bytes": actual_bytes, "files": len(to_archive),
            "raw_bytes": raw_bytes, "language": language,
        }
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
    result = {"ok": True, "action": "save", "session_id": session_id,
              "snapshot_id": snapshot_id, "bytes": actual_bytes,
              "files": len(to_archive), "created_at": created_at, "label": label}
    if skipped_hardlinks:
        result["skipped_hardlinks"] = skipped_hardlinks
    return result


def snapshot_list(session_id: str) -> dict:
    """Every snapshot saved for `session_id`, oldest first. An unknown or
    never-snapshotted session reports an empty list rather than an error —
    the same "the directory listing is the ground truth" stance
    `list_sessions()` already takes, and there is nothing to refuse here: a
    caller listing a session that happens to have never called
    `action="save"` has made no mistake."""
    try:
        d = _snapshot_session_dir(session_id)
    except ValueError as exc:
        return _guard_error(exc)
    out = []
    if d.is_dir():
        for meta_path in sorted(d.glob("*.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # a sidecar this module did not write cleanly; skip it
            out.append({
                "snapshot_id": meta.get("snapshot_id", meta_path.stem),
                "bytes": meta.get("bytes"),
                "files": meta.get("files"),
                "created_at": meta.get("created_at"),
                "label": meta.get("label"),
            })
    out.sort(key=lambda e: e.get("created_at") or "")
    return {"ok": True, "action": "list", "session_id": session_id, "snapshots": out}


def snapshot_delete(session_id: str, snapshot_id: str) -> dict:
    """Remove one snapshot. Identity-safe by construction, the same
    reasoning `_prune_spill` already applies to its own glob-then-unlink: the
    path is composed ENTIRELY from a validated session id and a validated
    32-hex-char snapshot id (`_snapshot_paths`), never from anything read out
    of the target directory, and each candidate is `lstat`-checked as a
    REGULAR file before it is unlinked — so this can only ever remove the
    two files (`<id>.tar.gz`, `<id>.json`) this module itself would have
    written at that exact path, never a symlink or anything else planted
    there under the real name.
    """
    try:
        tar_path, meta_path = _snapshot_paths(session_id, snapshot_id)
    except ValueError as exc:
        return _guard_error(exc)
    existed = False
    for p in (tar_path, meta_path):
        try:
            st = p.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            existed = True
            p.unlink(missing_ok=True)
    return {"ok": True, "action": "delete", "session_id": session_id,
            "snapshot_id": snapshot_id, "deleted": existed}


def _delete_all_snapshots(session_id: str) -> int:
    """Remove every snapshot `session_id` owns; the count of archives
    actually removed. Called from `stop()` unless `keep_snapshots=True`.

    Unlike the WORKSPACE `stop()` deletes a few lines above this call, the
    snapshot directory carries none of the rename-swap risk `_rmtree_checked`
    exists to guard against: it is never a session's own cwd, so code
    executed inside the session has no ordinary path to it to rename
    anything into (the same-uid residual `_session_unenforced` already
    documents for filesystem confinement is unrelated — it is about reading
    an ARBITRARY path this OS user owns, not about swapping THIS specific
    directory, which nothing but this module and an operator with shell
    access on the host has any reason to touch). A plain existence check and
    `shutil.rmtree` is therefore enough here, best-effort like every other
    background cleanup in this module (the idle-expiry marker, the lock
    file): a failure to remove a snapshot on session teardown must not fail
    the teardown itself.
    """
    try:
        snap_dir = _snapshot_session_dir(session_id)
    except ValueError:
        return 0
    if not snap_dir.is_dir():
        return 0
    count = len(list(snap_dir.glob("*.tar.gz")))
    shutil.rmtree(snap_dir, ignore_errors=True)
    return count


#: Sibling-of-SESSION_ROOT prefix for a restore's temp extraction directory
#: and (during `replace=True`) the old workspace set aside during the
#: atomic swap. Dot-prefixed so `_SAFE_NAME` (no session id may start with
#: `.`) can never resolve a real session id to one of these — the same
#: non-collision guarantee `_SNAPSHOT_DIRNAME` already relies on — and
#: `list_sessions()` excludes anything with this prefix for the identical
#: "not a phantom session" reason it already excludes `_SNAPSHOT_DIRNAME`.
_RESTORE_TMP_PREFIX = ".codecalc-restore-"


def _extraction_byte_budget() -> int:
    """The hard ceiling `_plan_tar_extraction` refuses ANY archive past —
    checked as a RUNNING total while walking members, not only once at the
    end. This is what actually bounds a gzip bomb's decompression cost:
    `tf.next()` only ever decompresses/skips as far as the CURRENT
    member's data when asked for the NEXT header, so aborting the instant
    the running total crosses this line means `_plan_tar_extraction` never
    makes that next call — the (potentially gigabytes-large) decompression
    for whatever comes after simply never happens, because nothing ever
    asks for it. No separate byte-counting stream wrapper is needed for
    the same reason: the expensive work only occurs on demand, one member
    at a time, and this stops the demand.

    `_max_snapshot_bytes()` (plus one member's slack, so a snapshot sitting
    right at the cap when it was saved is never refused restoring itself)
    rather than a new, independently-tunable constant: no archive
    `session_snapshot` itself ever produced can exceed `_max_snapshot_
    bytes()` of raw content — `snapshot_save` refuses to write one that
    would — so a restore SOURCE that does is already established as not
    one of ours, the same "the sidecar is advisory, the archive's own
    structure is authoritative" rule this module applies to `raw_bytes`
    everywhere else.
    """
    return _max_snapshot_bytes() + _max_artifact_bytes()


class _TarPlanError(Exception):
    """Internal control-flow signal from `_plan_tar_extraction`'s member
    loop, carrying the exact `errors.error_result(...)` dict to return. A
    bare `return` cannot escape both the `while True:` member loop and the
    enclosing `with tarfile.open(...) as tf:` in one step as cleanly as
    raising and catching once, outside both.
    """

    def __init__(self, result: dict) -> None:
        super().__init__(result.get("error"))
        self.result = result


def _tar_path_collision(known_paths: dict[str, str], relpath: str, kind: str) -> str | None:
    """None if `relpath` (`kind` "file" or "dir") can coexist with every
    member already registered in `known_paths`; otherwise the refusal
    message. Mutates `known_paths` to register `relpath`, and every
    ancestor directory it implies, on success.

    Two collision shapes are refused, found live by adversarial review
    against a `replace=True` restore that had already wiped the caller's
    workspace before hitting either one mid-extraction:

    - a path used as a plain FILE by one member while another member (or
      a longer path that implies it as an ancestor directory — a file `a`
      followed by a member `a/b`) requires it to be a DIRECTORY, in
      either order;
    - the same path declared as a file twice (`O_EXCL` would refuse the
      second write anyway, but that is a partial-extraction failure this
      function exists to catch BEFORE any write, not after the first one
      already landed). Two DIRECTORY entries for the same path are a
      harmless, common tar quirk and are allowed — `mkdir(exist_ok=True)`
      already treats a repeat the same way.
    """
    parts = relpath.split("/")
    for i in range(1, len(parts)):
        ancestor = "/".join(parts[:i])
        existing = known_paths.get(ancestor)
        if existing == "file":
            return (f"snapshot member {relpath!r} treats {ancestor!r} as a "
                    "directory, but an earlier member declared it a file")
        known_paths[ancestor] = "dir"
    existing = known_paths.get(relpath)
    if existing is not None and not (existing == "dir" and kind == "dir"):
        return (f"snapshot member {relpath!r} collides with an earlier member "
                f"of a different kind ({existing} vs {kind})")
    known_paths[relpath] = kind
    return None


def _plan_tar_extraction(archive_path: Path, *, max_members: int,
                         max_member_bytes: int) -> dict:
    """Walk `archive_path` member-by-member and validate every one, WITHOUT
    extracting anything or resolving against a real destination yet.

    On success: `{"ok": True, "members": [(relpath, is_dir, size), ...],
    "total_bytes": N, "file_count": N}`. `total_bytes`/`file_count` are
    RE-DERIVED from the archive's own structure here — never taken from a
    snapshot's `.json` sidecar, a file this function does not even open.
    Adversarial review reproduced the sidecar being trusted for a quota
    decision live: a hand-placed 20 MB archive with a sidecar lying
    `raw_bytes: 1` sailed through a 1 MB/10 MB quota, because the ONLY
    number `snapshot_restore` used to be checked was that lie. Every
    caller of this function must use `total_bytes`/`file_count` from HERE,
    not from `meta.get(...)`, for any quota or safety decision — the
    sidecar stays useful only for what it always was, a human-facing label
    and a starting-language hint.

    On any refusal: `errors.error_result(...)` — `ok` tells the two shapes
    apart, the same way `_extract_planned_tar`'s `None`-or-dict return
    already does for its own two shapes.

    Uses `tf.next()` in a loop, never `tf.getmembers()`. `getmembers()`
    walks the ENTIRE archive up front — for a compressed stream that means
    decompressing every member's data just to skip past it and find the
    next header, including a member this function is about to refuse for
    being oversized. Reproduced live: a single member honestly declaring a
    multi-GiB size, compressed to a couple of MiB of highly-repetitive
    content, cost several seconds of CPU under `getmembers()` before this
    function ever got a chance to reject it. `tf.next()` returns one
    header at a time with its size already known and NO data read yet;
    checking a member's declared size immediately and refusing WITHOUT
    calling `tf.next()` again is what stops tarfile from ever skipping —
    decompressing — past that member's data at all. The running
    `total_bytes` check below (against `_extraction_byte_budget()`) closes
    the complementary shape: many individually-small members whose SUM is
    still a bomb. Aborting the instant the running total crosses the
    budget means every member after that point is never asked for either,
    for the identical reason — the cost is bounded by the budget plus one
    member's slack, not by the archive's real (undecompressed) size.

    Collisions are refused here too, before extraction ever begins — see
    `_tar_path_collision`'s own docstring for the two shapes and why
    catching them here, rather than partway through a write pass, is what
    makes "a refusal leaves nothing on disk" true for a caller whose
    `replace=True` restore has already committed to using this snapshot.
    """
    budget = _extraction_byte_budget()
    members: list[tuple[str, bool, int]] = []
    known_paths: dict[str, str] = {}
    total_bytes = 0
    member_count = 0
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            while True:
                try:
                    member = tf.next()
                except (tarfile.TarError, OSError, EOFError) as exc:
                    raise _TarPlanError(errors.error_result(
                        errors.VALIDATION, f"corrupt snapshot archive: {exc}")) from exc
                if member is None:
                    break
                name = member.name
                if not name or name in (".", "./"):
                    continue  # the bare root entry some tar writers emit
                member_count += 1
                if member_count > max_members:
                    raise _TarPlanError(errors.error_result(
                        errors.RESOURCE_EXHAUSTED,
                        f"snapshot has more than {max_members} member(s), over "
                        f"the cap ({MAX_ARTIFACT_COUNT_ENV})",
                        remedy=f"raise {MAX_ARTIFACT_COUNT_ENV}",
                        max_members=max_members))
                if "\x00" in name or "\\" in name:
                    raise _TarPlanError(errors.error_result(
                        errors.PERMISSION_DENIED,
                        f"snapshot member name is malformed: {name!r}", member=name))
                if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                    raise _TarPlanError(errors.error_result(
                        errors.PERMISSION_DENIED,
                        f"snapshot member has an absolute path: {name!r}", member=name))
                parts = name.split("/")
                if any(part in ("", ".", "..") for part in parts):
                    raise _TarPlanError(errors.error_result(
                        errors.PERMISSION_DENIED,
                        f"snapshot member path traverses out of the workspace: {name!r}",
                        member=name))
                if member.issym() or member.islnk():
                    raise _TarPlanError(errors.error_result(
                        errors.PERMISSION_DENIED,
                        f"snapshot member {name!r} is a symlink/hardlink — refused",
                        member=name))
                is_dir = member.isdir()
                if not is_dir and not member.isreg():
                    raise _TarPlanError(errors.error_result(
                        errors.PERMISSION_DENIED,
                        f"snapshot member {name!r} is not a regular file or "
                        "directory (device/FIFO/socket) — refused", member=name))
                relpath = "/".join(parts)
                member_bytes = 0
                if not is_dir:
                    if member.size > max_member_bytes:
                        raise _TarPlanError(errors.error_result(
                            errors.RESOURCE_EXHAUSTED,
                            f"snapshot member {name!r} is {member.size} bytes, "
                            f"over the {max_member_bytes}-byte per-file cap "
                            f"({MAX_ARTIFACT_BYTES_ENV})",
                            remedy=f"raise {MAX_ARTIFACT_BYTES_ENV}",
                            member=name, member_bytes=member.size,
                            max_member_bytes=max_member_bytes))
                    member_bytes = member.size
                    total_bytes += member_bytes
                    if total_bytes > budget:
                        raise _TarPlanError(errors.error_result(
                            errors.RESOURCE_EXHAUSTED,
                            f"snapshot content exceeds the {budget}-byte "
                            "decompression budget — refusing to read further",
                            remedy=f"raise {MAX_SNAPSHOT_BYTES_ENV}",
                            budget_bytes=budget))
                collision = _tar_path_collision(
                    known_paths, relpath, "dir" if is_dir else "file")
                if collision is not None:
                    raise _TarPlanError(errors.error_result(
                        errors.PERMISSION_DENIED, collision, member=name))
                members.append((relpath, is_dir, member_bytes))
    except _TarPlanError as exc:
        return exc.result
    except (tarfile.TarError, OSError, EOFError) as exc:
        return errors.error_result(errors.VALIDATION, f"corrupt snapshot archive: {exc}")
    file_count = sum(1 for _, is_dir, _ in members if not is_dir)
    return {"ok": True, "members": members, "total_bytes": total_bytes,
           "file_count": file_count}


def _extract_planned_tar(archive_path: Path, members: list[tuple[str, bool, int]],
                         dest: Path) -> dict | None:
    """Write an ALREADY-VALIDATED `_plan_tar_extraction` plan into `dest`.
    `dest` must be a directory this call creates fresh and nothing else has
    ever written to — every member is written with `O_EXCL`, so this can
    never overwrite, or follow, an existing path.

    `None` on success; an `errors.error_result(...)` dict otherwise — never
    raises. Re-walks `archive_path` from the start (planning already
    consumed the first read of the stream) and cross-checks each member
    against the plan by position/name/kind/size, refusing on any mismatch
    rather than trusting a second read of the same path to agree with the
    first — belt-and-suspenders against the archive changing on disk
    between the two passes, not a scenario this module's own callers can
    trigger (both passes run back to back, on a path only this module
    wrote to), but the tar-parsing library itself offers no guarantee two
    reads of a corrupt or unusual stream produce identical results.

    RESIDUAL, stated rather than implied: `O_NOFOLLOW` on the open() below
    refuses a symlink at the FINAL path component only — the identical,
    accepted parent-component TOCTOU `_write_nofollow`'s and `_jail`'s own
    docstrings already document for every other write in this module (a
    session's own code sharing a PARENT directory as its cwd could, in
    principle, swap a component between this function's `mkdir`/`resolve`
    calls and its `open`). It is narrower here than it is for those two:
    `dest` is a temp directory nothing but this restore call has any
    reason to touch, not a live session workspace shared with executing
    code, so the window has no ordinary attacker on the other side of it.
    """
    dest = dest.resolve()
    index = 0
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            while True:
                try:
                    member = tf.next()
                except (tarfile.TarError, OSError, EOFError) as exc:
                    return errors.error_result(
                        errors.VALIDATION, f"corrupt snapshot archive: {exc}")
                if member is None:
                    break
                name = member.name
                if not name or name in (".", "./"):
                    continue
                if index >= len(members):
                    return errors.error_result(
                        errors.PERMISSION_DENIED,
                        "snapshot archive changed between validation and "
                        "extraction (more members than planned)")
                relpath, is_dir, size = members[index]
                index += 1
                if name != relpath or member.isdir() != is_dir or (
                        not is_dir and member.size != size):
                    return errors.error_result(
                        errors.PERMISSION_DENIED,
                        "snapshot archive changed between validation and "
                        f"extraction at member {relpath!r}")
                target = (dest / relpath).resolve()
                if not target.is_relative_to(dest):
                    return errors.error_result(
                        errors.PERMISSION_DENIED,
                        f"snapshot member resolves outside the new workspace: {relpath!r}",
                        member=relpath)
                if is_dir:
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                fileobj = tf.extractfile(member)
                if fileobj is None:
                    continue
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
                fd = os.open(target, flags, 0o600)
                try:
                    with os.fdopen(fd, "wb") as out:
                        shutil.copyfileobj(fileobj, out, length=1024 * 1024)
                finally:
                    fileobj.close()
    except OSError as exc:
        return errors.error_result(
            errors.PERMISSION_DENIED,
            f"snapshot extraction failed on {exc.filename or '?'}: {exc}")
    if index != len(members):
        return errors.error_result(
            errors.PERMISSION_DENIED,
            "snapshot archive changed between validation and extraction "
            "(fewer members than planned)")
    return None


def _materialize_tar_plan(archive_path: Path, plan: dict, base_dir: Path) -> Path | dict:
    """Extract an already-validated plan into a FRESH temp directory,
    created as a sibling of every real session directory under `base_dir`
    (always `SESSION_ROOT` in practice — `_session_dir(sid).parent` is
    always `SESSION_ROOT`, for a brand-new session and for `replace=True`
    alike). This is the atomicity primitive `snapshot_restore` builds on:
    nothing about a caller's real session directory is touched until AFTER
    this call has already fully succeeded, so a failure here — a hostile
    member the plan somehow missed, a disk error mid-write — leaves the
    caller's existing workspace (if any) completely untouched, and this
    function has already cleaned up its own temp directory before
    returning.

    `Path` (the temp directory, now fully populated and owned by the
    caller) on success; an `errors.error_result(...)` dict otherwise, with
    the temp directory already removed.
    """
    temp_dir = base_dir / f"{_RESTORE_TMP_PREFIX}{uuid.uuid4().hex}"
    executor.make_private_dir(temp_dir, exist_ok=False)
    failure = _extract_planned_tar(archive_path, plan["members"], temp_dir)
    if failure is not None:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return failure
    return temp_dir


def snapshot_restore(session_id: str, snapshot_id: str, *, replace: bool = False) -> dict:
    """Restore a snapshot's files.

    `replace=False` (default): start a brand-new session (same language the
    snapshot was saved from) and extract into ITS workspace. Returns the new
    session's own `start()` shape plus `restored_files`/`bytes`.

    `replace=True`: extract into a temp directory first, THEN wipe and
    recreate `session_id`'s OWN workspace by swapping it in — see
    `_snapshot_restore_replace`'s own docstring for the exact swap order and
    why extraction happens before anything about the existing workspace is
    touched at all. A stateful (python3/node) session's REPL worker is
    killed and a fresh one respawned once the swap lands — restoring FILES
    never restores interpreter state (variables, imports); nothing in this
    module keeps that around once a worker process exits, snapshot or no
    snapshot.

    The snapshot's `.json` sidecar is read for exactly one thing —
    `language`, a convenience default for which kind of session to start —
    and NEVER for a quota or safety decision: `_plan_tar_extraction` below
    re-derives `total_bytes`/`file_count` from the archive's own structure,
    because the sidecar sits beside an archive a caller (the hostile-archive
    tests in test_session_snapshot.py; in principle anything with the same
    filesystem access a session's own executed code has) can place, or
    replace, independently of the archive's real content.
    """
    try:
        tar_path, meta_path = _snapshot_paths(session_id, snapshot_id)
    except ValueError as exc:
        return _guard_error(exc)
    if not tar_path.is_file() or not meta_path.is_file():
        return {"ok": False,
                "error": f"unknown snapshot '{snapshot_id}' for session '{session_id}'"}
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return errors.error_result(errors.INTERNAL, f"snapshot metadata unreadable: {exc}")
    language = registry.canonical(meta.get("language") or "") or "python3"

    plan = _plan_tar_extraction(tar_path, max_members=_max_artifact_count(),
                                max_member_bytes=_max_artifact_bytes())
    if not plan.get("ok"):
        return plan

    if replace:
        return _snapshot_restore_replace(session_id, tar_path, plan, language)
    return _snapshot_restore_new(session_id, tar_path, plan, language)


def _finish_restored_session(session_id: str, d: Path, language: str,
                             plan: dict, *, replaced: bool) -> dict:
    """The shared tail of both restore paths: spawn a worker for a
    stateful language (never before this point — see each caller's own
    docstring for why), then build the result shape. `d` is already the
    session's FINAL, real directory by the time this runs.
    """
    result = {"ok": True, "action": "restore", "session_id": session_id,
              "language": language, "workdir": str(d),
              "restored_files": plan["file_count"], "bytes": plan["total_bytes"]}
    if replaced:
        result["replaced"] = True
    if language in _WORKER_LANGS:
        neww, why = _spawn_worker(language, d)
        if neww is not None:
            _write_lock_file(d)
            with _lock:
                _workers[session_id] = neww
                _touch(session_id)
            result["stateful"] = True
            result["confined"] = neww.confined
            result["unenforced"] = _session_unenforced(neww)
        else:
            result["stateful"] = False
            result["worker_restart_error"] = why or "unknown cause"
    else:
        result["stateful"] = False
    result["files"] = _list(d)
    return result


def _snapshot_restore_new(origin_session_id: str, tar_path: Path, plan: dict,
                          language: str) -> dict:
    """`snapshot_restore(replace=False)`: extract into a temp directory,
    THEN mint a new session id and rename the temp directory into place.
    Nothing named `origin_session_id` is written to at all — it is only
    where the SNAPSHOT lives; the new session gets its own fresh id and
    directory.
    """
    # Checked against a 0-byte baseline for the NEW session rather than
    # `origin_session_id`'s existing workspace (GH #399), under `_disk_lock`
    # across check + materialization + rename commit (GH #400).
    new_id = f"{language}-{uuid.uuid4().hex[:8]}"
    final_dir = SESSION_ROOT / new_id
    with _disk_lock:
        refusal = _disk_quota_refusal(new_id, plan["total_bytes"], total_bytes=0)
        if refusal is not None:
            return refusal
        materialized = _materialize_tar_plan(tar_path, plan, SESSION_ROOT)
        if isinstance(materialized, dict):
            return materialized
        temp_dir = materialized
        try:
            temp_dir.rename(final_dir)
        except OSError as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return errors.error_result(
                errors.INTERNAL, f"could not finalize the restored workspace: {exc}")
    with _lock:
        _SESSION_DIR_IDENTITY[new_id] = executor._dir_identity(final_dir)
    return _finish_restored_session(new_id, final_dir, language, plan, replaced=False)


def _snapshot_restore_replace(session_id: str, tar_path: Path, plan: dict,
                              language: str) -> dict:
    """`snapshot_restore(replace=True)`: extract into a temp directory
    FIRST, and only once that has fully succeeded, swap it in for
    `session_id`'s existing workspace — identity-check, rename the old
    workspace ASIDE, rename the new one IN, then delete the old one. A
    failure at ANY point before the first rename leaves the existing
    workspace (and its worker, if any) completely untouched; a failure
    between the two renames restores the original by renaming it back
    before returning. The worker is killed only once extraction has
    already succeeded (immediately before the first rename) and a
    replacement is spawned only after the second — never while the
    caller's existing workspace was the only copy of its files on disk.

    This ordering is the fix for a live-reproduced defect: the previous
    implementation wiped the workspace with `_rmtree_checked` BEFORE
    extracting, so a hostile or malformed archive caught only partway
    through extraction (a path-type collision on member 40 of 100, say)
    left the session with an empty workspace, no worker, and 39 files on
    disk — contradicting the "leaves nothing on disk" claim the extractor's
    own docstring made at the time.
    """
    try:
        d = _session_dir(session_id)
    except ValueError as exc:
        return _guard_error(exc)
    if not d.is_dir():
        return {"ok": False, "error": f"unknown session '{session_id}'"}
    _reap_then_note(session_id)
    with _lock:
        created = _SESSION_DIR_IDENTITY.get(session_id)
    if created is None or executor._dir_identity(d) != created:
        return errors.error_result(
            errors.PERMISSION_DENIED,
            f"session '{session_id}' workspace identity could not be "
            "verified — refusing to replace it",
            remedy="use a session this server process started")
    with _disk_lock:
        # The existing workspace will be deleted when replaced, so quota checks
        # must evaluate the replacement size (`plan["total_bytes"]`) against the
        # per-session cap and the net delta (`plan["total_bytes"] - current_bytes`)
        # against the global cap (GH #399), under `_disk_lock` across check +
        # swap commit (GH #400).
        current_bytes = _session_dir_size(session_id)
        net_delta = plan["total_bytes"] - current_bytes
        refusal = _disk_quota_refusal(session_id, net_delta, total_bytes=current_bytes)
        if refusal is not None:
            return refusal
        materialized = _materialize_tar_plan(tar_path, plan, SESSION_ROOT)
        if isinstance(materialized, dict):
            return materialized
        temp_dir = materialized
        # Re-checked immediately before the swap, not just at the top of this
        # function: extraction just did real (bounded, but non-zero) work, and
        # this is the LAST point before `d` itself is touched at all — the
        # identity guarantee this whole path exists for is only as strong as
        # the final check before the write it protects.
        with _lock:
            created_now = _SESSION_DIR_IDENTITY.get(session_id)
        if created_now is None or executor._dir_identity(d) != created_now:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return errors.error_result(
                errors.PERMISSION_DENIED,
                f"session '{session_id}' workspace identity changed during "
                "restore — refusing to replace it",
                remedy="use a session this server process started")
        with _lock:
            w = _workers.pop(session_id, None)
            _LAST_ACTIVITY.pop(session_id, None)
            _discard_expired_locked(session_id)
        if w is not None:
            w.close()
            _remove_lock_file(session_id)
        old_aside = d.with_name(f"{_RESTORE_TMP_PREFIX}old-{uuid.uuid4().hex}")
        try:
            d.rename(old_aside)
        except OSError as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return errors.error_result(
                errors.INTERNAL, f"could not set aside the existing workspace: {exc}")
        try:
            temp_dir.rename(d)
        except OSError as exc:
            # The one case where a failure must not leave the caller with
            # NEITHER workspace: put the original back before giving up.
            with contextlib.suppress(OSError):
                old_aside.rename(d)
            shutil.rmtree(temp_dir, ignore_errors=True)
            return errors.error_result(
                errors.INTERNAL, f"could not finalize the restored workspace: {exc}")
        shutil.rmtree(old_aside, ignore_errors=True)
        with _lock:
            _SESSION_DIR_IDENTITY[session_id] = executor._dir_identity(d)
    return _finish_restored_session(session_id, d, language, plan, replaced=True)


#: Per-call ceilings a STATEFUL worker cannot honour, and why.
#:
#: The worker is one long-lived process shared by every call in the session, so
#: a per-call rlimit cannot be applied to it after the fact, and `--no-net`
#: (a seccomp-bpf filter where the Linux kernel supports it, an
#: LD_PRELOAD/dyld symbol shim otherwise — NOT "seccomp on Linux"
#: unconditionally; a Linux kernel that refuses the filter also falls back to
#: the shim) is a decision taken at exec time. These used to be accepted and
#: silently dropped: `no_net=True` with a session_id reached the network, and
#: `max_memory_mb=32` allocated 300 MB. Reported through `unenforced` — the same
#: field the Rust executor already uses to say "asked for, not applied" —
#: instead of being discarded.
_WORKER_CANNOT_ENFORCE = {
    "max_memory_mb": "fixed at worker start; use a workspace session or omit session_id",
    "max_cpu": "cumulative across a long-lived worker; the per-call wall clock applies instead",
    "no_net": "enforcement (seccomp where the Linux kernel supports it, a symbol shim otherwise) is applied at exec; start the session without a worker to use it",
    "max_output_kb": "the worker caps at 64 KiB; a custom cap needs a fresh process",
}

#: The spill mechanism below (see SPILL_CAPTURE_KB) is scoped to
#: this same "needs a fresh process" boundary: a stateful worker's own 64 KiB
#: cap is hardcoded inside its bootstrap protocol script and applied BEFORE
#: the bytes ever cross into this process, so there is nothing here to
#: capture a larger version of without changing that protocol — same reason
#: `max_output_kb` above cannot be honoured for a worker either. A caller
#: whose worker output is oversized gets the same remedy: session_run (or a
#: workspace session) instead of the stateful worker.

#: Guarantees a ONE-SHOT execution carries that a stateful worker does not,
#: keyed by the name `check_parity.py` matches against the executor.
#:
#: These are reported UNCONDITIONALLY, which is the opposite of the rule
#: `executor._unmeasured` follows ("a ceiling is only disclaimed when it was
#: REQUESTED... a field that always says something is a field callers stop
#: reading"). The distinction is who could have known to ask.
#:
#: `max_memory_mb` is a ceiling the caller passes, so naming it unasked is
#: noise. The Rust sandbox is not: it is what `execute_code()` gives you by
#: default, and adding `session_id=` silently takes it away. A caller cannot
#: ask for a guarantee it does not know it just lost, so the only place that
#: fact can appear is in every result that lacks it. #104.
_SESSION_STRUCTURAL_GAPS = {
    "sandbox_backend": (
        "the worker is a plain subprocess, not codecalc-exec: the Rust "
        "executor's ceilings, argv/env handling and its own unenforced "
        "reporting do not apply to this call"),
    "no_net": (
        "enforcement (seccomp where the Linux kernel supports it, a symbol "
        "shim otherwise) is applied at exec and a worker is long-lived, so "
        "this session reaches the network"),
    "process_group_kill": (
        "applied per call on the one-shot path; here the worker's group is "
        "reaped at timeout or session_stop, so a background child outlives "
        "the call that started it"),
    "peak_memory_kb": (
        "not measured for worker calls; the field is null rather than zero"),
}

#: The filesystem half, which is conditional because it is the one gap that
#: CAN close. Landlock confines the worker to its workspace where the kernel
#: supports it (#23 built the module; ABI is checked at spawn).
_NO_FS_CONFINEMENT = (
    "filesystem_confinement: the worker can read any path this user can; "
    "Landlock is unavailable here ({})")


def _session_unenforced(w: Worker | None) -> list[str]:
    """Everything a stateful session does not carry, whether or not asked.

    `w is None` means a workspace-only session, which runs a fresh sandboxed
    process per call and therefore carries all of it — the empty list is a
    real answer, not a missing one.
    """
    if w is None:
        return []
    gaps = dict(_SESSION_STRUCTURAL_GAPS)
    refused = _worker_refused(w.language)
    if refused is not None:
        # Said when the session starts, so that nobody learns it from the first call.
        gaps["no_net"] = f"execute_code in this session is refused: {refused[1]}"
    out = [f"{k}: {v}" for k, v in gaps.items()]
    if not w.confined:
        abi = landlock.abi_version()
        why = "kernel reports Landlock ABI 0" if abi == 0 else f"ABI {abi}"
        out.append(_NO_FS_CONFINEMENT.format(why))
    else:
        # Confined is not unconfined, but it is also not total. Landlock leaves
        # metadata syscalls and (below ABI 10) UDP alone at every version, and
        # saying "confined" without that reads as more than it is.
        out.extend(landlock.unenforced_reasons(scope="session"))
    return out + w.limit_notes


def _worker_refused(language: str) -> tuple[capabilities.CapabilityPolicy, str] | None:
    """The policy that refuses code for a session's worker, and why; or None.

    A worker cannot be kept from the network. Where another way can be blocked,
    that is the one to use. Where nothing can, the worker is no different from any
    other run: it goes on and `unenforced` names `no_net`, unless `strict`.
    """
    policy = capabilities.policy_in_force()
    if policy is None or not capabilities.network_withheld(policy):
        return None
    if executor.network_can_be_blocked():
        return policy, (f"the capability policy withholds the network, and the {language} "
                        "worker of a session cannot be kept from it. Write the code to a file "
                        "of the session and use session_run, or run it without a session")
    if policy.strict:
        return policy, ("strict policy: the network is withheld, and this host cannot keep a "
                        "session's worker from it")
    return None


def execute(session_id: str, code: str, language: str | None = None,
            stdin: str = "", timeout: int = 30, max_memory_mb: int = 0,
            max_output_kb: int = 0, max_cpu: int = 0, no_net: bool = False) -> dict:
    """Run code in a session. Stateful langs go to the REPL worker; the rest
    run as fresh processes in the session workdir.

    Per-call ceilings are passed through to the workspace path, which runs a
    fresh sandboxed process and can honour all of them. A stateful worker
    cannot, so anything it cannot apply comes back in `unenforced` rather than
    being dropped on the floor.
    """
    try:
        d = _session_dir(session_id)
    except ValueError as exc:
        return _guard_error(exc)
    if not d.is_dir():
        return {"ok": False, "error": f"unknown session '{session_id}'"}
    # ONE walk of `d` feeds quota_precheck's own two checks below AND the
    # pre-run snapshot right after it — nothing else touches this directory
    # in between, so there is no reason for either to re-glob it on its own.
    # See `_workspace_scan`'s docstring for the walk count this collapses.
    scan_before = _workspace_scan(d)
    # refused BEFORE anything runs, not just before this module's
    # own writes — executed code can write straight into the workspace
    # (open("x", "w") in a worker, or a fresh process's own output files),
    # which no per-write check below can bound. See `quota_precheck`'s
    # docstring for why re-measuring here (rather than a sticky flag) is what
    # makes "refused until freed" self-healing.
    quota_refusal = quota_precheck(session_id, scan=scan_before)
    if quota_refusal is not None:
        return quota_refusal
    # Taken now, before either branch below runs anything: `quota_postcheck`
    # diffs against this to report `artifacts_created` regardless of which
    # branch actually ran the code.
    before = _artifact_snapshot(d, entries=scan_before[0])
    # Lazy check-on-access: reap this session's worker if it has
    # sat idle past the configured TTL, and learn whether it already had
    # been. ONE call, ONE critical section — see `_get_worker_or_expired`'s
    # docstring for the fix-round-1 CRITICAL this replaced (two separate
    # lock acquisitions let a concurrent reap land in between them).
    w, expired = _get_worker_or_expired(session_id)
    if expired:
        # NOT a fall-through to the workspace-only branch below. Running the
        # call there would be a silent respawn of exactly the state
        # guarantee the caller lost when its worker was reaped.
        ttl = _idle_ttl_seconds()
        window = f"{ttl:g}s" if ttl is not None else "its configured TTL"
        return errors.error_result(
            errors.WORKER_FAILURE,
            f"session '{session_id}' expired after sitting idle past {window}; "
            "call session_stop and start a new one")
    if w is not None:
        if language and registry.canonical(language) != w.language:
            return {"ok": False, "error": f"session is {w.language}, not {language}"}
        refused = _worker_refused(w.language)
        if refused is not None:
            _note_activity(session_id)  # as below: a refused call is a call
            return capabilities.unenforceable_result(*refused, no_net=no_net)
        asked = {"max_memory_mb": max_memory_mb, "max_cpu": max_cpu,
                 "no_net": no_net, "max_output_kb": max_output_kb}
        out = w.run(code, stdin=stdin, timeout=timeout)
        if out.get("verdict") == "TLE":
            # `run` killed the worker, and the state went with it. Said here and
            # not in `run`, which also serves the warm-up of a session that does
            # not exist yet.
            out["error"] = (f"{w.language} worker timed out after {timeout}s; the session has "
                            "ended and its variables and imports are gone. Files in its "
                            "workspace stay until session_stop. Start a new session to go on")
        # Any call is activity, whether the executed code itself succeeded or
        # not — an idle SESSION is one nothing has called into, not one whose
        # last call happened to error. Shared with every other entry point:
        # see `_note_activity`.
        _note_activity(session_id)
        # Two lists, deliberately: what the caller asked for and did not get,
        # and what the caller never asked for because it did not know it was
        # being dropped. `no_net` appears in both vocabularies; dict ordering
        # plus the dedup below keeps the per-call phrasing, which is the more
        # actionable of the two because it names the fix.
        unenforced = [f"{k}: {_WORKER_CANNOT_ENFORCE[k]}" for k, v in asked.items() if v]
        seen = {e.split(":", 1)[0] for e in unenforced}
        unenforced += [e for e in _session_unenforced(w)
                       if e.split(":", 1)[0] not in seen]
        out.setdefault("unenforced", []).extend(unenforced)
        out["backend"] = "session-worker"
        out["confined"] = w.confined
        # point 4: the worker just ran arbitrary code with the
        # workspace as its cwd — measure what it left behind and disclose an
        # over-quota session rather than let it grow silently forever. ONE
        # fresh post-run scan feeds quota_postcheck's size/classify/count
        # checks below — same collapse as `scan_before` above, just taken
        # now instead of before the run, since the run just changed `d`.
        return quota_postcheck(session_id, out, d=d, before=before, scan=_workspace_scan(d))
    # workspace-only session: fresh process in the session dir, fully sandboxed
    lang = registry.canonical(language) if language else "python3"
    if max_output_kb > 0:
        # An EXPLICIT caller ceiling is honoured exactly — see SPILL_CAPTURE_KB.
        result = executor.execute(lang, code, stdin=stdin, timeout=timeout, workdir=str(d),
                                  max_memory_mb=max_memory_mb, max_output_kb=max_output_kb,
                                  max_cpu=max_cpu, no_net=no_net)
        return quota_postcheck(session_id, result, d=d, before=before, scan=_workspace_scan(d))
    result = executor.execute(lang, code, stdin=stdin, timeout=timeout, workdir=str(d),
                              max_memory_mb=max_memory_mb, max_output_kb=SPILL_CAPTURE_KB,
                              max_cpu=max_cpu, no_net=no_net)
    result = spill_if_truncated(session_id, result, 0)
    return quota_postcheck(session_id, result, d=d, before=before, scan=_workspace_scan(d))


def _spill_dir(d: Path) -> Path:
    """The session's spill subdirectory, jailed like every other session path.

    `_jail` FIRST, `mkdir` second, and that order is the whole fix. The first
    version composed the path by hand (`d / _SPILL_DIRNAME`) and never jailed
    it, which was an arbitrary-directory write AND delete in the UNSANDBOXED
    server process:

    - `mkdir(exist_ok=True)` does not follow a symlink at the final component
      — it just swallows the EEXIST the link produces — so a `.codecalc-spill`
      SYMLINK survived it intact and every later operation resolved through it.
    - `O_NOFOLLOW` on the spill FILE guards only the final component. It never
      saw the swapped directory — and a parent component is exactly what
      `_jail`'s resolve() does check.
    - Executed code runs with the workspace as its cwd, so replacing
      `.codecalc-spill` with a symlink to anywhere the server user can reach
      is something a session can simply do.

    Routed through the same `_jail` that already guards write_file,
    list_files and resource_read rather than a bespoke check, so there is one
    definition of "inside this workspace" for every path in this module. A
    refusal raises ValueError, which is what `_jail` raises everywhere else
    and what `guarded_call` already classifies for callers.
    """
    spill = _jail(d, _SPILL_DIRNAME)
    spill.mkdir(exist_ok=True)
    return spill


def _prune_spill(d: Path) -> None:
    """Keep only the _SPILL_RETENTION most recently written spill files.

    Same shape as run_supervisor.RunSupervisor._prune: a bounded count,
    oldest first, used here because no other quota governs this artifact
    class (see SPILL_CAPTURE_KB's docstring).

    Takes the SESSION directory and re-derives the jailed spill path itself
    rather than accepting one a caller already resolved: the delete path is
    held to the same strictness as the write path (this module's rule), so it
    cannot become a standalone arbitrary-unlink primitive if some future
    caller reaches it without jailing first. `glob` is one level deep and
    `unlink` removes a symlink rather than its target, so with the directory
    itself jailed there is nothing left here that can name a file outside the
    workspace.
    """
    spill = _jail(d, _SPILL_DIRNAME)
    entries: list[tuple[float, Path]] = []
    for p in spill.glob("*.bin"):
        try:
            st = p.lstat()
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        entries.append((st.st_mtime, p))
    entries.sort(key=lambda item: item[0], reverse=True)
    for _, stale in entries[_SPILL_RETENTION:]:
        stale.unlink(missing_ok=True)


def _write_spill(session_id: str, d: Path, stream: str, data: bytes) -> str | None:
    """Write one stream's captured bytes into the session workspace.

    Returns the path RELATIVE to the session dir — readable through the same
    `_jail`-guarded routes (resource_read, session_files) as any other
    workspace file. The filename is generated HERE (uuid4), never taken from
    a caller, so the only traversal surface is the DIRECTORY, which
    `_spill_dir` jails. The earlier version of this docstring argued that `d`
    already being the jailed session root left nothing to defend; that was
    wrong, because the component UNDER `d` is one executed code controls.

    returns None, writing nothing, if this write would exceed the
    per-artifact or disk-quota ceilings (`_write_guard`), checked and written
    under `_disk_lock` as one step — see that lock's docstring. A spill is a
    best-effort EXTRA copy of output an execution already captured and
    already returns (truncated) inline; refusing the disk write must not
    turn an execution that already succeeded into a failed one, so the
    caller (`spill_if_truncated`) treats None as "kept the truncated inline
    value, skipped the extra copy on disk", never as an error to propagate.
    """
    with _disk_lock:
        # A spill file is always brand-new (uuid4-named), so its net effect
        # on disk usage always equals its full size — no overwrite case here.
        if _write_guard(session_id, d, len(data), len(data), is_new_file=True) is not None:
            return None
        spill = _spill_dir(d)
        name = f"{uuid.uuid4().hex}-{stream}.bin"
        target = spill / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
        fd = os.open(target, flags, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _prune_spill(d)
        return f"{_SPILL_DIRNAME}/{name}"


def _requested_cap_bytes(max_output_kb: int) -> int:
    """The cap a caller asked for, or the executor's own default."""
    return max_output_kb * 1024 if max_output_kb > 0 else executor.MAX_OUTPUT_BYTES


def spill_if_truncated(session_id: str, result: dict, requested_cap_kb: int) -> dict:
    """Move oversized stdout/stderr from an inline truncation to a workspace
    artifact instead of dropping it.

    Call this AFTER executing at a CAPTURE cap (SPILL_CAPTURE_KB) that is
    `>=` the caller's own requested cap, so `result['stdout']`/`['stderr']`
    may already hold more than the caller asked to see inline. This
    re-applies the caller's cap for the INLINE value — so a caller reading
    `stdout` sees exactly what it always would have, truncated at exactly
    the same length — and, only where that trims something real, writes the
    captured bytes to a session file and references it instead of the
    prefix being all a caller can ever get back.
    """
    d = _session_dir(session_id)
    if not d.is_dir():
        return result
    cap = _requested_cap_bytes(requested_cap_kb)
    spilled = False
    for stream in ("stdout", "stderr"):
        text = result.get(stream)
        if not isinstance(text, str):
            continue
        # Re-encoded rather than compared as a Python string length: the cap
        # (and the executor's own truncation this mirrors) is a BYTE budget,
        # and codecalc's whole pipeline already represents output as text
        # decoded with errors="replace" — this inherits that same fidelity
        # rather than promising a stronger one nothing upstream provides.
        data = text.encode("utf-8", errors="replace")
        if len(data) <= cap:
            continue
        # The capture itself may have hit ITS OWN ceiling, and the re-encoding
        # here may exceed what the resource route will ever serve. Either way
        # the spill is fuller than the inline value but is not proven to be
        # the WHOLE stream, which is what this one flag says.
        capped = len(data) >= SPILL_CAPTURE_KB * 1024
        if len(data) > RESOURCE_MAX_BYTES:
            # A spill nobody can fetch is not a spill. The capture ceiling is
            # SPILL_CAPTURE_KB of RAW stream bytes, but what lands on disk is
            # this errors="replace" RE-ENCODING of an already-decoded str,
            # where one invalid input byte becomes a 3-byte U+FFFD — so a
            # capture well under its own ceiling can still encode to 3x that.
            # `resource_read` refuses anything over RESOURCE_MAX_BYTES
            # OUTRIGHT (None, not a short read), so past this point the URI
            # below would name a file every fetch fails on. Bounding the
            # WRITE by the same constant the READ enforces makes "everything
            # this writes is fully readable back" true by construction,
            # instead of true only for output that happens to be ASCII.
            data = data[:RESOURCE_MAX_BYTES]
            capped = True
        rel = _write_spill(session_id, d, stream, data)
        result[stream] = data[:cap].decode("utf-8", errors="replace") + "\n…[truncated]"
        if rel is None:
            # the disk-quota/artifact-cap gate refused the spill
            # WRITE. The execution already succeeded and already has a real
            # (truncated) inline value above — that stands; this only says
            # the fuller copy could not be kept on disk, and why, so a
            # caller does not have to guess why `..._spill` is absent this
            # time when it was present on an earlier, smaller run.
            result[f"{stream}_spill_refused"] = (
                f"disk-quota ceiling reached; only the truncated inline "
                f"{stream} above is available for this run")
        else:
            result[f"{stream}_spill"] = f"codecalc://session/{session_id}/files/{rel}"
            if capped:
                result[f"{stream}_spill_capped"] = True
        spilled = True
    if spilled:
        result["output_truncated"] = True
    return result


def write_file(session_id: str, path: str, content: str) -> dict:
    try:
        d = _session_dir(session_id)
        if not d.is_dir():
            return {"ok": False, "error": f"unknown session '{session_id}'"}
        _reap_then_note(session_id)  # F4: reap an expired worker, never revive it
        target = _jail(d, path)
    except ValueError as exc:
        # #212: `_jail`/`_session_dir` REFUSE an out-of-workspace or malformed
        # request by raising, same as every other guard in this module — but
        # this is a PUBLIC session function, which returns `{"ok": False,
        # ...}` like the rest of them, never an exception.
        return _guard_error(exc)
    data = content.encode("utf-8", errors="replace")
    # the quota check and the write are ONE critical section under
    # `_disk_lock` — see that lock's docstring for why a race here would
    # otherwise let two concurrent writes both pass the check and together
    # exceed the quota. Never a partial write: refused entirely, or written
    # entirely, nothing in between.
    with _disk_lock:
        is_new = not target.exists()
        # fix round 3: `_session_dir_size` (inside `_disk_quota_refusal`)
        # already counts a PRE-EXISTING `target` at its current size, so
        # checking the FULL new size double-counts it and wrongly refuses a
        # same-size or SHRINKING overwrite near quota. The NET delta — new
        # size minus what is already there — is what actually changes
        # workspace usage. `lstat`, not `stat`: this must never be inflated
        # by following a symlink to an unrelated file's size, the same rule
        # `_iter_regular_files`/`_artifact_entries` apply everywhere else in
        # this module. A missing/unreadable target (races away, or is not a
        # plain file `_write_nofollow` can size this way) falls back to 0 —
        # the existing behaviour for a genuinely new file.
        try:
            existing_size = 0 if is_new else target.lstat().st_size
        except OSError:
            existing_size = 0
        net_bytes = len(data) - existing_size
        refusal = _write_guard(session_id, d, len(data), net_bytes, is_new_file=is_new)
        if refusal is not None:
            return refusal
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _write_nofollow(target, content)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return errors.error_result(
                    errors.PERMISSION_DENIED,
                    f"refusing to follow symlink while writing {path!r}",
                )
            return errors.error_result(
                errors.INTERNAL,
                f"failed to write {path!r}: {exc}",
            )
    # `.as_posix()` for the same protocol-path reason as artifacts(): the
    # returned path is a caller-facing identity that must read back the same
    # on Windows, where `str(relative_to)` would emit backslashes for a nested
    # write while read_file/run_file speak forward slashes.
    return {"ok": True, "path": target.relative_to(d).as_posix()}


def delete_file(session_id: str, path: str) -> dict:
    """Remove one file (or symlink entry) from a session workspace — GH
    #325's in-band recovery path the artifact-COUNT cap lacked: a session
    already over `CODECALC_MAX_ARTIFACT_COUNT` has `execute()`/`run_file()`
    refused by `quota_precheck` before anything runs, `write_file` can only
    create or overwrite content, never unlink it, and the pre-fix refusal's
    own remedy ("delete unneeded files") named an action no tool in the
    package could perform. This is that action.

    Deliberately exempt from BOTH quota gates (`_write_guard`,
    `_artifact_count_refusal`) — neither is even consulted here. A delete
    can only shrink usage, never grow it, so gating it on a cap it can only
    relieve would refuse the one call that fixes the refusal — the same
    `net_bytes <= 0` reasoning `_write_guard`'s own early return already
    applies to a shrinking WRITE (see that function's docstring), just with
    no gate to bypass at all rather than one that lets a non-positive delta
    through.

    Uses `_jail_nofollow`, not `_jail`: `_jail` resolves the whole path,
    final component included, which is right for READING or WRITING (a
    symlink pointing outside the workspace must never be followed to
    disclose or overwrite what it targets, so `_jail` correctly refuses
    that as "escapes") and wrong for DELETING the SAME symlink — the entry
    being removed sits squarely inside the workspace regardless of what it
    points to. `_jail_nofollow` never resolves anything at all (see its own
    docstring); `_unlink_pinned` below is what actually walks the
    filesystem, exactly once, per path component.

    Refuses a runner-internal path (`.codecalc-run/`, `.codecalc-spill/`,
    the session lock file, the idle-expiry marker, an 8.3-shaped root name
    — `_is_runner_internal`/`_reserved_root_name`, the set
    `session_artifacts` already excludes plus the Windows-alias refusals
    fix round 3 added) and a directory: this tool removes one file/symlink
    at a time, the same granularity `write_file` writes at, never a
    recursive `rm -r`.

    #325 fix round 3 (grok verify-security, HIGH): round 2's "pin the
    parent by `(st_dev, st_ino)`" was STILL two separate filesystem walks
    of the same path string (`_jail_nofollow`'s `resolve()`, then this
    function's own `parent.stat()`/`os.open`) — a worker racing an
    INTERMEDIATE component between them made both walks agree on the
    attacker's directory. `_unlink_pinned` replaces both with ONE walk:
    `openat`-style directory-fd hops from the workspace root, one per
    component, `O_NOFOLLOW` on every hop — see that function's own
    docstring for why this needs no identity comparison at all. Falls back
    to a plain lstat+unlink (`_DIR_FD_SUPPORTED` False, i.e. Windows) with
    the same documented parent-component TOCTOU residual `_jail`/
    `_write_nofollow` already accept there.
    """
    try:
        d = _session_dir(session_id)
        if not d.is_dir():
            return {"ok": False, "error": f"unknown session '{session_id}'"}
        _reap_then_note(session_id)  # F4: reap an expired worker, never revive it
        parts = _jail_nofollow(path)
    except ValueError as exc:
        return _guard_error(exc)  # #212, see write_file's comment above
    # The runner-internal/reserved-name check runs on the CALLER'S OWN
    # components, straight from `_jail_nofollow` — no filesystem trust
    # needed, so this always runs before any syscall touches disk. On the
    # `not _DIR_FD_SUPPORTED` fallback (Windows) only, the FINAL component
    # is additionally canonicalized to its long form first (#325 fix round
    # 3, MEDIUM): an 8.3 short name (`CODECA~1`) spells the SAME on-disk
    # file as the reserved long name there, and a bare string compare
    # would miss it. The `dir_fd`-pinned walk below needs no equivalent —
    # see `_final_component_long_name`'s own docstring.
    check_parts = parts
    if not _DIR_FD_SUPPORTED:
        check_parts = [*parts[:-1], _final_component_long_name(d, parts)]
    if _is_runner_internal(tuple(check_parts)):
        return errors.error_result(
            errors.PERMISSION_DENIED,
            f"{path!r} is a runner-internal path and cannot be deleted",
        )
    display_path = "/".join(parts)  # caller-facing identity; matches write_file's as_posix() shape
    # Same critical section shape as write_file's `_disk_lock`, even though
    # no quota is checked here: a delete mutates the same on-disk state a
    # concurrent write_file's usage measurement reads, and "check what is
    # there, then remove it" must be one atomic step for the same reason
    # `_write_guard`'s "measure usage, then write" is — see `_disk_lock`'s
    # own docstring.
    with _disk_lock:
        if _DIR_FD_SUPPORTED:
            st, refusal = _unlink_pinned(d, parts, display_path)
            if refusal is not None:
                return refusal
        else:
            # Windows: no dir_fd-addressed unlink/lstat (`_DIR_FD_SUPPORTED`
            # is False there). Falls back to a plain lstat+unlink, with the
            # SAME accepted parent-component TOCTOU residual `_jail`/
            # `_write_nofollow` already document for every other write path
            # in this module — closing it fully needs a platform-specific
            # primitive (NtOpenFile with FILE_OPEN_REPARSE_POINT) this
            # module does not implement.
            target = d.joinpath(*parts)
            try:
                st = target.lstat()  # never follow — see _jail_nofollow's docstring
            except OSError:
                return errors.error_result(errors.VALIDATION, f"no such file: {path}")
            if stat.S_ISDIR(st.st_mode):
                return errors.error_result(
                    errors.VALIDATION,
                    f"{path!r} is a directory; session_delete_file removes one "
                    "file (or symlink) at a time, not a directory",
                )
            try:
                target.unlink()
            except OSError as exc:
                return errors.error_result(
                    errors.INTERNAL, f"could not delete {path!r}: {exc}")
    return {
        "ok": True,
        "path": display_path,
        "deleted": "symlink" if stat.S_ISLNK(st.st_mode) else "file",
    }


def list_files(session_id: str, path: str = "") -> dict:
    try:
        d = _session_dir(session_id)
        if not d.is_dir():
            return {"ok": False, "error": f"unknown session '{session_id}'"}
        _reap_then_note(session_id)  # F4: reap an expired worker, never revive it
        base = _jail(d, path)
    except ValueError as exc:
        return _guard_error(exc)  # #212, see write_file's comment above
    if not base.is_dir():
        return {"ok": False, "error": f"no such directory: {path}"}
    return {"ok": True, "path": path or ".", "files": _list(base)}


def resource_read(session_id: str, path: str,
                  max_bytes: int = RESOURCE_MAX_BYTES) -> tuple[bytes, str] | None:
    """Serve a session file as an MCP resource: (bytes, mime_type) or None.

    Image files are served as image/png|jpeg|gif|webp so MCP clients render
    them inline; everything else as application/octet-stream.
    """
    try:
        d = _session_dir(session_id)
        _reap_then_note(session_id)  # F4: reap an expired worker, never revive it
        target = _jail(d, path)
    except ValueError:
        return None
    data = _read_nofollow(target, max_bytes)
    if data is None:
        return None
    mime, _ = mimetypes.guess_type(str(target))
    if mime and mime.startswith("image/"):
        return data, mime
    return data, "application/octet-stream"


def artifacts(session_id: str) -> dict:
    """Files created by executed code (anything beyond the runner's own
    `_RUNNER_SCRATCH_DIRNAME` scratch subdirectory and the
    `.codecalc-spill/` directory — see `_artifact_entries`)."""
    try:
        d = _session_dir(session_id)
    except ValueError as exc:
        return _guard_error(exc)  # #212, see write_file's comment
    if not d.is_dir():
        return {"ok": False, "error": f"unknown session '{session_id}'"}
    _reap_then_note(session_id)  # F4: reap an expired worker, never revive it
    # lstat, not is_file()/stat(): those FOLLOW a symlink, and a session can
    # plant one pointing outside the workspace (`ln -s /etc/shadow leak`) to
    # make this listing disclose the target's size or existence — the same
    # class of leak #208 fixed in `_list()` below, and exactly what
    # `session_read_file` already refuses via `_jail`'s
    # resolve()-then-boundary-check. A symlink is excluded rather than
    # reported: this function's contract is "files created inside the
    # workspace", and following a link to describe what may lie outside it is
    # not that. `_artifact_entries` (shared with the artifact-count
    # cap, so the two never define "artifact" differently) applies this rule.
    files = [
        # `.as_posix()`, not `str()`: the workspace path is a protocol-facing
        # identity (it composes the file's `codecalc://session/.../files/<path>`
        # resource URI and is what a caller passes back to read_file/run_file).
        # `str(relative_to)` emits the OS separator, so a nested artifact
        # reported "data\\x" on Windows while write_file/read_file take
        # "data/x" — the same value the fallback matrix asserts. Forward
        # slashes keep the identity identical on ubuntu, macos and windows;
        # pathlib accepts "/" as input on every platform, so the reported path
        # round-trips.
        {"path": p.relative_to(d).as_posix(), "size": st.st_size}
        for p, st in _artifact_entries(d)
    ]
    return {"ok": True, "session_id": session_id, "artifacts": files}


def _list(d: Path) -> list[dict]:
    """The directory listing behind `session_files`.

    #208: `p.is_dir()`/`p.stat()` FOLLOW a symlink, so a session could plant
    one pointing outside the workspace (`ln -s /etc/shadow leak`) and this
    listing would disclose the target's size or existence — leaking
    information about a path `session_read_file` already refuses to touch
    (that refusal comes from `_jail`'s resolve()-then-boundary-check, which
    also follows the symlink, just to REJECT rather than report). `lstat`
    never follows, so a symlink entry is reported as a symlink — never as
    whatever it happens to point at, inside the workspace or out.
    """
    out = []
    for p in sorted(d.iterdir()):
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode):
            out.append({"path": p.name, "type": "symlink"})
        elif stat.S_ISDIR(st.st_mode):
            out.append({"path": p.name + "/", "type": "dir"})
        else:
            out.append({"path": p.name, "type": "file", "size": st.st_size})
    return out


#: O_NOFOLLOW does not exist on Windows, where the value 0 makes the flag a
#: no-op. That is not silently equivalent: see `_write_nofollow`.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

#: Ditto for O_CLOEXEC/O_DIRECTORY — both POSIX-only, both a no-op-as-0 on a
#: platform without them, used by `delete_file`'s `dir_fd` fast path below.
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)

#: True only where the platform supports opening a directory as an fd
#: (`os.O_DIRECTORY`, absent on Windows), addressing `open`/`unlink`/
#: `lstat` relative to that fd (`dir_fd=`, `os.supports_dir_fd` — checked
#: live, never assumed from the OS name, the same reasoning
#: `os.supports_dir_fd` itself exists for), AND refusing a symlink at the
#: component being opened (`os.O_NOFOLLOW`). `_unlink_pinned` (#325 fix
#: round 3, grok verify-security HIGH) needs all four to walk the
#: workspace tree one `openat`-style hop per path component from a pinned
#: root fd, never re-walking a path STRING a racing worker could swap a
#: component of between two separate looks — see `_unlink_pinned`'s own
#: docstring. Where this is False (Windows), `delete_file` falls back to a
#: plain lstat+unlink and documents the same parent-component TOCTOU
#: residual `_jail`/`_write_nofollow` already accept there.
#:
#: #325 fix round 4 (grok verify-security, LOW): `_O_NOFOLLOW != 0` was
#: missing from this list. Every platform this module currently ships on
#: that has `os.O_DIRECTORY`/`dir_fd` support also has `O_NOFOLLOW`, so
#: this was not reachable in practice — but the whole POINT of
#: `_unlink_pinned`'s walk is "a symlink at any hop fails that hop's own
#: open", and that guarantee comes entirely from `O_NOFOLLOW` being a REAL
#: flag in the `os.open(..., _O_NOFOLLOW | ...)` calls below. A
#: hypothetical host with `dir_fd` support but no `O_NOFOLLOW` would have
#: silently made `_O_NOFOLLOW` a no-op `0` (the same degrade-to-0 pattern
#: `_O_NOFOLLOW`'s own definition uses for Windows) and every hop would
#: FOLLOW a symlink instead of refusing it — the exact class of bug this
#: module's several TOCTOU fixes exist to close, reintroduced by a missing
#: guard on the guard. Asserted here, not discovered by a symlink quietly
#: being followed on such a host.
_DIR_FD_SUPPORTED = (
    _O_DIRECTORY != 0
    and _O_NOFOLLOW != 0
    and os.open in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.lstat in os.supports_dir_fd
)


def _unlink_pinned(d: Path, parts: list[str], display_path: str) -> tuple[os.stat_result | None, dict | None]:
    """Delete the file/symlink named by `parts[-1]`, walking from the
    session workspace root ONE `openat`-style directory-fd hop per
    component in `parts[:-1]` — `dir_fd=` of the PREVIOUS hop's fd every
    time, `O_DIRECTORY|O_NOFOLLOW` on every hop — then `lstat`/`unlink`
    the final name relative to the LAST hop's fd. Returns `(final_lstat,
    None)` on success, or `(None, refusal)` with `refusal` an
    `errors.error_result(...)` dict ready to return verbatim.

    #325 fix round 3 (grok verify-security, HIGH): this is the fix for the
    nested-parent variant round 2's `parent.stat()` + `os.open(parent,
    O_NOFOLLOW)` pair missed — see `_jail_nofollow`'s docstring for why
    two separate walks of the same path string can never be made to agree
    safely under a race. There is exactly ONE walk here: each `openat`
    call either lands on the real, in-workspace directory the previous hop
    already proved reachable, or fails outright —
    - a symlink at hop N fails that hop's own `open()` with `ELOOP`
      (`O_NOFOLLOW` governs the LAST component of THAT specific open,
      which is exactly the name being opened at this hop — never an
      earlier or later one, so there is no "intermediate component" left
      for a symlink to hide in);
    - a missing/non-directory component fails with `ENOENT`/`ENOTDIR`;
    - a hop that races AFTER it already succeeded cannot un-happen: the fd
      it returned stays open and stays pinned to whatever directory it
      opened, regardless of what the NAME "a" (say) is renamed to,
      replaced with, or deleted immediately afterward — a `dir_fd` denotes
      the open file description, never the path used to obtain it.

    This is the component-wise portable equivalent of
    `openat2(RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS)` (Linux 5.6+, not used
    directly since this module supports older kernels and non-Linux POSIX)
    and needs NO inode/identity comparison at all — there is nothing to
    compare against an earlier observation, because every check here is
    made against the fd currently in hand, not a path re-resolved a second
    time.

    Every intermediate fd this opens is closed once it is no longer
    needed (the root fd and the final directory fd both close in the
    `finally`); no fd outlives this call.

    #325 fix round 4 (grok verify-security, LOW): the workspace-root open
    itself used to sit OUTSIDE any `try`/`except` here — every per-hop
    open below it is guarded (`ELOOP`/`ENOENT`/`ENOTDIR` all become the
    ordinary "no such file" refusal), but a failure on THIS one (the
    session directory itself gone, or — pathologically — replaced by
    something `O_DIRECTORY|O_NOFOLLOW` refuses) propagated as a raw,
    uncaught `OSError` instead, which no caller of `delete_file` expects
    from a tool result. Guarded the same way every hop after it already
    is, for the same reason.
    """
    try:
        root_fd = os.open(d, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError:
        return None, errors.error_result(
            errors.VALIDATION, f"no such file: {display_path}")
    cur_fd = root_fd
    try:
        for component in parts[:-1]:
            try:
                next_fd = os.open(
                    component, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                    dir_fd=cur_fd)
            except OSError:
                # ELOOP (a symlink at this hop), ENOENT, ENOTDIR — all "no
                # such path inside the workspace", the same refusal a
                # missing FILE gets; none worth distinguishing to the
                # caller, who already treats this as "not found".
                return None, errors.error_result(
                    errors.VALIDATION, f"no such file: {display_path}")
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = next_fd
        name = parts[-1]
        try:
            st = os.lstat(name, dir_fd=cur_fd)  # never follows — see module docstring
        except OSError:
            return None, errors.error_result(
                errors.VALIDATION, f"no such file: {display_path}")
        if stat.S_ISDIR(st.st_mode):
            return None, errors.error_result(
                errors.VALIDATION,
                f"{display_path!r} is a directory; session_delete_file removes "
                "one file (or symlink) at a time, not a directory",
            )
        try:
            os.unlink(name, dir_fd=cur_fd)
        except OSError as exc:
            return None, errors.error_result(
                errors.INTERNAL, f"could not delete {display_path!r}: {exc}")
        return st, None
    finally:
        if cur_fd != root_fd:
            os.close(cur_fd)
        os.close(root_fd)


def _final_component_long_name(d: Path, parts: list[str]) -> str:
    """The literal last element of `parts`, unless the platform can alias
    it to a DIFFERENT on-disk spelling of the SAME entry — Windows 8.3
    short names (`CODECA~1` for `.codecalc-session-lock`) are the case this
    exists for (#325 fix round 3, MEDIUM). `os.path.realpath` resolves a
    short name to its long form via the platform's own
    `_getfinalpathname`/`GetFinalPathNameByHandle` there; on every other
    platform this is a same-string round trip (POSIX has no such
    aliasing), so calling it unconditionally — rather than gating on
    `os.name == "nt"` — costs nothing and needs no platform branch of its
    own.

    Used ONLY on `delete_file`'s `not _DIR_FD_SUPPORTED` fallback path: the
    `dir_fd`-pinned walk (`_unlink_pinned`) needs no equivalent, since a
    short name reaching THAT walk is just another spelling `openat`
    resolves the same as any other, and that walk never trusts a
    caller-supplied final name for anything but the single `lstat`/
    `unlink` call it makes relative to an fd it already proved is the real,
    in-workspace directory.

    A target that does not exist on disk has nothing a short name could
    alias to, so any error here silently falls back to the literal name —
    the `lstat`/`unlink` that follows reports "no such file" either way.
    """
    try:
        real = os.path.realpath(d.joinpath(*parts))
    except OSError:
        return parts[-1]
    return Path(real).name or parts[-1]


def _write_nofollow(target: Path, content: str) -> None:
    """Write `target`, refusing to follow a symlink at the final component.

    `_jail` resolves the path and the caller then opens it, and those are two
    separate syscalls. Code running inside the session shares the workspace as
    its cwd, so it can delete the resolved file and drop a symlink to, say,
    /path/to/home/.ssh/authorized_keys in its place in between — the check
    passes on the real path and the write lands on the attacker's target.
    Reported alongside #104.

    O_NOFOLLOW closes the final component, which is the component `_jail`'s
    resolve() cannot re-verify. Parent components are still a window: a
    session's own executed code shares the workspace as its cwd, and between
    `_jail`'s resolve() and this open() it can plant a symlink in a PARENT
    directory the same way #104 planted one at the final component — swapping
    a directory this write was headed into for one it was not. Closing that
    fully needs openat2(RESOLVE_BENEATH), which is Linux 5.6+ and has no
    portable equivalent; "resolve() already walked it" is not a mitigation,
    only a description of where the race starts.
    Landlock does NOT cover this either: it confines the WORKER (the process
    that runs the session's own code — see `_session_unenforced`), not the
    SERVER process this function runs in, so it has no bearing on the
    server's own open(). This parent-component TOCTOU is an accepted residual
    pending openat2, narrower than it sounds because it requires the
    session's own code to win a race against the server between resolve()
    and open() — not because anything here closes it. On Windows the flag is
    absent entirely and this degrades to an ordinary open, with the same
    residual.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)


def _read_nofollow(target: Path, max_bytes: int) -> bytes | None:
    """Read `target`, or None if it is not a regular file or is over the cap.

    The read counterpart of `_write_nofollow`, and it exists because #107 fixed
    the write path and left this one open — the same TOCTOU, one direction over.
    `_jail` resolves the path and this opens it, and code running in the session
    shares the workspace as its cwd, so it can drop a symlink into the resolved
    path in between. Here that would make the SERVER read a file outside the
    workspace and hand the bytes to the MCP client. The Landlock confinement
    added in #107 does not cover it: that confines the worker, and this read
    happens in the server process. Same accepted parent-component TOCTOU as
    `_write_nofollow` for the same reason — see its docstring.

    Three things this closes, not one:

    - O_NOFOLLOW refuses a symlink at the final component, as on the write side.
    - `fstat` on the OPEN descriptor replaces `target.is_file()`. Checking the
      path and then opening it is two syscalls with the same window between them
      that the check is meant to remove; asking the descriptor is the only form
      that cannot be swapped underneath.
    - The size is read from that same `fstat` and refused BEFORE any content is
      read. The previous code called `read_bytes()` and then compared `len(data)`
      to the cap, so an oversized artifact was fully loaded into memory before
      being rejected. That is the defect `read_capture` had on the Rust side
      (#103) reproduced here in Python, and a session can create the file that
      triggers it.

    O_NONBLOCK so that a FIFO left in the workspace cannot park the server on
    open() waiting for a writer. It has no effect on a regular file, which the
    S_ISREG check has by then established this is.
    """
    flags = os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        # ELOOP (symlink), ENOENT, EACCES, ENXIO — all "not a file this may
        # serve", and none of them worth distinguishing to the caller, which
        # already treats None as "no such resource".
        return None
    # fstat the RAW descriptor, before fdopen. Ordering is load-bearing, not
    # style: `os.open` SUCCEEDS on a directory, and `os.fdopen` on that
    # descriptor then raises IsADirectoryError. With the fstat inside the
    # `with`, that exception escaped `_read_nofollow` entirely — the old
    # `is_file()` check had returned None for a directory — AND leaked the
    # descriptor, because os.open had already succeeded and nothing closed it.
    # Measured: `session_read_file` on a directory raised instead of reporting,
    # and every attempt burned an fd toward RLIMIT_NOFILE.
    #
    # Screening on S_ISREG here rejects directories, device nodes, sockets and
    # FIFOs before fdopen is ever reached, and the try/finally guarantees the
    # descriptor is closed on every path that does not hand it to fdopen.
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as fh:
        # max_bytes + 1, and reject on the extra byte. The fstat above rejects a
        # file that is ALREADY too big without reading it, but a session can
        # append to its own artifact between that fstat and this read — the
        # descriptor is open, and nothing about holding it freezes the size.
        # `fh.read(max_bytes)` would then return the first max_bytes of a file
        # that is now over the cap and report success, so the caller gets a
        # SILENTLY TRUNCATED resource while this function's contract says an
        # over-cap file returns None.
        #
        # One byte past the cap distinguishes "exactly at the limit" from
        # "longer than the limit" without reading the whole thing, which is the
        # same shape as `read_capture`'s `take(cap + 1)` on the Rust side (#103).
        data = fh.read(max_bytes + 1)
        return None if len(data) > max_bytes else data


#: The `surrogateescape` range Python's own codec uses to represent a raw
#: byte that failed to decode as UTF-8 (0x80-0xFF -> U+DC80-U+DCFF) — see
#: `_has_unescaped_surrogate`'s docstring for why this exact range, and
#: nothing wider, is what stays deletable/writable.
_SURROGATEESCAPE_LOW = 0xDC80
_SURROGATEESCAPE_HIGH = 0xDCFF


def _has_unescaped_surrogate(name: str) -> bool:
    """True if `name` contains a UTF-16 surrogate code point (U+D800-
    U+DFFF) that is NOT a `surrogateescape`'d byte (U+DC80-U+DCFF) — i.e. a
    component that cannot exist as a real, real-byte filename and would
    raise (`UnicodeEncodeError`/`ValueError`, from whatever filesystem call
    it eventually reaches) if it were ever handed to one. A direct
    code-point check, not `os.fsencode(name)` raising: the same string must
    be refused identically on every platform, and the ENCODER's behaviour
    on a bare surrogate is platform-dependent in exactly the way this check
    is not (POSIX `surrogateescape` raises past this range, Windows
    `surrogatepass`/`mbcs` does not raise at all — see
    `_refuse_unrepresentable_component`'s docstring for the full history).
    """
    return any(ord(ch) < _SURROGATEESCAPE_LOW or ord(ch) > _SURROGATEESCAPE_HIGH
               for ch in name if 0xD800 <= ord(ch) <= 0xDFFF)


def _refuse_unrepresentable_component(name: str) -> None:
    """Raise `ValueError` if `name` — ONE path component, never a resolved
    path — is a NUL byte or contains an unescaped UTF-16 surrogate (see
    `_has_unescaped_surrogate`). Shared by BOTH jails in this module —
    `_jail` calls this on every component BEFORE `resolve()` runs, and
    `_jail_nofollow` calls it on every component it returns — so
    `write_file`/`list_files`/`resource_read` (via `_jail`) and
    `delete_file` (via `_jail_nofollow`) all refuse the identical
    NUL/surrogate input identically, on every platform, at validation
    time, never by leaning on a platform filesystem call to happen to
    reject it.

    THE-1103, three rounds, each found by a different reviewer/gate:

    Round 1 (this ticket): `delete_file` uses `_jail_nofollow`, which never
    calls `resolve()` at all (by design — see its own docstring), so a NUL
    byte or a lone surrogate reached a REAL filesystem call unrefused
    (`_unlink_pinned`'s `os.lstat`/`os.open`, or `_final_component_long_name`'s
    `os.path.realpath` on the Windows fallback) and raised straight past
    `delete_file`'s own guarded `try`. Assumed at the time that `write_file`/
    `list_files`/`resource_read` (all via `_jail`) were already safe: `_jail`'s
    `(base / path).resolve()` raises `ValueError` for a NUL or an unencodable
    name on POSIX, and every `_jail` caller already wraps that call in
    `except ValueError: return _guard_error(exc)`.

    Round 2 (grok verify-security + an in-pool reviewer, both independently):
    the surrogate check added to `_jail_nofollow` asked `os.fsencode(name)`
    whether it raised — which depends on `sys.getfilesystemencoding()`/
    `getfilesystemencodeerrors()`, NOT the same on every platform. POSIX pins
    `surrogateescape`, so `os.fsencode` raised for a surrogate outside the
    range it itself produces; Windows (PEP 529) uses `surrogatepass` (or
    `mbcs`/`replace`), under which `os.fsencode("foo\\ud800bar")` SUCCEEDS —
    the surrogate would pass `_jail_nofollow` unrefused there. Fixed by
    checking code points directly against the fixed `surrogateescape` range
    (`_has_unescaped_surrogate`), which means the same thing everywhere
    regardless of the platform's own default filesystem encoding.

    Round 3 (CI, windows-latest/py3.14, PR #345): round 1's assumption that
    `_jail`'s own `resolve()` already caught a NUL for free was ALSO
    platform-dependent, and this time the NUL check itself, not the
    surrogate one. `(base / path).resolve()` on POSIX raises `ValueError`
    ("embedded null character in path") for a NUL — but on Windows,
    `ntpath.realpath(..., strict=False)` SWALLOWS that `ValueError` instead
    of propagating it (a documented CPython behaviour, gh-106242), so the
    NUL survives `_jail` unrefused there too, and `write_file`'s
    `_write_nofollow` raised `os.open`'s own `ValueError` straight past
    `write_file`'s guarded `try` — the identical class of escape THE-1103
    closed for `_jail_nofollow`, just on the OTHER jail, caught by CI
    instead of a reviewer this time. Fixed by moving both checks into this
    one shared helper and calling it from both jails BEFORE either one asks
    a platform resolver anything, so the answer no longer depends on what
    that resolver happens to do with a NUL or a surrogate on a given
    platform.
    """
    if "\x00" in name:
        raise ValueError("path escapes session workspace")
    if _has_unescaped_surrogate(name):
        raise ValueError("path escapes session workspace")


def _jail(d: Path, path: str) -> Path:
    """Resolve `path` under the session dir; refuse anything outside it.

    `is_relative_to` compares path COMPONENTS. The previous check was
    `str(p).startswith(str(d))`, and a string prefix is not a path boundary: a
    sibling directory whose name merely extends the session id satisfied it, so
    `../python3-deadbeefEVIL/pwned.txt` resolved out of the workspace and
    `session_write_file` would mkdir it into existence.

    resolve() first, so a symlink planted inside the workspace by executed code
    is followed BEFORE the comparison and cannot be used as a write primitive.

    the length/segment check runs BEFORE that resolve() — see
    `_MAX_JAIL_PATH_LEN`/`_MAX_JAIL_PATH_SEGMENTS`'s comment for why `.resolve()`
    itself is the thing being bounded here, not just an odd input being
    rejected for its own sake. Segments are counted on the raw string (both
    separators, since a caller on this server can hand either one regardless
    of host OS) rather than via `Path(path).parts`, so the cost of refusing
    stays a cheap `str.count()` and never constructs the object this is trying
    to avoid resolving.

    THE-1103 round 3: every raw, `/`-or-`\\`-split component is also checked
    with `_refuse_unrepresentable_component` BEFORE `.resolve()` runs. This
    used to be implicit — `resolve()` itself raises `ValueError` for a NUL
    or an unencodable name on POSIX, and every caller of this function
    already catches that — but CI on windows-latest found that implicit
    guarantee was POSIX-only: `ntpath.realpath(..., strict=False)` swallows
    the `ValueError` a NUL would otherwise raise (gh-106242) rather than
    propagating it, so relying on `resolve()` to reject it was never
    portable. See `_refuse_unrepresentable_component`'s own docstring for
    the full history (three rounds, one per jail, one per reviewer/gate).
    """
    if len(path) > _MAX_JAIL_PATH_LEN:
        raise ValueError(
            f"path too long ({len(path)} chars, max {_MAX_JAIL_PATH_LEN})")
    segments = path.count("/") + path.count("\\") + 1
    if segments > _MAX_JAIL_PATH_SEGMENTS:
        raise ValueError(
            f"path has too many segments ({segments}, max {_MAX_JAIL_PATH_SEGMENTS})")
    for component in re.split(r"[/\\]", path):
        _refuse_unrepresentable_component(component)
    base = d.resolve()
    p = (base / path).resolve()
    if not p.is_relative_to(base):
        raise ValueError("path escapes session workspace")
    return p


def _jail_nofollow(path: str) -> list[str]:
    """String-level validation ONLY — length, segment count, absolute-path
    and `..`-escape refusal, the same checks `_jail` applies — with NO
    filesystem `resolve()` anywhere in this function. Returns `path` split
    into workspace-relative COMPONENTS (`.`/empty segments dropped), never
    a `Path`.

    #325 fix round 3 (grok verify-security, HIGH): round 2 still called
    this to RESOLVE the path (`parent = candidate.parent.resolve()`,
    itself a filesystem walk), then had `delete_file` walk the SAME path a
    SECOND time (`parent.stat()`, then `os.open(parent, O_NOFOLLOW)`) to
    capture and re-check identity. `O_NOFOLLOW` on that second open only
    refuses a symlink at the FINAL component of THAT open — an
    INTERMEDIATE component swapped for a symlink BETWEEN the two walks
    (`a/b/file`, `a` swapped to a symlink after `resolve()` sees the real
    `a/b` but before `parent.stat()`/`os.open` run) makes both walks land
    on the attacker's directory and agree with each other, which is
    exactly the round-2 reviewer sketch demonstrated working against
    559d3d0. Two SEPARATE filesystem walks of a caller-controlled path
    cannot be made to agree safely under a live race — the only fix is to
    never take a second walk at all. This function accordingly resolves
    NOTHING and touches no filesystem; `delete_file` walks the real
    filesystem exactly ONCE, one `openat`-style directory-fd hop per
    component this returns, refusing the instant any hop meets a symlink
    (`O_NOFOLLOW` on THAT hop's own open, so it is checked at the exact
    moment it matters, never compared against an earlier observation a
    race could have invalidated) — see `_unlink_pinned`'s own docstring
    for the walk.

    Absolute-path detection is done on the STRING
    (`PurePath(path).is_absolute()`, plus an explicit Windows drive-letter
    check — POSIX's `PurePath` flavor does not recognise `C:\\foo` as
    absolute, so a caller on this server can hand either path shape
    regardless of host OS, same reasoning `_jail`'s own segment count
    applies), never by joining onto a base and letting `Path`'s own
    division silently let an absolute operand override it. A literal `..`
    component is refused outright for the same "no second interpretation"
    reason: `_unlink_pinned`'s walk never interprets `..`, it only ever
    `openat`s a name handed to it verbatim, so an unrefused `..` would
    silently become a literal (almost certainly nonexistent) filename
    rather than moving up a directory — catching it here is what makes "no
    `..` traversal" a validation-time guarantee instead of an accident of
    the walk not finding a file named `..`. An empty path (nothing left
    after dropping `.`/empty segments — includes `""`, `"."`, `"/"`) is
    refused the same way: there is no root to hand `_unlink_pinned`, and
    deleting the workspace root belongs under the identical refusal every
    other out-of-bounds path gets, not a bespoke message.

    THE-1103: a NUL byte or an unescaped UTF-16 surrogate in a component
    used to reach a real filesystem call unrefused (`_unlink_pinned`'s
    `os.lstat`/`os.open`, or `_final_component_long_name`'s
    `os.path.realpath` on the Windows fallback), raising a bare,
    uncaught `ValueError`/`UnicodeEncodeError` past `delete_file`'s own
    guarded `try` — since this function never resolves anything (that is
    the entire point, see above), nothing upstream of that `try` ever
    checked for either. Refused via `_refuse_unrepresentable_component`,
    the SAME helper `_jail` now calls on every component before its own
    `resolve()` — see that helper's own docstring for the full three-round
    history (this function's fix, the platform-dependent surrogate check
    that replaced it, and the sibling gap on `_jail` CI found afterward).
    Checked here, at the same string-only stage as every other refusal in
    this function.
    """
    if len(path) > _MAX_JAIL_PATH_LEN:
        raise ValueError(
            f"path too long ({len(path)} chars, max {_MAX_JAIL_PATH_LEN})")
    segments = path.count("/") + path.count("\\") + 1
    if segments > _MAX_JAIL_PATH_SEGMENTS:
        raise ValueError(
            f"path has too many segments ({segments}, max {_MAX_JAIL_PATH_SEGMENTS})")
    if PurePath(path).is_absolute() or (len(path) >= 2 and path[1] == ":"):
        raise ValueError("path escapes session workspace")
    parts = [p for p in re.split(r"[/\\]", path) if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError("path escapes session workspace")
    for p in parts:
        _refuse_unrepresentable_component(p)
    return parts


# ── REPL workers ───────────────────────────────────────────────────────────

#: The longest reply the server reads from a worker. A worker cuts stdout and
#: stderr at `executor.MAX_OUTPUT_BYTES` each, and a byte of them takes at most
#: six in JSON, so its own replies stay under 800 KiB.
_MAX_REPLY_BYTES = 1024 * 1024
_CUT_MARK = "\n...[truncated]"


def _cap_reply(out: dict) -> None:
    """Hold a reply to the output cap that the worker's own code applies. The
    reply comes from the process that runs the session's program."""
    for key in ("stdout", "stderr"):
        text = out.get(key, "")
        if len(text) > executor.MAX_OUTPUT_BYTES + len(_CUT_MARK):
            out[key] = text[:executor.MAX_OUTPUT_BYTES] + _CUT_MARK
            out["output_truncated"], out["verdict"] = True, "OLE"


def _readline_timeout(stream, timeout: float) -> str | None:
    """Read one line from a pipe with a wall-clock timeout. None on timeout.
    ValueError for a line longer than `_MAX_REPLY_BYTES`, which is not read on.

    Uses a reader THREAD rather than select(). On Windows `select.select` is
    provided by WinSock and accepts sockets only — handing it a subprocess pipe
    raises, so the previous implementation made every stateful session
    (session_start on python3/node) fail there outright. A blocking readline on
    a daemon thread is the portable primitive: it behaves identically on all
    three platforms and needs no non-blocking pipe support.

    The thread is a daemon and the queue is bounded to one line, so a worker that
    never answers leaks one parked thread rather than blocking interpreter exit.
    """
    import queue
    import threading as _th

    q: queue.Queue = queue.Queue(maxsize=1)

    def _read():
        try:
            line = stream.readline(_MAX_REPLY_BYTES + 1)
        except Exception:
            line = b""
        try:
            q.put_nowait(line)
        except queue.Full:  # pragma: no cover — caller already timed out
            pass

    t = _th.Thread(target=_read, daemon=True)
    t.start()
    try:
        line = q.get(timeout=timeout)
    except queue.Empty:
        return None
    if not line:
        return ""  # EOF: the worker closed its stdout
    if len(line) > _MAX_REPLY_BYTES:
        raise ValueError(f"a reply longer than {_MAX_REPLY_BYTES} bytes")
    return line.decode(errors="replace").rstrip("\r\n")


class Worker:
    """Stateful interpreter: JSON-lines protocol on stdin/stdout. Globals
    persist across run() calls because exec() reuses one dict."""

    def __init__(self, language: str, proc: subprocess.Popen, proto=None):
        self.language = language
        self.proc = proc
        #: Whether Landlock confined this worker to its workspace. Set by
        #: `_spawn_worker` after the process is up; read by `execute` so a
        #: result can say which filesystem guarantee the caller actually got
        #: rather than describing the one the code hoped to apply.
        self.confined = False
        #: Limits that the worker did not get as asked, for `unenforced`.
        self.limit_notes: list[str] = []
        #: Where RESPONSES arrive. Four routes, and on none of them can output
        #: written to fd 1 by a child process land in the protocol stream:
        #:
        #:   node, POSIX      an out-of-band pipe handed over with `pass_fds`
        #:   node, Windows    a `_TailReader` over a file the worker appends to,
        #:                    because there is no `pass_fds` or `preexec_fn`
        #:                    there to place a descriptor
        #:   python3, POSIX   the child's stdout, safe because the worker dups
        #:                    the ORIGINAL fd 1 at startup and points fd 1 at a
        #:                    capture file while executing (`_worker_bootstrap`)
        #:   python3, Windows a `_TailReader` over a file, same as node — the
        #:                    fd-1 dup above is not trusted there: a child can
        #:                    still be handed the OS-level standard HANDLE
        #:                    instead of the redirected CRT descriptor
        #:
        #: The echoed request id is a backstop on all four, not the guarantee
        #: on any of them. It was the only guard on Windows before the
        #: file-backed route existed; it is not any more.
        self._proto = proto if proto is not None else proc.stdout
        self._wlock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closed = False
        self._seq = 0
        self._stderr_log: list[str] = []
        # drain stderr so a full pipe can never deadlock the worker
        self._drain = threading.Thread(target=self._drain_stderr, daemon=True)
        self._drain.start()
        # When the protocol has its own pipe, the worker's stdout carries only
        # whatever executed code wrote to fd 1 directly, and NOTHING reads it.
        # A session that writes enough there would fill the pipe and block the
        # worker forever — the same deadlock the stderr drain exists to prevent.
        if self._proto is not proc.stdout and proc.stdout is not None:
            self._raw = threading.Thread(target=self._drain_stdout, daemon=True)
            self._raw.start()

    def _drain_stderr(self):
        try:
            # In pieces: a line may have no end.
            for line in iter(lambda: self.proc.stderr.readline(8192), b""):
                self._stderr_log.append(line.decode(errors="replace").rstrip())
                if len(self._stderr_log) > 200:
                    self._stderr_log.pop(0)
        except Exception:
            # Pipe closes on worker exit; stop draining stderr silently.
            pass

    def _drain_stdout(self):
        """Discard fd-1 output. It cannot be attributed to a call — it may be
        written by a background process started several calls earlier — so it is
        dropped rather than reported against whichever request is in flight."""
        try:
            while self.proc.stdout.read1(65536):
                pass
        except Exception:
            # Pipe closes on worker exit; stop draining stdout silently.
            pass

    def stderr_tail(self, n: int = 5) -> str:
        return "\n".join(self._stderr_log[-n:])

    def alive(self) -> bool:
        if not executor.has_exited(self.proc, 0):
            return True
        # Seen dead: end what it left running, then collect it, in that order
        # (see `executor.has_exited`). `close()` does both by itself.
        with self._close_lock:
            if not self._closed and self.proc.returncode is None:
                executor._reap_group(self.proc)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=3)
        return False

    def run(self, code: str, stdin: str = "", timeout: int = 30) -> dict:
        if not self.alive():
            return {"ok": False, "error": f"{self.language} worker died",
                    "verdict": "RTE"}
        with self._wlock:
            self._seq += 1
            req_id = self._seq
            req = json.dumps({"id": req_id, "code": code, "stdin": stdin,
                              "timeout_ms": int(max(1, timeout) * 1000)})
            try:
                self.proc.stdin.write((req + "\n").encode())
                self.proc.stdin.flush()
                line = _readline_timeout(self._proto, timeout)
                if line is None:
                    # worker hung — kill it; the session is unusable
                    self.close()
                    return {"ok": False, "error": f"{self.language} worker timed out",
                            "verdict": "TLE"}
                if line == "":
                    self.close()  # it ended, or can never answer again
                    return {"ok": False, "error": "worker closed", "verdict": "RTE"}
                out = json.loads(line)
                if not isinstance(out, dict):
                    raise ValueError("the reply is not an object")
                if not all(isinstance(out.get(key, ""), str) for key in ("stdout", "stderr")):
                    raise ValueError("the reply's output is not text")
            except (OSError, ValueError, RecursionError) as exc:
                # OSError, not just BrokenPipeError. Writing to a worker that has
                # already exited raises EPIPE on POSIX and EINVAL on Windows, and
                # EINVAL is a plain OSError — so on Windows this escaped run()
                # entirely and reached the MCP caller as an unhandled exception
                # instead of the structured {"ok": false} every other failure
                # path returns. Found the first time these tests ran there.
                # KILL the worker. Returning an error while leaving the stream
                # desynced was far worse than the corruption itself: the real
                # reply stayed queued, so every later call returned the PREVIOUS
                # call's result with ok=True. Measured — a call asking for
                # `marker-4` came back with the output of the call before it.
                # A dead session is honest; an off-by-one session is not.
                self.close()
                return {"ok": False, "verdict": "RTE",
                        "error": f"worker protocol error, session terminated: {exc}"}
            # The worker echoes the id it answered. Without this, ANY future
            # desync silently returns a well-formed answer to a different
            # question, which no caller can detect.
            if out.get("id") != req_id:
                self.close()
                return {"ok": False, "verdict": "RTE",
                        "error": (f"worker replied to request {out.get('id')!r} while "
                                  f"{req_id!r} was outstanding; session terminated "
                                  f"rather than return another call's result")}
            out.pop("id", None)
        _cap_reply(out)
        out.setdefault("session", True)
        return out

    def close(self):
        """Stop the worker and everything it started, then release its fds.

        Three things this did not do, all found in review after the fix above
        was already written:

        * It signalled only the worker. The worker is spawned with
          `start_new_session=True`, so anything it forked lives in ITS process
          group and simply carried on — the same one-hop mistake the native
          executor had, where killing the parent reaped the direct child and
          left the grandchild running against no clock at all.
        * After falling through to `kill()` it never reaped, leaving a zombie.
        * It closed no descriptors, so every dead session held on to its pipes
          until the server exited.

        Idempotent: `stop()` calls it, the timeout path calls it, and a protocol
        error calls it, so it must tolerate being called on an already-dead
        worker.
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            executor._kill_group(self.proc)
            # That returns as soon as the worker has ended. What it started may
            # still be there, for example because it ignores SIGTERM. On Windows
            # it has ended the whole tree already.
            if not executor.IS_WINDOWS:
                executor._reap_group(self.proc)
        except Exception:
            with contextlib.suppress(Exception):
                self.proc.kill()
        with contextlib.suppress(Exception):
            self.proc.wait(timeout=3)
        # Close the streams AFTER the process is gone: closing the read end of
        # a pipe a live worker is writing to would hand it SIGPIPE instead of a
        # clean exit. A thread for each, so that one cannot hold up the others,
        # and not waited for beyond 2 seconds: a stream that a reader thread is
        # still using closes when that read ends.
        def _close_stream(stream) -> None:
            with contextlib.suppress(Exception):
                stream.close()

        closers = []
        for stream in (self._proto, self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is None:
                continue
            closer = threading.Thread(target=_close_stream, args=(stream,), daemon=True)
            # No thread to be had: the stream closes once nothing refers to it.
            with contextlib.suppress(RuntimeError):
                closer.start()
                closers.append(closer)
        deadline = time.monotonic() + 2
        for closer in closers:
            closer.join(timeout=max(0.0, deadline - time.monotonic()))


#: Test seam: force the file-backed protocol channel on a platform that would
#: otherwise use a pipe (node) or a dup'd fd 1 (python3). The Windows path is
#: otherwise unreachable from CI on Linux or macOS, and an unexercised
#: fallback is one that works until it is needed. Read by `_spawn_worker` for
#: BOTH worker languages.
_FORCE_FILE_PROTOCOL = False


class _TailReader:
    """`readline()` over a file another process appends to.

    A plain file object returns b"" at EOF rather than waiting, so it cannot
    stand in for a pipe — `_readline_timeout` expects a blocking readline. This
    polls, and gives up when the worker is gone so a dead worker leaves a
    thread that exits rather than one that spins.
    """

    def __init__(self, path: Path, proc: subprocess.Popen):
        self._path = path
        self._proc = proc
        self._offset = 0
        self._buf = b""

    def readline(self, size: int = -1) -> bytes:
        """A line, or its first `size` bytes, as `BufferedReader.readline`."""
        import time as _time

        while True:
            # Asked before the read: what it wrote last is then in the file.
            gone = executor.has_exited(self._proc, 0)
            try:
                with self._path.open("rb") as fh:
                    fh.seek(self._offset)
                    chunk = fh.read(max(0, size - len(self._buf)) if size >= 0 else -1)
            except OSError:
                chunk = b""
            if chunk:
                self._offset += len(chunk)
                self._buf += chunk
            if b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                return line + b"\n"
            if 0 <= size <= len(self._buf):
                line, self._buf = self._buf, b""
                return line
            if gone and not chunk:
                return b""          # worker exited and wrote nothing more
            _time.sleep(0.005)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._path.unlink()


def _proto_pipe() -> tuple[int, int] | None:
    """A pipe the child inherits for protocol responses, or None if impossible.

    The child is told the descriptor NUMBER through the environment rather than
    having it dup2'd to a fixed 3. subprocess calls preexec_fn BEFORE closing
    inherited descriptors, so a dup2 there is undone a moment later —
    verified: fd 3 came back EBADF in the child. `pass_fds` keeps the original
    number open and inheritable, which is the supported way to do this.

    Windows has neither preexec_fn nor pass_fds, so no descriptor can be handed
    over and this returns None. That is NOT a fallback to stdout: the caller
    gives the worker a file to append to instead (`CODECALC_PROTO_PATH`, read
    back through `_TailReader`), which keeps fd 1 out of the protocol by a
    different route. `_FORCE_FILE_PROTOCOL` takes that same path on POSIX so the
    suite exercises it where Windows is not available to.
    """
    if os.name == "nt" or _FORCE_FILE_PROTOCOL:
        return None
    return os.pipe()


def _confinement_paths(workdir: Path, proto_file: Path | None) -> tuple[list[str], list[str]]:
    """(read_only, read_write) for a worker confined to its session workspace.

    Read-only covers what an interpreter needs in order to START: its own
    prefix, the loader and shared libraries, and the character devices that
    everything opens. It is deliberately a superset across layouts — a path
    that does not exist is skipped by `landlock.restrict_self` rather than
    being fatal, because refusing to confine at all because /opt is absent
    would be the worst outcome.

    The interpreter prefix is resolved from the RUNTIME path, not from
    `sys.prefix`. The server's own interpreter and the `python3` a worker
    execs are frequently not the same install (here: a mise-managed 3.14.6
    under /data), and granting the server's prefix would confine the worker
    out of its own stdlib.

    Read-write is the workspace and nothing else. That is why TMPDIR is
    repointed into the workspace instead of /tmp being granted: /tmp holds
    every other session's scratch files, and a confinement that leaves them
    readable has not confined the thing worth confining.
    """
    ro = [
        str(Path(__file__).resolve().parent),   # the bootstrap the worker execs
        "/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/opt",
        # platform.libc_ver() and os.cpu_count() read these; denying /proc
        # makes an interpreter fail in ways that name libc rather than the
        # sandbox, which is a diagnostic dead end.
        "/proc",
        "/dev/null", "/dev/zero", "/dev/urandom", "/dev/random",
    ]
    for exe in ("python3", "node"):
        found = registry.which(exe)
        if not found:
            continue
        unresolved = Path(found)
        real = unresolved.resolve()
        ro.append(str(real))
        # <prefix>/bin/python3 -> <prefix>. The stdlib, shared objects and (for
        # node) lib/node_modules all hang off it.
        if real.parent.name in ("bin", "Scripts"):
            ro.append(str(real.parent.parent))
        # The UNRESOLVED prefix as well, when it differs. A venv's python3 is a
        # symlink into a base interpreter, and resolving it grants only the
        # base — but sys.executable stays the venv path, and CPython's
        # site.venv() reads <venv>/pyvenv.cfg BESIDE it during interpreter
        # startup (plus <venv>/lib for site-packages). With only the resolved
        # prefix granted, Landlock denies that read and the worker dies before
        # the bootstrap runs a single line. `uvx codecalc` and any MCP client
        # spawning the console script from a venv resolve python3 exactly this
        # way, so this is the COMMON deployment, not an edge case. Measured:
        # the worker exited 1 with `PermissionError: ... .venv/pyvenv.cfg`
        # while session_start reported ok=True (see _spawn_worker's warm-up).
        if unresolved != real and unresolved.parent.name in ("bin", "Scripts"):
            ro.append(str(unresolved.parent.parent))
    rw = [str(workdir)]
    if proto_file is not None:
        # The protocol file lives in the system temp dir, so it is granted as a
        # FILE. landlock.restrict_self narrows the mask for a non-directory;
        # passing the directory mask for a file returns EINVAL and takes the
        # whole ruleset down, leaving the worker unconfined.
        rw.append(str(proto_file))
    return ro, rw


def _worker_preexec(workdir: Path, proto_file: Path | None, base):
    """preexec_fn applying `base` (`executor.session_worker_limits()`) and then
    Landlock, or None where neither runs.

    Order matters only in that both must happen before exec; Landlock is
    applied last because it is irreversible and a failed setrlimit should not
    leave a confined-but-unlimited child.

    Failure to confine is FATAL here. `restrict_self` raising propagates out of
    preexec_fn, `Popen` raises in the parent, and `_spawn_worker` reports it —
    which is the whole point of the module: a worker that silently starts
    unconfined is the outcome this exists to remove. The caller still learns
    that confinement is unavailable rather than broken, because
    `landlock.available()` is checked before the spawn, not inside the child.
    """
    if not landlock.available():
        return base
    ro, rw = _confinement_paths(workdir, proto_file)

    def _apply() -> None:
        if base is not None:
            base()
        landlock.restrict_self(read_write=rw, read_only=ro)

    return _apply


def _worker_env(workdir: Path) -> dict:
    """Worker environment with TMPDIR inside the workspace.

    `TMPDIR`/`TEMP`/`TMP` are already on the executor's env allowlist on both
    the Rust and Python sides, so this needs no parity change; `packages.py`
    already does the same thing for installs. Without it, confined session code
    calling `tempfile.mkstemp()` gets EACCES, because /tmp is not granted.
    """
    env = executor._env()
    tmp = workdir / _TMP_DIRNAME
    with contextlib.suppress(OSError):
        tmp.mkdir(parents=True, exist_ok=True)
    for key in ("TMPDIR", "TEMP", "TMP"):
        env[key] = str(tmp)
    return env


def _spawn_worker(language: str, workdir: Path) -> tuple[Worker | None, str | None]:
    bootstrap = Path(__file__).resolve().with_name("_worker_bootstrap.py")
    # Only node needs an out-of-band pipe. The python worker keeps a private dup
    # of the original fd 1 taken before anything is redirected, which gives it
    # the same guarantee without an extra descriptor — except on Windows (or
    # forced), where the file-backed route below stands in for it, for the same
    # reason node needs one there: a subprocess can still write through the
    # process's inherited OS stdout HANDLE rather than the redirected CRT
    # descriptor the dup trick relies on.
    pipe = _proto_pipe() if language != "python3" else None
    proto = None
    proto_file: Path | None = None
    try:
        # Before the protocol file is made: without a program there is no worker.
        exe = registry.program(language, registry.which)
        limits = executor.session_worker_limits()
        if language == "python3":
            env = _worker_env(workdir)
            if os.name == "nt" or _FORCE_FILE_PROTOCOL:
                # Same file-backed arrangement node uses on Windows (see the
                # `else` branch below): a path executed code cannot reach by
                # writing to fd 1, because on Windows the dup'd-fd-1 protocol
                # _worker_bootstrap.py otherwise relies on is not trustworthy.
                fd, name = tempfile.mkstemp(prefix="codecalc-proto-", suffix=".jsonl")
                os.close(fd)
                proto_file = Path(name)
                env["CODECALC_PROTO_PATH"] = str(proto_file)
            proc = subprocess.Popen(
                [exe, "-u", str(bootstrap)],
                cwd=str(workdir),
                env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                umask=executor.program_umask,
                preexec_fn=_worker_preexec(workdir, proto_file, limits),
            )
            if proto_file is not None:
                proto = _TailReader(proto_file, proc)
        else:  # node
            env = _worker_env(workdir)
            if pipe is not None:
                read_fd, write_fd = pipe
                env["CODECALC_PROTO_FD"] = str(write_fd)
                extra = {"pass_fds": (write_fd,)}
            else:
                # No pass_fds and no preexec_fn here (Windows), so the protocol
                # cannot be handed over as a descriptor. A file the worker
                # appends to is the portable equivalent: executed code writing
                # to fd 1 cannot reach it, which is the property that matters —
                # previously the protocol shared fd 1 and any child spawned with
                # inherited stdio corrupted it.
                fd, name = tempfile.mkstemp(prefix="codecalc-proto-", suffix=".jsonl")
                os.close(fd)
                proto_file = Path(name)
                env["CODECALC_PROTO_PATH"] = str(proto_file)
                extra = {}
            # Computed after the branch, because the ruleset has to grant the
            # protocol FILE when that is the channel — and which channel it is
            # is only settled above.
            pre = _worker_preexec(workdir, proto_file, limits)
            if pre is not None:
                extra["preexec_fn"] = pre
            proc = subprocess.Popen(
                [exe, "-e", _WORKER_BOOTSTRAP_NODE],
                cwd=str(workdir),
                env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                umask=executor.program_umask,
                **extra,
            )
            if pipe is not None:
                os.close(write_fd)
                proto = os.fdopen(read_fd, "rb")
                pipe = None          # ownership transferred to `proto`
            elif proto_file is not None:
                proto = _TailReader(proto_file, proc)
        w = Worker(language, proc, proto=proto)
        w.confined = landlock.available()
        if limits is not None:
            w.limit_notes = limits.unenforced()
        # warm up: verify the worker answers before returning. Both failure
        # paths go through w.close(), which reaps the process group and closes
        # the protocol pipe — `proc.kill()` alone left the read end open on
        # every failed start, and nothing else was going to close it.
        try:
            r = w.run("", timeout=10)
        except Exception as exc:
            w.close()
            return None, f"worker did not answer the warm-up call: {exc}"
        if not r.get("ok"):
            # ANY failed warm-up is fatal, not just one that carries `stderr`.
            # The old condition was `not ok AND r.get("stderr")` — but a worker
            # that dies BEFORE answering returns {"ok": False, "error":
            # "worker closed"} with no stderr key at all, so the gate passed
            # exactly the workers that were already dead, and session_start
            # reported ok=True for a session whose every later call would fail
            # with "worker died". A gate keyed on the wrong field is the shape
            # this repo keeps finding; this one was in the function whose job
            # is to be the gate. The worker's stderr tail is carried because it
            # holds the actual traceback (the venv/Landlock case prints a
            # PermissionError there that no other surface reports).
            detail = (r.get("stderr") or r.get("error") or "no detail")[:200]
            tail = w.stderr_tail(5)
            w.close()
            reason = f"worker failed on warm-up: {detail}"
            if tail:
                reason += f" | worker stderr: {tail[:400]}"
            return None, reason
        return w, None
    except Exception as exc:
        # The reason is returned rather than swallowed. A confinement allow-list
        # that is wrong makes `landlock_add_rule` fail inside preexec_fn, which
        # surfaces here as a spawn failure — and "failed to start python3 REPL
        # worker" with no cause is the diagnostic dead end this repo keeps
        # closing elsewhere (#62, #66, #80). Name what actually went wrong.
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        if proto_file is not None and proto is None:
            # Made for a worker that did not start, so nothing else removes it.
            with contextlib.suppress(OSError):
                proto_file.unlink()
        # If the pipe was created but never handed to a Worker, neither end has
        # an owner: leaking a read end here would eventually exhaust NOFILE.
        if pipe is not None:
            for fd in pipe:
                with contextlib.suppress(OSError):
                    os.close(fd)


_WORKER_BOOTSTRAP_NODE = r'''
const readline = require('readline');
const vm = require('vm');
const fs = require('fs');

// The protocol channel: an inherited pipe whose NUMBER the parent passes in the
// environment. Responses used to go to fd 1 via console.log, which any child
// spawned with stdio:'inherit' writes to as well. The number is not fixed at 3
// on purpose — subprocess runs preexec_fn before closing inherited descriptors,
// so a dup2 to a fixed number there is undone a moment later. When the parent
// cannot pass one at all (Windows), PROTO_FD is 1 and the echoed request id is
// what keeps a corrupted stream from being answered with a stale result.
const PROTO_FD = Number(process.env.CODECALC_PROTO_FD || 1);
// A path wins over a descriptor: it is used where the parent could not hand
// over an fd at all (Windows has neither pass_fds nor preexec_fn), and it is
// the only arrangement executed code cannot reach by writing to fd 1.
const PROTO_PATH = process.env.CODECALC_PROTO_PATH || '';
// The Buffer form with an EXPLICIT null position. `fs.writeSync(fd, string)`
// throws EINVAL on a pipe, because the string overload supplies a file position
// and a pipe is not seekable — verified, it killed the worker on the first
// response. The loop is because a pipe write can be partial.
function respond(obj) {
  const buf = Buffer.from(JSON.stringify(obj) + '\n', 'utf8');
  if (PROTO_PATH) { fs.appendFileSync(PROTO_PATH, buf); return; }
  let off = 0;
  while (off < buf.length) {
    off += fs.writeSync(PROTO_FD, buf, off, buf.length - off, null);
  }
}
const rl = readline.createInterface({ input: process.stdin });

// Persistent context: top-level let/const/var and globals survive across
// calls (runInNewContext would throw them away each time). Output is
// captured into a holder object reset before every call.
const holder = { stdout: '', stderr: '' };
const sb = {
  console: {
    log:   (...a) => { holder.stdout += a.map(String).join(' ') + '\n'; },
    info:  (...a) => { holder.stdout += a.map(String).join(' ') + '\n'; },
    warn:  (...a) => { holder.stderr += a.map(String).join(' ') + '\n'; },
    error: (...a) => { holder.stderr += a.map(String).join(' ') + '\n'; },
  },
  process: { stdout: { write: (s) => { holder.stdout += String(s); return true; } },
             stderr: { write: (s) => { holder.stderr += String(s); return true; } } },
  require, setTimeout, clearTimeout, setInterval, clearInterval,
};
sb.globalThis = sb;
const context = vm.createContext(sb);

// Same cap as the Rust executor and the python worker. A stateful session is
// not exempt from the output limit just because it keeps state.
const MAX_OUTPUT_BYTES = 64 * 1024;
function cap(s) {
  // `write` stops before a character that does not fit whole, however long `s` is.
  const buf = Buffer.alloc(MAX_OUTPUT_BYTES);
  const kept = buf.toString('utf8', 0, buf.write(s));
  return kept.length === s.length ? [s, false] : [kept + '\n...[truncated]', true];
}

// The text of what a program threw. Reading `stack` and making a text of it can
// run code of the program, so this has a time limit, which also ends such code.
const ERROR_TEXT_MS = 200;
const limited = vm.createContext({ run: null });
function textOf(thrown) {
  let text;
  limited.run = () => { text = String((thrown && thrown.stack) || thrown); };
  // Without `displayErrors`: Node reads `stack` of what `run` throws, after the time limit.
  try { vm.runInContext('run()', limited, { timeout: ERROR_TEXT_MS, displayErrors: false }); } catch { text = undefined; }
  limited.run = null;
  return text === undefined ? 'an error that cannot be shown as text' : text;
}

rl.on('line', (line) => {
  line = line.trim();
  if (!line) return;
  let req;
  try { req = JSON.parse(line); } catch { return; }
  holder.stdout = '';
  holder.stderr = '';
  let ok = true, err = '';
  try {
    // The caller's deadline, not a hardcoded 30s. `timeout: 30000` ignored the
    // timeout argument entirely, so a session call asking for 5s could burn 30
    // and one asking for 120s was cut off at 30.
    vm.runInContext(req.code, context, { timeout: Math.max(1, (req.timeout_ms | 0) || 30000) });
  } catch (e) {
    ok = false;
    if (!holder.stderr) err = textOf(e);
  }
  const [out, outTrunc] = cap(holder.stdout);
  const [errOut, errTrunc] = cap(holder.stderr || err);
  // `id` is echoed so the reader can tell an answer to THIS request from a
  // stale one left in the pipe by an earlier corruption. Without it a desynced
  // stream returns a well-formed answer to a different question and no caller
  // can detect it.
  respond({
    id: req.id, ok, stdout: out, stderr: errOut,
    exit_code: ok ? 0 : 1,
    output_truncated: outTrunc || errTrunc,
    verdict: (outTrunc || errTrunc) ? 'OLE' : (ok ? 'OK' : 'RTE'),
  });
});
'''
