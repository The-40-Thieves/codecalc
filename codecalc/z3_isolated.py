"""A z3 stand-in that keeps one solver call away from every other.

WHY. z3py builds every term and solver in ONE process-global `z3.Context`
unless told otherwise, and a context is meant for one thread at a time. Tool
calls already run in a process each (see `solver_process`); a context of its own
keeps a call independent of that too, for code that runs several in one process.

THE RULE FOR CALLERS. Make one `IsolatedZ3` per call and build everything
that call needs through it. Never mix its objects with objects of another
context (another instance's, or z3's global one): z3 rejects the combination.
Never hand an instance, or anything built from one, to another thread.

Only the constructors that would otherwise fall back to the global context are
rebound here. Operators and functions such as `z3.And`, `z3.If` or `z3.Length`
take their context from their arguments, so they are forwarded unchanged --
pass them at least one z3 term, not only Python values, or they fall back to
the global context too. Any other name raises: add it to `_NEEDS_CTX` if it
builds something from plain values, to `_FORWARDED` if it cannot.
"""

from __future__ import annotations

import functools
from typing import Any

_NEEDS_CTX = frozenset({"Int", "Bool", "String", "IntVal", "BoolVal", "StringVal",
                        "Solver", "Optimize"})
#: Operators on existing terms, predicates and constants: no context to choose.
_FORWARDED = frozenset({"Not", "And", "Or", "If", "AtMost", "Length", "sat", "unsat", "is_true",
                        "is_int_value", "is_string_value", "get_version_string"})


class IsolatedZ3:
    """The z3 module, with its constructors bound to a private `ctx`."""

    def __init__(self, z3: Any) -> None:
        self._z3 = z3
        self.ctx = z3.Context()

    def __getattr__(self, name: str) -> Any:
        if name in _NEEDS_CTX:
            return functools.partial(getattr(self._z3, name), ctx=self.ctx)
        if name in _FORWARDED:
            return getattr(self._z3, name)
        raise AttributeError(f"IsolatedZ3 does not know z3.{name}: forwarding it could use "
                             f"z3's global context. Add it in codecalc/z3_isolated.py.")
