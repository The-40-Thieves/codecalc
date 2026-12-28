"""Runtime availability needs the COMPILE tool, not only what `run` launches.

Kotlin compiles with `kotlinc` and runs with `java -jar`. A probe that checks
the run command first reports kotlin available from a JRE alone. Both backends
are asked, with a PATH holding nothing but empty executables.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import executor

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def probe_with(tools: set[str], backend: str) -> dict:
    """The probe result on a PATH holding only `tools`."""
    saved_env = {k: os.environ.get(k) for k in ("PATH", "CODECALC_RUNTIME_PATH")}
    saved_rust = executor._rust
    with tempfile.TemporaryDirectory(prefix="codecalc-probe-") as d:
        for tool in tools:
            fake = pathlib.Path(d) / (tool + (".exe" if os.name == "nt" else ""))
            fake.write_text("")
            fake.chmod(0o755)
        try:
            os.environ["PATH"] = d
            os.environ.pop("CODECALC_RUNTIME_PATH", None)
            if backend == "rust":
                # The binary itself, not executor.probe(): that falls back to
                # Python on any failure, which would pass for the wrong backend.
                proc = subprocess.run([saved_rust, "--probe"],
                                      capture_output=True, timeout=15)
                return json.loads(proc.stdout.decode())
            executor._rust = None
            return executor.probe()
        finally:
            executor._rust = saved_rust
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


BACKENDS = ["rust", "python"] if executor._rust else ["python"]
if not executor._rust:
    print("SKIP rust backend (no native executor built)")

for backend in BACKENDS:
    for tools, expected in (({"java"}, False), ({"kotlinc"}, False),
                            ({"java", "kotlinc"}, True)):
        check(f"{backend}: kotlin with {sorted(tools)}",
              probe_with(tools, backend)["kotlin"] is expected)
    check(f"{backend}: c still resolves from its compiler",
          probe_with({"gcc"}, backend)["c"] is True)

print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else
      "\n=== ALL RUNTIME PROBE TESTS PASS ===")
sys.exit(1 if FAILS else 0)
