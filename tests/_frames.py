"""Looks for a text in everything a traceback keeps alive.

A crash reporter, a debugger or a verbose log shows the local variables of every
frame, so an error is only safe to pass on if the key is in none of them.
"""

from __future__ import annotations

_DEEP = 6


def in_frames(exc: BaseException | None, needle: str, own_file: str) -> list[str]:
    """Where `needle` is in the frames of `exc` and of what it was raised from,
    but for the frames of `own_file`, the test that made the key up."""
    found: list[str] = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        tb = exc.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            if code.co_filename != own_file:
                for name, value in list(tb.tb_frame.f_locals.items()):
                    found += [f"{code.co_name}: {name}{path}" for path in _paths(value, needle, _DEEP, set())]
            tb = tb.tb_next
        exc = exc.__cause__ or exc.__context__
    return found


def _paths(value: object, needle: str, depth: int, seen: set[int]) -> list[str]:
    if isinstance(value, str):
        return [""] if needle in value else []
    if isinstance(value, (bytes, bytearray)):
        return [""] if needle.encode() in value else []
    if depth == 0 or id(value) in seen:
        return []
    seen.add(id(value))
    if isinstance(value, dict):
        items = [(f"[{k!r:.40}]", v) for k, v in value.items()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = [(f"[{i}]", v) for i, v in enumerate(value)]
    else:
        # A Secret has slots and no __dict__, so it is not opened: holding one
        # is how a key is meant to be held.
        items = [(f".{k}", v) for k, v in getattr(value, "__dict__", {}).items()]
    return [path + rest for path, v in items for rest in _paths(v, needle, depth - 1, seen)]
