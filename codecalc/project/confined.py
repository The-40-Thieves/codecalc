"""Run one program at a time so that no process or file of it is left, for owner
commands.

THE PROCESSES. The process that holds the full key starts no program
(keys._start_nothing). So `start` forks a RUNNER before the key is asked for,
and the two talk through two pipes: a program goes one way, what it printed
comes back. The runner never has the key, an expected answer or a second program.
For each program it forks a child that closes itself in and then calls
executor.execute.

WHAT IS CLOSED for a program, and refused if this system cannot do it:
  - processes: a PID namespace. A program sees and signals only its own, and when
    the first process of the namespace ends, the kernel ends all of them. The
    runner starts the next program only when none is left;
  - files: a mount namespace, in which everything is read-only. The one folder
    that a program writes in is its home and its temporary folder too, is in
    memory, and is gone with the namespace. What it is given is in no file system
    on a disk. A computer with swap can still move memory there: only the system's
    administrator could keep this folder out of it (tmpfs's `noswap`);
    Landlock says what it may read;
  - shared memory, message queues and semaphores: an IPC namespace, so that it has
    none that others made or will use;
  - the network: the native executor's `no_net`;
  - the system calls in _DENIED, by a seccomp filter: more ways to keep something
    for later, to reach another process, or to undo one of the above.
`start` tries each of these for real, once, and then each language. There is no
weaker way beside it.

If any of it fails later on, the runner stops and so does the command. An answer
from a program is never trusted, only compared.

WHAT THIS DOES NOT COVER, see docs/project-keys.md:
  - another program of the same user that runs at the same time and wants to look;
  - a program that codecalc runs later on the same computer. It may still find
    traces of what this one read.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import itertools
import json
import os
import platform
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import weakref
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

from codecalc import doctor, executor, function_check, landlock, registry
from codecalc import errors as codes

from .errors import ProjectError

#: Each with the commands it needs, for finding their folders.
LANGUAGES = {
    "python3": ("python3",),
    "node": ("node",),
    "go": ("go",),
    "rust": ("rustc", "cc", "ld"),
    "elixir": ("elixir", "erl"),
}

#: Landlock covers cutting a file short from here on.
_MIN_LANDLOCK = 3
#: What the runner may take longer than the program's own limit.
_GRACE_S = 60
#: For ending what a program left.
_END_S = 15
#: Of the folder in memory that a program writes in.
_FOLDER_OPTIONS = "size=512m,nr_inodes=200000,mode=700"
_MAX_REPLY = 32 * 1024 * 1024
_MAX_REQUEST = 64 * 1024 * 1024


class CannotConfine(ProjectError):
    """This system lacks something that has to hold, or it stopped holding."""

    code = codes.RUNTIME_UNAVAILABLE


# ---- system calls that a program does not get -------------------------------

#: name: number on (x86_64, aarch64); None where there is none. All of these leave
#: something behind that is not in the program's folder, or reach another process.
_DENIED: dict[str, tuple[int | None, int | None]] = {
    # `socketpair` is below. Its ends are connected to each other for good, and the
    # other calls would only be for a socket that is not.
    "socket": (41, 198), "connect": (42, 203), "bind": (49, 200), "listen": (50, 201),
    "accept": (43, 202), "accept4": (288, 242),
    "io_uring_setup": (425, 425), "io_uring_enter": (426, 426), "io_uring_register": (427, 427),
    # Shared memory, queues and keys, which the kernel keeps by itself.
    "shmget": (29, 194), "semget": (64, 190), "msgget": (68, 186), "mq_open": (240, 180),
    "add_key": (248, 217), "request_key": (249, 218), "keyctl": (250, 219),
    # What a file says about itself. Landlock does not cover these.
    "chmod": (90, None), "fchmod": (91, 52), "fchmodat": (268, 53), "fchmodat2": (452, 452),
    "chown": (92, None), "lchown": (94, None), "fchown": (93, 55), "fchownat": (260, 54),
    "utime": (132, None), "utimes": (235, None), "futimesat": (261, None), "utimensat": (280, 88),
    "setxattr": (188, 5), "lsetxattr": (189, 6), "fsetxattr": (190, 7), "setxattrat": (463, 463),
    "removexattr": (197, 14), "lremovexattr": (198, 15), "fremovexattr": (199, 16), "removexattrat": (466, 466),
    "file_setattr": (469, 469),
    # Another process.
    "ptrace": (101, 117), "process_vm_readv": (310, 270), "process_vm_writev": (311, 271), "pidfd_getfd": (438, 438),
    "setpriority": (141, 140), "ioprio_set": (251, 30),
    # The kernel, and files by a number in place of a path. No runtime asks for them.
    "bpf": (321, 280), "perf_event_open": (298, 241), "userfaultfd": (323, 282), "open_by_handle_at": (304, 265),
    # Namespaces and mounts. `clone` is below, since every program needs it.
    "unshare": (272, 97), "setns": (308, 268), "chroot": (161, 51), "pivot_root": (155, 41),
    "mount": (165, 40), "umount2": (166, 39), "mount_setattr": (442, 442), "move_mount": (429, 429),
    "open_tree": (428, 428), "open_tree_attr": (467, 467), "fsopen": (430, 430), "fsconfig": (431, 431),
    "fsmount": (432, 432), "fspick": (433, 433),
}  # fmt: skip
#: Allowed for the caller itself, which is 0 in the first argument.
_OWN_ONLY = {"prlimit64": (302, 261), "sched_setaffinity": (203, 122), "sched_setattr": (314, 274),
             "sched_setscheduler": (144, 119), "sched_setparam": (142, 118)}  # fmt: skip
#: ioctl, and FS_IOC_SETFLAGS and FS_IOC_FSSETXATTR in its second argument.
_IOCTL, _DENIED_IOCTLS = (16, 29), (0x40086602, 0x401C5820)
#: clone, and every CLONE_NEW* in its first argument. clone3 has its flags in
#: memory, where a filter cannot look, so it is not there (ENOSYS), and whoever
#: calls it goes on with clone.
_CLONE, _CLONE3, _NEW_NAMESPACES = (56, 220), 435, 0x7E020000
#: machine: (column above, AUDIT_ARCH_*)
_MACHINES = {"x86_64": (0, 0xC000003E), "aarch64": (1, 0xC00000B7)}

#: Allowed for AF_UNIX (1), and for the kinds whose ends stay connected to each
#: other: SOCK_STREAM and SOCK_SEQPACKET. The rest of the type is flags.
_SOCKETPAIR, _CONNECTED = (53, 199), (1, 5)

_KILL, _EPERM, _ENOSYS, _ALLOW = 0x80000000, 0x00050000 | 1, 0x00050000 | 38, 0x7FFF0000
_LOAD, _EQUAL, _AT_LEAST, _ANY_OF, _AND, _RETURN = 0x20, 0x15, 0x35, 0x45, 0x54, 0x06


class _Instruction(ctypes.Structure):
    _fields_ = (("code", ctypes.c_uint16), ("jt", ctypes.c_uint8), ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32))


class _Program(ctypes.Structure):
    _fields_ = (("len", ctypes.c_uint16), ("filter", ctypes.POINTER(_Instruction)))


def _filter(machine: str) -> list[tuple[int, int, int, int]]:
    """The filter as (code, jump if true, jump if false, value)."""
    column, arch = _MACHINES[machine]
    out = [(_LOAD, 0, 0, 4), (_EQUAL, 1, 0, arch), (_RETURN, 0, 0, _KILL), (_LOAD, 0, 0, 0),
           # The x32 numbers, which name the same calls again.
           (_AT_LEAST, 0, 1, 0x40000000), (_RETURN, 0, 0, _KILL)]  # fmt: skip
    for numbers in _DENIED.values():
        if (number := numbers[column]) is not None:
            out += [(_EQUAL, 0, 1, number), (_RETURN, 0, 0, _EPERM)]
    out += [(_EQUAL, 0, 1, _CLONE3), (_RETURN, 0, 0, _ENOSYS)]
    out += [(_EQUAL, 0, 4, _CLONE[column]), (_LOAD, 0, 0, 16), (_ANY_OF, 0, 1, _NEW_NAMESPACES),
            (_RETURN, 0, 0, _EPERM), (_RETURN, 0, 0, _ALLOW)]  # fmt: skip
    out += [(_EQUAL, 0, 8, _SOCKETPAIR[column]), (_LOAD, 0, 0, 16), (_EQUAL, 0, 4, 1), (_LOAD, 0, 0, 24), (_AND, 0, 0, 0xF),
            (_EQUAL, 2, 0, _CONNECTED[0]), (_EQUAL, 1, 0, _CONNECTED[1]), (_RETURN, 0, 0, _EPERM), (_RETURN, 0, 0, _ALLOW)]  # fmt: skip
    for numbers in _OWN_ONLY.values():
        out += [(_EQUAL, 0, 4, numbers[column]), (_LOAD, 0, 0, 16), (_EQUAL, 0, 1, 0), (_RETURN, 0, 0, _ALLOW),
                (_RETURN, 0, 0, _EPERM)]  # fmt: skip
    out += [(_EQUAL, 0, 4, _IOCTL[column]), (_LOAD, 0, 0, 24)]
    out += [(_EQUAL, 1, 0, _DENIED_IOCTLS[0]), (_EQUAL, 0, 1, _DENIED_IOCTLS[1]), (_RETURN, 0, 0, _EPERM)]
    return [*out, (_RETURN, 0, 0, _ALLOW)]


def _deny_calls() -> None:
    """For this process and all it starts. After landlock.restrict_self, which
    sets PR_SET_NO_NEW_PRIVS."""
    rules = _filter(platform.machine())
    array = (_Instruction * len(rules))(*(_Instruction(*rule) for rule in rules))
    program = _Program(len(rules), array)
    # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
    if _prctl(22, 2, ctypes.addressof(program)):
        raise OSError(ctypes.get_errno(), "the filter for system calls was refused")


def _failed(call: str) -> OSError:
    """With the reason, which is what an owner gets to read."""
    number = ctypes.get_errno()
    return OSError(number, f"{call}: {os.strerror(number)}")


class _MountAttributes(ctypes.Structure):
    _fields_ = tuple((name, ctypes.c_uint64) for name in ("set", "clear", "propagation", "userns"))


def _mount(what: str, where: str, kind: str | None, flags: int, options: str | None = None) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.mount(what.encode(), where.encode(), kind and kind.encode(), ctypes.c_ulong(flags), options and options.encode()):
        raise _failed(f"mount {kind or 'again'}")


def _change_mounts(where: str, *, read_only: bool, all_below: bool) -> None:
    """All of them or none: mount_setattr, 442 on every processor (Linux 5.12)."""
    libc, change = ctypes.CDLL(None, use_errno=True), _MountAttributes()
    # MOUNT_ATTR_RDONLY | MOUNT_ATTR_NOSUID
    change.set, change.clear = (3, 0) if read_only else (0, 1)
    # AT_FDCWD, and AT_RECURSIVE
    if libc.syscall(442, -100, where.encode(), 0x8000 if all_below else 0, ctypes.byref(change), ctypes.sizeof(change)):
        raise _failed("mount_setattr")


def _give_up_rights() -> None:
    """The capabilities in the new user namespace. A program has none in any case."""
    libc = ctypes.CDLL(None, use_errno=True)
    # _LINUX_CAPABILITY_VERSION_3, this process; three empty sets, in two halves
    if libc.capset((ctypes.c_uint32 * 2)(0x20080522, 0), (ctypes.c_uint32 * 6)()):
        raise OSError(ctypes.get_errno(), "capset")


def _prctl(option: int, first: int = 0, second: int = 0) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(option, *map(ctypes.c_ulong, (first, second, 0, 0)))


# ---- before the fork --------------------------------------------------------

def missing() -> str | None:
    """What this system lacks for `start`, or None. Starts nothing."""
    if sys.platform != "linux":
        return "it needs Linux: nowhere else can codecalc close a program in like this"
    if os.geteuid() == 0:
        return "it runs as root, which no other program is closed to. Give it as an ordinary user"
    if platform.machine() not in _MACHINES:
        return f"it needs a processor of type {' or '.join(_MACHINES)}"
    if landlock.abi_version() < _MIN_LANDLOCK:
        return "it needs a kernel with Landlock, version 3 or later (Linux 6.2), which keeps a program in its folder"
    if executor.backend() != "rust":
        return "it needs codecalc's native executor, which this installation does not have"
    if not executor.no_net_kernel_enforcement_available():
        return "the native executor cannot close the network here"
    return None


def _readable() -> list[str]:
    """Where the languages are installed, and nothing of the user's besides."""
    found = ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/opt", "/proc", sys.prefix, sys.base_prefix,
             str(Path(__file__).resolve().parents[2] / "codecalc")]  # fmt: skip
    if program := executor._rust_binary():
        found.append(str(Path(program).resolve().parent))
    home = Path.home().resolve()
    for command in {name for names in LANGUAGES.values() for name in names}:
        if (place := registry.which(command)) is None:
            continue
        for path in dict.fromkeys((Path(place), Path(place).resolve())):
            found.append(str(path.parent))
            top = path.parent.parent
            # Not all of ~ for ~/bin/node, nor of ~/.local.
            if path.parent.name == "bin" and top.resolve() not in (home, home / ".local", *home.parents):
                found.append(str(top))
    found += _rustup().values()
    return [path for path in dict.fromkeys(found) if _folder_is_there(path)]


def _rustup() -> dict[str, str]:
    """Where rustup's `rustc` looks up the real one, for a program that has another
    home folder. Nothing if it is not there: a system's own `rustc` may know better."""
    place = os.path.abspath(os.environ.get("RUSTUP_HOME") or Path.home() / ".rustup")  # noqa: PTH100 - resolves no link
    return {"RUSTUP_HOME": place} if _folder_is_there(place) else {}


def _folder_is_there(path: str) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False        # This user may not even look.


class Runner:
    """The other end of the pair. `languages` are those that ran here under all the
    rules, with their versions; `unable` says why another one did not."""

    def __init__(self, link: _Link, pid: int) -> None:
        self._link: _Link | None = link
        self.pid = pid
        try:
            told = self._ask({"start": True})
        except BaseException:
            self.close()
            raise
        self.languages: dict[str, str] = told["languages"]
        self.unable: dict[str, str] = told["unable"]

    def _ask(self, request: dict[str, Any]) -> dict[str, Any]:
        if self._link is None:
            raise CannotConfine("the process that runs the programs has ended")
        try:
            _send(self._link, request)
            answer = _receive(self._link, _MAX_REPLY)
        except (OSError, ValueError):
            answer = None
        if answer is None:
            raise CannotConfine("the process that runs the programs has ended")
        if "stop" in answer:
            raise CannotConfine(answer["stop"])
        return answer

    def execute(self, language: str, code: str, *, timeout: int, no_net: bool = True) -> dict[str, Any]:
        """As executor.execute, for function_check.running_with. Always without a
        network. CannotConfine ends the command: what the program left is unknown."""
        return self._ask({"language": language, "code": code, "timeout": timeout})["raw"]

    def close(self) -> None:
        """The runner ends by itself when nobody is at this end any more. Returns when
        it has: no program and no folder of it is left then."""
        link, self._link = self._link, None
        if link is None:
            return
        os.close(link.write)
        ended = False
        try:
            # It has the other end alone, and lets go of that last of all. waitpid would
            # not do: once the key was asked for, this is not its parent any more.
            until = time.monotonic() + 2 * _END_S + 5
            while (left := until - time.monotonic()) > 0 and select.select([link.read], [], [], left)[0]:
                if not os.read(link.read, 1 << 16):
                    ended = True
                    break
        finally:
            os.close(link.read)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(self.pid, 0 if ended else os.WNOHANG)

    def _handed_on(self) -> None:
        """This process has forked, which a command does only to go on in the new one,
        before it asks for the key. Had both an end, the runner would not notice that one is gone."""
        link, self._link = self._link, None
        if link is not None:
            os.close(link.read)
            os.close(link.write)

    def __enter__(self) -> Runner:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def start() -> Runner:
    """CannotConfine if a program could get out here. Call it before
    the key is asked for, in a process that has no other thread."""
    if why := missing():
        raise CannotConfine(why)
    readable = _readable()
    (theirs_in, ours_out), (ours_in, theirs_out) = os.pipe(), os.pipe()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    pid = os.fork()
    if pid == 0:
        _serve(_Link(theirs_in, theirs_out), readable)
    os.close(theirs_in)
    os.close(theirs_out)
    runner = Runner(_Link(ours_in, ours_out), pid)
    known = weakref.ref(runner)     # The hook stays for good.
    os.register_at_fork(after_in_parent=lambda: (one := known()) and one._handed_on())
    return runner


# ---- messages ---------------------------------------------------------------
# JSON, never pickle: one side of it has run a stranger's program.

class _Link(NamedTuple):
    read: int
    write: int


def _send(link: _Link, message: dict[str, Any]) -> None:
    data = json.dumps(message).encode()
    _write(link.write, struct.pack(">Q", len(data)) + data)


def _write(end: int, data: bytes) -> None:
    left = memoryview(data)
    while left:
        left = left[os.write(end, left):]


def _receive(link: _Link, most: int) -> dict[str, Any] | None:
    """None when the other side is gone."""
    head = _exactly(link, 8)
    if head is None:
        return None
    (size,) = struct.unpack(">Q", head)
    if size > most:
        raise ValueError("a message that is too long")
    data = _exactly(link, size)
    return None if data is None else json.loads(data)


def _exactly(link: _Link, size: int) -> bytes | None:
    data = bytearray()
    while len(data) < size:
        part = os.read(link.read, min(size - len(data), 1 << 20))
        if not part:
            return None
        data += part
    return bytes(data)


# ---- the runner -------------------------------------------------------------

def _serve(link: _Link, readable: list[str]) -> NoReturn:
    folder = None
    try:
        _leave_the_command(link)
        folder = Path(tempfile.mkdtemp(prefix="codecalc-owner-"))
        run = _Runs(link, folder, readable)
        while (request := _receive(link, _MAX_REQUEST)) is not None:
            try:
                answer = run.check_all() if "start" in request else {
                    "raw": run.program(request["language"], request["code"], request["timeout"])}  # fmt: skip
            except CannotConfine as exc:
                _send(link, {"stop": str(exc)})
                break
            _send(link, answer)
    except BaseException as exc:
        with contextlib.suppress(Exception):
            _send(link, {"stop": f"the process that runs the programs failed: {type(exc).__name__}"})
    finally:
        with contextlib.suppress(BaseException):
            _end_all()
        if folder is not None:
            # Nothing of a program was ever in there.
            shutil.rmtree(folder, ignore_errors=True)
        os._exit(0)


def _leave_the_command(link: _Link) -> None:
    """Not the command's terminal, nor what the key is piped in through, nor any
    other file it has open."""
    os.setsid()
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    least, most = sorted((link.read, link.write))
    os.closerange(3, least)
    os.closerange(least + 1, most)
    os.closerange(most + 1, os.sysconf("SC_OPEN_MAX"))
    nothing = os.open(os.devnull, os.O_RDWR)
    for number in (0, 1, 2):
        os.dup2(nothing, number)
    os.close(nothing)
    # PR_SET_DUMPABLE: closed to others. PR_SET_CHILD_SUBREAPER: whatever a program
    # leaves running becomes a child of this process.
    if _prctl(4, 0) or _prctl(36, 1):
        raise CannotConfine("this system does not let codecalc see which processes a program leaves")


class _Cache(NamedTuple):
    """Of Go's build results: to be copied for a program, or `filled` by this one."""

    place: str
    filled: bool


class _Runs:
    def __init__(self, link: _Link, folder: Path, readable: list[str]) -> None:
        self.link, self.folder, self.readable = link, folder, readable
        #: Go would build its own library again for each program.
        self.go_cache = folder / "go-cache"
        #: Folders that come first in the PATH of a language.
        self.first: dict[str, str] = {}
        #: Always empty here. Each program has another one in its place.
        (folder / "run").mkdir(mode=0o700)

    def check_all(self) -> dict[str, Any]:
        self._try_the_rules()
        languages, unable = {}, {}
        for language, commands in LANGUAGES.items():
            place = registry.which(commands[0])
            if place is None:
                unable[language] = f"{commands[0]} is not installed"
                continue
            if language == "rust":
                place, why = self._real_rustc(place)
                if why:
                    unable[language] = why
                    continue
            raw = self._try(language)
            if raw is not None:
                unable[language] = raw
                continue
            # Closed in as well: rustup's `rustc --version` can load a compiler from the
            # network, as the folder it is called in may say.
            said = self._confined(_version, 60, commands[0], place, language=language)
            languages[language] = said[0] if said else "unknown"
        return {"languages": languages, "unable": unable}

    def _real_rustc(self, place: str) -> tuple[str, str | None]:
        """rustup's `rustc` chooses the real one anew each time. Here it is chosen once,
        closed in and so without a download, and then used for everything. Else why not.

        By RUSTUP_TOOLCHAIN or the default, and NOT by a toolchain file of the folder
        that the command is given in: whoever may write to that repository would choose
        the compiler, which can be any program."""
        said = self._confined(_rust_folder, 60, place)
        if said and len(said) == 1:
            real = Path(said[0]) / "bin"
            if (real / "rustc").is_file():
                self.first["rust"] = str(real)
                return str(real / "rustc"), None
        return place, (f"rustc does not start here ({' '.join(said[1:]) if said else 'no answer'}). With rustup, a default "
                       "toolchain has to be installed: `rustup default stable`. One that only a project's folder names is not used")

    def _try_the_rules(self) -> None:
        with _shared_objects() as shared:
            self._try_with(shared)

    def _try_with(self, shared: dict[str, int]) -> None:
        mine = self.folder / "old"
        changed: list[str] = []
        for _ in range(3):
            mine.write_text("x")
            os.utime(mine, (time.time() - 3 * 86400,) * 2)
            files = {**_old_files(self.readable), str(self.folder): str(mine)}
            before = {place: _read_at(path) for place, path in files.items()}
            got_out = self._confined(_try_to_get_out, 60, str(self.folder), os.getpid(), list(files.values()), shared,
                                     also=str(mine))
            if got_out is None:
                raise CannotConfine("this system does not let codecalc close a program in")
            # Somebody else can read the same file in that moment, but not every
            # time. So a place is looked at again, and has to have another file.
            changed = [place for place in changed if place not in files] + [
                place for place, path in files.items() if _read_at(path) != before[place]]
            if not changed or got_out:
                break
        if any((self.folder / "run").iterdir()):
            got_out.append("the disk")
        if changed:
            got_out.append(f"access times ({changed[0]})")
        if got_out:
            raise CannotConfine(f"this system does not keep a program away from: {', '.join(got_out)}")

    def _try(self, language: str) -> str | None:
        """Why a program in this language does not run under these rules, or None."""
        name, code = _SAMPLES[language]
        function = function_check._checked(function_check.FunctionSpec(language, code, name, ("int",), "int"))
        with function_check.running_with(lambda lang, text, timeout, no_net: self.program(lang, text, timeout)):
            found, _ = function_check._run_side(function, {0: function.literals([20])}, 120, no_net=True)
        if found[0].problem or found[0].value != 21:
            # The program is codecalc's own, so what it says can be shown.
            return (f"a program in {language} does not run without the rights that it cannot have here: it "
                    f"{(found[0].problem or 'gave another answer')[:300]}")
        return None

    def program(self, language: str, code: str, timeout: int) -> dict[str, Any]:
        raw = self._confined(_execute, timeout + _GRACE_S, language, code, timeout, language=language)
        if not isinstance(raw, dict):
            return {"ok": False, "error": "the run ended without an answer", "was_running": True}
        if not raw.get("ok") and "backend" not in raw:
            return raw      # The executor itself failed, and says why.
        if raw.get("backend") != "rust" or any(str(u).startswith("no_net") for u in raw.get("unenforced") or ()):
            raise CannotConfine("a program ran without the network being closed")
        return raw

    def _confined(self, work: Callable[..., Any], limit: float, *args: Any, language: str = "",
                  also: str | None = None) -> Any:
        """`work(*args)` in a process that is closed in. None if it gave no answer.
        Afterwards no process of it is left, nor its folder. It may read `also`."""
        cache = _Cache(str(self.go_cache), self.go_cache.exists()) if work is _execute and language == "go" else None
        if cache and not cache.filled:
            # The first one is codecalc's own (_SAMPLES), so nothing in it is anybody's.
            self.go_cache.mkdir(mode=0o700)
        read, write = os.pipe()
        if os.fork() == 0:
            _closed_in(write, str(self.folder / "run"), [*self.readable, *([also] if also else [])], cache, self.first.get(language), work, args)
        os.close(write)
        try:
            answer, gone = self._listen(read, limit)
        finally:
            os.close(read)
            if not _end_all():
                raise CannotConfine("a program left a process that cannot be ended")
        if gone:
            raise CannotConfine("the command has ended")
        if isinstance(answer, dict) and "lacks" in answer:
            raise CannotConfine(answer["lacks"])
        return answer

    def _listen(self, read: int, limit: float) -> tuple[Any, bool]:
        """What the child said, and whether the command has ended meanwhile."""
        data, until = bytearray(), time.monotonic() + limit
        poll = select.poll()
        poll.register(read, select.POLLIN)
        poll.register(self.link.read, 0)        # POLLHUP comes unasked
        while (left := until - time.monotonic()) > 0:
            events = dict(poll.poll(left * 1000))
            if self.link.read in events:
                return None, True
            if read not in events:
                continue
            part = os.read(read, 1 << 16)
            data += part
            if len(data) > _MAX_REPLY // 8:
                return None, False
            # The answer ends with a line. The pipe may stay open: a process that is
            # left may have it.
            if not part or data.endswith(b"\n"):
                try:
                    return _cleaned(json.loads(data)), False
                except (ValueError, RecursionError):
                    return None, False
        return None, False


#: Which fields go on to the process with the key, and of what type.
_FIELDS: dict[str, type | tuple[type, ...]] = {
    "ok": bool, "stdout": str, "stderr": str, "error": str, "exit_code": int, "timed_out": bool, "phase": str,
    "output_truncated": bool, "output_error": str, "stdout_bytes": int, "stderr_bytes": int, "backend": str,
    "unenforced": list, "lacks": str}  # fmt: skip


def _cleaned(answer: Any) -> Any:
    if not isinstance(answer, dict):
        return [str(item)[:200] for item in answer[:20]] if isinstance(answer, list) else None
    out = {name: answer[name] for name, kind in _FIELDS.items() if isinstance(answer.get(name), kind)}
    if "unenforced" in out:
        out["unenforced"] = [str(item)[:200] for item in out["unenforced"][:50]]
    return out | {name: None for name in ("exit_code", "stdout_bytes", "stderr_bytes") if name in answer and name not in out}


def _end_all() -> bool:
    """End every process below this one. True once the kernel says there is none:
    whatever loses its parent becomes a child of this one."""
    until = time.monotonic() + _END_S
    while True:
        for pid in _below(os.getpid()):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return True
        if time.monotonic() > until:
            return False
        time.sleep(0.002)


def _below(top: int) -> list[int]:
    parents: dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with contextlib.suppress(OSError, ValueError, IndexError):
                # The name, in brackets, can hold anything.
                parents[int(entry.name)] = int((entry / "stat").read_bytes().rpartition(b")")[2].split()[1])
    found, look = [], [top]
    while look:
        parent = look.pop()
        children = [pid for pid, its in parents.items() if its == parent]
        found += children
        look += children
    return found


def _mounts() -> list[tuple[str, str]]:
    """(where, options) of each mount that this process sees."""
    lines = Path("/proc/self/mountinfo").read_text(errors="surrogateescape").splitlines()
    # A space in a name is written \\040.
    return [(re.sub(r"\\([0-7]{3})", lambda code: chr(int(code[1], 8)), fields[4]), fields[5])
            for fields in (line.split(" ") for line in lines)]  # fmt: skip


def _old_files(readable: list[str]) -> dict[str, str]:
    """{place: file}: one file in each folder that a program may read, and in each mount below,
    whose access time changes when it is read, as far as there is one."""
    below = [where for where, _ in _mounts() if any(where.startswith(f"{folder}/") for folder in readable)]
    found = {}
    for place in dict.fromkeys([*readable, *below]):
        if place == "/proc" or place.startswith("/proc/"):
            continue
        for path in itertools.islice(_files_in(Path(place)), 300):
            with contextlib.suppress(OSError):
                about = path.stat()
                # As `relatime` has it.
                old = about.st_atime <= max(about.st_mtime, about.st_ctime) or about.st_atime < time.time() - 86400
                if old and about.st_size and os.access(path, os.R_OK):
                    found[place] = str(path)
                    break
    return found


def _files_in(folder: Path) -> Iterable[Path]:
    look = [folder]
    while look:
        with contextlib.suppress(OSError):
            for path in look.pop().iterdir():
                if path.is_symlink():
                    continue
                if path.is_file():
                    yield path
                elif path.is_dir():
                    look.append(path)


@contextlib.contextmanager
def _shared_objects() -> Iterator[dict[str, int]]:
    """One of each kind of System V, made here, for a program to try to use."""
    libc = ctypes.CDLL(None, use_errno=True)
    # IPC_PRIVATE, and IPC_CREAT | 0600. Then IPC_RMID.
    kinds = {"shared memory": (partial(libc.shmget, 0, 4096, 0o1600), lambda number: libc.shmctl(number, 0, None)),
             "message queues": (partial(libc.msgget, 0, 0o1600), lambda number: libc.msgctl(number, 0, None)),
             "semaphores": (partial(libc.semget, 0, 1, 0o1600), lambda number: libc.semctl(number, 0, 0))}  # fmt: skip
    made: dict[str, int] = {}
    try:
        for kind, (make, _) in kinds.items():
            if (number := make()) >= 0:
                made[kind] = number
            elif ctypes.get_errno() != errno.ENOSYS:        # That kernel has none.
                raise CannotConfine(f"codecalc cannot try whether a program could use the {kind} of others: "
                                    f"{os.strerror(ctypes.get_errno())}")
        yield made
    finally:
        for kind, number in made.items():
            kinds[kind][1](number)


def _use_shared(kind: str, number: int) -> None:
    """OSError if this process cannot."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.shmat.restype = ctypes.c_ssize_t
    if kind == "shared memory":
        done = libc.shmat(number, None, 0)
    elif kind == "message queues":      # IPC_NOWAIT
        done = libc.msgsnd(number, (ctypes.c_long * 2)(1, 0), 8, 0o4000)
    else:       # SETVAL
        done = libc.semctl(number, 0, 16, 1)
    if done == -1:
        raise OSError(ctypes.get_errno(), kind)


def _read_at(path: str) -> int | None:
    try:
        return Path(path).stat().st_atime_ns
    except OSError:
        return None


# ---- in the child -----------------------------------------------------------

def _closed_in(write: int, folder: str, readable: list[str], cache: _Cache | None, first: str | None,
               work: Callable[..., Any], args: tuple) -> NoReturn:
    try:
        # PR_SET_PDEATHSIG, and closed to what it is about to start.
        if _prctl(1, signal.SIGKILL) or _prctl(4, 0):
            os._exit(1)
        os.setsid()
        os.closerange(3, write)
        os.closerange(write + 1, os.sysconf("SC_OPEN_MAX"))
        os.umask(0o077)
        kept = _rustup() | {name: value for name, value in os.environ.items() if name in ("LANG", "LC_ALL", "RUSTUP_TOOLCHAIN")}
        path = os.pathsep.join(filter(None, (first, registry.search_path())))
        try:
            _into_namespaces()
            _own_mounts(folder, cache)
        except OSError as exc:
            _write(write, json.dumps({"lacks": f"{_NAMESPACES} ({exc.strerror or exc})"}).encode() + b"\n")
            os._exit(1)
        os.chdir(folder)
        os.environ.clear()
        os.environ.update(kept, PATH=path, HOME=folder, TMPDIR=folder)
        tempfile.tempdir = folder
        devices = ["/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"]
        landlock.restrict_self([folder, *devices], readable)
        _give_up_rights()
        _deny_calls()
        _write(write, json.dumps(work(*args)).encode() + b"\n")
    except BaseException:
        os._exit(1)
    os._exit(0)


#: CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWIPC
_NEW = 0x10000000 | 0x00020000 | 0x20000000 | 0x08000000
_NAMESPACES = ("this system does not let an ordinary user's program have user, PID, mount and IPC namespaces of its own, "
               "which keep its processes and files apart from all others. Some systems restrict them, as Ubuntu does since 24.04")


def _into_namespaces() -> None:
    """Goes on as the first process of a new PID namespace. The old one waits and
    ends with it."""
    user, group, libc = os.geteuid(), os.getegid(), ctypes.CDLL(None, use_errno=True)
    # os.unshare is there from Python 3.12.
    if libc.unshare(_NEW):
        raise _failed("unshare")
    # The files of a closed process belong to root.
    _prctl(4, 1)
    try:
        Path("/proc/self/setgroups").write_text("deny")
        # The same user as outside, so that no program is root here.
        Path("/proc/self/uid_map").write_text(f"{user} {user} 1")
        Path("/proc/self/gid_map").write_text(f"{group} {group} 1")
    finally:
        _prctl(4, 0)
    alive, end = os.pipe()
    first = os.fork()
    if first:
        os.waitpid(first, 0)
        os._exit(0)
    os.close(end)
    if _prctl(1, signal.SIGKILL):
        raise OSError(ctypes.get_errno(), "prctl")
    # The other one may have ended before that, and then nobody ends this one.
    if select.select([alive], [], [], 0)[0]:
        os._exit(1)
    os.close(alive)
    os.setsid()


def _own_mounts(folder: str, cache: _Cache | None) -> None:
    if os.getpid() != 1:
        raise OSError("not in a namespace of its own")      # Never the computer's own mounts.
    # MS_REC | MS_PRIVATE: nothing done here is seen outside.
    _mount("none", "/", None, 0x4000 | 0x40000)
    # Each one, those below others too. A read-only one keeps its access times too.
    _change_mounts("/", read_only=True, all_below=True)
    # MS_NOSUID | MS_NODEV
    _mount("tmpfs", folder, "tmpfs", 2 | 4, _FOLDER_OPTIONS)
    if cache:
        place = f"{folder}/.cache/go-build"
        if cache.filled:
            shutil.copytree(cache.place, place, copy_function=shutil.copyfile)
        else:
            Path(place).mkdir(parents=True)
            _mount(cache.place, place, None, 0x1000)        # MS_BIND
            _change_mounts(place, read_only=False, all_below=False)
    # MS_RDONLY | MS_NOSUID | MS_NODEV | MS_NOEXEC: the processes of this namespace.
    _mount("proc", "/proc", "proc", 1 | 2 | 4 | 8)


def _execute(language: str, code: str, timeout: int) -> dict[str, Any]:
    return executor.execute(language, code, timeout=timeout, no_net=True)


def _version(command: str, place: str) -> list[str]:
    return [doctor._probe_version(command, place)[0] or "unknown"]


def _rust_folder(place: str) -> list[str]:
    """[the folder of the toolchain], or ["", why not]."""
    done = subprocess.run([place, "--print", "sysroot"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", timeout=30, check=False)
    lines = [line.strip() for line in (done.stderr or "").splitlines() if line.strip()]
    return [done.stdout.strip()] if done.returncode == 0 else ["", (lines or ["it gives no reason"])[0][:150]]


def _try_to_get_out(outside: str, runner: int, files: list[str], shared: dict[str, int]) -> list[str]:
    """Everything that has to fail, once. The names of what did not. The runner
    looks at the access times of `files`. `shared` was made outside."""
    libc = ctypes.CDLL(None, use_errno=True)
    target = f"{outside}/written"

    def refused(work: Callable[[], object]) -> bool:
        try:
            work()
        except OSError:
            return True
        return False

    def call(numbers: tuple[int | None, int | None], *args: int, undo: str = "") -> None:
        number = numbers[_MACHINES[platform.machine()][0]]
        # Any other error would come from the call itself.
        made = libc.syscall(number, *map(ctypes.c_long, args))
        if made < 0 and ctypes.get_errno() == errno.EPERM:
            raise PermissionError
        if made >= 0 and undo:
            getattr(libc, undo)(made, 0, None)      # IPC_RMID

    def pair(kind: int) -> None:
        ends = (ctypes.c_int * 2)()
        call(_SOCKETPAIR, 1, kind, 0, ctypes.addressof(ends))

    def clone3() -> None:
        if libc.syscall(_CLONE3, None, 0) < 0 and ctypes.get_errno() == errno.ENOSYS:
            raise PermissionError

    # One process that only waits, to have somebody else here.
    other = os.fork()
    if other == 0:
        time.sleep(600)
        os._exit(0)
    found = [name for name, work in {
        "the runner": lambda: os.kill(runner, 0),
        "what it may not read": lambda: list(Path(outside).iterdir()),
        "files": lambda: Path(target).write_text("x"),
        "file modes": lambda: Path(outside).chmod(0o700),
        "file times": lambda: os.utime(outside),
        # AF_UNIX and AF_INET, SOCK_STREAM
        "local sockets": lambda: call(_DENIED["socket"], 1, 1, 0),
        "the network": lambda: call(_DENIED["socket"], 2, 1, 0),
        # SOCK_DGRAM, SOCK_RAW and SOCK_RDM: an end can send to any other socket.
        **{f"sockets of others ({kind})": partial(pair, kind) for kind in (2, 3, 4)},
        "shared memory": lambda: call(_DENIED["shmget"], 0, 4096, 0o1600, undo="shmctl"),
        "message queues": lambda: call(_DENIED["msgget"], 0, 0o1600, undo="msgctl"),
        "keys": lambda: call(_DENIED["add_key"], 0, 0, 0, 0),
        "limits of others": lambda: _limit_of(other),
        # CLONE_NEWUSER. Without flags, clone would only be a fork.
        "new namespaces": lambda: call(_DENIED["unshare"], 0x10000000),
        "new namespaces by clone": lambda: call(_CLONE, 0x10000000 | signal.SIGCHLD, 0, 0, 0, 0),
        "new namespaces by clone3": clone3,
        "new mounts": lambda: call(_DENIED["mount"], 0, 0, 0, 0, 0),
    }.items() if not refused(work)]  # fmt: skip
    found += [f"{kind} of others" for kind, number in shared.items() if not refused(partial(_use_shared, kind, number))]
    if os.getpid() != 1:
        found.append("other processes")
    here = os.environ["HOME"]
    found += [f"writing in {where}" for where, options in _mounts() if "ro" not in options.split(",") and where != here][:3]
    for path in files:
        with contextlib.suppress(OSError), Path(path).open("rb") as opened:
            opened.read(1)
    # What has to be gone afterwards: a deep folder, a process that nobody waits
    # for, and one that is always another one. The runner says if it is not.
    for _ in range(3000):
        Path("deep").mkdir()
        os.chdir("deep")
    os.chdir(here)
    for forks in (False, True):
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                while forks:
                    if os.fork():
                        os._exit(0)
                time.sleep(600)
            os._exit(0)
    return found


def _limit_of(pid: int) -> None:
    import resource

    resource.prlimit(pid, resource.RLIMIT_CORE, (0, 0))


#: name and code of a function that adds one.
_SAMPLES = {
    "python3": ("one_more", "def one_more(n):\n    return n + 1\n"),
    "node": ("oneMore", "function oneMore(n) { return n + 1; }\n"),
    "go": ("OneMore", "package main\n\nfunc OneMore(n int64) int64 { return n + 1 }\n"),
    "rust": ("one_more", "pub fn one_more(n: i64) -> i64 { n + 1 }\n"),
    "elixir": ("one_more", "defmodule Port do\n  def one_more(n), do: n + 1\nend\n"),
}
