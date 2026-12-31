"""THIRD_PARTY_NOTICES.md matches the lockfiles, and reaches the people who get the code.

The wheel ships a compiled executor. It used to carry codecalc's
own licence and nothing about the crates inside that binary. Two things are held
here: scripts/third_party_notices.py notices when the file and a lockfile
disagree (each case below seeds one disagreement in a copy of the repository),
and a wheel and a source distribution BUILT here both contain the file.

The build needs `uv` and an index to fetch the build backend from. Without `uv`
that half is skipped with a line saying so, and fails in CI.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import third_party_notices as notices

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


DOCUMENT = (REPO_ROOT / notices.NOTICES).read_text(encoding="utf-8")
INPUTS = ["executor/Cargo.lock", "executor/rust-toolchain.toml", "calculators/Cargo.lock",
          "calculators/rust-toolchain.toml", ".github/workflows/release.yml"]


def problems(edits: dict[str, tuple[str, str]] | None = None, document: str = DOCUMENT) -> list[str]:
    """What the gate says about a copy of the repository with `edits` made to it."""
    with tempfile.TemporaryDirectory() as tmp:
        for name in INPUTS:
            text = (REPO_ROOT / name).read_text(encoding="utf-8")
            if edits and name in edits:
                old, new = edits[name]
                assert old in text, f"{name} no longer holds {old!r}"
                text = text.replace(old, new, 1)
            target = pathlib.Path(tmp, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return notices.check(pathlib.Path(tmp), document)


# ── the gate ─────────────────────────────────────────────────────────────────
found = problems()
check("the committed file agrees with the lockfiles", found == [], f"-> {found}")

RUST, ZIG = notices.pins(REPO_ROOT)
ITOA = next(v for n, v in notices.locked(REPO_ROOT, "executor") if n == "itoa")
NEW = '[[package]]\nname = "newcomer"\nversion = "1.2.3"\nchecksum = "00"\n\n[[package]]\nname = "itoa"'
both = {f"{c}/rust-toolchain.toml": (f'"{RUST}"', '"9.9.9"') for c in notices.CRATES}
for name, edits, wanted in [
    ("a crate moved to another version",
     {"executor/Cargo.lock": (f'name = "itoa"\nversion = "{ITOA}"', 'name = "itoa"\nversion = "99.0.0"')},
     ["itoa 99.0.0 is in a Cargo.lock and not in THIRD_PARTY_NOTICES.md"]),
    ("a crate was added to the executor",
     {"executor/Cargo.lock": ('[[package]]\nname = "itoa"', NEW)},
     ["newcomer 1.2.3 is in a Cargo.lock and not in THIRD_PARTY_NOTICES.md"]),
    ("a crate was added to the calculators",
     {"calculators/Cargo.lock": ('[[package]]\nname = "itoa"', NEW)},
     ["newcomer 1.2.3 is in a Cargo.lock and not in THIRD_PARTY_NOTICES.md"]),
    ("the Rust toolchain moved", both,
     [f"Rust standard library is {RUST} in THIRD_PARTY_NOTICES.md; the release builds with 9.9.9"]),
    ("the release links with another Zig",
     {".github/workflows/release.yml": (f"version: {ZIG}", "version: 9.9.9")},
     [f"Zig compiler runtime is {ZIG} in THIRD_PARTY_NOTICES.md; the release builds with 9.9.9"]),
]:
    found = problems(edits)
    check(f"rejected: {name}", found == wanted, f"-> {found}")

found = problems(document=DOCUMENT.replace("| itoa |", "| gone |"))
check("rejected: a crate is named that no lockfile has",
      any(p.startswith("gone ") and p.endswith("in no Cargo.lock") for p in found), f"-> {found}")
found = problems(document=DOCUMENT.replace("Permission is hereby granted", "Permission is granted", 1))
check("rejected: one licence text was edited",
      len(found) == 1 and found[0].endswith("is not the text that was generated"), f"-> {found}")
found = problems(document=DOCUMENT.replace(f"### itoa {ITOA}\n", "### something else\n"))
check("rejected: a crate lost its licence text",
      found == [f"itoa {ITOA} has no licence text in THIRD_PARTY_NOTICES.md"], f"-> {found}")
found = problems(document="")
check("rejected: an empty file", len(found) > 10, f"-> {len(found)} problems")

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
