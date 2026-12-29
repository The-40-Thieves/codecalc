#!/usr/bin/env python3
"""Start a packed .mcpb the way Claude Desktop does, and talk to it.

    python3 scripts/start_mcpb.py <bundle.mcpb> <wheel dir> [--machine ARM64]

Unpacks the bundle, runs the command its own manifest.json names, and speaks
MCP to the process over stdio: initialize, tools/list, and one call each into
the exact arithmetic and the SMT solver. `mcpb validate` proves the manifest is
well formed; it says nothing about whether the dependencies install on a given
platform or whether the server then answers.

The wheel directory holds a wheel of THIS checkout. The bundle pins the exact
codecalc version, which during a release is not on PyPI yet. Everything else
comes from PyPI as wheels only, so a dependency that has none for this platform
fails here by name instead of starting a compiler.

--machine asserts what the bundle's interpreter reports. A Windows ARM64 runner
runs x86-64 Python too, and a pass under emulation would prove nothing.

STDLIB ONLY.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import queue
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

#: Covers a first launch: resolving and downloading about 120 MB.
STARTUP_SECONDS = 600

CALLS = (
    ("calc_exact", {"expr": "0.1 + 0.2 == 0.3"}, "true"),
    ("z3_check", {"smt2": "(declare-const x Int)(assert (> x 5))(assert (< x 7))(check-sat)"}, "sat"),
)


def launch_command(bundle: pathlib.Path) -> tuple[list[str], dict[str, str]]:
    """The manifest's command, with a blank user_config, as a fresh install has."""
    config = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))["server"]["mcp_config"]
    argv = [a.replace("${__dirname}", str(bundle)) for a in (config["command"], *config["args"])]
    env = {k: "" if v.startswith("${user_config.") else v for k, v in config.get("env", {}).items()}
    return argv, env


class Server:
    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        # stderr is inherited, so uv's own errors land in the job log.
        self.proc = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self.lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.last_id = 0

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict, seconds: float = 120) -> dict:
        self.last_id += 1
        self.send({"id": self.last_id, "method": method, "params": params})
        deadline = time.monotonic() + seconds
        while True:
            try:
                line = self.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise SystemExit(f"::error::no answer to {method} in {seconds:.0f} s") from None
            if line is None:
                raise SystemExit(f"::error::the server exited ({self.proc.wait()}) before answering {method}")
            message = json.loads(line)  # stdout carries nothing but MCP
            if message.get("id") == self.last_id:
                if "result" not in message:
                    raise SystemExit(f"::error::{method} failed: {message}")
                return message["result"]

    def stop(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description="Start a packed .mcpb and talk to it.")
    parser.add_argument("bundle", type=pathlib.Path)
    parser.add_argument("wheels", type=pathlib.Path)
    parser.add_argument("--machine")
    args = parser.parse_args()
    if not list(args.wheels.glob("codecalc-*.whl")):
        raise SystemExit(f"::error::no codecalc wheel in {args.wheels}")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        bundle = pathlib.Path(tmp).resolve() / "bundle"
        with zipfile.ZipFile(args.bundle) as z:
            z.extractall(bundle)
        argv, extra = launch_command(bundle)
        env = {**os.environ, **extra,
               "UV_FIND_LINKS": str(args.wheels.resolve()), "UV_NO_BUILD": "1"}

        probe = subprocess.run(
            ["uv", "run", "--directory", str(bundle), "python", "-c",
             ("import platform, sympy, z3, tree_sitter_language_pack;"
              "print(platform.machine(), platform.python_version())")],
            env=env, stdout=subprocess.PIPE, text=True, timeout=STARTUP_SECONDS)
        if probe.returncode != 0:
            raise SystemExit("::error::the bundle's environment did not install or import")
        print(f"interpreter: {probe.stdout.strip()}")
        if args.machine and probe.stdout.split()[0] != args.machine:
            raise SystemExit(f"::error::expected a native {args.machine} interpreter")

        server = Server(argv, env)
        try:
            info = server.request("initialize", {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "start_mcpb", "version": "1"}}, STARTUP_SECONDS)
            print(f"initialize: {info['serverInfo']}")
            server.send({"method": "notifications/initialized"})
            tools = {t["name"] for t in server.request("tools/list", {})["tools"]}
            print(f"tools/list: {len(tools)} tools")
            for name, arguments, want in CALLS:
                result = server.request("tools/call", {"name": name, "arguments": arguments})
                value = result.get("structuredContent", {})
                print(f"{name}: {json.dumps(value)[:300]}")
                got = str(value.get("value", value.get("result", ""))).lower()
                if result.get("isError") or got != want:
                    raise SystemExit(f"::error::{name} answered {got!r}, expected {want!r}")
        finally:
            server.stop()
    print("ok   the bundle starts and answers")
    return 0


if __name__ == "__main__":
    sys.exit(main())
