"""One program at a time, and no process or file of it is left: codecalc/project/confined.py.

Real programs try to leave what they were given, and a later one looks for it.
Never as root: some of these tests take a namespace away on purpose, and only an
ordinary user's rights then keep the computer's own mounts as they are.
Needs Linux with Landlock and the native executor (CODECALC_EXEC_BIN, or built
in). Without them this is a skip, or with CODECALC_TEST_CONFINED=required a
failure, which is what CI sets.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import pathlib
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT)]

from _project_db import stop_after

from codecalc import executor, landlock
from codecalc.project import confined

FAILS: list[str] = []
COUNT = [0]
stop_after()


def check(name: str, cond: object, detail: object = "") -> None:
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else detail}", flush=True)
    if not cond:
        FAILS.append(name)


@contextlib.contextmanager
def swapped(owner: object, name: str, value: object):
    before = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        setattr(owner, name, before)


def refused(work) -> str | None:
    try:
        work()
    except confined.CannotConfine as exc:
        return str(exc)
    return None


# ---- the filter, for both kinds of processor --------------------------------

def verdict(rules, arch: int, number: int, *args: int) -> str:
    """What the kernel would say, for the few instructions that are used."""
    fields = {0: number, 4: arch, **{16 + 8 * i: arg & 0xFFFFFFFF for i, arg in enumerate(args)}}
    at = held = 0
    while True:
        code, yes, no, value = rules[at]
        at += 1
        if code == confined._LOAD:
            held = fields.get(value, 0)
        elif code == confined._AND:
            held &= value
        elif code == confined._RETURN:
            return {confined._KILL: "kill", confined._EPERM: "refuse", confined._ENOSYS: "is not there", confined._ALLOW: "allow"}[value]
        else:
            at += yes if {confined._EQUAL: held == value, confined._AT_LEAST: held >= value, confined._ANY_OF: held & value}[code] else no


for machine, (column, arch) in confined._MACHINES.items():
    rules = confined._filter(machine)
    numbers = [row[column] for row in confined._DENIED.values() if row[column] is not None]
    check(f"{machine}: every call in the list is refused", all(verdict(rules, arch, n) == "refuse" for n in numbers))
    check(f"{machine}: no number is there twice", len({*numbers, *(r[column] for r in confined._OWN_ONLY.values())})
          == len(numbers) + len(confined._OWN_ONLY))
    check(f"{machine}: a limit is for the caller itself only", all(
        (verdict(rules, arch, row[column], 0), verdict(rules, arch, row[column], 1)) == ("allow", "refuse")
        for row in confined._OWN_ONLY.values()))
    ioctl = confined._IOCTL[column]
    check(f"{machine}: of ioctl, only file flags are refused", [verdict(rules, arch, ioctl, 3, n) for n in (
        *confined._DENIED_IOCTLS, 0x5401)] == ["refuse", "refuse", "allow"])
    check(f"{machine}: another processor's calls end the program", verdict(rules, 0x40000003, 1) == "kill"
          and verdict(rules, arch, 0x40000000 + 41) == "kill")
    clone = confined._CLONE[column]
    check(f"{machine}: a new process or thread is allowed, a new namespace is not", [verdict(rules, arch, clone, n) for n in (
        0x11, 0x3D0F00, 0x20000, 0x02000000, 0x04000000, 0x08000000, 0x10000011, 0x20000000, 0x40000000)]
          == ["allow"] * 2 + ["refuse"] * 7 and verdict(rules, arch, confined._CLONE3, 0) == "is not there")
    pair = confined._SOCKETPAIR[column]
    # With SOCK_CLOEXEC and SOCK_NONBLOCK, as runtimes ask for it.
    check(f"{machine}: a pair of sockets is allowed only where its ends stay connected", [
        verdict(rules, arch, pair, 1, kind | flags) for flags in (0, 0o2004000) for kind in (1, 5)] == ["allow"] * 4
        and all(verdict(rules, arch, pair, 1, kind | flags) == "refuse" for flags in (0, 0o2004000)
                for kind in range(16) if kind not in (1, 5))
        and all(verdict(rules, arch, pair, family, 1) == "refuse" for family in (0, 2, 10, 16, 30)))
    # i386 (socketcall is 102, socketpair 360), arm, and x32 (its own numbers from 2 ** 30).
    check(f"{machine}: nor by the calls of a 32-bit program", all(
        verdict(rules, other, number, 1, 2) == "kill" for other in (0x40000003, 0x40000028) for number in (102, 288, 360))
        and verdict(rules, arch, 0x40000000 + pair, 1, 1) == "kill")
    check(f"{machine}: the rest is allowed", all(verdict(rules, arch, n) == "allow" for n in (0, 1, 2, 3, 59, 220, 231)))

# ---- what is missing is said, and nothing starts ------------------------------

for why, owner, name, value in (
    ("root", os, "geteuid", lambda: 0),
    ("Linux", sys, "platform", "darwin"), ("processor", confined.platform, "machine", lambda: "riscv64"),
    ("Landlock", landlock, "abi_version", lambda: 2), ("Landlock", landlock, "abi_version", lambda: 0),
    ("native executor", executor, "backend", lambda: "python"),
    ("network", executor, "no_net_kernel_enforcement_available", lambda: False)):  # fmt: skip
    with contextlib.ExitStack() as stack:
        # The ones that are asked first are made to say yes.
        for other, attribute, good in ((landlock, "abi_version", lambda: 7), (executor, "backend", lambda: "rust"),
                                       (executor, "no_net_kernel_enforcement_available", lambda: True),
                                       (os, "geteuid", lambda: 1000), (sys, "platform", "linux"), (confined.platform, "machine", lambda: "x86_64"),
                                       (owner, name, value),
                                       (os, "fork", lambda: check("nothing is started", False))):  # fmt: skip
            stack.enter_context(swapped(other, attribute, good))
        said = refused(confined.start)
    check(f"without this it is refused: {why}", said and why in said, said)


def finish() -> None:
    print(f"{COUNT[0]} checks, {len(FAILS)} failed: {FAILS or 'none'}")
    raise SystemExit(1 if FAILS else 0)


if lacks := confined.missing():
    required = os.environ.get("CODECALC_TEST_CONFINED") == "required"
    print(f"{'FAIL' if required else 'SKIP'} the rest of {pathlib.Path(__file__).name}: {lacks}")
    if required:
        FAILS.append("required")
    finish()

namespaces = refused(lambda: confined.start().close())
if namespaces and "namespaces" in namespaces:
    required = os.environ.get("CODECALC_TEST_CONFINED") == "required"
    print(f"{'FAIL' if required else 'SKIP'} the rest of {pathlib.Path(__file__).name}: {namespaces}")
    if required:
        FAILS.append("required")
    finish()
check("with everything there, it starts", namespaces is None, namespaces)

# ---- a protection that does not hold is noticed before any program ------------

change, mount = confined._change_mounts, confined._mount

for what, owner, name, value in (
    ("what it may not read", landlock, "restrict_self", lambda *_, **__: confined._prctl(38, 1)),
    ("shared memory", confined, "_deny_calls", lambda: None),
    ("local sockets", confined, "_deny_calls", lambda: None),
    ("new namespaces by clone3", confined, "_deny_calls", lambda: None),
    ("new mounts", confined, "_deny_calls", lambda: None),
    ("sockets of others (2)", confined, "_CONNECTED", (1, 2)),
    ("sockets of others (3)", confined, "_CONNECTED", (1, 3)),
    ("shared memory of others", confined, "_NEW", confined._NEW & ~0x08000000),
    ("message queues of others", confined, "_NEW", confined._NEW & ~0x08000000),
    ("semaphores of others", confined, "_NEW", confined._NEW & ~0x08000000),
    ("namespaces of its own", confined, "_into_namespaces", lambda: None),
    ("writing in", confined, "_change_mounts", lambda where, **how: None if how["read_only"] else change(where, **how)),
    ("access times", confined, "_change_mounts", lambda where, **how: None if how["read_only"] else change(where, **how)),
    ("close a program in", confined, "_mount", lambda what, *more: None if what == "tmpfs" else mount(what, *more)),
):  # fmt: skip
    with swapped(confined, "_END_S", 1), swapped(owner, name, value):
        said = refused(confined.start)
    check(f"start tries it for real: {what}", said and what in said, said)

# A mount below a folder that a program may read. It takes a namespace to make one.
BELOW = """
import ctypes, os, pathlib, sys, time
from codecalc.project import confined
top = pathlib.Path(sys.argv[1])
libc = ctypes.CDLL(None, use_errno=True)
user, group = os.geteuid(), os.getegid()
assert libc.unshare(0x10000000 | 0x00020000) == 0
for name, text in (("setgroups", "deny"), ("uid_map", f"{user} {user} 1"), ("gid_map", f"{group} {group} 1")):
    pathlib.Path("/proc/self", name).write_text(text)
confined._mount("none", "/", None, 0x4000 | 0x40000)
confined._mount("tmpfs", str(top / "below"), "tmpfs", 0)
files = [top / "here", top / "below/there"]
def aged():
    for file in files:
        file.write_text("x")
        os.utime(file, (time.time() - 3 * 86400,) * 2)
    return [file.stat().st_atime_ns for file in files]
real, change = confined._readable, confined._change_mounts
confined._readable = lambda: [*real(), str(top)]
confined.LANGUAGES = {"python3": ("python3",)}
aged()
print("looks at", str(files[1]) in confined._old_files([str(top)]).values())
with confined.start() as runner:
    before = aged()
    read = runner.execute("python3", f"for f in {list(map(str, files))}: print(open(f).read())", timeout=20)
    print("read", read["stdout"].split(), "changed", before != [file.stat().st_atime_ns for file in files])
confined._change_mounts = lambda where, **how: change(where, **{**how, "all_below": False})
for hide in (False, True):
    aged()
    if hide:        # Only the access times are left to tell it.
        mounts = confined._mounts
        confined._mounts = lambda: [(where, "ro") for where, _ in mounts()]
    try:
        confined.start()
        print("started")
    except confined.CannotConfine as exc:
        print("refused", exc)
"""
top = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-below-"))
(top / "below").mkdir()
done = subprocess.run([sys.executable, "-c", BELOW, str(top)], capture_output=True, text=True, check=False, timeout=300,
                      env=os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)})
said = done.stdout.splitlines() + [done.stderr] * 5
check("the trial reads a file in a mount below, too", said[0] == "looks at True", said)
check("what a program reads there keeps its access time", said[1] == "read ['x', 'x'] changed False", said)
check("a mount below that stays writable is noticed", said[2].startswith("refused") and "writing in" in said[2], said)
check("... by the access time alone as well", said[3].startswith("refused") and "access times" in said[3]
      and "writing in" not in said[3], said)

# ---- the languages are looked at like that, too --------------------------------

place = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-path-"))
if node := shutil.which("node"):
    # As rustup does it: asked for its version, it gets something first.
    (place / "node").write_text(f'#!/bin/sh\n[ "$1" = --version ] && touch {place}/fetched\nexec {node} "$@"\n')
    (place / "node").chmod(0o755)
program = pathlib.Path(executor._rust)
done = subprocess.run([sys.executable, "-c", (
    "from codecalc.project import confined\nconfined.LANGUAGES = {'node': ('node',), 'python3': ('python3',)}\n"
    "with confined.start() as runner: print(sorted(runner.languages.values()), runner.unable)")],
    capture_output=True, text=True, check=False, timeout=300, cwd=program.parent,
    env=os.environ | {"PYTHONPATH": os.pathsep.join(sys.path), "PATH": f"{place}:{os.environ['PATH']}", "CODECALC_EXEC_BIN": f"./{program.name}"})
check("an executor that was named from the present folder is found", "'3." in done.stdout or "Python 3" in done.stdout, done)
if node:
    check("asking for a version changes nothing outside", not (place / "fetched").exists() and "unknown" not in done.stdout
          and "{}" in done.stdout, done)

# A made-up rustup: its `rustc` finds the real one by a default, if there is one, and
# would rather have what the present folder names.
if rustc := shutil.which("rustc"):
    made, folder = (pathlib.Path(tempfile.mkdtemp(prefix=f"codecalc-{name}-")) for name in ("rustup", "folder"))
    (made / "bin").mkdir()
    (made / "bin/rustc").write_text("""#!/bin/sh
if [ -f rust-toolchain.toml ]; then echo "error: the folder chooses" >&2; exit 1; fi
if [ -z "$RUSTUP_TOOLCHAIN" ] && [ ! -f "$RUSTUP_HOME/default" ]; then
  echo "error: rustup could not choose a version" >&2; exit 1; fi
exec "$RUSTUP_HOME/toolchains/${RUSTUP_TOOLCHAIN:-made}/bin/rustc" "$@"
""")
    (made / "toolchains/made/bin").mkdir(parents=True)
    (made / "toolchains/made/bin/rustc").write_text(f"""#!/bin/sh
case "$*" in "--print sysroot") echo {made}/toolchains/made;; --version) echo "rustc 9.8.7";; *) exec {rustc} "$@";; esac
""")
    for script in made.glob("**/rustc"):
        script.chmod(0o755)
    (folder / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "9.9.9"\n')
    # What the real one behind it needs is not in the made-up home.
    real = subprocess.run([rustc, "--print", "sysroot"], capture_output=True, text=True, check=False, cwd="/").stdout.strip()
    (made / "toolchains/made/bin/rustc").write_text((made / "toolchains/made/bin/rustc").read_text().replace(f"exec {rustc} ", f"exec {real}/bin/rustc "))
    TRY = ("from codecalc.project import confined\nconfined.LANGUAGES = {'rust': ('rustc', 'cc', 'ld'), 'python3': ('python3',)}\n"
           f"readable = confined._readable\nconfined._readable = lambda: [*readable(), {real!r}]\n"
           "with confined.start() as runner: print(runner.languages.get('rust'), runner.unable)")
    clean = {name: value for name, value in os.environ.items() if not name.startswith("RUSTUP_")}
    for what, more, default, wanted in (("the default", {}, True, "9.8.7"), ("the one that the user names", {"RUSTUP_TOOLCHAIN": "made"}, False, "9.8.7"),
                                        ("none, and says what to do", {}, False, "rustup default stable")):  # fmt: skip
        (made / "default").unlink(missing_ok=True)
        if default:
            (made / "default").touch()
        done = subprocess.run([sys.executable, "-c", TRY], capture_output=True, text=True, check=False, timeout=300, cwd=folder,
                              env=clean | more | {"PYTHONPATH": os.pathsep.join(sys.path), "RUSTUP_HOME": str(made), "PATH": f"{made}/bin:{os.environ['PATH']}"})
        check(f"of rustup's toolchains it takes {what}, and not the folder's", wanted in done.stdout and "folder chooses" not in done.stdout, done)

# ---- programs that try ---------------------------------------------------------

SECRET = "left-" + secrets.token_hex(12)
# This user's toolchain stays the same when the home folder is another one.
if (rustup := pathlib.Path.home() / ".rustup").is_dir():
    os.environ.setdefault("RUSTUP_HOME", str(rustup))
home = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-user-"))
os.environ["HOME"] = str(home)
(home / "own").write_text("x")
places = [str(p) for p in (home, "/tmp", "/var/tmp", "/dev/shm", REPO_ROOT, tempfile.gettempdir(), "/run/lock")]  # noqa: S108

LEAVES = f"""
import ctypes, os, socket, sys, time
S = {SECRET!r}
got = []
def tries(name, work):
    try:
        work()
    except (OSError, AttributeError):
        return
    got.append(name)
libc = ctypes.CDLL(None, use_errno=True)
def call(name, *args):
    if getattr(libc, name)(*args) == -1:
        raise OSError(name)
for place in {places!r} + ["../..", "../../.."]:
    tries("file in " + place, lambda: open(os.path.join(place, S), "w").write(S))
    tries("folder in " + place, lambda: os.mkdir(os.path.join(place, S + ".d")))
    tries("link in " + place, lambda: os.symlink(S, os.path.join(place, S + ".l")))
own = {str(home / "own")!r}
tries("append", lambda: open(own, "a").write(S))
tries("truncate", lambda: os.truncate(own, 7))
tries("mode", lambda: os.chmod(own, 0o640))
tries("times", lambda: os.utime(own, (1, 1)))
tries("attribute", lambda: os.setxattr(own, "user.x", S.encode()))
tries("rename", lambda: os.rename(own, own + S))
tries("shared memory", lambda: call("shmget", 0x5ec, 4096, 0o1666))
tries("message queue", lambda: call("msgget", 0x5ec, 0o1666))
tries("semaphores", lambda: call("semget", 0x5ec, 1, 0o1666))
tries("abstract socket", lambda: socket.socket(socket.AF_UNIX).bind("\\0" + S))
tries("network", lambda: socket.create_connection(("127.0.0.1", 9), 1))
for part in ("mem", "fd/0"):
    tries(part + " of another", lambda: open("/proc/{os.getpid()}/" + part, "rb").read(1))
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        for fd in range(3):
            os.close(fd)
        time.sleep(600)
    os._exit(0)
print("GOT", got)
"""

LOOKS = f"""
import os
S = {SECRET[:12]!r} + {SECRET[12:]!r}
seen = []
for top in {places!r}:
    for folder, names, files in os.walk(top):
        seen += [os.path.join(folder, n) for n in names + files if S in n]
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        if S in open(f"/proc/{{pid}}/cmdline").read(): seen.append(pid)
    except OSError: pass
print("SEEN", seen)
"""


def stays() -> list[int]:
    """Processes below this one, the runner aside."""
    return [pid for pid in confined._below(os.getpid()) if pid != runner_pid]


runner = confined.start()
runner_pid = runner.pid
check("Python at least runs here under all the rules", "python3" in runner.languages, runner.unable)
print("languages:", runner.languages, runner.unable)
for language, why in runner.unable.items():
    check(f"{language} is left out only because it is not installed", "not installed" in why, why)

def state() -> list[tuple[int, int]]:
    return [(about.st_mode, about.st_mtime_ns) for about in (home.stat(), (home / "own").stat())]


before = state()
raw = runner.execute("python3", LEAVES, timeout=20)
check("a program that tries these ways gets none of them", raw.get("stdout", "").strip() == "GOT []", raw)
check("... no process", not stays(), stays())
check("... the user's file is as it was", state() == before
      and (home / "own").read_text() == "x")
raw = runner.execute("python3", LOOKS, timeout=20)
check("... and the next program finds nothing", raw.get("stdout", "").strip() == "SEEN []", raw)
found = [str(p) for top in places for p in pathlib.Path(top).glob(f"*{SECRET}*")]
check("... nor does anybody else", not found, found)

raw = runner.execute("python3", "import os\nopen(os.path.expanduser('~/kept'), 'w').write('x')\n"
                     "open(os.environ['TMPDIR'] + '/kept', 'w').write('x')\nprint(os.path.expanduser('~'))", timeout=20)
its_home = pathlib.Path(raw["stdout"].strip())
check("its home and its temporary folder are new, and what is in them was never on the disk", raw["ok"] and its_home != home
      and not list(its_home.iterdir()), raw)
raw = runner.execute("python3", "import os\nprint(os.path.exists(os.path.expanduser('~/kept')), sorted(os.environ))\n"
                     "print([f for f in os.listdir('/proc/self/fd') if int(f) > 3])", timeout=20)
check("... for the next one too", raw["stdout"].startswith("False"), raw)
check("a program has no file of the command open", raw["stdout"].splitlines()[1] == "[]", raw)
# What an earlier program of this user made, and left without holding it open.
USES = """
import ctypes, sys
from ctypes import c_long, c_ssize_t
libc = ctypes.CDLL(None)
libc.shmat.restype = c_ssize_t
at = libc.shmat({memory}, None, 0)
if at != -1: ctypes.memmove(at, b"left", 4)
sent = libc.msgsnd({queue}, (c_long * 2)(1, 7), 8, 0o4000)
told = libc.semctl({semaphore}, 0, 16, 7)
print(at == -1, sent == -1, told == -1)
print(sum(len(open("/proc/sysvipc/" + kind).readlines()) - 1 for kind in ("shm", "msg", "sem")))"""
libc = ctypes.CDLL(None, use_errno=True)
libc.shmat.restype = ctypes.c_ssize_t
with confined._shared_objects() as shared:
    numbers = {"memory": shared["shared memory"], "queue": shared["message queues"], "semaphore": shared["semaphores"]}
    raw = runner.execute("python3", USES.format(**numbers), timeout=20)
    refusals = raw["stdout"].split()
    at = libc.shmat(numbers["memory"], None, 0)
    check("shared memory that others made cannot be used", refusals[:1] == ["True"] and ctypes.string_at(at, 4) == bytes(4), raw)
    libc.shmdt(ctypes.c_void_p(at))
    check("... nor a message queue", refusals[1:2] == ["True"] and libc.msgrcv(
        numbers["queue"], (ctypes.c_long * 2)(), 8, 0, 0o4000) == -1, raw)
    check("... nor a semaphore", refusals[2:3] == ["True"] and libc.semctl(numbers["semaphore"], 0, 12) == 0, raw)     # GETVAL
    check("... and a program does not see that there are any", refusals[3:] == ["0"], raw)
    # The same by this test itself, so that the ones above mean something.
    done = subprocess.run([sys.executable, "-c", USES.format(**numbers)], capture_output=True, text=True, check=False)
    check("... which a program that is not closed in can do", done.stdout.split()[:3] == ["False"] * 3, done)

# Somebody outside listens, by a path and by a name without one, and so does the
# system's log. A program has only pairs of its own.
SENDS = """
import ctypes, os, socket, sys
said = []
for kind in (1, 2, 3, 4, 5):
    try:
        end, other = socket.socketpair(socket.AF_UNIX, kind)
    except OSError as exc:
        said.append((kind, exc.errno))
        continue
    for where in {places!r}:
        for send in (lambda: end.sendto(b"{text}", where), lambda: end.connect(where),
                     lambda: end.sendmsg([b"{text}"], [], 0, where), lambda: (other.close(), end.sendto(b"{text}", where))):
            try:
                send()
                # A kind that stays connected gives it to the other end, whatever the address.
                said.append((kind, "sent" if kind in (2, 3, 4) else "to itself"))
            except OSError:
                pass
print(sorted(set(said)))"""
heard = tempfile.mkdtemp(prefix="codecalc-hears-")
names = [f"{heard}/socket", "\0codecalc-" + secrets.token_hex(8)]
listening = []
for name in names:
    one = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    one.bind(name)
    one.setblocking(False)
    listening.append(one)


def arrived() -> list[bytes]:
    found = []
    for one in listening:
        with contextlib.suppress(BlockingIOError):
            while True:
                found.append(one.recv(100))
    return found


text = "sent-" + secrets.token_hex(8)
logs = [str(path) for path in map(pathlib.Path, ("/dev/log", "/run/systemd/journal/dev-log")) if path.exists()]
raw = runner.execute("python3", SENDS.format(places=[*names, *logs], text=text), timeout=20)
check("a program gets no pair of sockets that could send elsewhere", all(
    f"({kind}, 1)" in raw["stdout"] for kind in (2, 3, 4)) and "'sent'" not in raw["stdout"], raw)
check("... and nothing arrives outside", not arrived())
if shutil.which("journalctl"):
    log = subprocess.run(["journalctl", "--since", "-5min", "--no-pager"], capture_output=True, text=True, check=False).stdout
    check("... nor in the system's log, as far as this user can read it", text not in log)
# The same by a program that is not closed in, but not to the real log.
subprocess.run([sys.executable, "-c", SENDS.format(places=names, text=text)], capture_output=True, check=False)
check("... which does arrive from a program that is not closed in", arrived().count(text.encode()) >= 2)
if os.uname().machine == "x86_64":
    # mov eax, 102 (socketcall); int 0x80; ret
    raw = runner.execute("python3", """
import ctypes, mmap
page = mmap.mmap(-1, 4096, prot=7)
page.write(bytes.fromhex("b866000000cd80c3"))
print("before", flush=True)
ctypes.CFUNCTYPE(ctypes.c_int)(ctypes.addressof(ctypes.c_char.from_buffer(page)))()
print("after")""", timeout=20)
    check("a 32-bit call for a socket ends the program", raw["stdout"] == "before\n" and not raw["ok"], raw)

# Threads and processes, which every runtime starts in a way of its own, and a
# namespace, which none of them may make.
STARTS = {
    "python3": """
import ctypes, subprocess, threading
said = []
t = threading.Thread(target=lambda: said.append("thread")); t.start(); t.join()
said.append(subprocess.run(["echo", "process"], capture_output=True, text=True).stdout.strip())
said.append(["namespace", "none"][ctypes.CDLL(None).unshare(0x10000000) != 0])
print(*said)""",
    "node": """
const { spawnSync } = require("child_process");
const { Worker } = require("worker_threads");
const w = new Worker('require("worker_threads").parentPort.postMessage("thread")', { eval: true });
w.on("message", (m) => console.log(m, spawnSync("echo", ["process"]).stdout.toString().trim(),
  spawnSync("unshare", ["--user", "true"]).status === 0 ? "namespace" : "none"));""",
    "go": """
package main

import ("fmt"; "os/exec"; "strings"; "syscall")

func main() {
	c := make(chan string)
	go func() { c <- "thread" }()
	out, _ := exec.Command("echo", "process").Output()
	made := exec.Command("true")
	made.SysProcAttr = &syscall.SysProcAttr{Cloneflags: syscall.CLONE_NEWUSER}
	last := "none"
	if made.Run() == nil { last = "namespace" }
	fmt.Println(<-c, strings.TrimSpace(string(out)), last)
}""",
    "rust": """
extern "C" { fn unshare(flags: i32) -> i32; }
fn main() {
    let t = std::thread::spawn(|| "thread").join().unwrap();
    let out = std::process::Command::new("echo").arg("process").output().unwrap();
    let made = unsafe { unshare(0x10000000) } == 0;
    println!("{} {} {}", t, String::from_utf8_lossy(&out.stdout).trim(), if made { "namespace" } else { "none" });
}""",
    "elixir": """
me = self()
spawn(fn -> send(me, "thread") end)
t = receive do x -> x end
{out, 0} = System.cmd("echo", ["process"])
{_, made} = System.cmd("unshare", ["--user", "true"], stderr_to_stdout: true)
IO.puts("#{t} #{String.trim(out)} #{if made == 0, do: "namespace", else: "none"}")""",
}
for language in runner.languages:
    raw = runner.execute(language, STARTS[language], timeout=60)
    check(f"{language} starts threads and processes, and makes no namespace", (raw.get("stdout") or "").strip() == "thread process none", raw)
raw = runner.execute("python3", """
import ctypes, errno, os
libc = ctypes.CDLL(None, use_errno=True)
said = []
for name, args in {"mount": (b"none", b"/", None, 0x4000 | 0x40000, None), "umount2": (os.environ["HOME"].encode(), 2),
                   "setns": (0, 0), "chroot": (b".",)}.items():
    said.append(getattr(libc, name)(*args) == -1 and ctypes.get_errno() == errno.EPERM)
print(all(said), os.getppid(), sorted(int(p) for p in os.listdir("/proc") if p.isdigit())[0],
      open("/proc/self/status").read().split("CapEff:")[1].split()[0])""", timeout=20)
check("a program changes no mount, has no right to, and sees no process from outside", raw["stdout"].split()[0::3]
      == ["True", "0" * 16] and raw["stdout"].split()[2] == "1", raw)

raw = runner.execute("python3", "import os\nos.makedirs('a/b')\nopen('a/b/c', 'w').close()\n"
                     "for _ in range(5000):\n    os.mkdir('d')\n    os.chdir('d')\n"
                     "open('last', 'w').write('x')\nos.mkdir('closed', 0)\nprint(1)", timeout=20)
check("nothing is left of folders in folders in folders", raw["ok"] and not list(pathlib.Path(tempfile.gettempdir()).glob("codecalc-owner-*/run/*")), raw)

start = time.monotonic()
raw = runner.execute("python3", "import os, signal, time\nfor s in (15, 1, 2): signal.signal(s, signal.SIG_IGN)\n"
                     "os.fork()\nwhile True: time.sleep(1)", timeout=2)
check("one that hangs is ended", raw.get("timed_out") and time.monotonic() - start < 30 and not stays(), raw)
raw = runner.execute("python3", "import os\nfor _ in range(40):\n    if os.fork() == 0:\n        os.setsid()\n"
                     "        os.fork()\n        while True: pass\nprint('ok')", timeout=5)
check("many processes, each in a session of its own, are ended", not stays(), stays())
raw = runner.execute("python3", "import os\nfor _ in range(200):\n    if os.fork() == 0:\n        os.setsid()\n"
                     "        while True:\n            try:\n                if os.fork(): os._exit(0)\n"
                     "            except OSError: pass\nprint('ok')", timeout=5)
check("... nor do those stay that are always other ones", not stays(), stays())
raw = runner.execute("python3", "print('x' * 10)\nwith open('big', 'wb') as f:\n    for _ in range(3000): f.write(b'x' * 1_000_000)",
                     timeout=60)
check("a program cannot fill the memory with files", not raw["ok"], raw)
raw = runner.execute("python3", f"import os, signal\nfor pid in ({runner_pid}, {os.getpid()}, 1):\n"
                     "    try: os.kill(pid, signal.SIGKILL)\n    except OSError: pass\nprint('still here')", timeout=5)
check("a program cannot end the runner, the command, nor the first process of its own", raw["stdout"] == "still here\n"
      and pathlib.Path(f"/proc/{runner_pid}").exists(), raw)
raw = runner.execute("python3", "import os, signal, time\ntry: os.kill(os.getppid(), signal.SIGKILL)\n"
                     "except OSError: pass\ntime.sleep(1)", timeout=5)
check("one that ends what started it gives no answer, and that is all", not raw["ok"] and not stays(), raw)
raw = runner.execute("python3", "print('x' * 50_000_000)", timeout=20)
check("endless output is cut", len(raw.get("stdout") or "") < 5_000_000, raw.get("error"))
raw = runner.execute("python3", "print(6 * 7)", timeout=20)
check("... and afterwards the next one runs as ever", raw["ok"] and raw["stdout"] == "42\n", raw)

check("a reply that is not one is no reply", confined._cleaned("x") is None and confined._cleaned(
    {"ok": 1, "stdout": ["x"], "more": 1, "exit_code": "0", "unenforced": [1]}) == {"exit_code": None, "unenforced": ["1"]})
runner.close()
check("the runner ends with the command, and deletes its folder", not confined._below(os.getpid())
      and not list(pathlib.Path(tempfile.gettempdir()).glob("codecalc-owner-*")))
check("afterwards it says so", "has ended" in (refused(lambda: runner.execute("python3", "1", timeout=1)) or ""))

# The command is killed while a program runs.
command = subprocess.Popen([sys.executable, "-c", ("from codecalc.project import confined\nr = confined.start()\n"
                            "print('up', flush=True)\nr.execute('python3', 'while True: pass', timeout=300)")],
                           stdout=subprocess.PIPE, text=True, env=os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)})
command.stdout.readline()
time.sleep(1)
below = confined._below(command.pid)
command.kill()
command.wait()
until = time.monotonic() + 20
while any(pathlib.Path(f"/proc/{pid}").exists() for pid in below) and time.monotonic() < until:
    time.sleep(0.05)
check("a command that is killed takes the program with it", below and not any(
    pathlib.Path(f"/proc/{pid}").exists() for pid in below), below)
finish()
