"""THIRD_PARTY_NOTICES.md matches the lockfiles, and reaches the people who get the code.

The wheel ships a compiled executor. It used to carry codecalc's
own licence and nothing about the crates inside that binary. Two things are held
here: scripts/third_party_notices.py notices when the file and a lockfile
disagree, or when something was taken out of the file (each case below seeds one
fault in a small repository made up for the purpose), and a wheel and a source
distribution BUILT here both contain the file.

The build needs `uv` and an index to fetch the build backend from. Without `uv`
that half is skipped with a line saying so, and fails in CI.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import third_party_notices as notices

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


# ── the committed file ───────────────────────────────────────────────────────
RECORDED = json.loads((REPO_ROOT / notices.PARTS).read_text(encoding="utf-8"))
found = notices.check(REPO_ROOT, (REPO_ROOT / notices.NOTICES).read_text(encoding="utf-8"), RECORDED)
check("the committed file agrees with the lockfiles and the recorded parts", found == [], f"-> {found}")
check("the recorded parts are a plausible number", len(RECORDED) > 20, f"-> {len(RECORDED)}")

# ── the gate, on a repository made up here ───────────────────────────────────
# Nothing below reads a real lockfile, so a dependency that moves cannot break it.
LICENCE = "MIT License\n\nCopyright (c) 2001 {0}\n\nPermission is hereby granted to use {0}."
UPSTREAM = {"LICENSE": LICENCE.format("Upstream"), "NOTICE": "Upstream\nCopyright 2001 Upstream"}
notices.COPIED = [("Upstream", "commit abc", "MIT", "`codecalc/x.py`", "up/stream/abc",
                   {file: notices.digest(text + "\n") for file, text in UPSTREAM.items()})]


def part(name: str, version: str, origin: str, texts: dict[str, str] | None = None) -> notices.Component:
    texts = texts or {"LICENSE-MIT": LICENCE.format(name)}
    return notices.Component(name, version, "MIT", "MIT", "Linux", origin, [f"Copyright (c) 2001 {name}"],
                             texts=list(texts.items()))


CRATES = {"executor": ["alpha", "beta", "gamma", "delta"], "calculators": ["alpha", "eta", "theta"]}
IDLE = {"executor": ["idle-a", "idle-b", "idle-c"], "calculators": ["idle-d", "idle-e"]}
FILES = {f"{crate}/Cargo.lock": "version = 4\n" + "".join(
    f'\n[[package]]\nname = "{name}"\nversion = "1.0.0"\nchecksum = "00"\n'
    for name in CRATES[crate] + IDLE[crate]) for crate in CRATES}
FILES |= {f"{crate}/rust-toolchain.toml": '[toolchain]\nchannel = "1.2.3"\n' for crate in CRATES}
FILES[".github/workflows/release.yml"] = """\
      - uses: goto-bus-stop/setup-zig@0000 # v2
        with:
          version: 4.5.6
"""
DOCUMENT = notices.render(
    [part(name, "1.0.0", "crates.io") for name in sorted({n for names in CRATES.values() for n in names})]
    + [part("Rust standard library", "1.2.3", "Rust toolchain"), part("stdcrate", "2.0.0", "Rust toolchain"),
       part("Zig compiler runtime", "4.5.6", "Zig 4.5.6"), part("some C library", "from Zig 4.5.6", "Zig 4.5.6")],
    [part("Upstream", "commit abc", "github.com/up/stream", UPSTREAM)],
    [(name, "1.0.0") for names in IDLE.values() for name in names])
MADE = notices.parts(DOCUMENT)


def problems(edits: dict[str, tuple[str, str]] | None = None, document: str = DOCUMENT) -> list[str]:
    """What the gate says about the made-up repository with `edits` made to its files."""
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in FILES.items():
            if edits and name in edits:
                assert edits[name][0] in text, f"{name} does not hold {edits[name][0]!r}"
                text = text.replace(*edits[name], 1)
            target = pathlib.Path(tmp, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return notices.check(pathlib.Path(tmp), document, MADE)


def cut(pattern: str, new: str = "", document: str = DOCUMENT) -> str:
    """The document with one match of `pattern` replaced; it has to be there."""
    changed, count = re.subn(pattern, lambda _: new, document, count=1, flags=re.S | re.M)
    assert count == 1, f"nothing matches {pattern!r}"
    return changed


found = problems()
check("the made-up file is accepted", found == [], f"-> {found}")

NAME = notices.NOTICES
NEWCOMER = '\n[[package]]\nname = "newcomer"\nversion = "1.2.3"\nchecksum = "00"\n'
for name, edits, wanted in [
    ("a crate moved to another version",
     {"executor/Cargo.lock": ('name = "beta"\nversion = "1.0.0"', 'name = "beta"\nversion = "9.0.0"')},
     [f"beta 9.0.0 is in a Cargo.lock and not in {NAME}", f"beta 1.0.0 is in {NAME} and in no Cargo.lock"]),
    ("a crate the two lockfiles share moved in one of them",
     {"executor/Cargo.lock": ('name = "alpha"\nversion = "1.0.0"', 'name = "alpha"\nversion = "9.0.0"')},
     [f"alpha 9.0.0 is in a Cargo.lock and not in {NAME}"]),
    ("a crate was added to the executor", {"executor/Cargo.lock": ("version = 4\n", "version = 4\n" + NEWCOMER)},
     [f"newcomer 1.2.3 is in a Cargo.lock and not in {NAME}"]),
    ("a crate was added to the calculators",
     {"calculators/Cargo.lock": ("version = 4\n", "version = 4\n" + NEWCOMER)},
     [f"newcomer 1.2.3 is in a Cargo.lock and not in {NAME}"]),
    ("the Rust toolchain moved", {f"{c}/rust-toolchain.toml": ("1.2.3", "9.9.9") for c in CRATES},
     [f"Rust standard library is 1.2.3 in {NAME}; the release builds with 9.9.9"]),
    ("the release links with another Zig", {".github/workflows/release.yml": ("4.5.6", "9.9.9")},
     [f"Zig compiler runtime is 4.5.6 in {NAME}; the release builds with 9.9.9"]),
]:
    found = problems(edits)
    check(f"rejected: {name}", found == wanted, f"-> {found}")

number = re.search(r"`NOTICE` is \[text (\d+)\]", DOCUMENT)[1]
no_link = cut(r"; `NOTICE` is \[text \d+\]\(#text-\d+\)")
no_text = cut(rf"^### Text {number}\n.*?\n````text\n.*?\n````\n")
CHANGED = "its entry or its licence texts are not the ones that were generated"
GONE = f"is in {notices.PARTS} and not in {NAME}"
for name, document, wanted in [
    ("the link to a copied NOTICE is gone", no_link,
     [f"Upstream commit abc: {CHANGED}", f"Upstream commit abc: its NOTICE is not in {NAME}"]),
    ("the text of a copied NOTICE is gone", no_text,
     [f"Upstream commit abc: {CHANGED}", f"Upstream commit abc: its NOTICE is not in {NAME}"]),
    ("the link and the text are both gone",
     cut(rf"^### Text {number}\n.*?\n````text\n.*?\n````\n", document=no_link),
     [f"Upstream commit abc: {CHANGED}", f"Upstream commit abc: its NOTICE is not in {NAME}"]),
    ("the copied-source section is gone", cut(r"^## Copied into the Python source\n.*?(?=^## )"),
     [f"Upstream commit abc {GONE}", f"Upstream commit abc: its LICENSE is not in {NAME}",
      f"Upstream commit abc: its NOTICE is not in {NAME}"]),
    ("the row of a crate inside the standard library is gone", cut(r"^\| stdcrate \|.*?\n"),
     [f"stdcrate 2.0.0 {GONE}"]),
    ("the row of a C library is gone", cut(r"^\| some C library \|.*?\n"),
     [f"some C library from Zig 4.5.6 {GONE}"]),
    ("the entry of a C library is gone", cut(r"^### some C library.*?(?=^### )"),
     [f"some C library from Zig 4.5.6 has no licence text in {NAME}"]),
    ("a link leads to the text of another part",
     cut(r"(?<=^### stdcrate 2\.0\.0\n).*?\[text \d+\]\(#text-\d+\)",
         re.search(r"^### stdcrate 2\.0\.0\n(.*?)\[text \d+\]", DOCUMENT, re.S | re.M)[1] + "[text 1](#text-1)"),
     [f"stdcrate 2.0.0: {CHANGED}"]),
    ("a link's number and its target differ", cut(r"\[text 1\]\(#text-1\)", "[text 1](#text-2)"),
     [f"alpha 1.0.0: {CHANGED}"]),
    ("a copyright line is gone", cut(r"(?<=^````text\n)Copyright \(c\) 2001 beta\n"), [f"beta 1.0.0: {CHANGED}"]),
    ("a licence text was edited", cut(r"hereby granted to use beta", "granted to use beta"),
     ["licence text 2 is not the text that was generated", f"beta 1.0.0: {CHANGED}"]),
]:
    found = problems(document=document)
    check(f"rejected: {name}", found == wanted, f"-> {found}")
found = problems(document="")
check("rejected: an empty file", len(found) > 10, f"-> {len(found)} problems")


# ── what --write needs ───────────────────────────────────────────────────────
def refusal(call: Callable[[], object]) -> str:
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            call()
    except SystemExit:
        return said.getvalue()
    return "accepted"


with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp).resolve()
    library, docs = root / "library", root / "docs"
    said = refusal(lambda: notices.rust_sources(library, docs, "1.2.3"))
    check("--write names a missing rust-src", "rustup component add rust-src" in said, said.strip())
    library.mkdir()
    said = refusal(lambda: notices.rust_sources(library, docs, "1.2.3"))
    check("--write names a missing toolchain document", "COPYRIGHT-library.html" in said, said.strip())
    said = refusal(lambda: notices.zig_components(root, "4.5.6"))
    check("--write names a folder with no zig in it", f"no zig in {root}" in said, said.strip())
    if os.name == "posix":
        # `--zig .` has to run the zig in that folder, not the one on PATH.
        for folder, version in (("given", "4.5.6"), ("on-path", "9.9.9")):
            (root / folder).mkdir()
            (root / folder / "zig").write_text(f"#!/bin/sh\necho {version}\n", encoding="utf-8")
            (root / folder / "zig").chmod(0o755)
        for file in ("LICENSE", "lib/libc/musl/COPYRIGHT", "lib/libunwind/LICENSE.TXT"):
            (root / "given" / file).parent.mkdir(parents=True, exist_ok=True)
            (root / "given" / file).write_text("Copyright 2001 Someone\n", encoding="utf-8")
        before, path = pathlib.Path.cwd(), os.environ["PATH"]
        os.chdir(root / "given")
        os.environ["PATH"] = f"{root / 'on-path'}{os.pathsep}{path}"
        try:
            said = refusal(lambda: notices.zig_components(pathlib.Path(), "4.5.6"))
        finally:
            os.chdir(before)
            os.environ["PATH"] = path
        check("--zig . runs the zig in this folder", said == "accepted", said.strip())
    else:
        print("SKIP --zig . (the stand-in for zig is a shell script)")

# ── the built artifacts ──────────────────────────────────────────────────────
uv = shutil.which("uv")
if uv is None:
    print("SKIP the built wheel and source distribution (no uv on this machine)")
    if os.environ.get("CI"):
        check("CI builds the wheel", False, "-> uv is not on PATH")
else:
    # A copy of the tracked files, so that nobody's build output is swept in.
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, check=True, capture_output=True)
    with tempfile.TemporaryDirectory() as tmp:
        source, dist = pathlib.Path(tmp, "source"), pathlib.Path(tmp, "dist")
        for name in filter(None, listed.stdout.decode().split("\0")):
            if (REPO_ROOT / name).is_file():
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO_ROOT / name, source / name)
        built = subprocess.run([uv, "build", "--wheel", "--sdist", "--out-dir", str(dist)],
                               cwd=source, capture_output=True, text=True, timeout=300)
        check("uv build succeeds", built.returncode == 0, built.stderr[-600:] if built.returncode else "")
        want = (REPO_ROOT / notices.NOTICES).read_bytes()
        for path in sorted(dist.glob("codecalc-*")):
            if path.suffix == ".whl":
                with zipfile.ZipFile(path) as wheel:
                    held = {n: wheel.read(n) for n in wheel.namelist() if ".dist-info/" in n}
                info = next(iter(held)).split("/")[0]
                check("the wheel carries the notices", held.get(f"{info}/licenses/{notices.NOTICES}") == want)
                check("the wheel still carries LICENSE",
                      held.get(f"{info}/licenses/LICENSE") == (REPO_ROOT / "LICENSE").read_bytes())
                check("the wheel's metadata names both files",
                      {b"License-File: LICENSE", b"License-File: THIRD_PARTY_NOTICES.md"}
                      <= set(held[f"{info}/METADATA"].splitlines()))
            elif path.name.endswith(".tar.gz"):
                with tarfile.open(path) as sdist:
                    name = f"{path.name.removesuffix('.tar.gz')}/{notices.NOTICES}"
                    held = sdist.extractfile(name).read() if name in sdist.getnames() else None
                check("the source distribution carries the notices", held == want)
        check("one wheel and one source distribution were opened",
              len(list(dist.glob("codecalc-*"))) == 2)

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== THIRD-PARTY NOTICES HOLD ===")
sys.exit(1 if FAILS else 0)
