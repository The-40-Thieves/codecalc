#!/usr/bin/env python3
"""Both PyPI publishing jobs run the reviewed container image, and only that.

    python3 scripts/check_publisher_image.py [release.yml]

`pypa/gh-action-pypi-publish@<commit>` pins a wrapper, not the program that
uploads: the wrapper runs `docker://ghcr.io/pypa/gh-action-pypi-publish:<commit>`
and that tag can be pushed again. So release.yml names the image by digest, and
Docker refuses bytes that do not hash to it. What Docker cannot know is whether
the digest in the workflow is the one somebody reviewed. That is this gate:
`scripts/data/pypi_publisher_image.json` is the reviewed record, and the
publishing step in each job must be, character for character, the step rendered
from it.

The whole step rather than its `uses:` line, because a `docker://` step gets
none of the defaults in the action's action.yml. Every input has to be written
out: `user: __token__` with a present, empty `password` is what selects trusted
publishing, and the image stops on an unbound variable when either is absent.

release.yml runs this in `verify`, which both publishing jobs need. To move to a
new image, follow "Updating the PyPI publisher image" in RELEASING.md.

STDLIB ONLY and offline, like the other gates.
"""

from __future__ import annotations

import json
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "release.yml"
RECORD = REPO / "scripts" / "data" / "pypi_publisher_image.json"

#: The one producer accepted, stated here as well as in the record so that a
#: record edited to name another one does not vouch for itself.
IMAGE = "ghcr.io/pypa/gh-action-pypi-publish"
SOURCE = "https://github.com/pypa/gh-action-pypi-publish"

JOBS = {
    "publish-pypi": {
        "environment": "pypi", "repository_url": "https://upload.pypi.org/legacy/"},
    "publish-testpypi": {
        "environment": "testpypi", "repository_url": "https://test.pypi.org/legacy/"},
}


def load_record() -> dict:
    return json.loads(RECORD.read_text(encoding="utf-8"))


def expected_step(record: dict, repository_url: str) -> str:
    return f"""\
      - name: upload with the reviewed PyPA image
        uses: docker://{record['image']}@{record['digest']}
        with:
          user: __token__
          password: ''
          repository-url: {repository_url}
          packages-dir: dist
          verify-metadata: 'true'
          skip-existing: 'false'
          verbose: 'true'
          print-hash: 'true'
          attestations: 'true'
"""


def job_body(workflow: str, job: str) -> str:
    m = re.search(rf"^  {re.escape(job)}:\n((?:(?:    .*| *)\n)*)", workflow, re.M)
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

    rest = workflow
    for job, want in JOBS.items():
        body = job_body(workflow, job)
        if not body:
            found.append(f"{job}: no such job in the workflow")
            continue
        step = expected_step(record, want["repository_url"])
        _, sep, after = body.partition(step)
        if not sep:
            found.append(f"{job}: the publishing step is not the reviewed one. Expected:\n{step}")
        # The step must also END there: one more key could replace the entrypoint.
        elif re.match(r" {8,}[^\s#]", after):
            found.append(f"{job}: the publishing step has a key that was not reviewed")
        for line in (f"    environment: {want['environment']}\n",
                     "    needs: [build, verify]\n",
                     "      id-token: write\n"):
            if line not in body:
                found.append(f"{job}: missing `{line.strip()}`")
        rest = rest.replace(step, "", 1)

    for line in rest.splitlines():
        if re.match(r"\s*(?:- )?uses:.*(?:docker://|gh-action-pypi-publish)", line):
            found.append(f"unreviewed publisher or docker:// step: {line.strip()}")

    if "run: python3 scripts/check_publisher_image.py\n" not in job_body(workflow, "verify"):
        found.append("verify: does not run this gate, so nothing would stop the publishing jobs")
    return found


def main(argv: list[str]) -> int:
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
