"""Who else an access list on macOS lets in, beside what the mode says.

`chmod +a` gives a file or folder a list of entries that allow or forbid one
account or group something. The mode does not show it, and a new file takes
over the entries of its folder that are meant for that.

Can be imported on every system; only the calls need macOS.
"""

from __future__ import annotations

import ctypes
import errno
import os
from functools import cache
from typing import Any

_EXTENDED = 0x100               # ACL_TYPE_EXTENDED, the only kind there is
_FIRST, _NEXT = 0, -1
_DENY = 2                       # ACL_EXTENDED_DENY
#: Reading data, attributes and the list itself, looking a name up, and
#: SYNCHRONIZE: what does not change a folder.
_READING = 1 << 1 | 1 << 3 | 1 << 7 | 1 << 9 | 1 << 11 | 1 << 20


@cache
def _api() -> Any:
    lib = ctypes.CDLL(None, use_errno=True)
    p, number = ctypes.c_void_p, ctypes.c_int
    to = ctypes.POINTER
    for name, result, *args in (
            ("acl_get_fd_np", p, number, number), ("acl_get_entry", number, p, number, to(p)),
            ("acl_get_tag_type", number, p, to(number)), ("acl_get_qualifier", p, p),
            ("acl_get_permset_mask_np", number, p, to(ctypes.c_uint64)), ("acl_free", number, p),
            ("mbr_uid_to_uuid", number, ctypes.c_uint32, ctypes.c_char_p)):
        call = getattr(lib, name)
        call.restype, call.argtypes = result, args
    return lib


def _failed() -> OSError:
    number = ctypes.get_errno()
    return OSError(number, os.strerror(number))


def lets_others(fd: int, *, change: bool = False) -> bool:
    """Does the list of this open file or folder allow somebody else anything?
    With `change`, only what is more than reading. OSError if nobody can tell."""
    api = _api()
    ctypes.set_errno(0)
    held = api.acl_get_fd_np(fd, _EXTENDED)
    if not held:
        if ctypes.get_errno() == errno.ENOENT:      # it has none
            return False
        raise _failed()
    try:
        me = ctypes.create_string_buffer(16)
        if api.mbr_uid_to_uuid(os.geteuid(), me):
            raise OSError(errno.EINVAL, "this user has no identity")
        entry, which = ctypes.c_void_p(), _FIRST
        while api.acl_get_entry(held, which, ctypes.byref(entry)) == 0:
            which = _NEXT
            if _allows(api, entry, me.raw, _READING if change else 0):
                return True
        if ctypes.get_errno() != errno.EINVAL:      # what it says after the last one
            raise _failed()
        return False
    finally:
        api.acl_free(held)


def _allows(api: Any, entry: ctypes.c_void_p, me: bytes, harmless: int) -> bool:
    """Everything but "deny" counts as "allow"."""
    tag, rights = ctypes.c_int(), ctypes.c_uint64()
    if api.acl_get_tag_type(entry, ctypes.byref(tag)) or api.acl_get_permset_mask_np(entry, ctypes.byref(rights)):
        raise _failed()
    if tag.value == _DENY or not rights.value & ~harmless:
        return False
    whose = api.acl_get_qualifier(entry)
    if not whose:
        raise _failed()
    try:
        return ctypes.string_at(whose, 16) != me
    finally:
        api.acl_free(whose)
