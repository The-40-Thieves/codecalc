#!/usr/bin/env python3
"""Both PyPI publishing jobs run the reviewed container image, and only that.

    python3 scripts/check_publisher_image.py [release.yml]
    python3 scripts/check_publisher_image.py --registry

`pypa/gh-action-pypi-publish@<commit>` pins a wrapper, not the program that
uploads: the wrapper runs `docker://ghcr.io/pypa/gh-action-pypi-publish:<commit>`
and that tag can be pushed again. So release.yml names the image by digest, and
Docker refuses bytes that do not hash to it. What Docker cannot know is whether
the digest in the workflow is the one somebody reviewed. That is this gate:
`scripts/data/pypi_publisher_image.json` is the reviewed record, and each
publishing JOB must equal the job rendered from it, comments and blank lines
aside. To change a publishing job, change `expected_job()` with it.

Whole jobs, because the first version compared the step and searched the job for
a few lines, and `if: always()`, an `entrypoint:` after a comment and a
`continue-on-error:` all got past it.

Written-out inputs, because a `docker://` step gets none of the defaults in the
action's action.yml. Every input has to be written
out: `user: __token__` with a present, empty `password` is what selects trusted
publishing, and the image stops on an unbound variable when either is absent.

release.yml runs this in `verify`, which both publishing jobs need. To move to a
new image, follow "Updating the PyPI publisher image" in RELEASING.md.

`--registry` is a separate run that asks ghcr.io whether it still serves that
digest and hashes the manifest it returns. Nothing is executed. A registry that
has dropped the image would otherwise be found out by the publishing job itself.

STDLIB ONLY, and offline without `--registry`, like the other gates.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "release.yml"
RECORD = REPO / "scripts" / "data" / "pypi_publisher_image.json"

#: The one producer accepted, stated here as well as in the record so that a
#: record edited to name another one does not vouch for itself.
IMAGE = "ghcr.io/pypa/gh-action-pypi-publish"
SOURCE = "https://github.com/pypa/gh-action-pypi-publish"

#: Registry requests made before giving up: one lost request is not a missing image.
ATTEMPTS = 3

JOBS = {
    "publish-pypi": {
        "name": "publish to PyPI (trusted publishing)",
        "condition": "inputs.publish_to_pypi && startsWith(github.ref, 'refs/tags/v')",
        "environment": "pypi",
        "stage": "stage wheels only (PyPI does not accept the standalone archives)",
        "repository_url": "https://upload.pypi.org/legacy/",
        "before": """\
      - uses: actions/checkout@<sha>
        with:
          persist-credentials: false
      - name: the tag names the version in the tree
        run: python3 scripts/check_version.py
""",
        "after": "",
    },
    "publish-testpypi": {
        "name": "rehearse the upload on TestPyPI",
        "condition": "inputs.publish_to_testpypi",
        "environment": "testpypi",
        "stage": "stage wheels only (an index does not accept the standalone archives)",
        "repository_url": "https://test.pypi.org/legacy/",
        "before": "",
        "after": """\
      - name: what to look at now
        shell: bash
        run: |
          echo "Rehearsal uploaded. Check https://test.pypi.org/project/codecalc/ for:"
          echo "  - the long description RENDERS (METADATA was 700 bytes once — see #111)"
          echo "  - project URLs and classifiers are present"
          echo "  - the licence shows as Apache-2.0"
          echo "  - every platform wheel is listed, not just the first"
""",
    },
}

#: How `verify` must begin: straight after the checkout, on a leg that exists,
#: with nothing that lets either step fail quietly.
#: The registry is asked only when an upload was: an outage there must not stop a
#: tag build.
LEG = "linux-x86_64-musl"
VERIFY_KEYS = ["name", "needs", "runs-on", "strategy", "steps"]
VERIFY_LEG = f"          - id: {LEG}\n            os: ubuntu-latest\n          - id:"
VERIFY_STEPS = f"""\
    steps:
      - uses: actions/checkout@<sha>
      - name: the PyPI publisher image is the reviewed one
        if: matrix.id == '{LEG}'
        run: python3 scripts/check_publisher_image.py
      - name: the registry still serves that image
        if: matrix.id == '{LEG}' && (inputs.publish_to_pypi || inputs.publish_to_testpypi)
        run: python3 scripts/check_publisher_image.py --registry
      - """

#: Anything else at the top level (`env:`, `defaults:`) reaches into every job.
WORKFLOW_KEYS = ["name", "on", "permissions", "concurrency", "jobs"]


def load_record() -> dict:
    return json.loads(RECORD.read_text(encoding="utf-8"))


def expected_job(record: dict, job: str) -> str:
    want = JOBS[job]
    return f"""\
    name: {want['name']}
    needs: [build, verify]
    if: github.event_name == 'workflow_dispatch' && {want['condition']}
    runs-on: ubuntu-latest
    environment: {want['environment']}
    permissions:
      id-token: write
    steps:
{want['before']}      - uses: actions/download-artifact@<sha>
        with:
          pattern: release-*
          path: dl
          merge-multiple: true
      - name: {want['stage']}
        shell: bash
        run: |
          set -euo pipefail
          mkdir -p dist
          cp dl/*.whl dist/
          ls -la dist/
      - name: upload with the reviewed PyPA image
        uses: docker://{record['image']}@{record['digest']}
        with:
          user: __token__
          password: ''
          repository-url: {want['repository_url']}
          packages-dir: dist
          verify-metadata: 'true'
          skip-existing: 'false'
          verbose: 'true'
          print-hash: 'true'
          attestations: 'true'
{want['after']}"""


def code_only(workflow: str) -> str:
    """Without comments and blank lines, so neither can hide or end anything.

    GitHub's own actions stay pinned by commit, but WHICH commit is Dependabot's
    business and not this gate's.
    """
    kept = "".join(f"{line.rstrip()}\n" for line in workflow.splitlines()
                   if line.strip() and not line.lstrip().startswith("#"))
    return re.sub(r"(uses: actions/(?:checkout|download-artifact))@[0-9a-f]{40}(?: #.*)?$",
                  r"\1@<sha>", kept, flags=re.M)


def job_body(code: str, job: str) -> str:
    m = re.search(rf"^  {re.escape(job)}:\n((?:    .*\n)*)", code, re.M)
    return m.group(1) if m else ""


def problems(record: dict, workflow: str) -> list[str]:
    found: list[str] = []

    for key, pattern in (
        ("image", re.escape(IMAGE)),
        ("digest", r"sha256:[0-9a-f]{64}"),
        ("source_repository", re.escape(SOURCE)),
        ("source_commit", r"[0-9a-f]{40}"),
        ("producer_run", re.escape(SOURCE) + r"/actions/runs/\d+"),
    ):
        if not re.fullmatch(pattern, str(record.get(key, ""))):
            found.append(f"record: {key} is {record.get(key)!r}, expected {pattern}")
    if found:
        return found

    code = code_only(workflow)
    keys = re.findall(r"^([^\s:]+):", code, re.M)
    if keys != WORKFLOW_KEYS:
        found.append(f"workflow: top-level keys are {keys}, expected {WORKFLOW_KEYS}")

    rest = code
    for job in JOBS:
        body = job_body(code, job)
        want = expected_job(record, job)
        if not body:
            found.append(f"{job}: no such job in the workflow")
        elif body != want:
            diff = "".join(difflib.unified_diff(
                want.splitlines(True), body.splitlines(True), "reviewed", "release.yml", n=1))
            found.append(f"{job}: not the reviewed job:\n{diff}")
        rest = rest.replace(f"  {job}:\n{body}", "", 1)
    for line in rest.splitlines():
        if "docker://" in line or "gh-action-pypi-publish" in line:
            found.append(f"unreviewed publisher or docker:// step: {line.strip()}")

    verify = job_body(code, "verify")
    keys = re.findall(r"^    ([^\s:]+):", verify, re.M)
    if keys != VERIFY_KEYS:
        found.append(f"verify: keys are {keys}, expected {VERIFY_KEYS}")
    if VERIFY_LEG not in verify or re.search(r"^ +exclude:", verify, re.M):
        found.append(f"verify: the {LEG} leg, which runs this gate, is not certain to run")
    if VERIFY_STEPS not in verify:
        found.append("verify: does not begin with these steps, so nothing is sure to stop "
                     f"the publishing jobs:\n{VERIFY_STEPS}")
    return found


def registry_problem(record: dict) -> str | None:
    ref = f"{record['image']}@{record['digest']}"
    error = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            r = subprocess.run(["docker", "buildx", "imagetools", "inspect", "--raw", ref],
                               capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            error = "no answer in 60 s"
        else:
            if r.returncode == 0:
                got = "sha256:" + hashlib.sha256(r.stdout).hexdigest()
                if got == record["digest"]:
                    return None
                return f"{ref}: the registry returned a manifest that hashes to {got}"
            error = r.stderr.decode(errors="replace").strip()
        print(f"attempt {attempt}/{ATTEMPTS} failed: {error}")
        if attempt < ATTEMPTS:
            time.sleep(5 * attempt)
    return f"{ref}: the registry does not serve it: {error}"


def main(argv: list[str]) -> int:
    if argv[1:] == ["--registry"]:
        record = load_record()
        problem = registry_problem(record)
        print(f"::error::{problem}" if problem else
              f"ok   the registry serves {record['image']}@{record['digest']}")
        return 1 if problem else 0
    path = pathlib.Path(argv[1]) if len(argv) > 1 else WORKFLOW
    record = load_record()
    found = problems(record, path.read_text(encoding="utf-8"))
    for p in found:
        print(f"::error::{p}")
    if not found:
        print(f"ok   {', '.join(JOBS)} run {record['image']}@{record['digest']}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
