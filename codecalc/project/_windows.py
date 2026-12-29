"""Files that only this user can use, on Windows, where modes say nothing.

A file or folder made here belongs to the user, has one entry in its access
list, for that user, and inherits none. `problem` reads the list back from the
disk, because one that keeps no rights (FAT, some network shares) takes the
request without an error.

Can be imported on every system; only the calls need Windows.
"""

from __future__ import annotations

import ctypes
import os
import stat
from functools import cache
from pathlib import Path
from typing import Any

_FILE_OBJECT = 1
_OWNER, _DACL = 1, 4
_PROTECTED = 0x1000
_ALLOW, _DENY = 0, 1
#: Windows itself, administrators, and "whoever owns it". A file that a person
#: made in the own profile gives these rights, and they could take them anyway.
_ALWAYS_THERE = {"S-1-5-18", "S-1-5-32-544", "S-1-3-4"}


class _Attributes(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("descriptor", ctypes.c_void_p), ("inherit", ctypes.c_int)]


@cache
def _api() -> tuple[Any, Any]:
    p, u32, text = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p
    to = ctypes.POINTER
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    for where, name, result, *args in (
            (kernel, "GetCurrentProcess", p), (kernel, "CloseHandle", ctypes.c_int, p), (kernel, "LocalFree", p, p),
            (kernel, "CreateFileW", p, text, u32, u32, p, u32, u32, p),
            (kernel, "CreateDirectoryW", ctypes.c_int, text, p),
            (security, "OpenProcessToken", ctypes.c_int, p, u32, to(p)),
            (security, "GetTokenInformation", ctypes.c_int, p, ctypes.c_int, p, u32, to(u32)),
            (security, "ConvertSidToStringSidW", ctypes.c_int, p, to(p)),
            (security, "ConvertStringSecurityDescriptorToSecurityDescriptorW", ctypes.c_int, text, u32, to(p), p),
            (security, "GetSecurityInfo", u32, p, ctypes.c_int, u32, to(p), p, to(p), p, to(p)),
            (security, "GetNamedSecurityInfoW", u32, text, ctypes.c_int, u32, to(p), p, to(p), p, to(p)),
            (security, "GetSecurityDescriptorControl", ctypes.c_int, p, to(ctypes.c_uint16), to(u32)),
            (security, "GetAce", ctypes.c_int, p, u32, to(p))):
        function = getattr(where, name)
        function.restype, function.argtypes = result, args
    return kernel, security


def _need(worked: object) -> None:
    if not worked:
        raise ctypes.WinError(ctypes.get_last_error())


def _sid_text(sid: int | None) -> str:
    kernel, security = _api()
    text = ctypes.c_void_p()
    _need(security.ConvertSidToStringSidW(sid, ctypes.byref(text)))
    try:
        return ctypes.wstring_at(text.value)
    finally:
        kernel.LocalFree(text)


@cache
def _user() -> str:
    """This user's SID."""
    kernel, security = _api()
    token, size = ctypes.c_void_p(), ctypes.c_uint32()
    _need(security.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)))
    try:
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        found = ctypes.create_string_buffer(size.value)
        _need(security.GetTokenInformation(token, 1, found, size, ctypes.byref(size)))
        return _sid_text(ctypes.c_void_p.from_buffer(found).value)
    finally:
        kernel.CloseHandle(token)


def _made(rights: str, make: Any) -> Any:
    """`make(attributes)` with a list that holds this one entry."""
    kernel, security = _api()
    descriptor = ctypes.c_void_p()
    _need(security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"O:{_user()}D:P(A;{rights};FA;;;{_user()})", 1, ctypes.byref(descriptor), None))
    try:
        return make(ctypes.byref(_Attributes(ctypes.sizeof(_Attributes), descriptor, 0)))
    finally:
        kernel.LocalFree(descriptor)


def create(path: Path) -> int:
    """A new, empty file, open for writing. FileExistsError if there is one."""
    import msvcrt

    kernel, _ = _api()
    # Write, and read its access list; shared with nobody; only if it is new.
    handle = _made("", lambda attributes: kernel.CreateFileW(str(path), 0x40000000 | 0x20000, 0, attributes, 1, 0x80, None))
    if handle is None or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def make_folder(path: Path) -> None:
    kernel, _ = _api()
    _need(_made("OICI", lambda attributes: kernel.CreateDirectoryW(str(path), attributes)))


def is_link(path: Path) -> bool:
    """A symbolic link, a junction, or anything else that leads elsewhere."""
    return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def problem(what: int | Path, *, strict: bool) -> str | None:
    """Why somebody else could use this open file, or this folder; None if nobody
    can. `strict` is for what was made here; without it, what Windows puts on
    every file in a user's profile is fine."""
    kernel, security = _api()
    owner, entries, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    if isinstance(what, int):
        import msvcrt

        ask, name = security.GetSecurityInfo, msvcrt.get_osfhandle(what)
    else:
        ask, name = security.GetNamedSecurityInfoW, str(what)
    failed = ask(name, _FILE_OBJECT, _OWNER | _DACL, ctypes.byref(owner), None, ctypes.byref(entries), None,
                 ctypes.byref(descriptor))
    if failed:
        raise ctypes.WinError(failed)
    try:
        allowed = {_user()} if strict else {_user(), *_ALWAYS_THERE}
        if not owner.value or _sid_text(owner.value) not in allowed:
            return "belongs to another user"
        if not entries.value:
            return "is open to everybody, or is on a disk that keeps no rights"
        control, revision = ctypes.c_uint16(), ctypes.c_uint32()
        _need(security.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)))
        if strict and not control.value & _PROTECTED:
            return "takes over the rights of the folder it is in"
        # ACL: revision, padding, size, then the number of entries.
        for index in range(ctypes.c_uint16.from_address(entries.value + 4).value):
            entry = ctypes.c_void_p()
            _need(security.GetAce(entries, index, ctypes.byref(entry)))
            kind = ctypes.c_uint8.from_address(entry.value).value
            if kind == _DENY:
                continue
            # Type, flags, size and the rights come before the SID.
            if kind != _ALLOW or _sid_text(entry.value + 8) not in allowed:
                return "is open to other users. Take their rights away (Properties, Security)"
        return None
    finally:
        kernel.LocalFree(descriptor)
