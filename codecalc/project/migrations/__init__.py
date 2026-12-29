"""Changes to the project record, in order.

A migration is one file, `mNNNN_what_it_does.py`, that defines `SQL`. Files are
found by name, so adding one touches no shared list. Its id is the file name
without the `m`: `0001_project_record`.

RULES
  - A migration that has been merged is never edited. Write another.
  - Numbers are handed out ahead of time so that two branches cannot take the
    same one; a gap is fine, and a lower number may arrive later. The record
    remembers ids, not a highest number.
  - Statements only: no BEGIN or COMMIT, nothing that refuses to run in a
    transaction (CREATE INDEX CONCURRENTLY), no password.
  - An older codecalc stops when it meets an id it does not know. So a change
    that older versions could live with still makes every machine update.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from functools import cache


@cache
def all_migrations() -> dict[str, str]:
    """id -> SQL, in the order they run."""
    found: dict[str, str] = {}
    numbers: dict[str, str] = {}
    for name in sorted(m.name for m in pkgutil.iter_modules(__path__)):
        match = re.fullmatch(r"m(\d{4})_[a-z0-9_]+", name)
        if not match:
            raise RuntimeError(f"{name} is not named like a migration")
        if match[1] in numbers:
            raise RuntimeError(f"{name} and {numbers[match[1]]} have the same number")
        numbers[match[1]] = name
        found[name[1:]] = importlib.import_module(f"{__name__}.{name}").SQL
    return found
