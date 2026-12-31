"""Regressions for the executor sweep (Rust + C + shell) of 2026-08-08.

Ten defects, all reproduced on this box before being fixed. They share the shape
that has run through this whole codebase: a guard, a limit or a number that was
measuring something other than what it named.

Three of them came from a cross-vendor review of the first eight fixes, and two
of those were defects in the FIXES rather than in the original code — a signal
race the process-group kill opened, and a cleanup guard that keyed on where a
pathname came from instead of what it currently points at.

The shell-injection block is deliberately BOTH static and dynamic. The dynamic
half needs dotnet/gleam/nix and is skipped where they are absent — which is most
CI runners, so a dynamic-only test would be a gate that silently scans nothing.

The static half is stated over the ARGV and applied to BOTH language tables, so
it covers languages nobody has added yet. The first version did not: it keyed on
the argument following `-c`/`-e`/`--run` (so `bash -lc` walked past it) and named
three languages by hand on the Rust side. It asserted three instances while its
comment claimed a class. The Rust table is now parsed and required to be
identical to the Python one, with a floor on the parse: recovering fewer
languages than the registry defines is a failure, not a quiet skip.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from _helpers import resolve_native_executor

from codecalc import doctor, errors, executor, packages, providers, registry, runtimes, sessions

#: Resolved the SAME way codecalc/executor.py resolves it at import time
#: (CODECALC_EXEC_BIN first, then bin/) — see _helpers.resolve_native_executor.
#: `None` when no usable binary was found; every "rust:" branch below is
#: gated on `EXE` being truthy, never on a hardcoded path's `.exists()`.
EXE = resolve_native_executor()
if EXE:
    EXE = pathlib.Path(EXE).absolute()  # some checks below change the current folder

FAILS: list[str] = []
SKIPS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def skip(name: str, why: str) -> None:
    print(f"SKIP {name} ({why})")
    SKIPS.append(name)


def run_exec(code: str, lang: str = "python3", timeout: int = 30, **flags) -> dict:
    argv = [str(EXE), "--lang", lang, "--timeout", str(timeout)]
    for k, v in flags.items():
        argv += [f"--{k.replace('_', '-')}"] + ([str(v)] if v is not True else [])
    p = subprocess.run(argv, input=code, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout + 60)
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"_unparsable": p.stdout[:400], "_stderr": p.stderr[:400]}


# ═══ 1. a scratch-directory setup failure must not delete the caller's
# ═══    workdir ══════════════════════════════════════════════════════════
# `--workdir` is a SESSION directory holding the user's files. When the
# source write failed the cleanup path removed it wholesale, so a sandboxed
# program could destroy the whole session workspace with
# `rm -rf main.sh && mkdir main.sh` — the write then failed against a
# directory and the workspace went with it. The runner's own copy of the
# source now lives at `.codecalc-run/main.<ext>` (registry.
# RUN_SCRATCH_DIRNAME), which is WIPED AND RECREATED FRESH on every call
# (see that constant's docstring) — so a directory occupying that exact
# scratch-file name no longer survives to force the write itself to fail
# the way it used to; the reset silently clears it before the write ever
# runs. What DOES still force an early, structural failure, cross-platform
# (a plain file blocks directory use identically on POSIX and Windows,
# unlike a chmod-based sabotage, which Windows does not enforce the same
# way for directories): `.codecalc-run` itself pre-existing as a plain
# FILE rather than a directory, refused outright before anything is wiped
# or written.
if EXE:
    work = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-sweep-"))
    (work / "precious.txt").write_text("user data")
    (work / registry.RUN_SCRATCH_DIRNAME).write_text("not a directory")
    r = run_exec("print(1)", workdir=str(work))
    check("a scratch-directory setup failure leaves the caller's workdir intact",
          (work / "precious.txt").is_file(), f"-> ok={r.get('ok')} err={str(r.get('error'))[:60]}")
    check("  ...and it still reports the failure", r.get("ok") is False)
    shutil.rmtree(work, ignore_errors=True)

    # The executor's OWN temp dir must still be cleaned up when it made it.
    before = {p.name for p in pathlib.Path(tempfile.gettempdir()).glob("codecalc-*")}
    run_exec("print(1)")
    after = {p.name for p in pathlib.Path(tempfile.gettempdir()).glob("codecalc-*")}
    check("an executor-created workdir is still cleaned up", after <= before,
          f"-> leaked {sorted(after - before)[:3]}")
else:
    skip("workdir-deletion regressions", "bin/codecalc-exec not built")

# ═══ 1b. the /proc walk must not truncate a status file ════════════════════
# Sizing RLIMIT_NPROC means reading /proc/<pid>/status for every process. An
# optimisation that read a single fixed 4096-byte buffer was wrong twice over,
# and cross-vendor review caught both: `read` may legally return fewer bytes
# than are available, and status can genuinely EXCEED 4 KiB, because the kernel
# emits the whole `Groups:` list before `Threads:` and Linux allows up to 65536
# supplementary groups.
#
# The consequence is silent and one-directional: a process whose `Threads:` fell
# outside the window counted as ONE task instead of its real thread count,
# under-sizing the fork-bomb ceiling. A truncated `Threads:\t12345` could even
# parse as 123, which is worse than missing.
unix_src = (REPO_ROOT / "executor" / "src" / "platform" / "unix.rs")
if unix_src.exists():
    u_src = unix_src.read_text(encoding="utf-8")
    check("the /proc walk reads to EOF, not into a fixed window",
          "read_to_end" in u_src and "vec![0u8; 4096]" not in u_src,
          "-> a fixed buffer silently under-counts a process with many groups")
    check("  ...and reuses one buffer rather than allocating per process",
          "Vec::with_capacity" in u_src and "buf.clear()" in u_src)

# The Python fallback walks /proc too, and read_text() is STRICT: a task Name:
# holding non-UTF-8 bytes raises UnicodeDecodeError, which is not an OSError, so
# one such process aborted the entire measurement and silently dropped the limit
# to the fixed fallback. The two backends had diverged on the same file.
exec_src = (REPO_ROOT / "codecalc" / "executor.py").read_text(encoding="utf-8")
check("the python /proc walk decodes leniently",
      'read_text(errors="replace")' in exec_src,
      "-> strict decoding lets one process abort the whole count")

# The two walks must agree. Comparing current_uid_tasks() to ITSELF would pass
# unconditionally — the first version of this check did exactly that. The Rust
# side's count is recoverable from the ceiling it applies: the child's
# RLIMIT_NPROC is ambient + headroom, so subtracting the headroom recovers what
# it measured, and that is what can be compared against the Python walk.
if EXE and pathlib.Path("/proc/self/status").is_file():
    r = run_exec("import resource; print(resource.getrlimit(resource.RLIMIT_NPROC)[0])")
    applied = int((r.get("stdout") or "0").strip() or 0)
    rust_ambient = applied - executor.DEFAULT_PROCESS_HEADROOM
    py_ambient = executor.current_uid_tasks() or 0
    check("both /proc walks measure the same machine",
          py_ambient > 0 and abs(rust_ambient - py_ambient) < 100,
          f"-> rust {rust_ambient}, python {py_ambient} "
          f"(a large gap means one backend skips processes the other counts)")

# ═══ 2. the tempdir retry loop must terminate ═══════════════════════════════
# It retried on ANY error, so a permanent one (an unwritable TMPDIR) spun
# forever: the process hung until the outer timeout killed it at exit 124.
src = (REPO_ROOT / "executor" / "src" / "main.rs").read_text(encoding="utf-8")
check("tempdir retry is bounded", "MAX_TEMPDIR_ATTEMPTS" in src)
check("tempdir retry only retries a name collision",
      "AlreadyExists" in src, "-> must not retry permission errors")

if EXE and os.name != "nt":
    bad = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-rotmp-"))
    bad.chmod(0o500)                      # readable, NOT writable
    env = {**os.environ, "TMPDIR": str(bad)}
    t0 = time.monotonic()
    try:
        p = subprocess.run([str(EXE), "--lang", "python3", "--timeout", "10"],
                           input="print(1)", capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=25)
        hung = False
    except subprocess.TimeoutExpired:
        hung = True
        p = None
    bad.chmod(0o700)
    shutil.rmtree(bad, ignore_errors=True)
    check("an unwritable TMPDIR fails fast instead of hanging", not hung,
          f"-> {time.monotonic() - t0:.1f}s")
    if p is not None:
        check("  ...and says what went wrong", "tmp" in (p.stdout + p.stderr).lower(),
              f"-> {(p.stdout or p.stderr)[:80]}")
else:
    skip("unwritable-TMPDIR regression", "needs a POSIX host and a built binary")

# ═══ 3. killing the executor must not orphan the whole process tree ═════════
# PR_SET_PDEATHSIG only reaches the DIRECT child. Verified: killing the executor
# reaped `python3` and left its `sleep` grandchild reparented to init, running
# with no wall clock on it at all. The executor now kills the child's process
# GROUP on SIGTERM — it is the only participant that knows the pgid, because
# process_group(0) puts the child in a group the Python caller is not in.
unix = (REPO_ROOT / "executor" / "src" / "platform" / "unix.rs")
if unix.exists():
    u = unix.read_text(encoding="utf-8")
    check("executor kills the child's process GROUP on termination", "killpg" in u)
    check("  ...and PDEATHSIG remains as the SIGKILL backstop", "PR_SET_PDEATHSIG" in u)

if EXE and os.name != "nt":
    marker = pathlib.Path(tempfile.gettempdir()) / f"codecalc-orphan-{os.getpid()}"
    marker.unlink(missing_ok=True)
    # The grandchild writes the marker only if it OUTLIVES the kill. Checking a
    # file the descendant creates beats grepping `ps` for its command line: an
    # earlier version of this test used `pgrep -f` and matched the very shell
    # that held the pattern in its own argv, reporting a permanent false alarm.
    prog = (f"import subprocess,sys\n"
            f"subprocess.run([sys.executable,'-c',"
            f"\"import time,pathlib;time.sleep(6);"
            f"pathlib.Path({str(marker)!r}).write_text('orphan survived')\"])\n")
    proc = executor._popen_group([str(EXE), "--lang", "python3", "--timeout", "90"])
    proc.stdin.write(prog.encode())
    proc.stdin.close()
    time.sleep(3)
    executor._kill_group(proc)
    proc.wait(timeout=30)
    time.sleep(6)                          # past when the grandchild would fire
    check("no descendant survives the executor being killed", not marker.exists(),
          f"-> {marker.read_text(encoding='utf-8') if marker.exists() else 'reaped'}")
    marker.unlink(missing_ok=True)
else:
    skip("orphan-reaping regression", "needs a POSIX host and a built binary")

# The handler is installed before spawn(), but the pgid cannot be published
# until spawn() returns a pid. A SIGTERM arriving in that window found pgid == 0,
# killed nothing and exited — leaving exactly the descendants this is meant to
# reap. Blocking the signals across spawn+publish leaves it PENDING instead.
if unix.exists():
    check("termination signals are blocked across spawn and pgid publication",
          "block_term_signals" in u and "pthread_sigmask" in u)
    check("the handler uses kill(), which POSIX lists as async-signal-safe",
          "kill(-pgid" in u, "-> killpg() is not on that list")
    check("the pgid is cleared on the wait4 error path too",
          u.count("CHILD_PGID.store(0") >= 2,
          f"-> {u.count('CHILD_PGID.store(0')} clearing stores; a stale pgid can be reused")

# The block must not reach the sandboxed program: the signal mask survives
# execve, so a child inheriting it would ignore the very signal used to stop it.
if EXE and os.name != "nt":
    r = run_exec("import signal\n"
                 "blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])\n"
                 "names = sorted(s.name for s in blocked)\n"
                 "print('BLOCKED', names)\n")
    out = r.get("stdout", "")
    check("the sandboxed child does NOT inherit a blocked SIGTERM",
          "SIGTERM" not in out and "BLOCKED" in out, f"-> {out.strip()[:90]}")

# ═══ 3b. cleanup keys on WHAT the path is, not where it came from ══════════
# The guard was "we created this path, so we may delete it" — a claim about the
# past that the executed program can invalidate, since it runs with the workdir
# as its cwd:
#     os.rename(work, work + ".held")            # move ours aside
#     os.rename("/tmp/victim", work)             # put someone else's there
# Cleanup then deleted a directory the executor never made. It now compares
# (device, inode) recorded at creation and refuses when they differ.
if EXE and os.name != "nt":
    victim = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-victim-"))
    (victim / "important.txt").write_text("caller data")
    r = run_exec("import os\n"
                 "work = os.getcwd()\n"
                 f"os.rename(work, work + '.held')\n"
                 f"os.rename({str(victim)!r}, work)\n"
                 "print('swapped')\n")
    swapped_to = pathlib.Path(r.get("workdir", "/nonexistent"))
    check("a directory swapped in by rename is NOT deleted",
          (swapped_to / "important.txt").is_file(),
          f"-> {swapped_to} {'holds the data' if swapped_to.exists() else 'DELETED'}")
    for leftover in (swapped_to, pathlib.Path(str(swapped_to) + ".held"), victim):
        shutil.rmtree(leftover, ignore_errors=True)

# ═══ 4/5. the timeout is a total budget, and duration is the RUN ════════════
# Compile and run each got the FULL timeout, so `--timeout 10` could take 20s.
# And duration_ms included compile time, which made every compiled language look
# far slower than it is: C reported duration_ms=126 with cpu_ms=0.
check("run timeout is the remainder of the budget",
      "saturating_sub" in src and "spent_secs" in src)
check("compile time is reported separately", '"compile_ms"' in src and '"total_ms"' in src)

#
# 120s, because this is the first gcc start of the job and these checks are not
# about its speed: on hosted Windows the compile took 3.4s in the median of 198
# runs, over 19s in two, and once all of the 30s it had. Without a run there is
# no split to check, so the first check below says which phase ate the budget.
if EXE and shutil.which("gcc"):
    r = run_exec('#include <stdio.h>\nint main(){printf("hi\\n");return 0;}', lang="c",
                 timeout=120)
    check("the C program compiled and ran, so there are two phases to time",
          r.get("ok") is True and r.get("phase") == "run", f"-> {r}")
    for k in ("compile_ms", "duration_ms", "total_ms"):
        check(f"c run reports {k}", isinstance(r.get(k), int), f"-> {r.get(k)}")
    check("duration_ms EXCLUDES compile time",
          r.get("duration_ms", 0) < r.get("total_ms", 0),
          f"-> run={r.get('duration_ms')} compile={r.get('compile_ms')} total={r.get('total_ms')}")
    check("total_ms accounts for both phases",
          r.get("total_ms", 0) >= r.get("compile_ms", 0) + r.get("duration_ms", 0) - 5,
          f"-> {r.get('total_ms')} vs {r.get('compile_ms')}+{r.get('duration_ms')}")
else:
    skip("compile/run timing split", "needs gcc and a built binary")

# ═══ 6. --no-net must block the NETWORK, not all sockets ═══════════════════
# It refused socket() for every address family, so AF_UNIX — local IPC, used by
# ordinary libraries with no network involved — failed too. The block now keys
# on AF_INET/AF_INET6.
blocknet = (REPO_ROOT / "executor" / "blocknet.c")
if blocknet.exists():
    b = blocknet.read_text(encoding="utf-8")
    check("blocknet keys on the address family", "AF_INET" in b and "AF_INET6" in b)
    check("blocknet lets non-network families through",
          "blocknet_is_network" in b, "-> needs an explicit family predicate")
    check("blocknet forwards the calls it allows",
          "RTLD_NEXT" in b, "-> otherwise an allowed socket() still fails")

if EXE and sys.platform.startswith("linux") and blocknet.exists():
    # The AF_INET half is wrapped whole: no_net enforcement (seccomp on this
    # host if the kernel supports it, the shim otherwise) refuses at
    # socket(), not at connect(), so a test that only guarded connect() dies
    # on line 1 of its own try block and reports nothing either way.
    r = run_exec("import socket\n"
                 "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                 "print('AF_UNIX ok'); s.close()\n"
                 "try:\n"
                 "    t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
                 "    t.settimeout(4); t.connect(('1.1.1.1', 80))\n"
                 "    print('EGRESS REACHED')\n"
                 "except OSError as e:\n"
                 "    print('EGRESS blocked', e.errno)\n",
                 no_net=True)
    out = r.get("stdout", "")
    check("--no-net allows AF_UNIX (local IPC)", "AF_UNIX ok" in out, f"-> {out[:80]!r}")
    check("--no-net still blocks network egress", "EGRESS blocked" in out, f"-> {out[:80]!r}")
    check("--no-net reports nothing no_net-unenforced when genuinely applied "
          "(only strict_profile_not_requested remains on non-strict default runs)",
          r.get("unenforced") == ["strict_profile_not_requested"], f"-> {r.get('unenforced')}")

# ═══ 8. a STALE shim enforces the old policy and nothing notices ═══════════
# A MISSING shim is already honest on macOS, or a Linux kernel without
# seccomp support — the executor emits `no_net_requested_but_no_shim_
# available` in `unenforced` there, verified (a Linux kernel with seccomp
# support enforces `--no-net` in-kernel regardless of the shim). A stale
# one cannot be caught that way: the file exists, so every "is the shim there?"
# check says yes while the policy actually running is the previous build.
#
# This is not hypothetical. It fired during this sweep: blocknet.c was edited to
# stop blocking AF_UNIX, the source assertions above passed, and AF_UNIX went on
# failing because the .so beside the binary predated the edit. The shim is now
# built by executor/build.rs as part of `cargo build`, so it cannot lag its
# source; this asserts that rather than trusting it.
check("the shim is built by the build system, not by hand",
      (REPO_ROOT / "executor" / "build.rs").is_file())

shim = (EXE.parent / ("blocknet.dylib" if sys.platform == "darwin" else "blocknet.so")
        if EXE else None)
if shim and shim.exists() and blocknet.exists():
    check("the shim beside the executable is not older than its source",
          shim.stat().st_mtime >= blocknet.stat().st_mtime,
          f"-> shim {time.strftime('%H:%M:%S', time.localtime(shim.stat().st_mtime))} "
          f"vs source {time.strftime('%H:%M:%S', time.localtime(blocknet.stat().st_mtime))}")
elif os.name != "nt":
    skip("shim staleness check", "no shim built next to the executable")

# ═══ 7. no path may be interpolated into a shell script ════════════════════
# Three languages wrap their toolchain in `bash -c`. The paths were pasted into
# the script TEXT, so a workdir containing a space broke the command — a normal
# Windows home directory, `C:\Users\John Smith` — and a workdir containing
# `$(...)` was EXECUTED: `/tmp/cc$(id>/tmp/cc-pwned)x` ran `id`.
#
# This assertion is the invariant, not the instance: any future language that
# pastes a placeholder into a `bash -c` script fails here, with no toolchain
# needed to catch it.
PLACEHOLDER = re.compile(r"\{(file|exe|work)\}")

#: argv[0] values that make every later element shell SYNTAX rather than data.
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "cmd", "cmd.exe", "powershell", "pwsh"}


def shell_invariant(table: dict, label: str) -> None:
    """No path may reach a shell as anything but a whole argv element.

    Stated over the ARGV rather than over a list of known option spellings. An
    earlier version keyed on the argument following `-c`/`-e`/`--run`, which
    `bash -lc`, `bash -cSCRIPT`, or any other option form walks straight past —
    it protected three known instances while claiming to protect a class.

    An element that IS exactly a placeholder is fine: that is the safe form,
    where execve hands the path over as one argument with no parsing.
    """
    for lang, entry in table.items():
        for phase in ("compile", "run"):
            argv = entry.get(phase)
            if not argv or pathlib.PurePath(argv[0]).name not in SHELLS:
                continue
            for arg in argv:
                if PLACEHOLDER.fullmatch(arg):
                    continue
                check(f"{label} {lang}.{phase}: no path pasted into shell text",
                      not PLACEHOLDER.search(arg), f"-> {arg[:70]}")
            # Re-evaluation puts the argument back through a parser, which undoes
            # the whole point of passing it positionally.
            for arg in argv:
                check(f"{label} {lang}.{phase}: shell text does not eval",
                      not re.search(r"\beval\b", arg), f"-> {arg[:70]}")


shell_invariant(registry.LANGUAGES, "python")

# Where a script IS used, the paths have to arrive as positional parameters.
# Keyed on SHELL_WRAPPED rather than a hand-list: csharp left the wrapper set
# when .NET 10 made a shell unnecessary, and a hand-list here is how
# a test keeps asserting yesterday's registry.
for lang in sorted(registry.SHELL_WRAPPED):
    argv = registry.LANGUAGES[lang]["run"]
    check(f"{lang}: paths passed as positional parameters",
          any(PLACEHOLDER.fullmatch(a) for a in argv), f"-> {argv[-3:]}")
    script = argv[argv.index("-c") + 1]
    check(f"{lang}: the script reads $1/$2/$3", "$1" in script, f"-> {script[:60]}")


# ── the RUST table is the one that actually runs ───────────────────────────
# Rather than re-implement the invariant against Rust source with a regex — the
# previous attempt named three languages by hand and split on a literal
# `", "codecalc"`, so it was tied to today's formatting and blind to any new
# entry — parse the table and require it to be IDENTICAL to the Python one.
# Then the invariant above covers both, and divergence of any kind is caught.
#
# The parse has a FLOOR: it must recover exactly as many languages as the
# registry defines. A parser that stops understanding main.rs then fails loudly
# instead of quietly checking nothing, which is the failure mode that makes a
# gate worse than no gate.
def _rust_strings(block: str) -> list[str]:
    """String literals of a Rust `&[...]`, honouring backslash escapes."""
    out, i = [], 0
    while i < len(block):
        if block[i] != '"':
            i += 1
            continue
        i += 1
        buf = []
        while i < len(block) and block[i] != '"':
            if block[i] == "\\":
                buf.append(block[i + 1])
                i += 2
            else:
                buf.append(block[i])
                i += 1
        out.append("".join(buf))
        i += 1
    return out


def _rust_table(text: str) -> dict:
    """Parse every `Lang { ... }` entry by brace matching, not by line shape."""
    table: dict = {}
    for m in re.finditer(r"\bLang\s*\{", text):
        depth, j = 1, m.end()
        while j < len(text) and depth:
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            j += 1
        body = text[m.end():j - 1]
        name = re.search(r'name:\s*"((?:[^"\\]|\\.)*)"', body)
        ext = re.search(r'ext:\s*"((?:[^"\\]|\\.)*)"', body)
        if not name or not ext:
            continue
        entry: dict = {"ext": ext.group(1), "compile": None, "run": None}
        for field in ("compile", "run"):
            a = re.search(rf"{field}:\s*(?:Some\()?&\[", body)
            if not a:
                continue
            depth, k = 1, a.end()
            while k < len(body) and depth:
                depth += {"[": 1, "]": -1}.get(body[k], 0)
                k += 1
            entry[field] = _rust_strings(body[a.end():k - 1])
        table[name.group(1)] = entry
    return table


rust_table = _rust_table(src)
check("the rust language table parses at all", len(rust_table) > 0, f"-> {len(rust_table)}")
check("rust table covers every registry language",
      set(rust_table) == set(registry.LANGUAGES),
      f"-> rust-only {sorted(set(rust_table) - set(registry.LANGUAGES))}, "
      f"python-only {sorted(set(registry.LANGUAGES) - set(rust_table))}")

# Same invariant, now against what the Rust binary really runs.
shell_invariant(rust_table, "rust")

for lang in sorted(set(rust_table) & set(registry.LANGUAGES)):
    py, rs = registry.LANGUAGES[lang], rust_table[lang]
    check(f"{lang}: rust and python agree on the run argv", py["run"] == rs["run"],
          f"-> rust {rs['run']}\n        python {py['run']}")
    check(f"{lang}: rust and python agree on the compile argv",
          (py["compile"] or None) == (rs["compile"] or None),
          f"-> rust {rs['compile']} vs python {py['compile']}")
    check(f"{lang}: rust and python agree on the extension",
          registry.EXTENSIONS[lang] == rs["ext"],
          f"-> rust {rs['ext']} vs python {registry.EXTENSIONS[lang]}")

# ── dynamic: the two real failures, where the toolchain exists ──────────────
# haskell is here because REASONING that printf %q survives nix-shell's second
# shell is not the same as watching it: that entry is the only one with two
# levels of evaluation, so it is the one most worth exercising rather than
# arguing about.
TOOLCHAIN = {"csharp": "dotnet", "gleam": "gleam", "haskell": "nix-shell"}
SNIPPET = {
    "csharp": 'class P { static void Main() { System.Console.WriteLine("ok"); } }',
    "gleam": 'import gleam/io\npub fn main() { io.println("ok") }\n',
    "haskell": 'main :: IO ()\nmain = putStrLn "ok"\n',
}
#: Toolchains that do first-run setup the first time they are invoked. dotnet
#: prints a "Welcome to .NET" banner and populates ~/.dotnet, and inside the
#: sandbox that work died at exit 134 on a cold CI runner. Warming it OUTSIDE
#: the sandbox first makes the assertion about what it claims to be about —
#: whether a path containing spaces works — rather than about first-run state.
WARMUP = {"csharp": ["dotnet", "--version"], "gleam": ["gleam", "--version"]}

for lang, tool in TOOLCHAIN.items():
    if not (EXE and shutil.which(tool) and os.name != "nt"):
        skip(f"{lang} space/injection regression", f"{tool} not installed")
        continue
    warm = WARMUP.get(lang)
    if warm:
        try:
            subprocess.run(warm, capture_output=True, timeout=300, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            skip(f"{lang} space/injection regression", f"{tool} would not warm up: {exc}")
            continue

    # BASELINE first. The assertion is "a path with spaces works", which only
    # means anything if the toolchain works at all in this sandbox. On a cold CI
    # runner dotnet died at exit 134 doing first-run setup — the executor's env
    # allowlist means it meets that state fresh however often it is warmed
    # outside — and the suite reported that as a spaces failure, which it was
    # not. Now a broken baseline is a SKIP that says so.
    plain = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-plain-"))
    base = run_exec(SNIPPET[lang], lang=lang, timeout=420, workdir=str(plain))
    shutil.rmtree(plain, ignore_errors=True)
    if not (base.get("ok") and "ok" in (base.get("stdout") or "")):
        skip(f"{lang} space/injection regression",
             f"{tool} does not run in the sandbox here: exit={base.get('exit_code')} "
             f"{str(base.get('stderr'))[:60]!r}")
        continue

    work = pathlib.Path(tempfile.mkdtemp(prefix="codecalc sweep "))   # NOTE the spaces
    r = run_exec(SNIPPET[lang], lang=lang, timeout=420, workdir=str(work))
    check(f"{lang}: a workdir containing spaces works",
          r.get("ok") is True and "ok" in r.get("stdout", ""),
          f"-> exit={r.get('exit_code')} err={str(r.get('stderr'))[:70]}")
    shutil.rmtree(work, ignore_errors=True)

    # The marker is named RELATIVE to the hostile directory, which is also the
    # cwd of anything the shell would run. Embedding the absolute path put
    # SLASHES inside the directory name, so `cc$(id>/tmp/x)y` was three nested
    # components rather than one directory — and it passed locally only because
    # earlier manual debugging had left those parents lying around. On a clean
    # runner it was FileNotFoundError, which is a test bug wearing the costume
    # of a platform difference.
    hostile = pathlib.Path(tempfile.mkdtemp(prefix="cc-hostile-")) / "cc$(id>pwned)x"
    hostile.mkdir(parents=True, exist_ok=True)
    pwned = hostile / "pwned"
    pwned.unlink(missing_ok=True)
    run_exec(SNIPPET[lang], lang=lang, timeout=420, workdir=str(hostile))
    check(f"{lang}: a workdir containing $(...) is NOT executed", not pwned.exists(),
          f"-> {pwned.read_text(encoding='utf-8')[:60] if pwned.exists() else 'inert'}")
    shutil.rmtree(hostile.parent, ignore_errors=True)

# ── kotlin: a missing compile tool must fail CODED, not with a bare OS
# ═══    error, on EITHER backend (#280) ═════════════════════════════════════
#
# kotlin's `run` step launches `java -jar ...` directly, so on a host with a
# JRE and no `kotlinc` at all, doctor used to report it `installed` (fixed in
# codecalc/doctor.py — see tests/test_doctor.py) and `execute_code` failed at
# the COMPILE step's spawn with a bare `exit_code -2, stderr "spawn failed:
# No such file or directory (os error 2)"` — naming neither the phase nor
# which binary was missing, AND `-2` was a Rust-internal sentinel with no
# meaning to a caller. Reproduced here with a fake, WORKING `java` and no
# `kotlinc` anywhere on the sandbox PATH, on both backends: the compile
# spawn failure must come back as the SAME coded, non-crashing "runtime
# unavailable" shape a language with no compile step at all gets when its
# sole command is missing — never a raised exception, never phase="run" (the
# failure is in compiling, not in running a binary that was never built),
# and — as of the fix that also gives this failure an `error` key
# `errors.ensure_code` classifies `runtime_unavailable` — `exit_code: null`
# on BOTH backends, the SAME convention as any other "nothing spawned"
# result (see docs/contract/README.md).
_kotlin_fixture_dir = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-kotlin-fixture-"))
_fixture_java = _kotlin_fixture_dir / ("java.bat" if os.name == "nt" else "java")
if os.name == "nt":
    _fixture_java.write_text("@echo off\r\necho ok\r\nexit /b 0\r\n", encoding="utf-8")
else:
    _fixture_java.write_text("#!/bin/sh\necho ok\nexit 0\n", encoding="utf-8")
    _fixture_java.chmod(0o755)
KOTLIN_SNIPPET = 'fun main() { println(42) }'

if EXE:
    env = {**os.environ, "CODECALC_RUNTIME_PATH": str(_kotlin_fixture_dir)}
    p = subprocess.run(
        [str(EXE), "--lang", "kotlin", "--timeout", "30"],
        input=KOTLIN_SNIPPET, capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, timeout=60)
    try:
        r = json.loads(p.stdout)
        _parsed = True
    except json.JSONDecodeError:
        r, _parsed = {}, False
    check("rust: a missing kotlinc parses as JSON, not a crash",
          _parsed, f"-> stdout={p.stdout[:200]!r} stderr={p.stderr[:200]!r}")
    if _parsed:
        check("rust: ...ok is false", r.get("ok") is False, f"-> {r}")
        check("rust: ...fails at the COMPILE phase, not run",
              r.get("phase") == "compile", f"-> {r.get('phase')!r}")
        check("rust: ...NOT a bare, unexplained os-error spawn failure",
              "runtime unavailable" in (r.get("stderr") or ""),
              f"-> {r.get('stderr')!r}")
        check("rust: ...and names the actual missing binary (kotlinc)",
              "kotlinc" in (r.get("stderr") or ""), f"-> {r.get('stderr')!r}")
        # null, not the OLD Rust-internal `-2` sentinel: "nothing spawned"
        # now reads the same way on a compile failure as it does on a
        # missing single-command runtime, and as the Python fallback's own
        # `_runtime_unavailable_result` always has (see
        # docs/contract/README.md's "null means not measured" convention).
        check("rust: ...exit_code is null (nothing spawned), same convention "
              "as a missing single-command runtime, not Rust's old -2 sentinel",
              r.get("exit_code") is None, f"-> {r.get('exit_code')!r}")
        # `error` (not just `stderr`) is what `errors.ensure_code` reads —
        # this is the fact the whole fix exists to establish: a caller sees
        # the SAME code regardless of which backend answered.
        check("rust: ...classifies runtime_unavailable via ensure_code",
              errors.ensure_code(dict(r)).get("code") == errors.RUNTIME_UNAVAILABLE,
              f"-> {errors.ensure_code(dict(r)).get('code')!r} error={r.get('error')!r}")
else:
    skip("rust: kotlin missing-compiler fixture", "codecalc-exec not built")

_saved_rust_bin = executor._rust
_saved_runtime_path_env = os.environ.get("CODECALC_RUNTIME_PATH")
executor._rust = None  # force the Python fallback for this call
os.environ["CODECALC_RUNTIME_PATH"] = str(_kotlin_fixture_dir)
try:
    fb = executor.execute("kotlin", KOTLIN_SNIPPET, timeout=30)
finally:
    executor._rust = _saved_rust_bin
    if _saved_runtime_path_env is None:
        os.environ.pop("CODECALC_RUNTIME_PATH", None)
    else:
        os.environ["CODECALC_RUNTIME_PATH"] = _saved_runtime_path_env
check("python fallback: a missing kotlinc does not raise, returns a result",
      isinstance(fb, dict), f"-> {type(fb)}")
check("python fallback: ...ok is false", fb.get("ok") is False, f"-> {fb}")
check("python fallback: ...fails at the COMPILE phase, not run",
      fb.get("phase") == "compile", f"-> {fb.get('phase')!r}")
check("python fallback: ...names both the phase and the missing binary",
      "runtime unavailable" in (fb.get("stderr") or "")
      and "kotlinc" in (fb.get("stderr") or ""),
      f"-> {fb.get('stderr')!r}")
# The Python fallback's sentinel for "nothing spawned" has always been
# exit_code None (see executor._runtime_unavailable_result) — the SAME
# convention the Rust backend now also uses for this failure (it used to
# report its own internal `-2` here instead; see the "rust:" checks above).
check("python fallback: ...exit_code is None, its OWN not-installed "
      "sentinel — same as a missing single-command runtime gets here",
      fb.get("exit_code") is None, f"-> {fb.get('exit_code')!r}")
check("python fallback: ...classifies runtime_unavailable via ensure_code",
      errors.ensure_code(dict(fb)).get("code") == errors.RUNTIME_UNAVAILABLE,
      f"-> {errors.ensure_code(dict(fb)).get('code')!r} error={fb.get('error')!r}")

shutil.rmtree(_kotlin_fixture_dir, ignore_errors=True)

# ═══ availability is asked of the PATH the sandbox runs on ════════════════
# doctor and every real run resolve runtimes on registry.runtime_path(), which
# honours CODECALC_RUNTIME_PATH. Both availability probes looked on the server's
# own PATH instead, so the language list offered what a run could not find and
# hid what it could. Three tools exist ONLY in the named folder (kotlinc and
# java together, because kotlin needs a second lookup); python3 exists only
# outside it.
_only_here = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-runtime-path-"))
for _tool in ("lua", "kotlinc", "java"):
    _f = _only_here / (f"{_tool}.bat" if os.name == "nt" else _tool)
    _f.write_text("@echo off\r\necho only here\r\n" if os.name == "nt"
                  else "#!/bin/sh\necho only here\n", encoding="utf-8")
    _f.chmod(0o755)
_saved_rust_bin = executor._rust
_saved_runtime_path_env = os.environ.get("CODECALC_RUNTIME_PATH")
os.environ["CODECALC_RUNTIME_PATH"] = str(_only_here)
try:
    _doctor = {r["name"]: r["status"] == "installed" for r in doctor.report()["runtimes"]}
    check("runtime path: CONTROL — doctor sees exactly the tools in the folder",
          (_doctor["lua"], _doctor["kotlin"], _doctor["python3"]) == (True, True, False),
          f"-> {[n for n, ok in _doctor.items() if ok]}")
    for _label, _bin in (("rust", EXE), ("python fallback", None)):
        if _label == "rust" and not EXE:
            skip("rust: availability on CODECALC_RUNTIME_PATH", "codecalc-exec not built")
            continue
        executor._rust = str(_bin) if _bin else None
        # doctor lists each language once; the catalog also carries `c++`.
        _listed = {e["name"]: e["available"] for e in executor.catalog() if e["name"] in _doctor}
        check(f"{_label}: the language list agrees with doctor on every language",
              _listed == _doctor,
              f"-> differ: {sorted(n for n in _doctor if _listed.get(n) != _doctor[n])}")
        _ran = executor.execute("lua", "print(1)", timeout=10)
        _missing = executor.execute("python3", "print(1)", timeout=10)
        check(f"{_label}: a real run agrees with the list",
              _ran.get("ok") is True and (_ran.get("stdout") or "").splitlines() == ["only here"]
              and errors.ensure_code(dict(_missing)).get("code") == errors.RUNTIME_UNAVAILABLE,
              f"-> lua={_ran.get('stdout')!r}/{_ran.get('error')!r} python3={_missing.get('error')!r}")
    # A run starts in its own folder, so a relative entry names a different place
    # there than it does here. The list must not count what only this side sees.
    _saved_cwd = pathlib.Path.cwd()
    os.chdir(_only_here.parent)
    os.environ["CODECALC_RUNTIME_PATH"] = _only_here.name
    try:
        for _label, _bin in (("rust", EXE), ("python fallback", None)):
            if _label == "rust" and not EXE:
                continue
            executor._rust = str(_bin) if _bin else None
            _listed = [e["name"] for e in executor.catalog() if e["available"]]
            check(f"{_label}: a relative CODECALC_RUNTIME_PATH entry offers nothing",
                  not _listed, f"-> {_listed}")
            _ran = errors.ensure_code(executor.execute("lua", "print(1)", timeout=10))
            check(f"{_label}: ...because a run cannot start from it",
                  _ran.get("code") == errors.RUNTIME_UNAVAILABLE, f"-> {_ran.get('stdout')!r}")
        check("runtime path: doctor does not count a relative entry either",
              not [r for r in doctor.report()["runtimes"] if r["status"] != "supported"],
              f"-> {[r['name'] for r in doctor.report()['runtimes'] if r['status'] != 'supported']}")
        check("python fallback: ...nor does a run look there",
              executor._resolve_argv0("lua") is None, f"-> {executor._resolve_argv0('lua')!r}")
        # The other way round: the entry names nothing here and a runtime in the
        # program's own folder, which the list does not know about.
        os.chdir(_saved_cwd)
        _own = _only_here.parent / (_only_here.name + "-own")
        shutil.copytree(_only_here, _own / _only_here.name)
        for _label, _bin in (("rust", EXE), ("python fallback", None)):
            if _label == "rust" and not EXE:
                continue
            executor._rust = str(_bin) if _bin else None
            _ran = errors.ensure_code(
                executor.execute("lua", "print(1)", timeout=10, workdir=str(_own)))
            check(f"{_label}: ...nor from the program's own folder",
                  _ran.get("code") == errors.RUNTIME_UNAVAILABLE, f"-> {_ran.get('stdout')!r}")
        shutil.rmtree(_own, ignore_errors=True)
    finally:
        os.chdir(_saved_cwd)
    # shutil.which looks in the current folder first on Windows, whatever path it
    # is given.
    _empty = _only_here / "empty"
    _empty.mkdir()
    os.environ["CODECALC_RUNTIME_PATH"] = str(_empty)
    os.chdir(_only_here)
    try:
        check("runtime path: a tool in the current folder does not count",
              registry.which("lua") is None, f"-> {registry.which('lua')!r}")
    finally:
        os.chdir(_saved_cwd)
    # A program just compiled is named by its whole path: nothing to search for,
    # and PATHEXT has no say in it.
    _built = next(p for p in _only_here.iterdir() if p.stem == "lua")
    _pathext = os.environ.get("PATHEXT")
    os.environ["PATHEXT"] = ".XYZ"
    try:
        check("runtime path: a whole path is taken as it stands",
              registry.which(str(_built)) == str(_built)
              and registry.which(str(_built) + "-gone") is None)
    finally:
        if _pathext is None:
            del os.environ["PATHEXT"]
        else:
            os.environ["PATHEXT"] = _pathext
    # A folder that this user may not look into is passed over.
    _real_stat = pathlib.Path.stat

    def _closed(self, **kw):
        if self.parent == _empty:
            raise PermissionError(13, "Permission denied", str(self))
        return _real_stat(self, **kw)

    os.environ["CODECALC_RUNTIME_PATH"] = os.pathsep.join([str(_empty), str(_only_here)])
    pathlib.Path.stat = _closed
    try:
        check("runtime path: a closed folder does not hide the ones after it",
              registry._is_file(str(_empty / "lua")) is False
              and (registry.which("lua") or "").startswith(str(_only_here / "lua")),
              f"-> {registry.which('lua')!r}")
    finally:
        pathlib.Path.stat = _real_stat
    if sys.platform == "linux":
        # One folder name that is not UTF-8 made the binary drop the whole value.
        _raw = _only_here / os.fsdecode(b"dir\xe9")
        _raw.mkdir()
        os.environ["CODECALC_RUNTIME_PATH"] = os.pathsep.join([str(_raw), str(_only_here)])
        for _label, _bin in (("rust", EXE), ("python fallback", None)):
            if _label == "rust" and not EXE:
                continue
            executor._rust = str(_bin) if _bin else None
            _listed = {e["name"] for e in executor.catalog() if e["available"]}
            _ran = executor.execute("lua", "print(1)", timeout=10)
            check(f"{_label}: a folder name that is not UTF-8 does not hide the others",
                  "lua" in _listed and "python3" not in _listed
                  and _ran.get("stdout") == "only here\n", f"-> {_listed} {_ran.get('error')!r}")
    if os.name == "nt":
        os.environ["CODECALC_RUNTIME_PATH"] = f'"{_only_here}"'
        for _label, _bin in (("rust", EXE), ("python fallback", None)):
            if _label == "rust" and not EXE:
                continue
            executor._rust = str(_bin) if _bin else None
            _listed = {e["name"] for e in executor.catalog() if e["available"]}
            check(f"{_label}: a folder written in quotes is searched",
                  "lua" in _listed, f"-> {_listed}")
    check("runtime path: quotes on Windows are read as the binary reads them",
          registry._split_path('"C:\\a;b\\bin";C:\\c;;"C:\\d', windows=True)
          == ["C:\\a;b\\bin", "C:\\c", "", "C:\\d"])
finally:
    executor._rust = _saved_rust_bin
    if _saved_runtime_path_env is None:
        os.environ.pop("CODECALC_RUNTIME_PATH", None)
    else:
        os.environ["CODECALC_RUNTIME_PATH"] = _saved_runtime_path_env
    shutil.rmtree(_only_here, ignore_errors=True)



# ═══ batch files: the list, doctor and a run agree on Windows (THE-2217) ══
# Kotlin ships `kotlinc`, a script for POSIX shells, beside `kotlinc.bat`. The
# binary picked the first, which Windows cannot start, while the list and doctor
# counted the second. A batch file gets paths relative to the work folder.
_saved_pathext = os.environ.get("PATHEXT")
os.environ["PATHEXT"] = ".COM;.EXE;.BAT;.CMD;.VBS;.JS"
try:
    check("batch: a name stands for the files Windows can start, never for itself",
          registry._windows_names("kotlinc")
          == ["kotlinc.com", "kotlinc.exe", "kotlinc.bat", "kotlinc.cmd"]
          and registry._windows_names("Lua.EXE") == ["Lua.EXE"],
          f"-> {registry._windows_names('kotlinc')}")
finally:
    if _saved_pathext is None:
        del os.environ["PATHEXT"]
    else:
        os.environ["PATHEXT"] = _saved_pathext
_line = executor.batch_command(
    ["C:\\Program Files (x86)\\k.bat", "C:\\a b\\m.kt", "x,y;z=1", "C:\\end\\"], "C:\\cmd.exe")
check("batch: every word is quoted, and cmd.exe drops only the outermost pair",
      _line == '"C:\\cmd.exe" /d /e:on /v:off /s /c ""C:\\Program Files (x86)\\k.bat" '
               '"C:\\a b\\m.kt" "x,y;z=1" "C:\\end\\\\""', f"-> {_line}")
_passed = []
for _bad in "&|<>^%!\"\n\r":
    try:
        _passed.append(executor.batch_command(["k.bat", f"a{_bad}b"], "cmd.exe"))
    except OSError:
        pass  # refused, as it should be
check("batch: a character that cannot be passed as plain text is refused", not _passed, f"-> {_passed}")
_line = executor.batch_command(
    ["k.bat", "C:\\a) else b & c\\.codecalc-run\\m.kt", "C:\\a) else b & c/out.jar"],
    "cmd.exe", "C:\\a) else b & c")
check("batch: a path in the work folder is passed without the folder's name",
      _line.endswith('/c ""k.bat" ".codecalc-run\\m.kt" "out.jar""'), f"-> {_line}")
_passed = []
for _bad in ("\\\\host\\share\\w", "\\\\?\\C:\\w", "//host/share", "\\/host/s", "/\\host\\s"):
    try:
        _passed.append(executor.batch_command(["k.bat"], "cmd.exe", _bad))
    except OSError:
        pass  # refused, as it should be
check("batch: a network work folder is refused", not _passed, f"-> {_passed}")


def _passed_line(arg, cwd):
    try:
        return executor.batch_command(["k.bat", arg], "cmd.exe", cwd).split(" ", 6)[-1]
    except OSError as exc:
        return str(exc)


_passed = [_passed_line(_arg, _cwd)
           for _arg, _cwd in (("-IC:\\a b\\.codecalc-run/..", "C:\\a b\\.codecalc-run"),
                              (".read C:\\w\\m.sql", "C:\\w\\"), ("C:/w\\m.kt", "C:/w"),
                              ("C:\\w\\m.kt", "C:/w/"), ("C:\\work2\\m.kt", "C:\\work"),
                              ("C:\\R&D\\p\\m.kt", "C:\\R&D\\p\\."),
                              ("C:\\R&D\\p\\.\\m.kt", "C:\\R&D\\\\p"),
                              ("C:\\R&D\\q\\..\\m.kt", "C:\\R&D\\q\\.."),
                              ("c:\\r&d\\\u00c9\\m.kt", "C:\\R&D\\\u00e9"))]
check("batch: ...also behind an option, and with the folder written in another way",
      _passed == ['""k.bat" "-I..""', '""k.bat" ".read m.sql""', '""k.bat" "m.kt""',
                  '""k.bat" "m.kt""', '""k.bat" "C:\\work2\\m.kt""'] + ['""k.bat" "m.kt""'] * 4,
      f"-> {_passed}")
# A tool that is a batch file is listed, so no plan may hold what one is refused.
_passed = []
for _name, _entry in registry.LANGUAGES.items():
    _work = "C:\\R&D 100%\\w"
    for _plan in (_entry["compile"], _entry["run"]):
        if not _plan or not registry.plan_supported(_name, windows=True):
            continue
        _argv = [_part.replace("{file}", f"{_work}\\.codecalc-run\\main.x")
                 .replace("{exe}", f"{_work}\\.codecalc-run\\main.exe")
                 .replace("{work}", f"{_work}\\.codecalc-run") for _part in _plan]
        try:
            executor.batch_command(["tool.bat", *_argv[1:]], "cmd.exe", _work)
        except OSError as _exc:
            _passed.append(f"{_name}: {_exc}")
check("batch: every plan for Windows runs with a tool that is a batch file",
      not _passed, f"-> {_passed}")
check("batch: a runtime folder with a \\\\?\\ prefix is known with either slash",
      registry.batch_path_problem("//?/C:/k/k.bat") is not None
      and registry.batch_path_problem("C:/k/k.bat") is None)

# A runtime check does not look in the current folder.
_here = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-user-folder-"))
_there = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-asked-"))
if os.name == "nt":
    (_there / "lua.bat").write_text("@echo off\r\ncd\r\ncall helper\r\nexit /b 0\r\n", encoding="utf-8")
    (_there / "helper.bat").write_text("@echo installed helper\r\n", encoding="utf-8")
    (_here / "helper.bat").write_text("@echo helper of the user folder\r\n", encoding="utf-8")
    # The same for a tool that the server itself starts.
    shutil.copy(pathlib.Path(os.environ["SYSTEMROOT"]) / "System32" / "hostname.exe",
                _here / "local-tool.exe")
else:
    (_there / "lua.bat").write_text("#!/bin/sh\npwd\nls\n", encoding="utf-8")
    (_there / "lua.bat").chmod(0o755)
_saved_cwd = pathlib.Path.cwd()
os.chdir(_here)
try:
    _version, _problem, *_ = doctor._probe_version("lua", str(_there / "lua.bat"))
    if os.name == "nt":
        _batch = subprocess.run(**executor.startable([str(_there / "lua.bat")], str(_here),
                                                     {**executor._env(), "PATH": str(_there)}),
                                capture_output=True, text=True).stdout
        check("batch: programs are found on PATH, not in the current folder",
              "installed helper" in _batch and "user folder" not in _batch, f"-> {_batch!r}")
        _tool = runtimes._run(["local-tool"])
        check("a tool of the server is found on PATH, not in the current folder",
              not _tool.spawned and "not found" in (_tool.error or ""), f"-> {_tool}")
finally:
    os.chdir(_saved_cwd)
check("a runtime check runs in an empty folder of its own",
      _version is not None and "codecalc-probe-" in _version and _problem is None
      and not pathlib.Path(_version).exists(), f"-> {_version!r} {_problem!r}")
# What a version check started ends with it, or it would hold the check open: past
# the time limit, and when the first program ends before the one it started. By
# whole paths, so that the runtime path in use here does not matter.
if os.name == "nt":
    _s32 = pathlib.Path(os.environ["SYSTEMROOT"]) / "System32"
    _wait = f'"{_s32}\\ping.exe" -n 20 127.0.0.1'
    _checks = {"waits for": f"@echo off\r\n{_wait}\r\n",
               "leaves": f"@echo off\r\necho version 7\r\nstart /b \"\" {_wait}\r\n"}
else:
    _wait = f'{shutil.which("sleep", path=os.defpath + os.pathsep + "/usr/bin")} 20'
    _checks = {"waits for": f"#!/bin/sh\n{_wait}\n",
               "leaves": f"#!/bin/sh\necho version 7\n{_wait} &\n"}
_saved_limit = doctor._PROBE_TIMEOUT_S.get("lua")
_probe_folders = set(pathlib.Path(tempfile.gettempdir()).glob("codecalc-probe-*"))
doctor._PROBE_TIMEOUT_S["lua"] = 2
try:
    for _how, _text in _checks.items():
        (_there / "lua.bat").write_bytes(_text.encode())
        _t0 = time.monotonic()
        _got = doctor._probe_version("lua", str(_there / "lua.bat"))
        _t0 = time.monotonic() - _t0
        check(f"a version check that {_how} another program ends in time",
              _t0 < 7 and (_got[3] is True if _how == "waits for" else _got[0] == "version 7"),
              f"-> {_t0:.1f}s {_got}")
finally:
    if _saved_limit is None:
        del doctor._PROBE_TIMEOUT_S["lua"]
    else:
        doctor._PROBE_TIMEOUT_S["lua"] = _saved_limit
# Output without end is not kept until the time limit, and only the beginning is read.
(_there / "much").write_text(("y" * 99 + "\n") * 5000, encoding="utf-8")
if os.name == "nt":
    _show = f'@type "{_there}\\much"\r\n'
    _checks = {"ends": f"@echo version 7\r\n{_show}", "does not": f":again\r\n{_show}@goto again\r\n"}
else:
    _show = f'{shutil.which("cat", path=os.defpath + os.pathsep + "/usr/bin")} "{_there}/much"\n'
    _checks = {"ends": f"#!/bin/sh\necho version 7\n{_show}",
               "does not": f"#!/bin/sh\nwhile :; do {_show}done\n"}
for _how, _text in _checks.items():
    (_there / "lua.bat").write_bytes(_text.encode())
    _t0 = time.monotonic()
    _got = doctor._probe_version("lua", str(_there / "lua.bat"))
    _t0 = time.monotonic() - _t0
    check(f"a version check of a program that writes much and {_how}: "
          + ("its first line counts" if _how == "ends" else "ended early, and no evidence"),
          _got[0] == "version 7" if _how == "ends"
          else _t0 < 4 and "more than 1 MiB" in (_got[1] or "") and _got[2:4] == (False, True),
          f"-> {_t0:.1f}s {_got}")
(_there / "lua.bat").write_bytes(_checks["ends"].encode())
_got = len(doctor._run_check([str(_there / "lua.bat")], 30).stdout)
check("...and only the beginning is read", 0 < _got <= 65536, f"-> {_got}")
(_there / "much").unlink()
_got = set(pathlib.Path(tempfile.gettempdir()).glob("codecalc-probe-*")) - _probe_folders
check("...and its folder is removed", not _got, f"-> {_got}")
_saved_tmp = tempfile.tempdir
tempfile.tempdir = str(_there / "nowhere")
try:
    _got = doctor._probe_version("lua", str(_there / "lua.bat"))
finally:
    tempfile.tempdir = _saved_tmp
check("a version check with no folder to run in is no evidence against the runtime",
      _got[0] is None and "not probed" in (_got[1] or "") and _got[2:4] == (False, True),
      f"-> {_got}")
# Nor is anything else that keeps the check itself from starting.
import errno

_unfit = [("a full host", doctor.subprocess, "Popen", OSError(errno.EMFILE, "too many files"))]
if os.name == "nt":
    _startable = executor.startable
    _unfit += [("a temporary folder on the network", executor, "startable",
                lambda argv, _cwd, env: _startable(argv, "\\\\host\\share\\tmp", env)),
               ("a program that stays suspended", doctor, "_resume", lambda _child: False)]
for _label, _owner, _name, _instead in _unfit:
    def _raise(*_a, _exc=_instead, **_k):
        raise _exc
    _saved = getattr(_owner, _name)
    setattr(_owner, _name, _raise if isinstance(_instead, Exception) else _instead)
    try:
        _got = doctor._probe_version("lua", str(_there / "lua.bat"))
    finally:
        setattr(_owner, _name, _saved)
    check(f"...nor {_label}",
          _got[0] is None and "not probed" in (_got[1] or "") and _got[2:4] == (False, True),
          f"-> {_got}")
# Outside its job object a program could not be ended with what it started.
if os.name == "nt":
    (_there / "lua.bat").write_text(f'@echo ran>"{_there}\\ran"\r\n@echo version 7\r\n',
                                    encoding="utf-8")
    for _name, _answer in (("_create_windows_job", None), ("_assign_windows_job", False)):
        _saved_job = getattr(doctor.guarded, _name)
        setattr(doctor.guarded, _name, lambda *_a, _answer=_answer: _answer)
        try:
            _got = doctor._probe_version("lua", str(_there / "lua.bat"))
        finally:
            setattr(doctor.guarded, _name, _saved_job)
        check(f"a version check without its job does not start the runtime ({_name})",
              _got[0] is None and "not probed" in (_got[1] or "") and _got[2:4] == (False, True)
              and not (_there / "ran").exists(), f"-> {_got}")
        (_there / "ran").unlink(missing_ok=True)
    _got = set(pathlib.Path(tempfile.gettempdir()).glob("codecalc-probe-*")) - _probe_folders
    check("...and leaves no folder", not _got, f"-> {_got}")

# Where no batch file is started, one does not hide a program further on the path.
if os.name == "nt":
    def _tried(call, *args):
        """What `call` answers, or its error, so that one failure is one FAIL."""
        try:
            return call(*args)
        except Exception as exc:
            return exc

    def _proto_files():
        return set(pathlib.Path(tempfile.gettempdir()).glob("codecalc-proto-*"))

    _first, _then = _there / "first", _there / "then"
    _first.mkdir()
    _then.mkdir()
    for _tool in ("python3", "node", "uv", "mise", "only"):
        (_first / f"{_tool}.cmd").write_text("@echo batch\r\n", encoding="utf-8")
        if _tool != "only":
            shutil.copy(_s32 / "hostname.exe", _then / f"{_tool}.exe")
    _saved_paths = {k: os.environ.get(k) for k in ("PATH", "CODECALC_RUNTIME_PATH")}
    os.environ["PATH"] = os.environ["CODECALC_RUNTIME_PATH"] = f"{_first};{_then}"
    try:
        # hostname.exe does not know the worker's options: it starts, and ends.
        for _tool in ("python3", "node"):
            _got = _tried(sessions._spawn_worker, _tool, _there)
            check(f"a program behind a batch file: a {_tool} session starts it",
                  isinstance(_got, tuple) and "FileNotFoundError" not in str(_got[1]), f"-> {_got}")
            if isinstance(_got, tuple) and _got[0] is not None:
                _got[0].close()
        check("...and the runtime managers", runtimes._on_path("mise")
              and runtimes._run(["mise"]).spawned is True, f"-> {runtimes._run(['mise'])}")
        check("...and an install, from the path of a run",
              packages._manager("uv") == str(_then / "uv.exe"), f"-> {packages._manager('uv')}")
        # The direct start by name finds a .exe whatever PATHEXT says.
        _saved_pathext = os.environ.get("PATHEXT")
        os.environ["PATHEXT"] = ".CMD;.BAT"
        try:
            _got = (runtimes._run(["mise"]).spawned, runtimes._on_path("mise"),
                    packages._manager("uv"), registry.which("uv"))
        finally:
            if _saved_pathext is None:
                del os.environ["PATHEXT"]
            else:
                os.environ["PATHEXT"] = _saved_pathext
        check("...and each of them when PATHEXT names no .EXE",
              _got == (True, True, str(_then / "uv.exe"), str(_first / "uv.cmd")), f"-> {_got}")
        os.environ["CODECALC_RUNTIME_PATH"] = str(_first)
        check("...or from the server's, when the other has the batch file only",
              packages._manager("uv") == str(_then / "uv.exe"), f"-> {packages._manager('uv')}")
        _got = runtimes._run(["only"])
        check("a batch file with nothing behind it is called one",
              not _got.spawned and "is a batch file" in (_got.error or "")
              and not runtimes._on_path("only")
              and packages._manager("only") == str(_first / "only.cmd"), f"-> {_got}")
        (_first / "npm.cmd").write_text(f'@echo ran>"{_there}\\npm-ran"\r\n', encoding="utf-8")
        _got = packages.install("node", "left-pad", workdir=str(_there))
        check("an install that finds only npm.cmd says why it does not start",
              _got.get("ok") is False and "npm.cmd is a batch file" in _got.get("error", "")
              and not (_there / "npm-ran").exists(), f"-> {_got}")
        for _label in ("a session worker with no program says why", "...or that does not start"):
            _before = _proto_files()
            for _tool in ("python3", "node"):
                _got = _tried(sessions._spawn_worker, _tool, _there)
                check(f"{_label}, and leaves no file ({_tool})",
                      isinstance(_got, tuple) and _got[0] is None and _got[1]
                      and ("..." in _label or "is a batch file" in _got[1])
                      and _proto_files() == _before,
                      f"-> {_got} {_proto_files() - _before}")
                (_then / f"{_tool}.exe").write_bytes(b"not a program")
            os.environ["CODECALC_RUNTIME_PATH"] = str(_then)
    finally:
        for _k, _v in _saved_paths.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
shutil.rmtree(_here, ignore_errors=True)
shutil.rmtree(_there, ignore_errors=True)

_saved_flag = os.environ.get("CODECALC_WIN_APPCONTAINER")
_read = []
try:
    for _value in ("1", "true", "True", "TRUE", "tRue", "0", "yes", ""):
        os.environ["CODECALC_WIN_APPCONTAINER"] = _value
        if doctor._windows_isolation()["appcontainer_security_isolation"]["requested"]:
            _read.append(_value)
finally:
    if _saved_flag is None:
        del os.environ["CODECALC_WIN_APPCONTAINER"]
    else:
        os.environ["CODECALC_WIN_APPCONTAINER"] = _saved_flag
check("CODECALC_WIN_APPCONTAINER is read as the binary reads it",
      _read == ["1", "true", "True", "TRUE", "tRue"], f"-> {_read}")

if os.name != "nt":
    skip("batch: real runs", "batch files run on Windows only")
else:
    _batch_root = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-batch-"))
    _system = pathlib.Path(os.environ["SYSTEMROOT"]) / "System32"
    _saved_env = {k: os.environ.get(k) for k in
                  ("CODECALC_RUNTIME_PATH", "CODECALC_WIN_JOB_AT_CREATION",
                   "CODECALC_WIN_APPCONTAINER", "PATH", "COMSPEC")}
    # (label, binary, setting, what a run on that route says about itself)
    _routes = [("python fallback", None, {}, "")]
    if EXE:
        _routes += [
            ("rust", str(EXE), {}, ""),
            ("rust, old job route", str(EXE), {"CODECALC_WIN_JOB_AT_CREATION": "0"},
             "process_limit_enforcement_unverified_on_windows"),
            ("rust, AppContainer", str(EXE), {"CODECALC_WIN_APPCONTAINER": "1"},
             "appcontainer_isolation_unverified_on_windows")]
    else:
        skip("rust: batch files", "codecalc-exec not built")

    def _tool_folder(name, **files):
        folder = _batch_root / name
        folder.mkdir()
        for file, text in files.items():
            (folder / file.replace("_", ".")).write_bytes(text.encode())
        return folder

    def _three_answers(folder, lang, code, **kw):
        """(list, doctor, run) for `lang` with `folder` as the whole runtime path."""
        os.environ["CODECALC_RUNTIME_PATH"] = str(folder)
        listed = {e["name"]: e["available"] for e in executor.catalog()}[lang]
        row = next(r for r in doctor.report()["runtimes"] if r["name"] == lang)
        return listed, row, errors.ensure_code(executor.execute(lang, code, timeout=30, **kw))

    try:
        # The server's own PATH has a lua.exe that the runtime path does not.
        _other = _batch_root / "other"
        _other.mkdir()
        shutil.copy(_system / "hostname.exe", _other / "lua.exe")
        os.environ["PATH"] = str(_other) + os.pathsep + os.environ["PATH"]
        _echo = "@echo off\r\necho batch got %~nx1\r\nexit /b 3\r\n"
        _folders = [
            (_tool_folder("bat", lua="#!/bin/sh\n", lua_bat=_echo), "batch got main.lua", 3),
            (_tool_folder("cmd", lua_cmd=_echo), "batch got main.lua", 3),
            (_tool_folder("com"), "print the file", 0),
        ]
        shutil.copy(_system / "more.com", _folders[2][0] / "lua.com")
        _script_only = _tool_folder("script", lua="#!/bin/sh\n", lua_js="1\n")
        _amp = _tool_folder("a&b", lua_bat=_echo)
        # Laid out as Kotlin is: the batch file in `bin`, what it needs in `lib`.
        # And a tool of another kind beside it, which needs its own folder only.
        _dist = _tool_folder("dist")
        for _part in ("bin", "lib"):
            (_dist / _part).mkdir()
        (_dist / "bin" / "kotlinc.bat").write_bytes(
            # Opens the file and nothing else, as Java does; `copy` looks in the folder.
            b'@set /p _a=<"%~dp0..\\lib\\kotlin-compiler.jar" || exit /b 1\r\n'
            b'@echo %_a%>"%~4"\r\n')
        (_dist / "bin" / "java.bat").write_bytes(b'@type "%~2"\r\n')
        (_dist / "bin" / "lua.bat").write_bytes(b'@type "%~dp0own.txt"\r\n')
        (_dist / "bin" / "own.txt").write_text("from its own folder")
        (_dist / "lib" / "kotlin-compiler.jar").write_text("from lib")
        _jar = _dist / "lib" / "kotlin-compiler.jar"
        _every_app = "*S-1-15-2-1"
        for _nr, (_label, _bin, _setting, _token) in enumerate(_routes):
            executor._rust = _bin
            os.environ.pop("CODECALC_WIN_JOB_AT_CREATION", None)
            os.environ.pop("CODECALC_WIN_APPCONTAINER", None)
            os.environ.update(_setting)
            for _folder, _said, _code in _folders:
                _listed, _row, _ran = _three_answers(_folder, "lua", "print the file")
                check(f"{_label}: a runtime that is only a .{_folder.name} file is listed and runs",
                      _listed and _row["status"] == "installed"
                      and (_ran.get("stdout") or "").strip() == _said
                      and _ran.get("exit_code") == _code
                      and (not _token or _token in _ran.get("unenforced", [])),
                      f"-> {_listed} {_row['status']} {_ran.get('exit_code')!r} "
                      f"{_ran.get('stdout')!r} {_ran.get('error')!r}")
                check(f"{_label}: doctor warns about a batch file in the AppContainer, and only there",
                      ("AppContainer" in (_row.get("detail") or ""))
                      == ("AppContainer" in _label and _folder.name != "com"),
                      f"-> {_row.get('detail')!r}")
            _pf = os.environ.get("PROGRAMFILES", "")
            os.environ["PROGRAMFILES"] = str(_folders[0][0])
            _row = _three_answers(_folders[0][0], "lua", "x")[1]
            os.environ["PROGRAMFILES"] = _pf
            check(f"{_label}: ...nor where Windows lets app containers read",
                  _row["status"] == "installed" and not _row.get("detail"), f"-> {_row}")
            for _acl, _args, _open in (
                    ("open to them", [(_dist, "/grant", _every_app + ":(OI)(CI)RX")], True),
                    # Windows passes over a deny entry for app containers.
                    ("open to them, with a deny entry",
                     [(_dist / "lib", "/deny", _every_app + ":(OI)(CI)R")], True),
                    ("open to them, and the compiler in it not",
                     [(_dist / "lib", "/remove", _every_app), (_jar, "/inheritance:d"),
                      (_jar, "/remove", _every_app)], False),
                    ("closed to them, and the compiler in it open to be read",
                     [(_dist, "/remove", _every_app), (_jar, "/grant", _every_app + ":R")], True),
                    ("closed to app containers", [(_jar, "/reset")], False)):
                for _target, *_change in _args:
                    subprocess.run([str(_system / "icacls.exe"), str(_target), *_change],
                                   capture_output=True, check=True)
                _listed, _row, _ran = _three_answers(_dist / "bin", "kotlin", "x")
                _runs = "from lib" in (_ran.get("stdout") or "")
                check(f"{_label}: Kotlin is listed where it runs, its `lib` {_acl}",
                      _listed == _runs == (_row["status"] == "installed")
                      == (_open or "AppContainer" not in _label)
                      and (_runs or "Program Files" in (_row.get("detail") or "")),
                      f"-> {_listed} {_row} {_ran.get('stdout')!r} {_ran.get('stderr')!r}")
            _listed, _row, _ran = _three_answers(_dist / "bin", "lua", "x")
            check(f"{_label}: a batch file beside a `lib` that it does not need is listed and runs",
                  _listed and _row["status"] == "installed"
                  and "from its own folder" in (_ran.get("stdout") or ""),
                  f"-> {_listed} {_row} {_ran.get('stdout')!r} {_ran.get('stderr')!r}")
            _listed, _row, _ran = _three_answers(_script_only, "lua", "x")
            check(f"{_label}: files Windows cannot start are no runtime",
                  not _listed and _row["status"] != "installed"
                  and _ran.get("code") == errors.RUNTIME_UNAVAILABLE,
                  f"-> {_listed} {_row['status']} {_ran.get('error')!r}")
            _listed, _row, _ran = _three_answers(_amp, "lua", "x")
            check(f"{_label}: a batch file in a folder with `&` is not offered, and doctor says why",
                  not _listed and _row["status"] == "unhealthy"
                  and "batch file" in json.dumps(_row)
                  and _ran.get("code") == errors.RUNTIME_UNAVAILABLE,
                  f"-> {_listed} {_row} {_ran.get('error')!r}")
            _ext = "\\\\?\\" + str(_folders[0][0])
            _listed, _row, _ran = _three_answers(_ext, "lua", "x")
            check(f"{_label}: a batch file under a \\\\?\\ folder is not offered, and doctor says why",
                  not _listed and _row["status"] == "unhealthy"
                  and "batch file" in json.dumps(_row)
                  and _ran.get("code") == errors.RUNTIME_UNAVAILABLE,
                  f"-> {_listed} {_row} {_ran.get('error')!r}")
            # The name of the work folder makes no difference to a batch file,
            # wherever the plan puts the path: alone, or behind an option.
            _marked = _batch_root / "marked"
            _built = '@copy /y "%~dp0built.exe" "%~4"\r\n'
            for _nth, (_line, _name) in enumerate((
                    ("set _a=%~{n}", "a&mark&b"),
                    ("echo %~{n}", "a b&mark&c"),
                    ("if not exist %~{n} echo missing", "zz mark b"),
                    ("if defined NOPE (\r\n  set _a=%~{n}\r\n)", "a) else mark b"),
                    ("for %%i in (%~{n}) do echo %%i", "a) do mark (b"))):
                _first, _second = ("@echo off\r\n" + _line.replace("{n}", _n) + "\r\n"
                                   for _n in "12")
                _tools = _tool_folder(
                    f"named-{_nr}-{_nth}", mark_bat=f'@echo hit>"{_marked}"\r\n',
                    lua_bat=_first + "echo batch got %~nx1\r\nexit /b 0\r\n",
                    sqlite3_bat=_second + "echo batch got %~nx2\r\nexit /b 0\r\n",
                    gcc_bat=_second + _built)
                shutil.copy(_system / "hostname.exe", _tools / "built.exe")
                _work = _batch_root / f"w{_nr}" / _name
                (_work / "x").mkdir(parents=True)
                for _lang, _form in (("lua", str(_work)), ("sqlite", str(_work)), ("c", str(_work)),
                                     ("lua", f"{_work}\\"), ("lua", _work.as_posix()),
                                     ("lua", f"{_work}\\."), ("lua", f"{_work}\\x\\.."),
                                     ("lua", str(_work).replace("\\w", "\\\\w")),
                                     ("lua", str(_work).swapcase())):
                    if _lang == "sqlite" and "exist" in _line:
                        continue  # this plan's argument has a space of its own
                    _ran = _three_answers(_tools, _lang, "x", workdir=_form)[2]
                    check(f"{_label}: {_lang} runs the same in a work folder named {_form[-16:]!r}",
                          not _marked.exists() and _ran.get("ok") is True
                          and (_lang == "c" or "batch got main." in (_ran.get("stdout") or "")),
                          f"-> {_marked.exists()} {_ran.get('stdout')!r} "
                          f"{_ran.get('stderr')!r} {_ran.get('error')!r}")
                    _marked.unlink(missing_ok=True)
            _local = _batch_root / f"local-{_nr}"
            _local.mkdir()
            (_local / "helper.bat").write_text("@echo helper of the work folder\r\n")
            _helped = _tool_folder(
                f"helped-{_nr}", helper_bat="@echo installed helper\r\n",
                lua_bat="@echo off\r\nfor /f \"delims=\" %%i in ('helper') do echo %%i\r\nhelper\r\n")
            os.environ["COMSPEC"] = str(_local / "none.exe")
            _ran = _three_answers(_helped, "lua", "x", workdir=str(_local))[2]
            os.environ["COMSPEC"] = str(_system / "cmd.exe")
            check(f"{_label}: a batch file finds programs on PATH, not in the work folder",
                  (_ran.get("stdout") or "").split("\r\n")[:2] == ["installed helper"] * 2,
                  f"-> {_ran.get('stdout')!r} {_ran.get('stderr')!r}")
            for _form in ("\\\\?\\" + str(_local),
                          "\\\\localhost\\" + str(_local).replace(":", "$", 1)):
                if not pathlib.Path(_form).is_dir():
                    skip(f"{_label}: a work folder written {_form[:5]}...", "it cannot be opened here")
                    continue
                _ran = _three_answers(_helped, "lua", "x", workdir=_form)[2]
                check(f"{_label}: a work folder written {_form[:5]}... is refused",
                      _ran.get("exit_code") is None
                      and _ran.get("code") == errors.RUNTIME_UNAVAILABLE
                      and "is a batch file" in (_ran.get("error") or ""),
                      f"-> {_ran.get('stdout')!r} {_ran.get('error')!r}")
            _work = _batch_root / f"p (x86) \u00e9\u00e8,1;2=3-{_nr}"
            _work.mkdir()
            _ran = _three_answers(_folders[0][0], "lua", "x", workdir=str(_work))[2]
            check(f"{_label}: spaces, brackets and separators in a work folder are passed whole",
                  (_ran.get("stdout") or "").strip() == "batch got main.lua",
                  f"-> {_ran.get('stdout')!r} {_ran.get('stderr')!r}")
    finally:
        executor._rust = _saved_rust_bin
        for _k, _v in _saved_env.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
        shutil.rmtree(_batch_root, ignore_errors=True)


# ═══ 8. max_output_kb is ONE combined stdout+stderr cap (GH #354) ═════════
# The contract says output past the cap is truncated, and the cap is the
# combined size. The fallback gave each stream the whole cap to itself, so a
# mix that fit each stream but not the total came back OK. The fix is one pure
# split, applied once after both drains finish, and the drains share one byte
# count so the overflow kill uses the same total. Marker spelling pinned here:
# the Python backends append "\n…[truncated]" outside the budget.
_MARKER = "\n…[truncated]"
_MARK = _MARKER.encode()
_split = getattr(executor, "split_output_budget", lambda *a: (None, None, None))

_o, _e, _t = _split(10, b"a" * 15, b"")
check("split: stdout alone over the cap keeps cap bytes + one marker",
      _o == b"a" * 10 + _MARK and _e == b"" and _t is True, f"-> {_o!r} {_t}")
_o, _e, _t = _split(10, b"", b"b" * 15)
check("split: stderr alone over the cap keeps cap bytes + one marker",
      _o == b"" and _e == b"b" * 10 + _MARK and _t is True, f"-> {_e!r} {_t}")
_o, _e, _t = _split(10, b"aaaa", b"bbb")
check("split: mixed streams under the cap are kept whole, not truncated",
      (_o, _e, _t) == (b"aaaa", b"bbb", False), f"-> {(_o, _e, _t)!r}")
_o, _e, _t = _split(10, b"a" * 6, b"b" * 6)
check("split: each stream under the cap but combined over is truncated, "
      "fair split, one marker per cut stream",
      _o == b"a" * 5 + _MARK and _e == b"b" * 5 + _MARK and _t is True,
      f"-> {_o!r} {_e!r} {_t}")
_o, _e, _t = _split(10, b"a" * 5, b"b" * 5)
check("split: exactly cap combined is NOT truncated (no off-by-one)",
      (_o, _e, _t) == (b"a" * 5, b"b" * 5, False), f"-> {_t}")
_o, _e, _t = _split(10, b"a" * 10, b"")
check("split: exactly cap on one stream is NOT truncated",
      (_o, _e, _t) == (b"a" * 10, b"", False), f"-> {_t}")
_o, _e, _t = _split(10, b"a" * 6, b"b" * 5)
check("split: one byte over the combined cap IS truncated",
      _t is True, f"-> {_t}")
_o, _e, _t = _split(5, ("é" * 10).encode(), b"")
check("split: a multibyte character straddling the cut is not split (kept 'éé')",
      _o == "éé".encode() + _MARK and _t is True, f"-> {_o!r}")
_TB = b"Traceback (most recent call last):\n  File \"main.py\", line 2\nValueError: boom\n"
_o, _e, _t = _split(1024, b"x" * 10240, _TB)
check("split: a stdout flood keeps a short stderr traceback whole (fair split)",
      _e == _TB and _o == b"x" * (1024 - len(_TB)) + _MARK and _t is True,
      f"-> stderr_intact={_e == _TB} stdout_len={len(_o or b'')}")

# End to end through the real fallback runner, with a real program writing to
# both streams. Verdicts, not exit codes: the overflow kill races natural exit.
def _fallback(code: str, **kw) -> dict:
    return executor._execute_python("python3", code, timeout=20, **kw)


_r = _fallback("import sys; sys.stdout.write('a' * 600); sys.stderr.write('b' * 600)",
               max_output_kb=1)
check("fallback e2e: each stream under 1 KiB, combined over -> OLE + output_truncated",
      _r.get("verdict") == "OLE" and _r.get("output_truncated") is True,
      f"-> verdict={_r.get('verdict')} truncated={_r.get('output_truncated')}")
_r = _fallback("import sys; sys.stdout.write('a' * 300); sys.stderr.write('b' * 300)",
               max_output_kb=1)
check("fallback e2e: mixed streams under the combined cap are not truncated",
      _r.get("verdict") == "OK" and _r.get("output_truncated") is False,
      f"-> verdict={_r.get('verdict')}")
_r = _fallback("import sys; sys.stdout.write('a' * 512); sys.stderr.write('b' * 512)",
               max_output_kb=1)
check("fallback e2e: exactly the combined cap is not truncated",
      _r.get("verdict") == "OK" and _r.get("output_truncated") is False,
      f"-> verdict={_r.get('verdict')}")
_r = _fallback("import sys; sys.stdout.write('a' * 2000)", max_output_kb=1)
check("fallback e2e: stdout alone over the cap -> OLE (unchanged)",
      _r.get("verdict") == "OLE" and _r.get("output_truncated") is True,
      f"-> verdict={_r.get('verdict')}")
_r = _fallback("import sys; sys.stdout.write('b' * 10)"
               "; sys.stderr.write('e' * 2000)", max_output_kb=1)
check("fallback e2e: stderr alone over the cap -> OLE (unchanged)",
      _r.get("verdict") == "OLE" and _r.get("output_truncated") is True,
      f"-> verdict={_r.get('verdict')}")
_r = _fallback("import sys; sys.stdout.write('a' * 40000); sys.stderr.write('b' * 40000)")
check("fallback e2e: default cap 0 (64 KiB) applies to the COMBINED total",
      _r.get("verdict") == "OLE" and _r.get("output_truncated") is True,
      f"-> verdict={_r.get('verdict')}")
_r = _fallback("import sys; sys.stdout.write('a' * 32768); sys.stderr.write('b' * 32768)")
check("fallback e2e: default cap 0 at exactly 64 KiB combined is not truncated",
      _r.get("verdict") == "OK" and _r.get("output_truncated") is False,
      f"-> verdict={_r.get('verdict')}")
# A timeout drops what the program printed, and still has to say it was over the
# cap: otherwise a cut result looks like one that was only slow.
for _what, _bytes, _cut in (("over the cap", 200_000, True), ("under it", 1000, False)):
    _slow = f"import sys, time; sys.stdout.write('x' * {_bytes}); sys.stdout.flush(); time.sleep(60)"
    _runs = {"fallback": executor._execute_python("python3", _slow, timeout=2)}
    if EXE:
        _runs["rust"] = run_exec(_slow, timeout=2)
    for _name, _r in _runs.items():
        check(f"{_name}: a timeout after output {_what} -> TLE, output_truncated={_cut}",
              _r.get("verdict") == "TLE" and _r.get("timed_out") is True
              and _r.get("output_truncated") is _cut,
              f"-> verdict={_r.get('verdict')} truncated={_r.get('output_truncated')}")
# A reader that is not done when the wait for it ends: the size is unknown, but
# what it has read already shows that the output was over the cap.
_real_drain = executor._BoundedDrain.drain


def _slow_drain(self) -> None:
    _real_drain(self)
    time.sleep(8)


for _bytes, _cap_kb, _cut in ((200_000, 64, True), (3000, 1, True), (1000, 64, False)):
    _slow = f"import sys, time; sys.stdout.write('x' * {_bytes}); sys.stdout.flush(); time.sleep(60)"
    executor._BoundedDrain.drain = _slow_drain
    try:
        _r = executor._execute_python("python3", _slow, timeout=1, max_output_kb=_cap_kb)
    finally:
        executor._BoundedDrain.drain = _real_drain
    check(f"fallback: a timeout with {_bytes} bytes read so far -> output_truncated={_cut}, no count",
          _r.get("verdict") == "TLE" and _r.get("output_truncated") is _cut
          and _r.get("stdout_bytes") is None,
          f"-> {_r.get('verdict')} {_r.get('output_truncated')} {_r.get('stdout_bytes')}")


class _Unanswering:
    """An executor process whose streams never close."""

    pid = 0

    def communicate(self, input=None, timeout=None):
        raise subprocess.TimeoutExpired("executor", timeout, output=b"", stderr=b"its diagnostic")


_saved = executor._rust, executor._popen_group, executor._kill_group
executor._rust, executor._popen_group = "executor", lambda *_a, **_k: _Unanswering()
executor._kill_group = lambda _proc: None
try:
    _r = executor.execute("python3", "pass", timeout=1)
finally:
    executor._rust, executor._popen_group, executor._kill_group = _saved
check("an executor that does not answer: what it wrote to stderr is kept",
      _r.get("timed_out") is True and _r.get("stderr") == "its diagnostic", f"-> {_r}")
# The real scenario, at the DEFAULT cap (64 KiB): the program floods stdout to
# 10x the cap, does a little more work, THEN writes a traceback and a sentinel
# to stderr. Nothing is killed at the cap (owner decision 2026-10-27), so the
# traceback is still produced; the fair split keeps all of stderr and gives
# stdout the rest of the budget. The sleep makes the old overflow kill (which
# fires on the drain's first full 64 KiB read) land while the traceback is
# still to come, so this case is deterministic rather than a race. stderr is
# written as bytes: Windows text mode would turn each \n into \r\n.
_SENT = "SENTINEL-DONE\n"
_CAP = 64 * 1024
_r = _fallback("import sys, time; sys.stdout.write('x' * (10 * 65536)); sys.stdout.flush()"
               "; time.sleep(0.5)"
               f"; sys.stderr.buffer.write({_TB + _SENT.encode()!r})")
_err_want = _TB.decode() + _SENT
check("fallback e2e: stdout flood to 10x the cap, then a traceback: whole traceback retained, OLE, truncated",
      _r.get("verdict") == "OLE" and _r.get("output_truncated") is True
      and _r.get("stderr") == _err_want
      and _r.get("stdout") == "x" * (_CAP - len(_err_want)) + _MARKER,
      f"-> verdict={_r.get('verdict')} stderr_ok={_r.get('stderr') == _err_want} "
      f"stdout_len={len(_r.get('stdout') or '')}")
check("fallback e2e: the program ran to completion past the cap (stdout_bytes = 10x cap)",
      _r.get("stdout_bytes") == 10 * 65536, f"-> stdout_bytes={_r.get('stdout_bytes')}")
_r = _fallback("import sys, time; sys.stdout.write('a' * (50 * 65536)); sys.stdout.flush()"
               f"; time.sleep(0.5); sys.stderr.buffer.write({_SENT.encode()!r})")
_kept = len((_r.get("stdout") or "").encode()) + len((_r.get("stderr") or "").encode())
check("fallback e2e: 50x flood runs to completion, sentinel survives, retained bytes <= cap + markers",
      _r.get("verdict") == "OLE" and _r.get("stderr") == _SENT
      and _r.get("stdout_bytes") == 50 * 65536 and _kept <= _CAP + 2 * len(_MARK),
      f"-> verdict={_r.get('verdict')} stdout_bytes={_r.get('stdout_bytes')} kept={_kept}")
_r = executor._execute_python(
    "python3", "import sys, time; sys.stdout.write('a' * 5000); sys.stdout.flush(); time.sleep(30)",
    timeout=3, max_output_kb=1)
check("fallback e2e: flood past the cap, then the wall-clock timeout -> TLE (timeout still wins)",
      _r.get("verdict") == "TLE" and _r.get("timed_out") is True,
      f"-> verdict={_r.get('verdict')} timed_out={_r.get('timed_out')}")
# Compile-timeout path: the compile step runs through the same _run_step. A
# flood past the combined cap that then runs to the timeout must be reported as
# timed out (its captured output is discarded by design), never as an overflow.
_cwd = tempfile.mkdtemp(prefix="cc-compile-timeout-")
try:
    _rc, _o, _e, _to, *_ = executor._run_step(
        [sys.executable, "-c", ("import sys, time; sys.stdout.write('o' * 200000); "
         "sys.stderr.write('e' * 200000); sys.stdout.flush(); sys.stderr.flush(); time.sleep(30)")],
        _cwd, 3, "", 0, 0, 65536)
finally:
    shutil.rmtree(_cwd, ignore_errors=True)
check("compile step: a flood past the combined cap that hits the timeout is timed out, not OLE",
      _to is True and _e == b"<killed: exceeded wall-clock timeout>",
      f"-> timed_out={_to} stderr={_e[:40]!r}")
_r = _fallback("import sys; sys.stderr.write('zzz'); sys.stderr.flush()"
               "; sys.stdout.buffer.write(('é' * 1000).encode())", max_output_kb=1)
check("fallback e2e: multibyte cut lands on a character boundary (510 chars kept)",
      _r.get("stdout") == "é" * 510 + _MARKER and "�" not in (_r.get("stdout") or ""),
      f"-> stdout_chars={len(_r.get('stdout') or '')}")

# Parity with the native executor (GH #354): both backends must apply the same
# combined cap, so the same program gets the same verdict and output_truncated
# whichever one answers. Skipped when no native binary is built, like every
# "rust:" check, rather than comparing the fallback with itself.
_PARITY_CASES = [
    ("each stream under 1 KiB, combined over",
     "import sys; sys.stdout.write('a' * 600); sys.stderr.write('b' * 600)"),
    ("mixed streams exactly at the combined cap",
     "import sys; sys.stdout.write('a' * 512); sys.stderr.write('b' * 512)"),
    ("stdout flood, then a short stderr traceback",
     ("import sys; sys.stdout.write('x' * 10000); sys.stdout.flush()"
      f"; sys.stderr.buffer.write({_TB!r})")),
]
for _label, _code in _PARITY_CASES:
    if EXE is None:
        skip(f"parity: {_label}", "codecalc-exec not built")
        continue
    _rs = run_exec(_code, timeout=20, max_output_kb=1)
    _fb = _fallback(_code, max_output_kb=1)
    check(f"parity: {_label} — same verdict and output_truncated in both backends",
          _rs.get("verdict") == _fb.get("verdict")
          and _rs.get("output_truncated") == _fb.get("output_truncated"),
          f"-> rust={_rs.get('verdict')}/{_rs.get('output_truncated')} "
          f"fallback={_fb.get('verdict')}/{_fb.get('output_truncated')}")
if EXE is not None:
    _rs = run_exec(_PARITY_CASES[2][1], timeout=20, max_output_kb=1)
    check("parity: the stderr traceback is kept whole by the native executor too",
          _rs.get("stderr") == _TB.decode(), f"-> stderr={str(_rs.get('stderr'))[:60]!r}")

# Compile-failure output is capped the same way. The compiler is stubbed so
# the test needs no toolchain: the compile step reports both streams over the
# combined cap, and both must come back marked.
_saved_resolve, _saved_step = executor._resolve_argv0, executor._run_step


def _fake_compile(argv, cwd, timeout, stdin, *a, **k):
    return (1, b"o" * 600, b"e" * 600, False, 0, None, (600, 600))


executor._resolve_argv0 = lambda cmd: cmd
executor._run_step = _fake_compile
try:
    _c = executor._execute_python("c", "int main(void) { return 0; }", timeout=20,
                                  max_output_kb=1)
finally:
    executor._resolve_argv0, executor._run_step = _saved_resolve, _saved_step
check("compile failure: stdout+stderr over the combined cap is output_truncated",
      _c.get("output_truncated") is True,
      f"-> truncated={_c.get('output_truncated')} verdict={_c.get('verdict')}")
check("compile failure: each stream is cut to its fair share and marked",
      _c.get("stdout") == "o" * 512 + _MARKER and _c.get("stderr") == "e" * 512 + _MARKER,
      f"-> stdout_len={len(_c.get('stdout') or '')} stderr_len={len(_c.get('stderr') or '')}")


# Shared wall-clock budget (#353). The fallback used to give compile the full
# timeout and then give run the full timeout again, so a 10 s request could take
# ~20 s. Compile and run now share ONE deadline. The clock is faked and both
# steps are stubbed, so the split is asserted exactly rather than measured.
class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


_budget_clock = _FakeClock()
_budget_calls: list[tuple[str, float]] = []


def _budget_run(*, compile_secs: float, compile_rc: int = 0, compile_err: bytes = b"",
                compile_timed_out: bool = False, run_secs: float = 0.0,
                timeout: int = 10) -> dict:
    """Drive _execute_python's compile + run with a fake clock and stub steps.

    Each step advances the fake clock by its own seconds and records the budget
    it was handed. The first recorded step is always the compile.
    """
    workdir = tempfile.mkdtemp(prefix="cc-budget-")
    _budget_calls.clear()

    def _step(argv, cwd, timeout_arg, stdin, *a, **k):
        if not _budget_calls:
            _budget_calls.append(("compile", timeout_arg))
            _budget_clock.now += compile_secs
            return (compile_rc, b"", compile_err, compile_timed_out, 0, None,
                    executor._Seen(0, len(compile_err), len(compile_err)))
        _budget_calls.append(("run", timeout_arg))
        _budget_clock.now += run_secs
        return (0, b"ran", b"", False, 0, None, executor._Seen(3, 0, 3))

    saved = (executor._run_step, executor._resolve_argv0, time.monotonic)
    executor._run_step = _step
    executor._resolve_argv0 = lambda cmd: cmd
    time.monotonic = _budget_clock
    try:
        return executor._execute_python("c", "int main(void) { return 0; }",
                                        timeout=timeout, workdir=workdir)
    finally:
        executor._run_step, executor._resolve_argv0, time.monotonic = saved
        shutil.rmtree(workdir, ignore_errors=True)


_remaining_fn = getattr(executor, "_remaining_run_budget", None)
check("budget: _remaining_run_budget is deadline - now, None once nothing is left",
      _remaining_fn is not None and _remaining_fn(110.0, 104.0) == 6.0
      and _remaining_fn(110.0, 110.0) is None and _remaining_fn(110.0, 111.0) is None,
      f"-> {_remaining_fn}")

_b = _budget_run(compile_secs=4.0)
check("budget: compile is handed the whole timeout at the start",
      _budget_calls[:1] == [("compile", 10)], f"-> {_budget_calls}")
check("budget: run is handed only the 6 s left after a 4 s compile, not the full 10 s",
      len(_budget_calls) == 2 and _budget_calls[1][0] == "run"
      and abs(_budget_calls[1][1] - 6.0) < 1e-9 and _b.get("verdict") == "OK",
      f"-> {_budget_calls} verdict={_b.get('verdict')}")

_b = _budget_run(compile_secs=10.5)
check("budget: compile over the whole budget -> TLE in phase run, run never started",
      len(_budget_calls) == 1 and _b.get("verdict") == "TLE" and _b.get("phase") == "run",
      f"-> calls={_budget_calls} verdict={_b.get('verdict')} phase={_b.get('phase')}")
check("budget: exhausted-budget result has the Rust shape (timed_out, null exit and byte counts, marker)",
      _b.get("ok") is False and _b.get("timed_out") is True and _b.get("exit_code") is None
      and _b.get("duration_ms") == 0 and _b.get("stdout") == ""
      and _b.get("stdout_bytes") is None and _b.get("stderr_bytes") is None
      and _b.get("stderr") == "<killed: exceeded wall-clock timeout>"
      and _b.get("output_truncated") is False,
      f"-> {_b}")
_b = _budget_run(compile_secs=10.0)
check("budget: compile that ends exactly at the deadline leaves nothing, run not started",
      len(_budget_calls) == 1 and _b.get("phase") == "run" and _b.get("verdict") == "TLE",
      f"-> calls={_budget_calls} verdict={_b.get('verdict')}")

_b = _budget_run(compile_secs=0.0, compile_timed_out=True)
check("budget: compile killed by the timeout -> phase compile, verdict TLE, run not started",
      _b.get("phase") == "compile" and _b.get("verdict") == "TLE"
      and _b.get("timed_out") is True and len(_budget_calls) == 1,
      f"-> calls={_budget_calls} phase={_b.get('phase')} verdict={_b.get('verdict')}")
_b = _budget_run(compile_secs=1.0, compile_rc=1, compile_err=b"boom: syntax error")
check("budget: compile failure keeps its diagnostics (phase compile, RTE, exit 1, stderr)",
      _b.get("phase") == "compile" and _b.get("verdict") == "RTE"
      and _b.get("exit_code") == 1 and "boom: syntax error" in (_b.get("stderr") or "")
      and len(_budget_calls) == 1,
      f"-> calls={_budget_calls} verdict={_b.get('verdict')} stderr={_b.get('stderr')!r}")

# Real compile and run, no stubs: a spinning program must come back TLE from the
# run phase. Sanity only: a compile this cheap cannot show the 2x overrun by
# itself, so the fake-clock checks above carry the assertion.
#
# The budget has to outlast the compile, or no program ever spins: with 2s a
# hosted Windows runner once spent all of it in gcc (phase compile, 2.22s).
_gcc = shutil.which("gcc")
if _gcc is None:
    skip("fallback e2e: spinning C program under one budget", "no gcc on PATH")
else:
    _e2e_dir = tempfile.mkdtemp(prefix="cc-budget-e2e-")
    try:
        _t0 = time.monotonic()
        _r = executor._execute_python("c", "int main(void) { for (;;) { } }",
                                      timeout=10, workdir=_e2e_dir)
        _elapsed = time.monotonic() - _t0
    finally:
        shutil.rmtree(_e2e_dir, ignore_errors=True)
    check("fallback e2e: spinning C program is TLE in phase run, inside 2x the budget",
          _r.get("verdict") == "TLE" and _r.get("phase") == "run"
          and _r.get("timed_out") is True and _elapsed < 20.0,
          f"-> verdict={_r.get('verdict')} phase={_r.get('phase')} "
          f"compile_ms={_r.get('compile_ms')} elapsed={_elapsed:.2f}s")


# ═══ THE-1012: PYTHONUTF8/PYTHONIOENCODING force UTF-8 stdout on both backends ═
_UTF8_PROG = 'import sys; sys.stdout.write("A\\u2028B\\n")'
if EXE:
    _utf8_rust = executor.execute("python3", _UTF8_PROG)
    check("rust: non-code-page Unicode stdout (U+2028) succeeds cleanly",
          _utf8_rust.get("ok") is True
          and (_utf8_rust.get("stdout") or "").replace("\r\n", "\n") == "A\u2028B\n",
          f"-> {_utf8_rust}")
else:
    skip("rust: non-code-page Unicode stdout (U+2028)", "no native executor built")

_saved_rust_utf8 = executor._rust
executor._rust = None
try:
    _utf8_py = executor.execute("python3", _UTF8_PROG)
finally:
    executor._rust = _saved_rust_utf8
check("python fallback: non-code-page Unicode stdout (U+2028) succeeds cleanly",
      _utf8_py.get("ok") is True
      and (_utf8_py.get("stdout") or "").replace("\r\n", "\n") == "A\u2028B\n",
      f"-> {_utf8_py}")


# ═══ stdin reaches the program with the caller's own line breaks ══════════
# The native binary reads stdin from a file, which was written in text mode: on
# Windows every "\n" arrived as "\r\n", and "\r\n" as "\r\r\n". The program looks
# at the bytes, because Python's own text stdin would hide it.
_BREAKS = "a\nb\r\nc\rd\n"
_BYTES_PROG = "import sys; print(sys.stdin.buffer.read().hex())"


def _stdin_bytes(result: dict) -> bytes | None:
    return bytes.fromhex(result["stdout"].strip()) if result.get("ok") else None


for _label, _rust_path in (("rust", executor._rust), ("python fallback", None)):
    if _label == "rust" and not _rust_path:
        skip("rust: stdin keeps the caller's line breaks", "no native executor built")
        continue
    _saved_rust = executor._rust
    executor._rust = _rust_path
    try:
        _plain = executor.execute("python3", _BYTES_PROG, stdin=_BREAKS)
        _streamed = asyncio.run(executor.execute_stream(providers.ComputationSpec(
            language="python3", code=_BYTES_PROG, stdin=_BREAKS)))
    finally:
        executor._rust = _saved_rust
    for _how, _r in (("execute", _plain), ("execute_stream", _streamed)):
        check(f"{_label}: {_how} passes stdin with the caller's own line breaks",
              _stdin_bytes(_r) == _BREAKS.encode(), f"-> {_stdin_bytes(_r)} {_r.get('error')}")

# The same for the program's own text, which the program reads back.
_SOURCE_PROG = "import sys\nprint(open(sys.argv[0], 'rb').read().count(b'\\r'))\n"
for _label, _rust_path in (("rust", executor._rust), ("python fallback", None)):
    if _label == "rust" and not _rust_path:
        continue
    _saved_rust = executor._rust
    executor._rust = _rust_path
    try:
        _r = executor.execute("python3", _SOURCE_PROG)
    finally:
        executor._rust = _saved_rust
    check(f"{_label}: the source file has the caller's own line breaks",
          _r.get("ok") and _r["stdout"].strip() == "0", f"-> {_r.get('stdout')!r} {_r.get('error')}")


# ═══ run times must not move in polling steps ═════════════════════════════
# Both backends used to look at the child on a fixed tick (10 ms in Rust, 20 ms
# here), so a short run was reported at the next tick. A tick shows as lateness
# that DEPENDS on the length: programs a quarter of a tick apart end at the same
# tick. Starting a process costs every length the same, so the spread leaves the
# speed of the machine out of it, where an absolute bound would test the runner.
def lateness_spread(lengths_ms: tuple[float, ...], timed_ms) -> tuple[float, dict]:
    """Spread, in ms, of how late each length was reported. The fastest run of
    each length counts, interleaved, over ten rounds of ten at most: noise only
    ever adds time, and more runs get past it, while a tick is in every run."""
    fastest = dict.fromkeys(lengths_ms, float("inf"))
    for _ in range(10):
        for _ in range(10):
            for ms in lengths_ms:
                fastest[ms] = min(fastest[ms], timed_ms(ms))
        late = {ms: round(t - ms, 1) for ms, t in fastest.items()}
        spread = max(late.values()) - min(late.values())
        if spread < 4:
            break
    return spread, late


def _fallback_ms(ms: float) -> float:
    t = time.monotonic()
    step = executor._run_step([_sleep, str(ms / 1000)], tempfile.gettempdir(), 10, "")
    return (time.monotonic() - t) * 1000 if step[0] == 0 else float("inf")


def _rust_ms(ms: float) -> float:
    r = run_exec(f"sleep {ms / 1000}", lang="bash")
    return r["duration_ms"] if r.get("ok") else float("inf")


_sleep = shutil.which("sleep")
if os.name == "nt" or not _sleep:
    skip("a short run is timed to its end", "needs a POSIX sleep")
else:
    # A poll sleeps between two looks, so no sleep means no tick. This says it
    # without a clock: a busy shared Mac adds more noise than a tick is long.
    _real_sleep, _naps = time.sleep, []
    time.sleep = lambda s: (_naps.append(s), _real_sleep(s))[1]
    try:
        _fallback_ms(60)
    finally:
        time.sleep = _real_sleep
    check("python fallback: waits for the program's end without polling",
          not _naps, f"-> slept {len(_naps)} times")
    if sys.platform == "darwin":
        skip("python fallback: short programs are timed to their end", "covered by the check above")
    else:
        _spread, _late = lateness_spread((22, 27, 32, 37), _fallback_ms)
        check("python fallback: short programs are timed to their end, not to the next tick",
              _spread < 8, f"-> ms late, by program length: {_late}")

    _t = time.monotonic()
    _step = executor._run_step([_sleep, "30"], tempfile.gettempdir(), 1, "")
    _took = time.monotonic() - _t
    check("python fallback: the wall clock still ends a run on time",
          _step[3] is True and 1.0 <= _took < 3.0, f"-> timed_out={_step[3]} after {_took:.2f}s")

    def _is_running(pid: int) -> bool:
        # A dead process that nobody has reaped is still listed, and in a container
        # whose first process does not reap orphans it stays so.
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                               capture_output=True, text=True, check=False).stdout.strip()
        return bool(state) and not state.startswith("Z")

    from codecalc import sessions

    # A process number belongs to somebody else once its process has been
    # collected, so every signal has to come before that. A dead process that is
    # not collected still answers signal 0.
    _signals: list[tuple[str, bool]] = []
    _real_signal = {"killpg": os.killpg, "kill": os.kill}

    def _watched_signal(name: str):
        def _send(pid: int, sig: int) -> None:
            try:
                _real_signal["kill"](pid, 0)
                _signals.append((f"{name} {int(sig)}", True))
            except ProcessLookupError:
                _signals.append((f"{name} {int(sig)}", False))
            _real_signal[name](pid, sig)
        return _send

    _left = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-order-")) / "pid"
    _orders = [
        ("a program that ends", "exit 3", 10, 3),
        ("a program that leaves a child", f"sleep 30 & echo $! > '{_left}'; exit 0", 10, 0),
        ("a timeout", "sleep 30", 1, -1),
        ("a timeout that ignores SIGTERM", "trap '' TERM; sleep 30; sleep 30", 1, -1),
    ]
    os.killpg, os.kill = _watched_signal("killpg"), _watched_signal("kill")
    try:
        for _what, _script, _limit, _code in _orders:
            _signals.clear()
            _step = executor._run_step(["/bin/sh", "-c", _script], tempfile.gettempdir(), _limit, "")
            check(f"python fallback: {_what} — signalled only before it is collected",
                  bool(_signals) and all(held for _, held in _signals) and _step[0] == _code,
                  f"-> exit={_step[0]} {_signals}")

        # A session's worker that ended by itself and left a child.
        _signals.clear()
        _worker = object.__new__(sessions.Worker)
        _worker._close_lock, _worker._closed, _worker._proto = threading.Lock(), False, None
        _worker.proc = executor._popen_group(
            ["/bin/sh", "-c", "trap '' TERM; sleep 30 >/dev/null 2>&1 & echo $!; exit 0"])
        _worker_child = int(_worker.proc.stdout.readline())
        _until = time.monotonic() + 10
        while _worker.alive() and time.monotonic() < _until:
            time.sleep(0.01)
        _ended = not _worker.alive()
        _worker.close()
        check("a session worker that ended by itself is signalled only before it is collected",
              _ended and bool(_signals) and all(held for _, held in _signals)
              and _worker.proc.returncode == 0, f"-> ended={_ended} {_signals}")

        _signals.clear()
        _gone = executor._popen_group(["/bin/sh", "-c", "exit 0"])
        _gone.communicate()
        executor._kill_group(_gone)
        executor._reap_group(_gone)
        check("a process that was already collected is not signalled", not _signals,
              f"-> {_signals}")
    finally:
        os.killpg, os.kill = _real_signal["killpg"], _real_signal["kill"]
    _leaked = [int(_left.read_text()), _worker_child]
    for _ in range(200):
        _leaked = [p for p in _leaked if _is_running(p)]
        if not _leaked:
            break
        time.sleep(0.01)
    check("the children that both left behind are gone", not _leaked, f"-> {_leaked}")
    shutil.rmtree(_left.parent, ignore_errors=True)

    # The same where the system or the host program collects children by itself,
    # and with a Python that cannot watch a process without collecting it. Each
    # in a process of its own, as it changes how that process treats its children.
    _leftovers = """
import os, select, signal, subprocess, sys, tempfile, threading, time
from codecalc import executor, sessions
mode = sys.argv[1]
if mode == "ignored":
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
elif mode == "handler":
    def collect(*_):
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
    signal.signal(signal.SIGCHLD, collect)
elif mode == "no watch":
    for module, name in ((os, "waitid"), (select, "kqueue")):
        if hasattr(module, name):
            delattr(module, name)

def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    if os.path.exists("/proc/self/stat"):
        try:
            with open(f"/proc/{pid}/stat") as stat:
                return stat.read().rpartition(")")[2].split()[0] != "Z"
        except OSError:
            return False
    return True

def gone(pid):
    until = time.monotonic() + 5
    while running(pid) and time.monotonic() < until:
        time.sleep(0.02)
    if running(pid):
        try:
            os.kill(pid, 9)
        except ProcessLookupError:  # it ended since the last look
            return True
        return False
    return True

child = "(trap '' TERM; exec sleep 60) & echo $!; "
def step(script, limit):
    began = time.monotonic()
    with tempfile.NamedTemporaryFile("r") as pid:
        got = executor._run_step(["/bin/sh", "-c", script.replace("echo $!", f"echo $! > {pid.name}")],
                                 tempfile.gettempdir(), limit, "")
        said = pid.read().strip()
    took = time.monotonic() - began
    return got[0], got[3], took, not said or gone(int(said))

code, late, took, _ = step("exit 3", 10)
print("ends", late is False and took < 5 and (mode != "no watch" or code == 3), code, late)
_, late, took, clean = step(child + "exit 0", 10)
print("leaves a child", clean and late is False and took < 5, clean, late, round(took, 1))
_, late, took, clean = step(child + "sleep 60", 1)
print("timeout", clean and late is True and took < 9, clean, late, round(took, 1))
worker = object.__new__(sessions.Worker)
worker._close_lock, worker._closed, worker._proto = threading.Lock(), False, None
worker.proc = executor._popen_group(["/bin/sh", "-c", child + "exit 0"])
pid = int(worker.proc.stdout.readline())
until = time.monotonic() + 10
while worker.alive() and time.monotonic() < until:
    time.sleep(0.01)
ended = not worker.alive()
print("session seen ended", ended and worker.proc.returncode is not None and gone(pid),
      ended, worker.proc.returncode)
worker.close()
"""
    for _mode in ("default", "ignored", "handler", "no watch"):
        _out = subprocess.run([sys.executable, "-c", _leftovers, _mode], capture_output=True,
                              text=True, timeout=120, check=False,
                              env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
        _lines = _out.stdout.splitlines()
        for _case in ("ends", "leaves a child", "timeout", "session seen ended"):
            _line = next((ln for ln in _lines if ln.startswith(_case + " ")), "")
            check(f"children: {_mode} — {_case}: right answer, nothing left running",
                  _line.startswith(_case + " True"), f"-> {_line!r} {_out.stderr[-300:]}")

    # A program that starts the server may have SIGCHLD ignored, and that is
    # inherited. The server puts it back; importing the package does not.
    for _what, _run, _want in (
            ("the server", "sys.argv = ['codecalc', '--version']\ntry: server.main()\nexcept SystemExit: pass", "SIG_DFL"),
            ("an import", "pass", "SIG_IGN")):
        _out = subprocess.run(
            [sys.executable, "-c", ("import signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
             f"from codecalc import server\n{_run}\n"
             "print(signal.getsignal(signal.SIGCHLD).name)")],
            capture_output=True, text=True, timeout=120, check=False,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
        check(f"SIGCHLD ignored by the launcher: after {_what} it is {_want}",
              _out.stdout.split()[-1:] == [_want], f"-> {_out.stdout!r} {_out.stderr[-300:]}")

    # A host out of threads refuses `Thread.start` AFTER the program is running.
    # Nothing would then hold the clock, so the program and its children have to
    # go before the error does. Every one of the four threads can be the refused one.
    for _nth in range(1, 5):
        _pids = pathlib.Path(tempfile.mkdtemp(prefix="codecalc-nothread-")) / "pids"
        _started, _real_start = [], threading.Thread.start

        def _refusing_start(self, _nth=_nth, _pids=_pids, _started=_started, _real=_real_start):
            _started.append(self)
            if len(_started) < _nth:
                return _real(self)
            _until = time.monotonic() + 10
            while not (_pids.exists() and _pids.read_text().endswith("up\n")) \
                    and time.monotonic() < _until:
                time.sleep(0.01)
            raise RuntimeError("can't start new thread")

        threading.Thread.start = _refusing_start
        try:
            executor._run_step(
                ["/bin/sh", "-c", f"sleep 30 & echo $! $$ up > '{_pids}'; wait"],
                tempfile.gettempdir(), 20, "")
            _raised = None
        except RuntimeError as exc:
            _raised = str(exc)
        finally:
            threading.Thread.start = _real_start
        _alive = [int(p) for p in _pids.read_text().split()[:2]]
        for _ in range(200):
            _alive = [p for p in _alive if _is_running(p)]
            if not _alive:
                break
            time.sleep(0.01)
        check(f"python fallback: thread {_nth} of 4 refused — nothing is left running, and it raises",
              _raised == "can't start new thread" and not _alive,
              f"-> raised={_raised!r} still alive={_alive}")
        for _p in _alive:
            with contextlib.suppress(ProcessLookupError):  # it ended since the last look
                os.kill(_p, 9)
        shutil.rmtree(_pids.parent, ignore_errors=True)

    _watched = True
    if hasattr(os, "pidfd_open"):
        try:
            os.close(os.pidfd_open(os.getpid()))
        except OSError:  # an old kernel, or a filter: the binary then ticks every 10 ms
            _watched = False
    if sys.platform == "darwin":
        skip("rust: short programs are reported at their own length",
             "the unit test of the exit watch covers it without a clock")
    elif EXE and not _watched:
        skip("rust: short programs are reported at their own length", "pidfd_open is refused")
    elif EXE:
        _spread, _late = lateness_spread((12, 14.5, 17, 19.5), _rust_ms)
        check("rust: short programs are reported at their own length, not at the next tick",
              _spread < 5, f"-> ms late, by program length: {_late}")
    else:
        skip("rust: short programs are reported at their own length", "no native executor")


print(f"\n=== {len(FAILS)} FAILURE(S), {len(SKIPS)} skipped ===" if FAILS else
      f"\n=== EXECUTOR SWEEP REGRESSIONS FIXED ({len(SKIPS)} skipped) ===")
sys.exit(1 if FAILS else 0)
