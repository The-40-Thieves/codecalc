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
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib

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
    rejected(f"{job}: a changed condition is refused",
             seed(f"&& {cpi.JOBS[job]['condition']}", "&& true"), job)
    rejected(f"{job}: a dropped OIDC permission is refused",
             seed("      id-token: write\n", ""), job)
    rejected(f"{job}: no longer waiting for verify is refused",
             seed("needs: [build, verify]", "needs: [build]"), job)

    # The review of this gate's first version got each of these past it.
    last = "          attestations: 'true'\n"
    rejected(f"{job}: a key after a blank line is refused",
             seed(last, last + "\n        entrypoint: /bin/sh\n"), job)
    rejected(f"{job}: a key after a comment is refused",
             seed(last, last + "        # note\n        continue-on-error: true\n"), job)
    rejected(f"{job}: a key after a comment at job level is refused",
             seed(last, last + "  # note\n    continue-on-error: true\n"), job)
    rejected(f"{job}: an `if:` that ignores a failed verify is refused",
             seed("    if: github.event_name", "    if: always() && github.event_name"), job)
    for key in ("env:\n      INPUT_USER: x", "defaults:\n      run:\n        shell: sh",
                "container: python:3", "continue-on-error: true"):
        rejected(f"{job}: job-level `{key.split(':')[0]}:` is refused",
                 seed("    runs-on: ubuntu-latest\n", f"    runs-on: ubuntu-latest\n    {key}\n"), job)
    rejected(f"{job}: an extra step is refused",
             seed("    steps:\n", "    steps:\n      - run: echo hi\n"), job)

check("comments, blank lines and an artifact action bump are not findings",
      cpi.problems(RECORD, WORKFLOW.replace(
          "      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2",
          "\n      # moved on\n      - uses: actions/download-artifact@" + "a" * 40 + " # v9.0.0")) == [])

for name, step in (("flow-style", "      - {name: x, uses: 'docker://ghcr.io/other/tool:latest'}\n"),
                   ("wide-dash", "      -   uses: docker://ghcr.io/other/tool:latest\n")):
    rejected(f"an unreviewed {name} container step is refused",
             WORKFLOW.replace("  publish-crates:\n", "  extra:\n    steps:\n" + step + "  publish-crates:\n"),
             "docker://")
rejected("workflow-level env: is refused",
         WORKFLOW.replace("\njobs:\n", "\nenv:\n  INPUT_USER: x\njobs:\n"), "env")

for command in ("python3 scripts/check_publisher_image.py",
                "python3 scripts/check_publisher_image.py --registry"):
    run = f"        run: {command}\n"
    rejected(f"`{command}` with continue-on-error is refused",
             WORKFLOW.replace(run, run + "        continue-on-error: true\n"), "verify")
    rejected(f"`{command}` with continue-on-error after a comment is refused",
             WORKFLOW.replace(run, run + "\n        # note\n        continue-on-error: true\n"), "verify")
    head, _, tail = WORKFLOW.partition(run)
    leg = "if: matrix.id == 'linux-x86_64-musl'"
    cut = head.rindex(leg)
    rejected(f"`{command}` on a leg that does not exist is refused",
             head[:cut] + "if: matrix.id == 'nowhere'" + head[cut + len(leg):] + run + tail, "verify")
UPLOADS = " && (inputs.publish_to_pypi || inputs.publish_to_testpypi)"
check("the registry is asked only when an upload was asked for", WORKFLOW.count(UPLOADS) == 1)
for name, repl in (("one of the two uploads", " && inputs.publish_to_testpypi"),
                   ("no upload at all", " && inputs.publish_to_crates")):
    rejected(f"asking the registry for {name} only is refused",
             WORKFLOW.replace(UPLOADS, repl), "verify")
VERIFY = WORKFLOW.index("\n  verify:\n")
for name, old, repl in (
    ("continue-on-error on the job", "    needs: build\n", "    needs: build\n    continue-on-error: true\n"),
    ("an if: on the job", "    needs: build\n", "    needs: build\n    if: always()\n"),
    ("a matrix without the leg", "          - id: linux-x86_64-musl\n", "          - id: linux-other\n"),
    ("a matrix exclude", "        include:\n",
     "        exclude:\n          - id: linux-x86_64-musl\n        include:\n"),
):
    rejected(f"verify: {name} is refused",
             WORKFLOW[:VERIFY] + WORKFLOW[VERIFY:].replace(old, repl, 1), "verify")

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
registry_job = cpi.job_body(cpi.code_only(WORKFLOW), "publish-mcp-registry")
check("publish-mcp-registry can see the result of verify",
      "    needs: [verify, publish-pypi]\n" in registry_job)
check("publish-mcp-registry needs verify to have succeeded",
      "      && needs.verify.result == 'success'\n" in registry_job)
check("publish-mcp-registry still accepts a version PyPI got in an earlier run",
      "needs.publish-pypi.result == 'skipped'" in registry_job)

check("publish-mcp-registry does not take a refused PyPI upload for one",
      "(needs.publish-pypi.result == 'skipped' && !inputs.publish_to_pypi)" in registry_job)
check("publish-mcp-registry compares the tag with the version before it signs in",
      0 < registry_job.find("run: python3 scripts/check_version.py") < registry_job.find("login github-oidc"))
check("publish-mcp-registry takes server.json from a version tag only",
      "      && startsWith(github.ref, 'refs/tags/v')\n" in registry_job)

# ── a final upload comes from a version tag that names the version ──────────
CODE = cpi.code_only(WORKFLOW)
CHECK = "      - name: the tag names the version in the tree\n        run: python3 scripts/check_version.py\n"


def runs(job: str, event: str, ref: str, **inputs: bool) -> bool:
    """Whether GitHub would start `job`, worked out from the `if:` in the workflow.

    Knows the three kinds of term these jobs use, and stops on any other.
    """
    condition = re.search(r"^    if: (.*)$", cpi.job_body(CODE, job), re.M)[1]
    results = []
    for term in condition.split(" && "):
        if m := re.fullmatch(r"github\.event_name == '(\w+)'", term):
            results.append(event == m[1])
        elif m := re.fullmatch(r"inputs\.(\w+)", term):
            results.append(event == "workflow_dispatch" and inputs.get(m[1], False))
        elif m := re.fullmatch(r"startsWith\(github\.ref, '([^']+)'\)", term):
            results.append(ref.startswith(m[1]))
        else:
            raise AssertionError(f"{job}: cannot work out {term!r}")
    return all(results)


ASKED = {"publish_to_pypi": True, "publish_to_testpypi": True, "publish_to_crates": True}
for job in ("publish-pypi", "publish-crates"):
    check(f"{job}: a dispatch from a version tag uploads", runs(job, "workflow_dispatch", "refs/tags/v1.2.3", **ASKED))
    for ref in ("refs/heads/main", "refs/heads/v1.2.3", "refs/tags/1.2.3", "refs/pull/1/merge"):
        check(f"{job}: a dispatch from {ref} is skipped", not runs(job, "workflow_dispatch", ref, **ASKED))
    check(f"{job}: a tag push alone is skipped", not runs(job, "push", "refs/tags/v1.2.3"))
    check(f"{job}: a dispatch that did not ask is skipped", not runs(job, "workflow_dispatch", "refs/tags/v1.2.3"))
    body = cpi.job_body(CODE, job)
    upload = body.find("docker://" if job == "publish-pypi" else "crates-io-auth-action")
    check(f"{job}: the version is checked before anything is uploaded", 0 < body.find(CHECK) < upload)
check("publish-testpypi: a rehearsal runs from a branch",
      runs("publish-testpypi", "workflow_dispatch", "refs/heads/main", **ASKED))
rejected("publish-pypi: a dropped version check is refused",
         WORKFLOW.replace(CHECK, "", 1), "publish-pypi")
rejected("publish-pypi: a version check that may fail is refused",
         WORKFLOW.replace(CHECK, CHECK + "        continue-on-error: true\n", 1), "publish-pypi")

VERSION = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
for tag, code in ((f"v{VERSION}", 0), ("v9.9.9", 1), (f"vv{VERSION}", 1), (VERSION, 1),
                  (f"v{VERSION}-rc1", 1), (f"V{VERSION}", 1)):
    done = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "check_version.py")],
                          capture_output=True, text=True, timeout=60,
                          env={**os.environ, "GITHUB_REF": f"refs/tags/{tag}", "PYTHONUTF8": "1"})
    check(f"check_version.py exits {code} on the tag {tag}", done.returncode == code,
          done.stdout[-300:] if done.returncode != code else "")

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
