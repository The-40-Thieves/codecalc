"""The operating system's limits for one child process, on Linux and macOS.

Each limit is set by itself: one that cannot be set does not cost the others. A
value above the hard limit this process already has is lowered to that. Both are
reported, a lowered one in the words of the native executor
(executor/src/platform/unix.rs).
"""

from __future__ import annotations

import mmap
import os
import sys

if os.name != "nt":
    import resource

#: macOS accepts RLIMIT_AS and does not apply it, so it is not set there.
MEMORY_NOT_ENFORCED_ON_MACOS = "memory_limit_not_enforced_on_macos"

#: name: (RLIMIT_ constant, what a result calls it). The native executor does not
#: report a lowered count of open files either: it is only stricter.
_KINDS = {
    "cpu_seconds": ("CPU", "cpu_limit"),
    "memory_bytes": ("AS", "memory_limit"),
    "file_bytes": ("FSIZE", "file_size_limit"),
    "open_files": ("NOFILE", "open_file_limit"),
    "processes": ("NPROC", "process_limit"),
    "core_bytes": ("CORE", "core_dump_limit"),
}


class ChildLimits:
    """Made in the parent, called in the child between fork and exec (a
    `preexec_fn`) or right after fork, and asked by the parent afterwards."""

    def __init__(self, *, keep_owner_rights: bool = False, **wanted: int) -> None:
        """`keep_owner_rights` takes out of the child's umask what it takes from the owner."""
        self._keep_owner_rights = keep_owner_rights
        self._limits: list[tuple[int, int, str]] = []
        self._lowered: list[str] = []
        self._skipped: list[str] = []
        for name, value in wanted.items():
            constant, label = _KINDS[name]
            if name == "memory_bytes" and sys.platform == "darwin":
                self._skipped.append(MEMORY_NOT_ENFORCED_ON_MACOS)
                continue
            kind = getattr(resource, "RLIMIT_" + constant)
            hard = resource.getrlimit(kind)[1]
            if hard != resource.RLIM_INFINITY and hard < value:
                value = hard
                if name != "open_files":
                    self._lowered.append(label)
            self._limits.append((kind, value, label))
        # Shared with the child, which has no other way to say what failed: it
        # may be about to become another program, or be killed.
        self._failed = mmap.mmap(-1, len(_KINDS))

    def __call__(self) -> None:
        if self._keep_owner_rights:
            os.umask(os.umask(0o077) & ~0o700)
        for i, (kind, value, _) in enumerate(self._limits):
            try:
                resource.setrlimit(kind, (value, value))
            except (ValueError, OSError, OverflowError):
                self._failed[i] = 1

    def unenforced(self) -> list[str]:
        """What to put in a result's `unenforced`. Empty where all were set."""
        failed = [label for i, (_, _, label) in enumerate(self._limits) if self._failed[i]]
        return ([f"{label}_not_set" for label in failed]
                + [f"{label}_clamped_to_hard_rlimit" for label in self._lowered if label not in failed]
                + self._skipped)
