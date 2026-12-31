"""Regression lock for scripts/tool_select_llm_eval.py — the MODEL-driven
half of the tool-selection eval (scripts/tool_select_eval.py is the lexical
BM25 half).

Fully OFFLINE, per CONTRIBUTING.md's "most gates run on a bare checkout with
no network, no token" — this suite never calls the real gateway. It starts a
local `http.server.ThreadingHTTPServer` on `127.0.0.1` that speaks just
enough of the OpenAI chat-completions wire format to exercise the real
script end to end: real subprocess invocation, real argument parsing, real
cache files on disk, real JSON report. Every property below was watched
FAILING before being kept, per CONTRIBUTING.md's "rule that matters most":

  - parsing: the fake server always answers a TOOLS-mode call with the
    FIRST tool `tool_select_llm_eval.py` itself put first in `tools=[...]`
    (alphabetical, per `build_tools_payload`'s own sort) — a labeled prompt
    set with one entry expecting that tool and one expecting a different
    one proves both a hit AND a miss (confusion-list) path are exercised,
    not just a run that never disagrees with itself.
  - cache resume: the fake server counts every request it receives; a
    second run pointed at the same `--cache-dir` is asserted to raise that
    count by exactly zero.
  - top-3 fallback: a second fake model always 400s a TOOLS-mode request
    (a real gateway behavior for a model with no function-calling support)
    but answers LIST-mode normally — `top1_source` for that model must show
    every prompt resolved via `"list_fallback"`, never `"tool"`.
  - advisory vs strict: a doctored baseline claiming an impossible top-1
    hit count is asserted to print a `::warning::` and exit 0 by default,
    then exit 1 once `--strict` is added — same doctored file, two runs.
  - the secret never appears: the fake server's expected bearer token is a
    distinctive, never-otherwise-occurring string; asserted absent from the
    script's stdout, stderr, and the written JSON report after every run
    above.

Standalone script, not pytest — see tests/conftest.py and
tests/test_tool_select_eval.py for why (module-scope assertions, `sys.exit`
at the end).
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import tool_select_eval as tse
import tool_select_llm_eval as tsle

FAILS = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


#: Distinctive on purpose — a false negative ("the report just happens not to
#: contain a short common substring") is not a risk with a string this
#: specific and this unlikely to appear by coincidence anywhere else.
FAKE_API_KEY = "unit-test-fake-bearer-9f3c7a1e-do-not-leak"

#: A model name the fake server always fails TOOLS-mode for, simulating a
#: real gateway 400 for a model with no function-calling support.
NO_TOOLS_MODEL = "fake/no-tools-model"
TOOLS_MODEL = "fake/test-model"

#: A model name where TOOLS-mode and LIST-mode deliberately DISAGREE: TOOLS
#: mode calls the alphabetically-LAST tool in the catalog, LIST mode still
#: ranks the first three — so `tool_top1` is guaranteed absent from
#: `list_top3` (25 real 'core' tools, last vs. first three cannot overlap).
#: Exercises the strict-vs-union top-3 split aggregate() computes.
DISAGREE_MODEL = "fake/disagree-model"


# ── the fake OpenAI-compatible server ───────────────────────────────────────

class _FakeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.request_count = 0


class _FakeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):  # silence — CI output stays readable
        pass

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        state: _FakeState = self.server.fake_state  # type: ignore[attr-defined]
        with state.lock:
            state.request_count += 1

        if self.path != "/v1/chat/completions":
            self._send(404, {"error": {"message": f"no such path {self.path!r}"}})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {FAKE_API_KEY}":
            self._send(401, {"error": {"message": "bad bearer token"}})
            return

        body = json.loads(raw.decode("utf-8"))
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}

        if "tools" in body:
            if body.get("model") == NO_TOOLS_MODEL:
                self._send(400, {"error": {"message": "this model does not support tools"}})
                return
            if body.get("model") == DISAGREE_MODEL:
                chosen_tool = body["tools"][-1]["function"]["name"]  # LAST, not first
            else:
                chosen_tool = body["tools"][0]["function"]["name"]
            self._send(200, {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [{
                            "id": "call_0", "type": "function",
                            "function": {"name": chosen_tool, "arguments": "{}"},
                        }],
                    },
                }],
                "usage": usage,
            })
            return

        # LIST mode: pull `name` back out of the inlined catalog (one JSON
        # object per line, exactly tool_select_llm_eval.build_catalog_text's
        # own shape) rather than hardcoding tool names, so this fake server
        # stays correct regardless of which --groups schemas were loaded.
        system_content = body["messages"][0]["content"]
        catalog_block = system_content.split("TOOL CATALOG:\n", 1)[1]
        names = [json.loads(line)["name"] for line in catalog_block.splitlines() if line.strip()]
        top3 = names[:3]
        self._send(200, {
            "choices": [{"finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(top3)}}],
            "usage": usage,
        })


class _FakeServer(http.server.ThreadingHTTPServer):
    daemon_threads = True


@contextlib.contextmanager
def fake_server():
    server = _FakeServer(("127.0.0.1", 0), _FakeHandler)
    server.fake_state = _FakeState()  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


def base_url_for(server) -> str:
    host, port = server.server_address[:2]
    return f"http://{host}:{port}/v1"


def _cli_env(server) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        **{
            k: os.environ[k]
            for k in ("SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "TMPDIR", "USERPROFILE", "LOCALAPPDATA")
            if k in os.environ
        },
        tsle.ENV_BASE_URL: base_url_for(server),
        tsle.ENV_API_KEY: FAKE_API_KEY,
    }


def run_cli(server, tmp_data, tmp_cache_dir, tmp_json_out, *extra_args):
    cmd = [
        sys.executable, str(REPO_ROOT / "scripts" / "tool_select_llm_eval.py"),
        "--data", str(tmp_data),
        "--groups", "core",
        "--cache-dir", str(tmp_cache_dir),
        "--json", str(tmp_json_out),
        "--no-baseline",
        *extra_args,
    ]
    env = _cli_env(server)
    return subprocess.run(cmd, cwd=REPO_ROOT, env=env, capture_output=True, encoding="utf-8", timeout=120)


# ── fixture: a tiny labeled prompt set against the real 'core' schemas ─────

core_schemas = tsle.load_tool_schemas("core")
_sorted_core = sorted(core_schemas)
FIRST_TOOL = _sorted_core[0]          # what the fake server always "calls"
SECOND_TOOL = _sorted_core[1]         # deliberately mislabeled prompt below
LAST_TOOL = _sorted_core[-1]          # DISAGREE_MODEL's TOOLS-mode pick

DISAGREE_PROMPTS = [
    {"prompt": "Please work out a result for scenario Zeta, final case.", "expected": [LAST_TOOL]},
]
check("DISAGREE_PROMPTS pass the name-leak validator",
      tse.validate_prompts(DISAGREE_PROMPTS) == [])

FIXTURE_PROMPTS = [
    {"prompt": "Please work out a result for scenario Alpha, first case.", "expected": [FIRST_TOOL]},
    {"prompt": "Please work out a result for scenario Beta, second case.", "expected": [SECOND_TOOL]},
]
check("fixture prompts pass tool_select_eval's own name-leak validator "
      "(no expected tool's name/tokens appear in its own prompt text)",
      tse.validate_prompts(FIXTURE_PROMPTS) == [])


def write_fixture(path):
    path.write_text("\n".join(json.dumps(e) for e in FIXTURE_PROMPTS) + "\n", encoding="utf-8")


with tempfile.TemporaryDirectory(prefix="tool_select_llm_eval_test_") as _tmp:
    TMP = pathlib.Path(_tmp)
    data_path = TMP / "prompts.jsonl"
    write_fixture(data_path)
    cache_dir = TMP / "cache"
    json_out = TMP / "report.json"

    with fake_server() as server:
        # ── A: parsing — a real hit and a real miss, via the real CLI ──────
        proc1 = run_cli(server, data_path, cache_dir, json_out, "--models", TOOLS_MODEL)
        check("run A: the real CLI exits 0 against the fake server",
              proc1.returncode == 0, f"-> rc={proc1.returncode} stderr={proc1.stderr[-500:]!r}")

        report1 = json.loads(json_out.read_text(encoding="utf-8")) if json_out.is_file() else {}
        result1 = report1.get("results", {}).get(TOOLS_MODEL, {}).get("core", {})
        check("run A: n == 2 (both fixture prompts are applicable to 'core')",
              result1.get("n") == 2, f"-> {result1.get('n')}")
        check("run A: top1_hits == 1 (the fake server always calls the alphabetically-"
              "first tool, which matches only the FIRST fixture prompt's expected)",
              result1.get("top1_hits") == 1, f"-> {result1}")
        check("run A: the miss is recorded in the confusion list with got=FIRST_TOOL",
              any(c["got"] == FIRST_TOOL and c["expected"] == [SECOND_TOOL]
                  for c in result1.get("confusion", [])),
              f"-> {result1.get('confusion')}")
        check("run A: top1_source attributes both hits to real tool-calls, none to fallback",
              result1.get("top1_source") == {"tool": 2},
              f"-> {result1.get('top1_source')}")
        check("run A: the BM25 comparison number is present next to the model's own "
              "(tool_select_eval.evaluate() over the identical schemas/prompts)",
              result1.get("bm25", {}).get("n") == 2, f"-> {result1.get('bm25')}")
        check("run A: usage is summed from BOTH calls per prompt (2 prompts x 2 calls "
              "x 15 total_tokens/call = 60)",
              result1.get("usage", {}).get("total_tokens") == 60,
              f"-> {result1.get('usage')}")

        requests_after_a = server.fake_state.request_count
        check("run A: exactly 4 requests were made (2 prompts x 2 modes, nothing cached yet)",
              requests_after_a == 4, f"-> {requests_after_a}")

        # ── B: cache resume — an IDENTICAL second run makes zero new requests ──
        proc2 = run_cli(server, data_path, cache_dir, json_out, "--models", TOOLS_MODEL)
        check("run B: the real CLI exits 0 on the cached rerun",
              proc2.returncode == 0, f"-> rc={proc2.returncode}")
        requests_after_b = server.fake_state.request_count
        check("run B: the cached rerun made ZERO additional requests to the fake server",
              requests_after_b == requests_after_a,
              f"-> before={requests_after_a} after={requests_after_b}")
        report2 = json.loads(json_out.read_text(encoding="utf-8"))
        check("run B: the cached rerun reproduces the identical aggregate result",
              report2["results"][TOOLS_MODEL]["core"]["top1_hits"] == result1["top1_hits"])

        # ── C: top-3 fallback — a model with no tool-calling support ────────
        proc3 = run_cli(server, data_path, cache_dir, json_out, "--models", NO_TOOLS_MODEL)
        check("run C: the real CLI exits 0 even though every TOOLS-mode call 400s",
              proc3.returncode == 0, f"-> rc={proc3.returncode} stderr={proc3.stderr[-500:]!r}")
        report3 = json.loads(json_out.read_text(encoding="utf-8"))
        result3 = report3["results"][NO_TOOLS_MODEL]["core"]
        check("run C: every prompt's effective top-1 came from the list-mode FALLBACK, "
              "never from a real tool call",
              result3["top1_source"] == {"list_fallback": 2}, f"-> {result3['top1_source']}")
        check("run C: top-3 still hits — list-mode's own catalog-order answer contains "
              "both fixture tools",
              result3["top3_hits"] == 2, f"-> {result3}")

        # ── C2: STRICT vs UNION top-3, on a prompt where tool_top1 disagrees
        # with every list_top3 entry. This is the exact shape a cross-vendor
        # review found measured live (haiku/full: 179/196 reported vs
        # 134/196 strict) — aggregate() used to union `effective_top1` into
        # the top-3 candidate set before checking hits, so a correct
        # TOOLS-mode call could count as "top-3" even when LIST mode's own
        # three picks never named it at all.
        disagree_data = TMP / "disagree_prompts.jsonl"
        disagree_data.write_text(
            "\n".join(json.dumps(e) for e in DISAGREE_PROMPTS) + "\n", encoding="utf-8"
        )
        proc_disagree = run_cli(server, disagree_data, cache_dir, json_out, "--models", DISAGREE_MODEL)
        check("run C2: the real CLI exits 0",
              proc_disagree.returncode == 0, f"-> rc={proc_disagree.returncode}")
        report_disagree = json.loads(json_out.read_text(encoding="utf-8"))
        result_disagree = report_disagree["results"][DISAGREE_MODEL]["core"]
        check("run C2: tool_top1 (LAST_TOOL) disagrees with every list_top3 entry "
              "(first three, alphabetically) — the scenario this test exists to force",
              LAST_TOOL not in _sorted_core[:3], f"-> LAST_TOOL={LAST_TOOL!r} first3={_sorted_core[:3]}")
        check("run C2: top1_hits == 1 (TOOLS mode called the correct LAST_TOOL directly)",
              result_disagree["top1_hits"] == 1, f"-> {result_disagree}")
        check("run C2: STRICT top3_hits == 0 (LAST_TOOL is not among LIST mode's own "
              "three picks) — this is the assertion the old union bug would have failed, "
              "reporting 1 instead",
              result_disagree["top3_hits"] == 0, f"-> {result_disagree}")
        check("run C2: the UNION metric (top1_or_list_top3) still hits — reported under "
              "its own honest name, never folded back into top3",
              result_disagree["top1_or_list_top3_hits"] == 1, f"-> {result_disagree}")

        # ── C3: zero-cache-hits-despite-a-baseline warning ───────────────────
        # A baseline naming DISAGREE_MODEL/core exists, but --no-cache forces
        # every prompt to be a fresh call regardless of what is on disk — the
        # same OBSERVABLE shape a silently-stale cache_key (pre-fix) would
        # have produced by NEVER matching after a description edit. The
        # warning does not try to distinguish "forced" from "actually stale";
        # it fires on the same evidence either way (see tools_payload_hash).
        stale_baseline = TMP / "stale_baseline.json"
        stale_baseline.write_text(json.dumps({
            "prompt_set_sha256": tse.prompts_content_hash(DISAGREE_PROMPTS),
            "models": {DISAGREE_MODEL: {"core": {"n": 1, "top1_hits": 1}}},
        }), encoding="utf-8")
        cmd_c3 = [
            sys.executable, str(REPO_ROOT / "scripts" / "tool_select_llm_eval.py"),
            "--data", str(disagree_data), "--groups", "core", "--cache-dir", str(cache_dir),
            "--json", str(json_out), "--models", DISAGREE_MODEL, "--no-cache",
            "--baseline", str(stale_baseline),
        ]
        env_c3 = _cli_env(server)
        proc_c3 = subprocess.run(cmd_c3, cwd=REPO_ROOT, env=env_c3, capture_output=True, encoding="utf-8", timeout=120)
        check("run C3: exits 0 (the warning is informational, never a failure by itself)",
              proc_c3.returncode == 0, f"-> rc={proc_c3.returncode} stdout={proc_c3.stdout[-500:]!r}")
        check("run C3: prints the zero-cache-hits warning naming the model/group, since a "
              "baseline entry exists for it but --no-cache guaranteed zero hits",
              "::warning::zero cache hits" in proc_c3.stdout and DISAGREE_MODEL in proc_c3.stdout,
              f"-> stdout={proc_c3.stdout[-800:]!r}")

        # ── D: advisory vs strict exit codes ─────────────────────────────────
        doctored_baseline = TMP / "doctored_baseline.json"
        doctored_baseline.write_text(json.dumps({
            "prompt_set_sha256": tse.prompts_content_hash(FIXTURE_PROMPTS),
            "models": {TOOLS_MODEL: {"core": {"n": 2, "top1_hits": 2}}},  # impossible: run A got 1
        }), encoding="utf-8")

        # run_cli() always appends --no-baseline (every other run above wants
        # that), so this run builds its own argv without it — it is the ONE
        # scenario that needs the compare to actually run.
        # --epsilon 0: the fixture is only 2 prompts, so the max possible drop
        # is 2 — the script's own default epsilon (2) would tolerate that and
        # never warn, which would make this scenario indistinguishable from
        # "the compare never ran at all". 0 makes ANY drop a regression.
        cmd4 = [
            sys.executable, str(REPO_ROOT / "scripts" / "tool_select_llm_eval.py"),
            "--data", str(data_path), "--groups", "core", "--cache-dir", str(cache_dir),
            "--json", str(json_out), "--models", TOOLS_MODEL,
            "--baseline", str(doctored_baseline), "--epsilon", "0",
        ]
        env4 = _cli_env(server)
        proc4 = subprocess.run(cmd4, cwd=REPO_ROOT, env=env4, capture_output=True, encoding="utf-8", timeout=120)
        check("run D (advisory, default): a doctored baseline claiming an impossible "
              "top1_hits count prints a ::warning:: but still exits 0",
              proc4.returncode == 0 and "::warning::" in proc4.stdout and "dropped by" in proc4.stdout,
              f"-> rc={proc4.returncode} stdout={proc4.stdout[-500:]!r}")

        cmd5 = [*cmd4, "--strict"]
        proc5 = subprocess.run(cmd5, cwd=REPO_ROOT, env=env4, capture_output=True, encoding="utf-8", timeout=120)
        check("run D (--strict): the IDENTICAL doctored-baseline regression now exits 1",
              proc5.returncode == 1 and "::warning::" in proc5.stdout,
              f"-> rc={proc5.returncode} stdout={proc5.stdout[-500:]!r}")

        # ── D2: a baseline for other prompts is refused before any call ──────
        other_baseline = TMP / "other_baseline.json"
        other_baseline.write_text(json.dumps({"prompt_set_sha256": "other", "models": {}}), encoding="utf-8")
        cmd6 = [*cmd4, "--no-cache", "--strict"]
        cmd6[cmd6.index(str(doctored_baseline))] = str(other_baseline)
        proc6 = subprocess.run(cmd6, cwd=REPO_ROOT, env=env4, capture_output=True, text=True, timeout=120)
        check("run D2 (--strict): a baseline for other prompts stops the run before a call is made",
              proc6.returncode == 1 and "CORPUS CHANGED" in proc6.stdout and "calls complete" not in proc6.stderr,
              f"-> rc={proc6.returncode} stdout={proc6.stdout[-500:]!r} stderr={proc6.stderr[-200:]!r}")

        # ── E: the secret never appears, across every run above ─────────────
        all_stdout_stderr = "".join([
            proc1.stdout, proc1.stderr, proc2.stdout, proc2.stderr,
            proc3.stdout, proc3.stderr, proc_disagree.stdout, proc_disagree.stderr,
            proc_c3.stdout, proc_c3.stderr, proc4.stdout, proc4.stderr,
            proc5.stdout, proc5.stderr,
        ])
        check("the fake bearer token never appears in any run's stdout/stderr",
              FAKE_API_KEY not in all_stdout_stderr)
        all_reports_text = "".join(
            p.read_text(encoding="utf-8") for p in [json_out] if p.is_file()
        )
        check("the fake bearer token never appears in the written JSON report",
              FAKE_API_KEY not in all_reports_text)

# ── unit-level checks on the pure functions (no server, no subprocess) ──────

check("_scrub() redacts an exact secret match",
      tsle._scrub(f"HTTP 401: token {FAKE_API_KEY} rejected", FAKE_API_KEY)
      == "HTTP 401: token ***REDACTED*** rejected")
check("_scrub() is a no-op when there is nothing to redact",
      tsle._scrub("plain error, no secret here", FAKE_API_KEY) == "plain error, no secret here")
check("_scrub() is a no-op for an empty/None secret (never raises)",
      tsle._scrub("text", None) == "text" and tsle._scrub("text", "") == "text")

check("cache_key() is a function of ALL FOUR of (model, group, prompt, tools_hash) — "
      "changing any one changes the key, including tools_hash alone (a description edit "
      "with model/group/prompt held fixed)",
      len({
          tsle.cache_key("m1", "full", "p", "h1"), tsle.cache_key("m2", "full", "p", "h1"),
          tsle.cache_key("m1", "dev", "p", "h1"), tsle.cache_key("m1", "full", "q", "h1"),
          tsle.cache_key("m1", "full", "p", "h2"),
      }) == 5)

check("tools_payload_hash() changes when a description changes, tool ORDER held fixed "
      "(the whole point: an edited description must not silently replay a stale cached "
      "response)",
      tsle.tools_payload_hash([{"type": "function", "function": {"name": "a", "description": "d1"}}])
      != tsle.tools_payload_hash([{"type": "function", "function": {"name": "a", "description": "d2"}}]))
check("tools_payload_hash() is identical for the identical payload",
      tsle.tools_payload_hash([{"a": 1}]) == tsle.tools_payload_hash([{"a": 1}]))

check("_parse_ranked_names() extracts a JSON array embedded in prose/fences",
      tsle._parse_ranked_names(
          "Sure, here you go:\n```json\n[\"evaluate_expression\", \"calc_exact\", \"bogus_tool\"]\n```",
          {"evaluate_expression": {}, "calc_exact": {}},
      ) == ["evaluate_expression", "calc_exact"])
check("_parse_ranked_names() drops a hallucinated name absent from the schema set",
      "bogus_tool" not in tsle._parse_ranked_names(
          '["bogus_tool", "calc_exact"]', {"calc_exact": {}}))
check("_parse_ranked_names() returns [] for unparsable garbage rather than raising",
      tsle._parse_ranked_names("not json at all", {"calc_exact": {}}) == [])

# ── compare_baseline(): corpus mismatch, missing entries, real regression ──

_fake_report = {
    "prompt_set_sha256": "aaaa",
    "results": {"m": {"core": {"n": 10, "top1_hits": 5}}},
}
with tempfile.TemporaryDirectory(prefix="llm_eval_baseline_test_") as _btmp:
    bpath = pathlib.Path(_btmp) / "baseline.json"

    bpath.write_text(json.dumps({"prompt_set_sha256": "bbbb", "models": {}}), encoding="utf-8")
    warnings = tsle.compare_baseline(_fake_report, bpath, epsilon=2)
    check("compare_baseline() flags a corpus-hash mismatch distinctly",
          len(warnings) == 1 and "CORPUS CHANGED" in warnings[0], f"-> {warnings}")

    bpath.write_text(json.dumps({"prompt_set_sha256": "aaaa", "models": {}}), encoding="utf-8")
    warnings = tsle.compare_baseline(_fake_report, bpath, epsilon=2)
    check("compare_baseline() warns (not raises) when the baseline has no entry for a model",
          len(warnings) == 1 and "no baseline entry for" in warnings[0], f"-> {warnings}")

    bpath.write_text(json.dumps({
        "prompt_set_sha256": "aaaa", "models": {"m": {"core": {"n": 10, "top1_hits": 9}}},
    }), encoding="utf-8")
    warnings = tsle.compare_baseline(_fake_report, bpath, epsilon=2)
    check("compare_baseline() flags a real regression exceeding epsilon "
          "(baseline 9 -> current 5, drop=4 > epsilon=2)",
          len(warnings) == 1 and "dropped by 4" in warnings[0], f"-> {warnings}")

    warnings = tsle.compare_baseline(_fake_report, bpath, epsilon=10)
    check("compare_baseline() does NOT flag the same drop once epsilon covers it",
          warnings == [], f"-> {warnings}")

    bpath.write_text(json.dumps({
        "prompt_set_sha256": "aaaa", "models": {"m": {"core": {"n": 999, "top1_hits": 999}}},
    }), encoding="utf-8")
    warnings = tsle.compare_baseline(_fake_report, bpath, epsilon=2)
    check("compare_baseline() refuses to compare when the applicable-prompt count itself "
          "changed (n mismatch), rather than silently scoring against a different corpus slice",
          len(warnings) == 1 and "n=999" in warnings[0] and "n=10" in warnings[0], f"-> {warnings}")

# ── provider rules: default model, determinism params, forced tool_choice ───

#: Anthropic models that 400 on a forced tool_choice — tools mode must send
#: "auto" for these. Haiku 5.5 still accepts a forced tool, so it is not here.
_NO_FORCED_TOOL_CHOICE = (
    "anthropic/claude-opus-5-5",
    "anthropic/claude-sonnet-5-5",
    "anthropic/claude-fable-5-1",
    "anthropic/claude-mythos-5-1",
)
_ANTHROPIC_REJECTED_SAMPLING = ("temperature", "seed", "top_p", "top_k")

_schemas_core = tsle.load_tool_schemas("core")
_tools_core = tsle.build_tools_payload(_schemas_core)
_catalog_core = tsle.build_catalog_text(_schemas_core)


def _sent_payload(model, mode):
    """The exact body call_tool_mode / call_list_mode would POST for `model`.

    Only the HTTP layer is stubbed; both real call sites build their payloads.
    """
    sent = []
    real_post = tsle._post_json

    def _capture(base_url, api_key, payload, timeout, max_retries):
        sent.append(payload)
        return {"choices": [{"message": {"content": "[]",
                                         "tool_calls": [{"function": {"name": "calc_exact"}}]}}]}

    tsle._post_json = _capture
    try:
        if mode == "tools":
            tsle.call_tool_mode("http://stub/v1", FAKE_API_KEY, model, _tools_core, "x", 1.0, 0)
        else:
            tsle.call_list_mode("http://stub/v1", FAKE_API_KEY, model, _catalog_core,
                                _schemas_core, "x", 1.0, 0)
    finally:
        tsle._post_json = real_post
    return sent[0]


check("DEFAULT_MODELS: the Anthropic default is anthropic/claude-haiku-5-5 (4.5 is retiring)",
      tsle.DEFAULT_MODELS[0] == "anthropic/claude-haiku-5-5", f"-> {tsle.DEFAULT_MODELS}")

for _mode in ("tools", "list"):
    _p = _sent_payload("anthropic/claude-haiku-5-5", _mode)
    check(f"anthropic/ payload ({_mode} mode) has no temperature, seed, top_p or top_k",
          not [k for k in _ANTHROPIC_REJECTED_SAMPLING if k in _p], f"-> keys {sorted(_p)}")
    _p = _sent_payload("openai/gpt-4o-mini", _mode)
    check(f"openai/ payload ({_mode} mode) still sends temperature 0 and seed 0",
          _p.get("temperature") == 0 and _p.get("seed") == 0,
          f"-> temperature={_p.get('temperature')!r} seed={_p.get('seed')!r}")

check("anthropic/claude-haiku-5-5 tools mode keeps tool_choice 'required' (accepts a forced tool)",
      _sent_payload("anthropic/claude-haiku-5-5", "tools").get("tool_choice") == "required")
for _m in _NO_FORCED_TOOL_CHOICE:
    check(f"{_m} tools mode sends tool_choice 'auto' (a forced choice 400s on this model)",
          _sent_payload(_m, "tools").get("tool_choice") == "auto",
          f"-> {_sent_payload(_m, 'tools').get('tool_choice')!r}")

with tempfile.TemporaryDirectory(prefix="llm_eval_default_baseline_test_") as _dtmp:
    _dpath = pathlib.Path(_dtmp) / "baseline.json"
    _dpath.write_text(json.dumps({
        "prompt_set_sha256": "aaaa",
        "models": {"openai/gpt-4o-mini": {"core": {"n": 10, "top1_hits": 5}}},
    }), encoding="utf-8")
    _dreport = {
        "prompt_set_sha256": "aaaa",
        "results": {tsle.DEFAULT_MODELS[0]: {"core": {"n": 10, "top1_hits": 5}}},
    }
    _warnings = tsle.compare_baseline(_dreport, _dpath, epsilon=2)
    check("compare_baseline() warns, not raises, for the default model when the baseline has no entry for it",
          len(_warnings) == 1 and "no baseline entry for" in _warnings[0]
          and "claude-haiku-5-5" in _warnings[0], f"-> {_warnings}")

# ── a call that FAILED is never cached ──────────────────────────────────────
# Incident (2026-10-29, re-baselining on Haiku 5.5): a rerun with a wrong
# gateway key wrote 1,098 records like
#   {"tool_top1": null, "tool_error": "HTTP 401: {\"error\":{\"message\":
#    \"LiteLLM Virtual Key expected. ...\"}}", "list_top3": [], ...}
# into the cache, and the next run with a GOOD key would have replayed every
# one of them as a cache hit scoring 0/n. A transport failure is a fact about
# this run, not about the model's answer, so it must never be cached; a
# genuine model decline in LIST mode (empty list, no error) still is.
with fake_server() as _srv, tempfile.TemporaryDirectory(prefix="llm_eval_err_cache_") as _etmp:
    _ecache = pathlib.Path(_etmp) / "cache"
    _ehash = tsle.tools_payload_hash(_tools_core)
    _eargs = (base_url_for(_srv), DISAGREE_MODEL, "core", "add two numbers exactly",
              _tools_core, _ehash, _catalog_core, _schemas_core, 5.0, 0, _ecache, True)
    _bad, _ = tsle.evaluate_prompt(_eargs[0], "wrong-key", *_eargs[1:])
    check("a 401 from the gateway yields a record with tool_error set and no top-1",
          _bad["tool_top1"] is None and (_bad["tool_error"] or "").startswith("HTTP 401"),
          f"-> {_bad}")
    check("that failed record is NOT written to the cache",
          not _ecache.exists() or not any(_ecache.iterdir()),
          f"-> {sorted(p.name for p in _ecache.iterdir()) if _ecache.exists() else []}")
    _good, _good_hit = tsle.evaluate_prompt(_eargs[0], FAKE_API_KEY, *_eargs[1:])
    check("the next call with a good key is a real call (not a replayed failure) and succeeds",
          not _good_hit and _good["tool_error"] is None and _good["tool_top1"] is not None,
          f"-> from_cache={_good_hit} {_good}")
    check("a successful record IS cached",
          _ecache.exists() and len(list(_ecache.iterdir())) == 1)

print(f"\n=== {len(FAILS)} failures ===" if FAILS else "\n=== ALL TOOL-SELECT-LLM-EVAL TESTS PASS ===")
sys.exit(1 if FAILS else 0)
