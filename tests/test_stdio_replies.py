"""Every request over stdio gets a reply, also one the SDK cannot read (THE-2235).

A raw client: the SDK's own client refuses to send most of these lines. The
messages go to one server, one after the other, so each also shows that the
server went on after the one before it.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time

import anyio

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.stdout.reconfigure(errors="backslashreplace")

from mcp.shared.message import SessionMessage
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_REQUEST,
    PARSE_ERROR,
    JSONRPCNotification,
    JSONRPCResponse,
    TextContent,
    jsonrpc_message_adapter,
)

from codecalc import server, wire

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def raw_env(**more: str) -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": os.pathsep.join(
        filter(None, (os.environ.get("PYTHONPATH"), str(REPO_ROOT)))), **more}


class RawServer:
    def __init__(self, stderr: int = subprocess.DEVNULL, **more: str) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "codecalc.server"], cwd=REPO_ROOT,
            env=raw_env(**more),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
        self.lines: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.send({"jsonrpc": "2.0", "id": "start", "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "raw", "version": "1"}}})
        self.lines.get(timeout=120)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.lines.put(line)

    def send(self, message: dict | bytes) -> None:
        line = message if isinstance(message, bytes) else json.dumps(message).encode()
        try:
            self.proc.stdin.write(line + b"\n")
            self.proc.stdin.flush()
        except OSError:
            pass  # the server is gone, which the missing reply reports

    def replies_to(self, message: dict | bytes, wait: float = 60) -> list[dict]:
        """What comes back for `message`, up to the reply to a ping sent after it."""
        self.send(message)
        self.send({"jsonrpc": "2.0", "id": "next", "method": "ping"})
        got, until = [], time.monotonic() + wait
        while time.monotonic() < until:
            try:
                reply = json.loads(self.lines.get(timeout=max(0.01, until - time.monotonic())))
            except queue.Empty:
                break
            if reply.get("id") == "next":
                return got
            got.append(reply)
        return [*got, {"next": "no reply to the request after it"}]


def tool_call(tool: str, arguments: bytes) -> bytes:
    return (b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"' + tool.encode()
            + b'","arguments":' + arguments + b"}}")


LONE = rb'"\ud800"'
UNREADABLE = [  # name, line, the id that the reply must carry
    ("a lone surrogate in a program", tool_call("execute_code", b'{"language":"python3","code":' + LONE + b"}"), 7),
    ("a lone surrogate for z3_check", tool_call("z3_check", b'{"smt2":' + LONE + b"}"), 7),
    ("a lone surrogate before the id", b'{"jsonrpc":"2.0","method":"ping","params":{"a":' + LONE + b'},"id":"last"}', "last"),
    ("a number of 5,001 digits", tool_call("execute_code", b'{"timeout":' + b"1" * 5001 + b"}"), 7),
    ("nesting 300 deep", tool_call("execute_code", b'{"code":' + b"[" * 300 + b"]" * 300 + b"}"), 7),
    ("nesting 100,000 deep", tool_call("execute_code", b'{"code":' + b"[" * 100_000 + b"]" * 100_000 + b"}"), 7),
    ("nesting 100,000 deep, no end", tool_call("execute_code", b'{"code":' + b"[" * 100_000), None),
    ("a negative id of 4,300 digits", b'{"jsonrpc":"2.0","id":-' + b"9" * 4300 + b',"method":"ping","params":{"a":' + LONE + b"}}",
     -int("9" * 4300)),
    ("an id that is a lone surrogate", b'{"jsonrpc":"2.0","id":' + LONE + b',"method":"ping"}', None),
    ("an id of 5,001 digits", b'{"jsonrpc":"2.0","id":' + b"9" * 5001 + b',"method":"ping"}', None),
    ("a brace in a text that has no end", b'{"jsonrpc":"2.0","method":"ping","params":{"a":"b}}', None),
    ("half a message", b'{"jsonrpc":"2.0","id":7,"method":"pi', None),
    ("no JSON at all", b"hello", None),
]
NOT_A_REQUEST = [
    ("a batch", b'[{"jsonrpc":"2.0","id":7,"method":"ping"}]', None),
    ("a bare number", b"5", None),
    ("no jsonrpc field", b'{"id":7,"method":"ping"}', 7),
    ("no method", b'{"jsonrpc":"2.0","id":7}', 7),
    ("params that are a list", b'{"jsonrpc":"2.0","id":7,"method":"ping","params":[1]}', 7),
    ("an id of null", b'{"jsonrpc":"2.0","id":null,"method":"ping"}', None),
    ("an id of 1.5", b'{"jsonrpc":"2.0","id":1.5,"method":"ping"}', None),
    ("an id of true", b'{"jsonrpc":"2.0","id":true,"method":"ping"}', None),
    ("an id of null, with a method that MCP does not define", b'{"jsonrpc":"2.0","id":null,"method":"x/custom"}', None),
    ("a method that is null", b'{"jsonrpc":"2.0","method":null}', None),
    ("a method that is a number", b'{"jsonrpc":"2.0","id":7,"method":5}', 7),
    ("an id that is a list", b'{"jsonrpc":"2.0","id":[1],"method":"ping"}', None),
]
raw = RawServer()
for code, cases in ((PARSE_ERROR, UNREADABLE), (INVALID_REQUEST, NOT_A_REQUEST)):
    for name, line, id_ in cases:
        got = raw.replies_to(line)
        check(f"{name}: one error reply, id {id_!r}, and the server goes on",
              len(got) == 1 and got[0].get("id", "") == id_ and got[0].get("error", {}).get("code") == code,
              f"-> {str(got)[:300]}")

# Controls: what must stay as it was.
for name, line in (("an empty line", b""),
                   ("a notification", b'{"jsonrpc":"2.0","method":"notifications/none","params":{}}'),
                   ("a notification that cannot be read",
                    b'{"jsonrpc":"2.0","method":"notifications/none","params":{"a":' + LONE + b"}}"),
                   ("a notification with a number of 5,001 digits",
                    b'{"jsonrpc":"2.0","method":"notifications/none","params":{"a":' + b"1" * 5001 + b"}}"),
                   ("a notification nested 100,000 deep",
                    b'{"jsonrpc":"2.0","method":"notifications/none","params":{"a":' + b"[" * 100_000 + b"]" * 100_000 + b"}}"),
                   ("a notification that is not JSON-RPC 2.0", b'{"method":"notifications/none"}'),
                   ("a ping without an id", b'{"jsonrpc":"2.0","method":"ping"}'),
                   ("an answer that cannot be read and has no id", b'{"jsonrpc":"2.0","result":{"a":' + LONE + b"}}"),
                   ("an answer that cannot be read and has an id of null",
                    b'{"jsonrpc":"2.0","id":null,"result":{"a":' + LONE + b"}}"),
                   ("a notification of the client's own", b'{"jsonrpc":"2.0","method":"x/custom"}'),
                   ("a notification of another protocol",
                    b'{"jsonrpc":"2.0","method":"$/cancelRequest","params":{"id":3}}')):
    got = raw.replies_to(line)
    check(f"{name} gets no reply", got == [], f"-> {got}")
got = raw.replies_to(b'{"jsonrpc":"2.0","id":6,"id":' + b"9" * 30 + b',"method":"ping"}')
check("a readable request keeps its own reply", got == [{"jsonrpc": "2.0", "id": int("9" * 30), "result": {}}], f"-> {got}")

check("the server is still there", raw.proc.poll() is None)
try:
    raw.proc.stdin.close()
except OSError:
    pass  # it is gone already
try:
    ended = raw.proc.wait(30)
except subprocess.TimeoutExpired:
    raw.proc.kill()
    ended = None
check("the server ends with its stdin", ended == 0, f"-> {ended}")

# With a lower limit of Python's own, a number that is not the id does not cost the id.
few = RawServer(PYTHONINTMAXSTRDIGITS="640")
call = tool_call("execute_code", b'{"timeout":' + b"1" * 2000 + b',"code":' + LONE + b"}")
for name, line, id_ in (("a text", call.replace(b'"id":7', b'"id":"a"'), "a"),
                        ("a number", call, 7), ("longer than the limit", call.replace(b'"id":7', b'"id":' + b"9" * 700), None)):
    got = few.replies_to(line)
    check(f"PYTHONINTMAXSTRDIGITS=640, an id that is {name}: one error reply",
          len(got) == 1 and got[0].get("id", "") == id_ and "error" in got[0], f"-> {str(got)[:300]}")
got = few.replies_to(b'{"jsonrpc":"2.0","id":' + b"9" * 700 + b',"method":"ping"}')
check("... and a readable request with such an id gets one reply too", len(got) == 1 and got[0].get("id") == int("9" * 700), f"-> {str(got)[:300]}")
few.proc.kill()

# Nobody reads this server's stderr, so what it logs has to stay short.
unheard = RawServer(stderr=subprocess.PIPE)
bad = b'{"jsonrpc":"2.0","method":"notifications/none","params":{"a":' + LONE + b"}}"


def send_many() -> None:
    try:
        unheard.proc.stdin.write((bad + b"\n") * 5000 + b'{"jsonrpc":"2.0","id":"last","method":"ping"}\n')
        unheard.proc.stdin.flush()
    except OSError:
        pass  # killed below, after the check


threading.Thread(target=send_many, daemon=True).start()  # a write can wait for good
try:
    got = json.loads(unheard.lines.get(timeout=60))
except queue.Empty:
    got = None
check("a request after 5,000 unreadable notifications is answered when stderr is not read",
      got == {"jsonrpc": "2.0", "id": "last", "result": {}}, f"-> {got}")
unheard.proc.kill()
logged = unheard.proc.stderr.read().count(b"dropped a notification")
check("the first of them is logged, the others are not", logged == 1, f"-> {logged}")

check("every tool's result is made encodable",
      server._coded(lambda: {"ok": True, "k\ud800": ["\ud800", 1, None]})()["k\\ud800"] == ["\\ud800", 1, None])
check("two keys that are the same once written out keep their values",
      wire.encodable({"\ud800": 1, "\\ud800": 2, "a": 3}) == {"\\ud800": 1, "\\ud800_": 2, "a": 3})
check("so is a content block", wire.encodable(TextContent(type="text", text="\ud800")).text == "\\ud800")


async def _streams() -> None:
    """What no line of a client can bring about by itself: `_lines` and `_Replies` alone."""
    sent: list[SessionMessage] = []

    async def reply(message: SessionMessage) -> None:
        sent.append(message)

    async def passed(*lines: bytes) -> list[str]:
        sent.clear()
        return [line async for line in wire._lines(io.BytesIO(b"".join(line + b"\n" for line in lines)), reply)]

    lost = b'{"jsonrpc":"2.0",%s"result":{"a":' + LONE + b"}}"
    got = await passed(lost % b'"id":3,')
    check("an unreadable answer to the server's own question ends the wait for it, and is not sent back",
          len(got) == 1 and json.loads(got[0]).get("id") == 3 and "error" in json.loads(got[0]) and not sent, f"-> {got}")
    for name, line in (("no id", lost % b""), ("an id of null", lost % b'"id":null,'), ("an id of 1.5", lost % b'"id":1.5,'),
                       ("an id of null, readable", b'{"jsonrpc":"2.0","id":null,"result":{}}'),
                       ("no id, an error", b'{"jsonrpc":"2.0","error":{"code":1,"message":"x"}}')):
        got = await passed(line)
        check(f"an answer with {name} is dropped, not answered", not got and not sent, f"-> {got} {sent}")

    # What is passed on is what came, and the SDK reads all of it.
    head = b'{"jsonrpc":"2.0",'
    good = [head + rest for rest in (
        b'"id":1,"method":"ping"}', b' "method" : "x/y" ,\t"id":"\\u00e9\xc3\xa9", "params" : {"a":[1.50,{"b":null}]}, "more":1 }\r',
        b'"method":"ping"}', b'"method":"ping","params":null}', b'"id":-' + b"9" * 4300 + b',"method":"ping"}',
        b'"id":"","method":""}', b'"id":3,"result":{}}', b'"id":3,"error":{"code":1,"message":"x","data":[1]}}',
        b'"id":null,"error":{"code":1,"message":"x"}}', b'"id":1,"id":2,"method":"ping"}', b'"id":1,"method":"\xff"}')]
    got = await passed(*good)
    check("a line that can be read is passed on as it came",
          got == [line.decode("utf-8", "replace") + "\n" for line in good] and not sent, f"-> {got} {sent}")
    refused = []
    for line in got:
        try:
            jsonrpc_message_adapter.validate_json(line, by_name=False)
        except ValueError as exc:
            refused.append((line, exc))
    check("... and the SDK reads every one of them", not refused, f"-> {refused}")

    outgoing, to_client = anyio.create_memory_object_stream(9)
    replies = wire._Replies(outgoing)
    await replies.send(SessionMessage(JSONRPCNotification(jsonrpc="2.0", method="notifications/x", params={"a": "\ud800"})))
    await replies.send(SessionMessage(JSONRPCResponse(jsonrpc="2.0", id=4, result={"a": "\ud800"})))
    message = to_client.receive_nowait().message
    check("a reply that cannot be written becomes an error with the same id",
          message.id == 4 and message.error.code == INTERNAL_ERROR, f"-> {message}")
    outgoing.close()
    to_client.close()


anyio.run(_streams)

# The guard of descriptor 0, which the SDK sets only for a stdin that it opens itself.
guard = subprocess.run([sys.executable, "-c", """
import subprocess, sys
from codecalc import wire
child = [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"]
with wire._stdin() as stdin:
    print(subprocess.run(child, stdout=subprocess.PIPE, text=True).stdout.strip(), stdin.readline())
print(subprocess.run(child, stdout=subprocess.PIPE, text=True).stdout.strip())
"""], input=b"message\n", capture_output=True, cwd=REPO_ROOT, timeout=120, env=raw_env())
check("a child of the server reads nothing from its stdin, and the server reads the message",
      guard.stdout.split() == [b"''", b"b'message\\n'", b"''"], f"-> {guard.stdout!r} {guard.stderr[-500:]!r}")

print(f"\n=== {len(FAILS)} FAILURE(S) ===" if FAILS else "\n=== EVERY STDIO REQUEST GETS A REPLY ===")
sys.exit(1 if FAILS else 0)
