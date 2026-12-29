"""Both PyPI publishing jobs run one reviewed container image, by digest.

Standalone, like the other suites: a check() accumulator, sys.exit(1) on any
failure. Offline by construction: nothing here pulls an image, asks for a
credential or uploads a file.

`pypa/gh-action-pypi-publish@<commit>` looks pinned and is not. The commit pins
a wrapper that then runs `docker://ghcr.io/...:<commit>`, a TAG its publisher
can push again and has pushed four times. scripts/check_publisher_image.py
holds release.yml to the digest recorded in
scripts/data/pypi_publisher_image.json; this suite feeds it the real workflow
(which must pass) and one seeded defect at a time (each of which must not).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import pathlib
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts import check_publisher_image as cpi

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


RECORD = cpi.load_record()
WORKFLOW = cpi.WORKFLOW.read_text(encoding="utf-8")
DIGEST = RECORD["digest"]
#: Well formed, and not the reviewed one.
OTHER_DIGEST = "sha256:" + "0" * 64


def rejected(name: str, workflow: str, expect: str, record: dict = RECORD) -> None:
    """The defect was really seeded, and the gate names it."""
    if workflow == WORKFLOW and record == RECORD:
        check(name, False, "-> the defect was never seeded")
        return
    found = cpi.problems(record, workflow)
    check(name, any(expect in p for p in found), f"-> {found}")


# ── the matching fixture passes ─────────────────────────────────────────────
check("the committed workflow matches the reviewed image",
      cpi.problems(RECORD, WORKFLOW) == [], f"-> {cpi.problems(RECORD, WORKFLOW)}")
check("both jobs name the image by digest",
      WORKFLOW.count(f"uses: docker://{RECORD['image']}@{DIGEST}") == 2)

# ── a wrong digest or producer, in one job at a time ────────────────────────
for job in cpi.JOBS:
    start = WORKFLOW.index(f"\n  {job}:\n")

    def seed(old: str, new: str, start: int = start) -> str:
        return WORKFLOW[:start] + WORKFLOW[start:].replace(old, new, 1)

    rejected(f"{job}: another digest is refused", seed(DIGEST, OTHER_DIGEST), job)
    rejected(f"{job}: another producer is refused",
             seed("ghcr.io/pypa/", "ghcr.io/someone-else/"), job)
    rejected(f"{job}: a tag instead of a digest is refused",
             seed(f"@{DIGEST}", ":v1.14.3"), job)
    rejected(f"{job}: going back to the action wrapper is refused",
             seed(f"docker://{RECORD['image']}@{DIGEST}",
                  f"pypa/gh-action-pypi-publish@{RECORD['source_commit']}"), job)
    # `docker://` steps get no defaults from action.yml, and the image's script
    # dies on an unbound variable when either of these is absent.
    rejected(f"{job}: a dropped `user` is refused", seed("          user: __token__\n", ""), job)
    rejected(f"{job}: a dropped `password` is refused", seed("          password: ''\n", ""), job)
    rejected(f"{job}: a real password is refused",
             seed("password: ''", "password: ${{ secrets.PYPI }}"), job)
    rejected(f"{job}: attestations off is refused",
             seed("attestations: 'true'", "attestations: 'false'"), job)
    rejected(f"{job}: an extra key on the step is refused",
             seed("          attestations: 'true'\n",
                  "          attestations: 'true'\n          entrypoint: /bin/sh\n"), job)
    rejected(f"{job}: a dropped environment is refused",
             seed(f"    environment: {cpi.JOBS[job]['environment']}\n", ""), job)
    rejected(f"{job}: a dropped OIDC permission is refused",
             seed("      id-token: write\n", ""), job)
    rejected(f"{job}: no longer waiting for verify is refused",
             seed("needs: [build, verify]", "needs: [build]"), job)

rejected("a second, unreviewed container step is refused",
         WORKFLOW + "\n      - uses: docker://ghcr.io/other/tool:latest\n", "docker://")
rejected("the gate no longer running before the publish jobs is refused",
         WORKFLOW.replace("run: python3 scripts/check_publisher_image.py", "run: true"), "verify")
rejected("the registry check no longer running before the publish jobs is refused",
         WORKFLOW.replace("run: python3 scripts/check_publisher_image.py --registry", "run: true"),
         "verify")
rejected("a missing job is refused, not skipped",
         WORKFLOW.replace("\n  publish-testpypi:\n", "\n  renamed:\n"), "publish-testpypi")

# ── the record itself ───────────────────────────────────────────────────────
for key, value in (
    ("digest", OTHER_DIGEST),
    ("digest", "latest"),
    ("image", "ghcr.io/someone-else/gh-action-pypi-publish"),
    ("source_repository", "https://github.com/someone-else/gh-action-pypi-publish"),
    ("source_commit", "v1.14.3"),
    ("producer_run", "https://github.com/someone-else/gh-action-pypi-publish/actions/runs/1"),
):
    bad = copy.deepcopy(RECORD)
    bad[key] = value
    check(f"a record with {key}={value[:32]!r} is refused", cpi.problems(bad, WORKFLOW) != [])

# ── the exit code is what stops the job, so assert it on a real process ─────
SCRIPT = REPO_ROOT / "scripts" / "check_publisher_image.py"


def exit_code(workflow: str) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "release.yml"
        path.write_text(workflow, encoding="utf-8")
        return subprocess.run([sys.executable, str(SCRIPT), str(path)],
                              capture_output=True, timeout=60).returncode


check("the script exits 0 on the matching workflow", exit_code(WORKFLOW) == 0)
check("the script exits 1 on a wrong digest", exit_code(WORKFLOW.replace(DIGEST, OTHER_DIGEST)) == 1)
check("the script exits 1 on a wrong producer",
      exit_code(WORKFLOW.replace("ghcr.io/pypa/", "ghcr.io/someone-else/")) == 1)

# ── the MCP Registry is not told about a version PyPI did not get ───────────
# When `verify` fails, publish-pypi is SKIPPED, the same result it has in a
# registry-only dispatch for a version published earlier. Only `verify` tells
# the two apart.
registry_job = cpi.job_body(WORKFLOW, "publish-mcp-registry")
check("publish-mcp-registry can see the result of verify",
      "    needs: [verify, publish-pypi]\n" in registry_job)
check("publish-mcp-registry needs verify to have succeeded",
      "      && needs.verify.result == 'success'\n" in registry_job)
check("publish-mcp-registry still accepts a version PyPI got in an earlier run",
      "needs.publish-pypi.result == 'skipped'" in registry_job)

# ── the registry check, against a stub: no network here ─────────────────────
MANIFEST = b'{"schemaVersion": 2}'
SERVED = {**RECORD, "digest": "sha256:" + hashlib.sha256(MANIFEST).hexdigest()}
_real_run, _real_sleep = cpi.subprocess.run, cpi.time.sleep
cpi.time.sleep = lambda _s: None


def served(record: dict, *replies: tuple[int, bytes]) -> tuple[bool, list[list[str]]]:
    calls: list[list[str]] = []

    def fake(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess:
        code, out = replies[min(len(calls), len(replies) - 1)]
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, code, out, b"stub stderr")

    cpi.subprocess.run = fake
    with contextlib.redirect_stdout(io.StringIO()):
        return cpi.registry_problem(record) is None, calls


try:
    ok, calls = served(SERVED, (0, MANIFEST))
    check("registry: the reviewed bytes pass", ok and len(calls) == 1, f"-> {calls}")
    check("registry: it asks for the image by digest, and does not run it",
          calls[0] == ["docker", "buildx", "imagetools", "inspect", "--raw",
                       f"{SERVED['image']}@{SERVED['digest']}"], f"-> {calls[0]}")
    ok, calls = served(SERVED, (0, MANIFEST + b" "))
    check("registry: changed manifest bytes are refused", not ok)
    ok, calls = served(SERVED, (1, b""))
    check("registry: a missing image is refused, after retries",
          not ok and len(calls) == cpi.ATTEMPTS, f"-> {len(calls)} calls")
    ok, calls = served(SERVED, (1, b""), (0, MANIFEST))
    check("registry: one failed request does not stop a release", ok and len(calls) == 2)
finally:
    cpi.subprocess.run, cpi.time.sleep = _real_run, _real_sleep

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== PUBLISHER IMAGE OK ===")
sys.exit(1 if FAILS else 0)
