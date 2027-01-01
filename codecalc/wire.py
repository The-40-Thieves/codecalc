"""What codecalc adds to the MCP SDK's stdio transport: every request gets a reply.

The SDK parses a line of stdin, and what it cannot parse it drops or, from `mcp` 2.4
on, partly answers. A client that gets no reply waits until its own limit. A lone
surrogate (`"\\ud800"`, which Python's own `json.dumps` writes) or a number of 5,001
digits is enough.

So `_lines` looks at each line before the SDK does. A message that the SDK can read
goes on as it came. Any other is dealt with here, where it can still be told whether
it had an id: a request gets an error, a notification gets nothing, and an answer to
a question of ours never gets one back. That makes it the same on every version.

The seam is public: `stdio_server()` takes the stdin to read from. It guards file
descriptor 0 only when it opens stdin itself, so `_stdin` does that here. Stdout and
its guard stay with the SDK.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any, BinaryIO, Literal

import anyio
from mcp.os.win32.utilities import rebind_std_handle_to_fd
from mcp.server import MCPServer
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_REQUEST,
    PARSE_ERROR,
    ErrorData,
    JSONRPCError,
    JSONRPCNotification,
    JSONRPCRequest,
    RequestId,
)
from pydantic import BaseModel, TypeAdapter, ValidationError

_log = logging.getLogger(__name__)

#: What `_log_first` has logged as a warning in this process.
_logged: set[str] = set()


def _log_first(text: str, *args: Any) -> None:
    """Log the first message of each kind as a warning and the rest at debug level: a
    client may start us with a stderr that it never reads."""
    _log.log(logging.DEBUG if text in _logged else logging.WARNING, text, *args)
    _logged.add(text)


def encodable(value: Any) -> Any:
    """`value` with each lone surrogate in its texts written out, as `\\ud800`.

    UTF-8 has no form for one. A key that is then the same as one before it gets a `_`.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if type(value) is dict:
        written: dict = {}
        for key, item in value.items():
            name = encodable(key)
            while name in written:
                name += "_"
            written[name] = encodable(item)
        return written
    if type(value) in (list, tuple):
        return type(value)(encodable(v) for v in value)
    if isinstance(value, BaseModel):  # a content block; only the fields it was given
        return value.model_copy(update={k: encodable(getattr(value, k)) for k in value.model_fields_set})
    return value


# The messages of JSON-RPC as the SDK reads them, but for two things: an id that is there
# has to be usable, and what an object holds is parsed without being built.
class _Object(BaseModel):
    pass


class _Asks(BaseModel):  # a request, or a notification when it has no id
    jsonrpc: Literal["2.0"]
    method: str
    id: RequestId = 0
    params: _Object | None = None


class _Answers(BaseModel):
    jsonrpc: Literal["2.0"]
    id: RequestId
    result: _Object


class _Problem(BaseModel):
    code: int
    message: str


class _Fails(BaseModel):
    jsonrpc: Literal["2.0"]
    id: RequestId | None
    error: _Problem


_MESSAGE = TypeAdapter(_Asks | _Answers | _Fails)

#: A text, or a character that gives an object its structure, or the start of a text
#: that has no end.
_PART = re.compile(r'"[^"\\]*+(?:\\.[^"\\]*+)*+"|[\[\]{},:"]', re.DOTALL)


def _fields(line: str) -> dict[Any, str]:
    """The fields of the object in `line`, each as the text it was sent as; empty when
    `line` is no whole object. Nothing in a field is read, so it can hold what no
    parser takes, at any depth."""
    fields: dict[Any, str] = {}
    key, start, depth = None, 0, 0
    for part in _PART.finditer(line):
        mark = part[0]
        if mark == '"':
            break
        if mark in "[{":
            depth += 1
            if depth == 1:
                if mark == "[" or line[:part.start()].strip():
                    break
                start = part.end()
        elif mark in "]}":
            depth -= 1
        if depth == 1 and mark == ":":
            key, start = _value(line[start:part.start()]), part.end()
        elif depth == 0 or (depth == 1 and mark == ","):
            fields[key], start = line[start:part.start()], part.end()
            if depth == 0:
                return {} if line[start:].strip() else fields
    return {}


def _value(text: str | None) -> int | str | None:
    """The text or whole number that `text` stands for, or None."""
    try:
        value = json.loads(text or "null")
    except (ValueError, RecursionError):  # also a number longer than Python converts
        return None
    return value if type(value) in (int, str) else None


class _Replies:
    """The SDK's outgoing stream. A reply that cannot be written becomes an error reply."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def __aenter__(self) -> _Replies:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> bool | None:
        return await self._inner.__aexit__(*exc)

    async def send(self, item: SessionMessage) -> None:
        message = item.message
        try:
            message.model_dump_json(by_alias=True, exclude_unset=True)  # as the SDK's writer does
        except Exception as exc:
            _log_first("a %s could not be written: %s", type(message).__name__, type(exc).__name__)
            if isinstance(message, JSONRPCNotification):
                return
            if isinstance(message, JSONRPCRequest):
                raise  # to the tool that asks: nobody would answer it
            item = _error(message.id, ErrorData(code=INTERNAL_ERROR, message="the reply could not be written as JSON"))
        await self._inner.send(item)


def _error(id_: int | str | None, error: ErrorData) -> SessionMessage:
    return SessionMessage(JSONRPCError(jsonrpc="2.0", id=id_, error=error))


async def _lines(stdin: BinaryIO, reply: Callable[[SessionMessage], Awaitable[None]]) -> AsyncIterator[str]:
    """The lines of stdin, for the SDK to read, without those that are dealt with here."""
    async for sent in anyio.wrap_file(stdin):
        line = sent.decode("utf-8", "replace")
        try:
            _MESSAGE.validate_json(line)
        except ValidationError as exc:
            problem = exc.errors(include_url=False, include_input=False)[0]
        else:
            yield line
            continue
        if not line.strip():
            continue
        if problem["type"] == "json_invalid":
            error = ErrorData(code=PARSE_ERROR, message=(
                f"Parse error: {problem['ctx']['error']}. Nothing was run. A message cannot hold a lone "
                "surrogate (such as \\ud800), a number of more than 4300 digits, or very deep nesting."))
        else:
            error = ErrorData(code=INVALID_REQUEST, message=(
                "Invalid request: this is not a JSON-RPC 2.0 message. Nothing was run. It must be one object "
                '(not a batch) with "jsonrpc": "2.0", a "method", and an "id" that is a text or a whole number.'))
        fields = _fields(line)
        id_ = _value(fields.get("id"))
        if encodable(id_) != id_:
            id_ = None  # no reply could carry it
        if isinstance(_value(fields.get("method")), str):
            if "id" not in fields:
                _log_first("dropped a notification: %s", error.message)
                continue
        elif "result" in fields or "error" in fields:
            # The client's answer to a question of ours. The error is for the tool
            # that waits, not for the client.
            if id_ is not None:
                yield _error(id_, error).message.model_dump_json(by_alias=True, exclude_unset=True)
            else:
                _log_first("dropped an answer without a usable id: %s", error.message)
            continue
        # As in the SDK: go on reading when nobody takes replies any more.
        with contextlib.suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
            await reply(_error(id_, error))


@contextlib.contextmanager
def _stdin() -> Iterator[BinaryIO]:
    """Stdin, out of the reach of what the server starts.

    As `stdio_server` does for a stdin that it opens: descriptor 0 is the null device
    meanwhile, so a child process that inherits it reads no message. Where that cannot
    be done, stdin is read as it is.
    """
    try:
        private = os.dup(0) if sys.stdin.buffer.fileno() == 0 else 0
    except (OSError, ValueError):
        private = 0
    if private <= 2:  # not descriptor 0, or another standard one was closed
        if private:
            os.close(private)
        yield sys.stdin.buffer
        return
    try:
        null = os.open(os.devnull, os.O_RDONLY)
        try:
            _point_stdin_at(null)
        finally:
            os.close(null)
        # Not closed: a thread can still wait on it when the server has ended.
        yield os.fdopen(private, "rb", closefd=False)
    finally:
        _point_stdin_at(private)


def _point_stdin_at(fd: int) -> None:
    os.dup2(fd, 0)
    with contextlib.suppress(OSError):
        rebind_std_handle_to_fd(0)  # Windows keeps a second record; nothing elsewhere


class Server(MCPServer):
    async def run_stdio_async(self) -> None:
        async def reply(message: SessionMessage) -> None:
            await replies.send(message)

        with _stdin() as stdin:
            async with stdio_server(stdin=_lines(stdin, reply)) as (incoming, outgoing):
                replies = _Replies(outgoing)  # no line is read before this
                server = self._lowlevel_server
                await server.run(incoming, replies, server.create_initialization_options())
