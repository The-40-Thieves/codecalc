"""Which key may be where. A machine keeps a guest's key in a file that only its
user can read; the full key is typed for one command and is in no file, argument
or environment, and the process that has it is closed to others.

Whose key it is, only a database can say: test_project_guests.py.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import getpass
import os
import pathlib
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT)]

from _frames import in_frames
from _project_db import stop_after

from codecalc import sessions
from codecalc.project import _macos, errors, keys
from codecalc.project.database import Address, Database
from codecalc.project.secret import Secret

FAILS: list[str] = []
COUNT = [0]
stop_after()
PASSWORD = "pä%ss w0rd/@:" + secrets.token_hex(16)
#: The end of it reads the same in every spelling.
TAIL = PASSWORD[-32:]
wrong = f"mysql://owner:{PASSWORD}@h/d"


def check(name: str, cond: object, detail: object = "") -> None:
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {'' if cond else detail}", flush=True)
    if not cond:
        FAILS.append(name)


def raised(work) -> BaseException | None:
    try:
        work()
    except Exception as exc:
        return exc
    return None


@contextlib.contextmanager
def swapped(where: object, name: str, value: object):
    """`where.name` is `value` inside; a name that was not there is gone after."""
    missing = object()
    before = getattr(where, name, missing)
    setattr(where, name, value)
    try:
        yield
    finally:
        if before is missing:
            delattr(where, name)
        else:
            setattr(where, name, before)


address = Address(host="127.0.0.1", port=1, database="d", user="owner", password=Secret(PASSWORD), tls=False)
project = uuid.uuid4()

guest = keys.Guest(uuid.uuid4(), "r", address)


def full(*_: object) -> None:
    raise OSError(errno.ENOSPC, "no space left on device")


home = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-home-"))
os.environ["HOME"] = os.environ["USERPROFILE"] = str(home)
given = home / "given"
given.touch(0o600)

# ---- one kind of stored key, and one place that takes the other -------------

sources = {path.relative_to(REPO_ROOT / "codecalc").as_posix(): path.read_text(encoding="utf-8")
           for path in (REPO_ROOT / "codecalc").rglob("*.py")}
users = sorted(name for name, text in sources.items() if "owner_key" in text or "OwnerDatabase(" in text)
# owner.py is the command line of a person, and only server.main leads there.
check("nothing in codecalc asks for the full key by itself, no tool above all", users == ["project/keys.py", "project/owner.py"], users)
leads = [line.strip() for name, text in sources.items() if name != "project/owner.py" for line in text.splitlines()
         if "project.owner" in line or ("import" in line and "owner" in line)]
check("... and only the command line leads to the commands that do", leads == ["from .project import owner"]
      and "owner.main" in sources["server.py"].rpartition("\ndef main()")[2], leads)
asked = []


def refuse(*_: object) -> None:
    asked.append(1)
    raise keys.FullKeyRefused("no")


given.write_text(address.url().reveal(), encoding="utf-8")
with swapped(keys, "allow", refuse), swapped(getpass, "getpass", lambda prompt: address.url().reveal()):
    os.environ["CODECALC_TEST_ADDRESS"] = address.url().reveal()
    for name, work in {"stored": lambda: keys.save(project, address), "taken from a file": lambda: keys.from_file(given),
                       "taken from a variable": lambda: keys.from_environment("CODECALC_TEST_ADDRESS"),
                       "taken from a prompt": keys.from_prompt}.items():
        check(f"a key that is not a guest's is not {name}", isinstance(raised(work), keys.FullKeyRefused))
check("... and all of them ask whose it is", len(asked) == 4 and keys.stored() == ()
      and "CODECALC_TEST_ADDRESS" not in os.environ, asked)
exc = raised(lambda: keys.save(project, address))
check("without the database nobody can tell, so it is not a yes", isinstance(exc, errors.Unavailable)
      or type(exc).__name__ == "MissingExtra", exc)

# ---- the real files, on every system ---------------------------------------
# Which key it is has its test with a database, in test_project_guests.py.


def others_may(path: pathlib.Path, *, read: bool) -> None:
    if sys.platform == "win32":
        what = ("/grant", "*S-1-1-0:R") if read else ("/remove", "*S-1-1-0")
        subprocess.run(["icacls", str(path), *what], check=True, capture_output=True, timeout=60)
    else:
        path.chmod(path.stat().st_mode | 0o044 if read else path.stat().st_mode & ~0o077)


with swapped(keys, "allow", lambda *_: None):
    given.write_text(address.url().reveal(), encoding="utf-8")
    said = keys.save(project, address)
    check("a key is stored, and it is said what that means", said and "could read" in said, said)
    file = home / ".codecalc" / "keys" / f"{project}.key"
    if sys.platform == "win32":
        shown = [subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True, timeout=60).stdout
                 for path in (file, file.parent)]
        check("Windows says that one account has rights on the file, and one on the folder, and none is inherited",
              all(text.count(":(") == 1 and "(I)" not in text for text in shown), shown)
        check("... and it is this user", os.environ.get("USERNAME", "").lower() in shown[0].lower(), shown)
    else:
        check("only its owner can read it", file.stat().st_mode & 0o777 == 0o600
              and file.parent.stat().st_mode & 0o777 == 0o700)
    check("it is read again", keys.load(project) == address and keys.stored() == (project,))
    check("storing again replaces it, and says nothing", keys.save(project, address) is None
          and keys.load(project) == address and len(list(file.parent.glob("*.key"))) == 1)
    others_may(file, read=True)
    check("a key that others can read is refused", isinstance(raised(lambda: keys.load(project)), keys.KeyFileUnsafe))
    others_may(file, read=False)
    others_may(file.parent, read=True)
    check("so is one in a folder that they can read", isinstance(raised(lambda: keys.load(project)), keys.KeyFileUnsafe))
    others_may(file.parent, read=False)
    check("a file that a person made is taken", keys.from_file(given) == address)
    others_may(given, read=True)
    check("... but not one that everybody can read", isinstance(raised(lambda: keys.from_file(given)), keys.KeyFileUnsafe))
    others_may(given, read=False)
    if sys.platform == "win32":
        base = home / ".codecalc"
        others_may(base, read=True)
        check("nor is a key stored where others may use the folder above", isinstance(raised(
            lambda: keys.save(project, address)), keys.KeyFileUnsafe))
        others_may(base, read=False)
    # As Windows does while somebody has the old file open.
    real_replace, refusals = pathlib.Path.replace, []

    def busy(self, target):
        refusals.append(1)
        if len(refusals) <= busy.times:
            raise PermissionError(13, "in use")
        return real_replace(self, target)

    with swapped(pathlib.Path, "replace", busy):
        busy.times = 2
        check("a key file that is in use for a moment is replaced all the same", raised(
            lambda: keys.save(project, address)) is None and len(refusals) == 3)
        refusals.clear()
        busy.times = 1000
        exc = raised(lambda: keys.save(project, address))
        check("... and one that stays in use is an error of ours, which leaves nothing behind", isinstance(exc, errors.TimedOut)
              and not list(file.parent.glob("*.new-*")), (exc, list(file.parent.iterdir())))
    check("... and the old key is still there", keys.load(project) == address)
    keys.hand_over(guest, home / "invitation")
    check("an invitation is written, for this user only", keys.from_file(home / "invitation") == address)
    check("... and replaces nothing", isinstance(raised(lambda: keys.hand_over(guest, home / "invitation")), FileExistsError))
    check("a key is forgotten", keys.forget(project) and keys.stored() == () and not file.exists())
    # Listed, and then somebody else is quicker.
    listed, keys._files = keys._files, lambda folder: iter([(project, file)])
    check("... but not by who comes second", keys.forget(project) is False)
    keys._files = listed
    (home / "invitation").unlink()
shutil.rmtree(home / ".codecalc")

# ---- what a connection error says ------------------------------------------

for name, bad in {"a closed port": address,
                  "no such host": Address(host="nowhere.invalid", port=5432, database="d", user="owner",
                                          password=Secret(PASSWORD))}.items():
    exc = raised(lambda bad=bad: Database(bad, connect_timeout_s=5).transaction().__enter__())
    text = "".join(traceback.format_exception(exc)) + repr(exc) + repr(vars(exc)) + repr(bad)
    parts = [PASSWORD[i:i + 6] for i in range(len(PASSWORD) - 5) if PASSWORD[i:i + 6] in text]
    check(f"an error about {name} shows no part of the key",
          (isinstance(exc, errors.Unavailable) or type(exc).__name__ == "MissingExtra") and not parts, (exc, parts))

if sys.platform == "win32":
    print("SKIP the rest: modes, terminals and /proc are not there on Windows")
    shutil.rmtree(home, ignore_errors=True)
    print(f"=== {COUNT[0] - len(FAILS)} passed, {len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)

# ---- files, folders and mistakes, where there are modes ---------------------

backend = "posix"
with swapped(keys, "allow", lambda *_: None):
    keys.save(project, address)
    file = home / ".codecalc" / "keys" / f"{project}.key"
    # What the file may look like.
    file.chmod(0o640)
    check("a key file open to others is refused", isinstance(raised(lambda: keys.load(project)),
                                                             keys.KeyFileUnsafe))
    file.chmod(0o600)
    aside = home / "aside"
    file.rename(aside)
    file.symlink_to(aside)
    check("so is a link", isinstance(raised(lambda: keys.load(project)), keys.KeyFileUnsafe))
    file.unlink()
    aside.unlink()
    os.mkfifo(file, 0o600)
    check("so is anything but a file", isinstance(raised(lambda: keys.load(project)), keys.KeyFileUnsafe))
    file.unlink()
    check("no key is NotFound", isinstance(raised(lambda: keys.load(project)), errors.NotFound))
    file.write_bytes(b"\xff" + PASSWORD.encode())
    file.chmod(0o600)
    exc = raised(lambda: keys.load(project))
    check("a broken file is refused without its text", isinstance(exc, errors.AddressInvalid)
          and PASSWORD[-32:] not in "".join(traceback.format_exception(exc)) + repr(exc.__context__), exc)
    file.parent.chmod(0o755)
    check("a folder open to others is refused", isinstance(raised(lambda: keys.save(project, address)),
                                                           keys.KeyFileUnsafe))
    file.parent.chmod(0o700)
    base = file.parent.parent
    base.chmod(0o775)
    keys.save(project, address)
    check("a ~/.codecalc that a umask of 0002 made is repaired", base.stat().st_mode & 0o777 == 0o755)
    base.rename(home / "real")
    base.symlink_to(home / "real")
    check("one that is a link is refused", isinstance(raised(lambda: keys.save(project, address)),
                                                      keys.KeyFileUnsafe))
    base.unlink()
    (home / "real").rename(base)

    # Somebody of the same group puts a link there after it was looked at.
    victim, look = home / "victim", keys._check
    victim.mkdir()
    victim.chmod(0o775)
    base.chmod(0o775)

    def swap(path: pathlib.Path, *rest: object, look=look, base=base, victim=victim) -> None:
        look(path, *rest)
        if path == base and not base.is_symlink():
            base.rename(home / "real")
            base.symlink_to(victim)

    with swapped(keys, "_check", swap):
        exc = raised(lambda: keys.save(project, address))
    check("a link that is put there in between changes nothing elsewhere", isinstance(exc, keys.KeyFileUnsafe)
          and victim.stat().st_mode & 0o777 == 0o775 and list(victim.iterdir()) == [], (exc, list(victim.iterdir())))
    base.unlink()
    (home / "real").rename(base)
    base.chmod(0o755)
    shutil.rmtree(victim)

    # A save that was killed, or that finds the disk full.
    half = file.parent / f"{project}.new-0123"
    file.replace(half)
    check("a key from a save that was killed counts as stored", keys.stored() == (project,))
    check("and is forgotten with the rest", keys.forget(project) and not half.exists())
    half.write_text("x")
    keys.save(project, address)
    check("and removed by the next save", [p.name for p in file.parent.iterdir()] == [file.name])
    with swapped(os, "fsync", full):
        for name, work in {"an invitation": lambda: keys.hand_over(guest, home / "invitation"),
                           "a key": lambda: keys.save(project, address)}.items():
            check(f"{name} on a full disk is an error", isinstance(raised(work), OSError))
    check("and leaves no half file", not (home / "invitation").exists()
          and [p.name for p in file.parent.iterdir()] == [file.name])
    check("nor harms the key that was there", keys.load(project) == address)
    with swapped(sessions, "SESSION_ROOT", home / ".codecalc"):
        check("so is one that programs under test may read",
              isinstance(raised(lambda: keys.save(project, address)), keys.KeyFileUnsafe))
    check("a key can be forgotten", keys.forget(project) and keys.stored() == ())

    # Taking a key from a person.
    given.write_text(address.url().reveal() + "\n", encoding="utf-8")
    check("from a file", keys.from_file(given) == address and given.exists())
    given.chmod(0o644)
    check("not from one that others can read", isinstance(raised(lambda: keys.from_file(given)),
                                                          keys.KeyFileUnsafe))
    given.chmod(0o600)
    os.environ["CODECALC_TEST_ADDRESS"] = address.url().reveal()
    check("from a variable, which is then gone", keys.from_environment("CODECALC_TEST_ADDRESS") == address
          and "CODECALC_TEST_ADDRESS" not in os.environ)
    check("an empty one is refused", isinstance(raised(lambda: keys._given("  ").address()),
                                                      errors.AddressInvalid))

    # What a report with the variables of every function would show.
    given.write_text(wrong)
    for name, work in {
        "a file": lambda: keys.from_file(given),
        "a variable": lambda: (os.environ.__setitem__("CODECALC_TEST_ADDRESS", wrong),
                               keys.from_environment("CODECALC_TEST_ADDRESS")),
        "a prompt": keys.from_prompt,
        "a stored key": lambda: keys.load(project),
        "storing": lambda: keys.save(project, address),
        "handing over": lambda: keys.hand_over(guest, home / "none" / "x"),
        "a variable that is no text": lambda: keys._given(wrong + "\udcff").address(),
    }.items():
        if name == "a stored key":
            file.write_text(wrong)
        with swapped(getpass, "getpass", lambda prompt: wrong), swapped(os, "fsync", full):
            exc = raised(work)
        check(f"an error about {name} keeps the key out of every variable",
              exc is not None and TAIL not in repr(exc) and in_frames(exc, TAIL, __file__) == [],
              (repr(exc), in_frames(exc, TAIL, __file__)))
    keys.forget(project)

# ---- macOS: an access list beside the mode ----------------------------------

ALLOW, DENY, READ, WRITE = 1, 2, 1 << 1, 1 << 2
MINE, OTHER = b"m" * 16, b"o" * 16


class StandIn:
    """The calls of macOS that `_macos` makes. `lists(fd)` gives a file's entries as (tag, whose, rights),
    None for no list, or the number of an error."""

    def __init__(self, lists) -> None:
        self.lists, self.held, self.out = lists, {}, set()

    def _new(self, thing: object) -> int:
        at = 1000 + len(self.held)
        self.held[at] = thing
        self.out.add(at)
        return at

    def acl_get_fd_np(self, fd: int, kind: int):
        found = errno.EINVAL if kind != 0x100 else self.lists(fd)
        if found is None or isinstance(found, int):
            ctypes.set_errno(found or errno.ENOENT)
            return None
        return self._new([found, -1])

    def acl_get_entry(self, held: int, which: int, to) -> int:
        entries, at = self.held[held]
        at = {0: 0, -1: at + 1}[which]
        if at >= len(entries):
            ctypes.set_errno(errno.EINVAL)
            return -1
        self.held[held][1] = at
        to._obj.value = self._new(entries[at])
        self.out.remove(to._obj.value)      # part of the list
        return 0

    def acl_get_tag_type(self, entry, to) -> int:
        to._obj.value = self.held[entry.value][0]
        return 0

    def acl_get_permset_mask_np(self, entry, to) -> int:
        to._obj.value = self.held[entry.value][2]
        return 0

    def acl_get_qualifier(self, entry) -> int:
        text = ctypes.create_string_buffer(self.held[entry.value][1], 16)
        self.held[ctypes.addressof(text)] = text
        self.out.add(ctypes.addressof(text))
        return ctypes.addressof(text)

    def mbr_uid_to_uuid(self, uid: int, to) -> int:
        to.raw = MINE if uid == os.geteuid() else OTHER
        return 0

    def acl_free(self, at: int) -> int:
        self.out.remove(at)
        return 0


@contextlib.contextmanager
def on_macos(lists):
    api = StandIn(lists)
    with swapped(sys, "platform", "darwin"), swapped(_macos, "_api", lambda: api):
        yield
    check("  ... what the system lent is given back", not api.out, api.out)


def listed_at(path: pathlib.Path, found: object):
    """`found` is the list of what is at `path` now, and nothing else has one."""
    at = path.stat().st_ino
    return lambda fd: found if os.fstat(fd).st_ino == at else None


def refused(name: str, work, command: pathlib.Path | None) -> None:
    exc = raised(work)
    check(name, isinstance(exc, keys.KeyFileUnsafe)
          and (command is None or str(exc).endswith(f"chmod -N {shlex.quote(str(command))}")), repr(exc))
    # A module in a variable leads to every other one, this test with its key too.
    found = [where for where in in_frames(exc, TAIL, __file__) if "sys.modules['__main__']" not in where]
    check("  ... without a text of the key", exc is not None and TAIL not in repr(exc) and found == [], (exc, found))


with swapped(keys, "allow", lambda *_: None):
    keys.save(project, address)
    others = [(DENY, OTHER, READ), (ALLOW, MINE, READ), (ALLOW, OTHER, READ)]
    invitation = home / "with a space" / "invitation"
    invitation.parent.mkdir()
    for path, uses in {file: "a key file", file.parent: "the folder of the keys"}.items():
        with on_macos(listed_at(path, others)):
            refused(f"macOS: a list that lets another account use {uses} is refused, with the way out",
                    lambda: keys.load(project), path)
        with on_macos(listed_at(path, others[:2])):
            check(f"macOS: ... not one that only forbids, or names this user ({uses})", keys.load(project) == address)
        with on_macos(listed_at(path, [])):
            check(f"macOS: ... nor an empty one ({uses})", keys.load(project) == address)
        with on_macos(listed_at(path, errno.EIO)):
            refused(f"macOS: ... but one that cannot be read is ({uses})", lambda: keys.load(project), None)
    with on_macos(listed_at(file.parent, others)):
        refused("macOS: no key is stored in such a folder", lambda: keys.save(project, address), file.parent)
    with on_macos(listed_at(file.parent.parent, [(ALLOW, OTHER, WRITE)])):
        refused("macOS: nor where others could put another folder in its place", lambda: keys.save(project, address),
                file.parent.parent)
    with on_macos(listed_at(file.parent.parent, others)):
        check("macOS: ... to read ~/.codecalc is allowed, as its mode allows it", keys.load(project) == address)
    given.write_text(address.url().reveal(), encoding="utf-8")
    with on_macos(listed_at(given, others)):
        refused("macOS: a key is not taken from a file that others can read", lambda: keys.from_file(given), given)

    # A name that chmod would read as an option.
    dashed = home / "-dashed"
    dashed.write_text(address.url().reveal(), encoding="utf-8")
    dashed.chmod(0o600)
    before = pathlib.Path.cwd()
    os.chdir(home)
    try:
        with on_macos(listed_at(dashed, others)):
            refused("macOS: the command has the whole path of a file that was given with a relative one",
                    lambda: keys.from_file("-dashed"), pathlib.Path.cwd() / "-dashed")
    finally:
        os.chdir(before)

    # A folder gives its list to every new file in it.
    sizes = []

    def inherited(fd: int):
        about = os.fstat(fd)
        if not stat.S_ISREG(about.st_mode) or about.st_ino == file.stat().st_ino:
            return None
        sizes.append(about.st_size)
        return others

    with on_macos(inherited):
        refused("macOS: an invitation does not take over the list of its folder",
                lambda: keys.hand_over(guest, invitation), invitation.parent)
        refused("macOS: ... nor does a key", lambda: keys.save(project, address), file.parent)
    check("macOS: ... which is found out before the key is written", sizes == [0, 0], sizes)
    check("macOS: ... and no file is left", list(invitation.parent.iterdir()) == []
          and [p.name for p in file.parent.iterdir()] == [file.name])

    if sys.platform == "darwin":
        def chmod(*args: object) -> None:
            subprocess.run(["/bin/chmod", *map(str, args)], check=True, capture_output=True, timeout=60)

        def way_out(exc: BaseException | None) -> None:
            """What the message says to type."""
            chmod(*shlex.split(str(exc).rpartition("chmod ")[2]))

        me = getpass.getuser()
        for path, uses in {file: "a key file", file.parent: "the folder of the keys"}.items():
            chmod("+a", "everyone deny delete", path)
            chmod("+a", f"user:{me} allow read", path)
            check(f"real macOS: a list that opens nothing is no matter ({uses})", keys.load(project) == address)
            chmod("+a", "everyone allow read", path)
            check("  ... the mode does not show the next one", path.stat().st_mode & 0o077 == 0)
            exc = raised(lambda: keys.load(project))
            refused(f"real macOS: everybody may read {uses}: refused", lambda: keys.load(project), path)
            way_out(exc)
            check("  ... and what the message says helps", raised(lambda: keys.load(project)) is None)
        chmod("+a", "group:staff allow add_subdirectory,delete_child", base)
        refused("real macOS: a group may change ~/.codecalc: refused", lambda: keys.load(project), base)
        chmod("-N", base)
        chmod("+a", "everyone allow read", base)
        check("  ... it may read there", keys.load(project) == address)
        chmod("-N", base)
        chmod("+a", "everyone allow read,file_inherit", invitation.parent)
        (invitation.parent / "plain").touch(0o600)
        plain = raised(lambda: keys.from_file(invitation.parent / "plain"))
        check("real macOS: a new file does take over its folder's list", isinstance(plain, keys.KeyFileUnsafe), plain)
        (invitation.parent / "plain").unlink()
        refused("real macOS: ... an invitation is not written there", lambda: keys.hand_over(guest, invitation),
                invitation.parent)
        check("  ... and leaves nothing", list(invitation.parent.iterdir()) == [])
        os.chdir(home)
        try:
            chmod("+a", "everyone allow read", dashed)
            way_out(raised(lambda: keys.from_file("-dashed")))
            check("real macOS: the command works for a name that starts with a hyphen", keys.from_file("-dashed") == address)
        finally:
            os.chdir(before)
        way_out(raised(lambda: keys.hand_over(guest, invitation)))
        keys.hand_over(guest, invitation)
        check("  ... until the list is gone", keys.from_file(invitation) == address)
    keys.forget(project)

# ---- the full key, for one command ------------------------------------------

#: Opens an owner command and waits in it. The first argument says how the key comes.
HOLDER = """
import os, subprocess, sys
sys.path.insert(0, sys.argv[1])
from codecalc.project import keys
how = sys.argv[2]
if how == "open":       # as if the process did not close itself
    keys._close_this_process = lambda: None
try:
    with keys.owner_key(stdin=how != "prompt") as owner:
        here = [name for name, value in os.environ.items() if owner.address.password.reveal() in value]
        tries = []
        for start in (lambda: subprocess.run(["true"]), lambda: os.system("true"), os.fork,
                      lambda: os.posix_spawn("/bin/true", ["true"], {})):
            try:
                start()
                tries.append("started")
            except RuntimeError as exc:
                tries.append(type(exc).__name__)
        print("open", here, set(tries), hasattr(owner, "transaction"), flush=True)
        sys.stdin.close() if how == "prompt" else None
        import time
        while not os.path.exists(sys.argv[3]):
            time.sleep(0.05)
    print("after", subprocess.run(["true"]).returncode, flush=True)
except Exception as exc:
    print(type(exc).__name__, exc, flush=True)
"""


shutil.rmtree(home / ".codecalc", ignore_errors=True)
for left in (home / "invitation", given):
    left.unlink(missing_ok=True)
if sys.platform == "linux" and os.geteuid() == 0:
    told = subprocess.run([sys.executable, "-c", HOLDER, str(REPO_ROOT), "stdin", "/"], input="x", capture_output=True,
                          text=True, timeout=60)
    check("root is not asked for the full key", told.stdout.startswith("FullKeyRefused"), told)
    print("SKIP the rest: it needs an ordinary user")
    shutil.rmtree(home, ignore_errors=True)
    print(f"=== {COUNT[0] - len(FAILS)} passed, {len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


def held(how: str) -> tuple[str, list[bool], str]:
    """What an open owner command says, whether the system keeps each of its processes closed, and the end."""
    stop = home / f"stop-{how}"
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(REPO_ROOT), how, str(stop)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    try:
        holder.stdin.write(address.url().reveal() + "\n")
        holder.stdin.close()
        said, closed = holder.stdout.readline().strip(), []
        if sys.platform == "linux":
            children = pathlib.Path(f"/proc/{holder.pid}/task/{holder.pid}/children").read_text().split()
            # The entries of a closed process belong to root.
            closed = [pathlib.Path(f"/proc/{pid}/status").stat().st_uid == 0 for pid in (holder.pid, *children)]
        stop.touch()
        return said, closed, holder.stdout.read().strip()
    finally:
        holder.kill()
        holder.wait(60)


said, closed, end = held("stdin")
check("a full key that is piped in opens a command, which starts no program, and has it in no variable",
      said == "open [] {'RuntimeError'} False", said)
check("... and afterwards programs start again", end == "after 0", end)
if sys.platform == "linux":
    check("both of its processes are closed to other programs", closed == [True, True], closed)
    _, closed, _ = held("open")
    check("... which this test can tell from open ones", closed == [False, False], closed)

    # Two processes have to look like one to whoever gave the command.
    CHILD = ("import os, sys, time; sys.path.insert(0, sys.argv[1]); from codecalc.project import keys\n@FIRST@\n"
             "with keys.owner_key(stdin=True) as owner:\n    print(os.getpid(), os.getppid(), flush=True)\n    @WORK@")

    def command(work: str, first: str = "") -> subprocess.Popen:
        made = subprocess.Popen([sys.executable, "-c", CHILD.replace("@WORK@", work).replace("@FIRST@", first), str(REPO_ROOT)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        made.stdin.write(address.url().reveal())
        made.stdin.close()
        return made

    def alive(pid: int) -> bool:
        try:
            return pathlib.Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
        except OSError:
            return False

    made = command("sys.exit(7)")
    line = made.stdout.readline().split()
    check("an owner command works in a child, and ends with its code", made.wait(20) == 7 and int(line[1]) == made.pid, line)
    made = command("raise KeyError('x')")
    said = made.stdout.read()
    check("... also when it fails, saying so once", made.wait(20) == 1 and said.count("Traceback") == 1, said)
    ASK = "import signal; signal.signal(signal.{0}, lambda *_: (print('told', flush=True), os._exit(9))); time.sleep(30)"
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        made = command(ASK.format(name))
        made.stdout.readline()
        time.sleep(0.3)
        os.kill(made.pid, getattr(signal, name))
        check(f"... {name} reaches it", made.wait(20) == 9 and made.stdout.read() == "told\n", made.returncode)
    made = command("time.sleep(30)")
    child = int(made.stdout.readline().split()[0])
    os.kill(child, signal.SIGKILL)
    check("... and that it was killed is passed on", made.wait(20) == 128 + 9, made.returncode)
    made = command("time.sleep(30)")
    child = int(made.stdout.readline().split()[0])
    made.kill()
    made.wait(60)
    until = time.monotonic() + 10
    while alive(child) and time.monotonic() < until:
        time.sleep(0.05)
    check("it does not live on when what started it is killed", not alive(child))
    made = subprocess.Popen([sys.executable, "-c", CHILD.replace("@WORK@", "sys.exit(5)").replace("@FIRST@", ""), str(REPO_ROOT)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            preexec_fn=lambda: signal.signal(signal.SIGCHLD, signal.SIG_IGN))
    try:
        said = made.communicate(address.url().reveal(), timeout=20)[0]
        check("it ends as well when whoever started it does not want to hear of ended children", made.returncode == 5, said)
    except subprocess.TimeoutExpired:
        made.kill()
        check("it ends as well when whoever started it does not want to hear of ended children", False, "it waits for ever")

    # The first program of a terminal, as `ssh -t` starts one, whose window is closed.
    import pty

    out, into = os.pipe(), os.pipe()
    leader, window = pty.fork()
    if leader == 0:
        os.dup2(into[0], 0)
        os.dup2(out[1], 1)
        os.closerange(3, 200)
        os.execv(sys.executable, [sys.executable, "-c", CHILD.replace("@WORK@", "time.sleep(30)").replace("@FIRST@", ""),  # noqa: S606
                                  str(REPO_ROOT)])
    os.write(into[1], address.url().reveal().encode())
    for end in (*into, out[1]):
        os.close(end)
    child = int(os.read(out[0], 100).split()[0])
    os.close(window)
    until = time.monotonic() + 8
    while (alive(child) or alive(leader)) and time.monotonic() < until:
        time.sleep(0.05)
    check("closing its terminal ends both processes", not alive(child) and not alive(leader), (alive(child), alive(leader)))
    for left in (child, leader):
        with contextlib.suppress(ProcessLookupError):
            os.kill(left, signal.SIGKILL)
    os.waitpid(leader, 0)
    os.close(out[0])
    made = command("print('OPEN')", first="import threading; threading.Thread(target=time.sleep, args=(3,), daemon=True).start()")
    said = made.stdout.read()
    check("no full key in a process that has threads", "FullKeyRefused" in said and "OPEN" not in said and made.wait(20) == 1, said)
    made = command("pass\nwith keys.owner_key(stdin=True): pass")
    said = made.stdout.read()
    check("a second command in the same process does not start a third", "AddressInvalid" in said and made.wait(20) == 1, said)

    # Where the process cannot be closed, it does not even ask.
    CANNOT = ("import sys, ctypes, pathlib; sys.path.insert(0, sys.argv[1]); from codecalc.project import keys\n"
              "keys._from_stdin = lambda: print('ASKED')\n@CHANGE@\n"
              "try:\n    with keys.owner_key(stdin=True): print('OPEN')\nexcept keys.FullKeyRefused as e: print('refused', e)")
    for name, change in {
        "the system says no": "class Bad:\n    prctl = staticmethod(lambda *a: -1)\nctypes.CDLL = lambda *a, **k: Bad",
        "another program is attached": "real = pathlib.Path.read_text\npathlib.Path.read_text = lambda self, *a, **k: "
                                       "real(self, *a, **k).replace('TracerPid:\\t0', 'TracerPid:\\t7')"}.items():
        told = subprocess.run([sys.executable, "-c", CANNOT.replace("@CHANGE@", change), str(REPO_ROOT)], input="x",
                              capture_output=True, text=True, timeout=60)
        check(f"no full key where {name}", told.stdout.startswith("refused") and "ASKED" not in told.stdout, told)

for name, text in {"nothing": "", "no address": "hello\n", "far too much": "postgresql://" + "x" * 9000}.items():
    told = subprocess.run([sys.executable, "-c", HOLDER, str(REPO_ROOT), "stdin", "/"], input=text, capture_output=True,
                          text=True, timeout=60)
    check(f"{name} on stdin is refused, and not repeated", told.stdout.startswith("AddressInvalid")
          and "x" * 50 not in told.stdout + told.stderr and "hello" not in told.stdout, told)

import pty

for name, program in {
    "a guest's key": "keys.allow = lambda *a: None; got = keys.from_prompt('Address: ')",
    "the full key": "real = keys._from_prompt; keys._from_prompt = lambda _: real('Address: ')\n"
                    "with keys.owner_key() as owner: got = owner.address"}.items():
    pid, screen = pty.fork()
    if pid == 0:
        scope = {"keys": keys}
        try:
            exec(program, scope)
            os._exit(0 if scope["got"] == address else 3)
        except BaseException:
            os._exit(4)
    shown = b""
    while b"Address: " not in shown:
        shown += os.read(screen, 1000)
    os.write(screen, address.url().reveal().encode() + b"\n")
    with contextlib.suppress(OSError):
        while more := os.read(screen, 1000):
            shown += more
    status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    check(f"{name} from a prompt that does not show it", status == 0 and shown.strip() == b"Address:", (status, shown))
for name, call in {"a guest's key": "keys.from_prompt()", "the full key": "keys.owner_key().__enter__()"}.items():
    child = ("import sys; sys.path.insert(0, sys.argv[1]); from codecalc.project import keys\n"
             f"try: {call}\nexcept Exception as e: print(type(e).__name__)")
    told = subprocess.run([sys.executable, "-c", child, str(REPO_ROOT)], input="postgresql://a:b@h/d\n",
                          capture_output=True, text=True, start_new_session=True, timeout=60)
    check(f"without a terminal, asking for {name} does not read a protocol's input instead",
          told.stdout.strip() == "AddressInvalid", told)

shutil.rmtree(home, ignore_errors=True)
print(f"=== {COUNT[0] - len(FAILS)} passed, {len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
