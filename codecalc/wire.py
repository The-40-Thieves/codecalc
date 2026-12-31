"""What codecalc adds to the MCP SDK's stdio transport: every request gets a reply.

The SDK reads a line of stdin, and when it cannot parse it, passes the exception
on to a dispatcher that logs it at debug level and drops it. With `mcp` 2.3 the
client never hears about that request and waits until its own limit; the HTTP
transport does answer. A lone surrogate (`"\\ud800"`, which Python's own
`json.dumps` writes) or a number of 5,001 digits is enough.

`mcp` 2.4 answers most of these itself. It stays silent on a line that is no JSON,
a batch, or a message without a method, and it leaves out the id when a number is
too long, so its client goes on waiting. Those are still answered here, and what
the SDK answered is not answered twice: tests/test_stdio_replies.py passes on both
and fails when a later SDK changes this.

The seam is public: `stdio_server()` yields the two streams, and the exceptions
come through the first one. So this wraps both and leaves reading, writing and the
guarding of the file descriptors to the SDK.
"""

from __future__ import annotations

import json
import logging
from importlib.metadata import version
from typing import Any

import anyio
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
    methods,
)
from pydantic import BaseModel, ValidationError

_log = logging.getLogger(__name__)

#: From 2.4 on, the SDK answers an unreadable request itself.
SDK_ANSWERS = tuple(int(n) for n in version("mcp").split(".")[:2]) >= (2, 4)

#: The longest whole number the SDK's own parser takes, which is Python's default too.
_MAX_DIGITS = 4300


#: What `_log_first` has logged as a warning in this process.
_logged: set[str] = set()


def _log_first(text: str, *args: Any) -> None:
    """Log the first message of each kind as a warning and the rest at debug level: a
    client may start us with a stderr that it never reads."""
    _log.log(logging.DEBUG if text in _logged else logging.WARNING, text, *args)
    _logged.add(text)


def encodable(value: Any) -> Any:
    """`value` with each lone surrogate in its texts written out, as `\\ud800`.

    UTF-8 has no form for one. Two keys that are the same once written out become one.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if type(value) is dict:
        return {encodable(k): encodable(v) for k, v in value.items()}
    if type(value) in (list, tuple):
        return type(value)(encodable(v) for v in value)
    if isinstance(value, BaseModel):  # a content block; only the fields it was given
        return value.model_copy(update={k: encodable(getattr(value, k)) for k in value.model_fields_set})
    return value


def _usable_id(message: dict) -> int | str | None:
    """The message's id, or None when a reply could not carry it."""
    id_ = message.get("id")
    if type(id_) is int or (isinstance(id_, str) and encodable(id_) == id_):
        return id_
    return None


def _unread(exc: Exception) -> tuple[dict, ErrorData, bool] | None:
    """What can still be told of a line the SDK could not read, the error to answer it
    with, and whether an SDK that answers did so. None for an empty line, which asks nothing."""
    message: Any = None
    answered = False
    long_numbers: list[None] = []
    code, text = PARSE_ERROR, "Parse error: this line could not be read as JSON"
    problems = exc.errors(include_url=False) if isinstance(exc, ValidationError) else []
    if problems and problems[0]["type"] == "json_invalid":
        line = problems[0]["input"]
        if not line.strip():
            return None
        text = (f"Parse error: {problems[0]['ctx']['error']}. Nothing was run. A message cannot hold a lone "
                f"surrogate (such as \\ud800), a number of more than {_MAX_DIGITS} digits, or very deep nesting.")
        try:  # Python's parser takes the first two, which is enough to find the id
            message = json.loads(
                line, parse_int=lambda n: int(n) if len(n) <= _MAX_DIGITS else long_numbers.append(None))
        except RecursionError:
            answered = True
        except ValueError:
            pass
    elif problems:
        code = INVALID_REQUEST
        text = ("Invalid request: this is not a JSON-RPC 2.0 message. Nothing was run. It must be one object "
                '(not a batch) with "jsonrpc": "2.0", a "method", and an "id" that is a text or a whole number.')
        # A field that a message lacks is reported with the whole message.
        message = next((p["input"] for p in problems if p["type"] == "missing" and len(p["loc"]) == 2), None)
        # No such field: the SDK looked at the id by itself, and answered.
        answered = message is None and problems[0]["type"] != "model_type"
    if isinstance(message, dict):
        # With a long number the SDK's answer has no id. One that has it is still due.
        answered = "id" in message and "method" in message and not (long_numbers and _usable_id(message) is not None)
    else:
        message = {}
    return message, ErrorData(code=code, message=text), answered


class _Wrapped:
    """A stream of the SDK's, passed through but for what a subclass changes."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:  # aclose, and last_context on the way in
        return getattr(self._inner, name)

    async def __aenter__(self):
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> bool | None:
        return await self._inner.__aexit__(*exc)


class _Replies(_Wrapped):
    """The outgoing stream. A reply that cannot be written becomes an error reply."""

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


class _Requests(_Wrapped):
    """The incoming stream, without the messages that this class answers itself."""

    def __init__(self, inner: Any, replies: _Replies) -> None:
        super().__init__(inner)
        self._replies = replies

    def __aiter__(self) -> _Requests:
        return self

    async def __anext__(self) -> SessionMessage:
        try:
            return await self.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def receive(self) -> SessionMessage:
        while True:
            item = await self._inner.receive()
            if not isinstance(item, Exception):
                message = item.message
                # `mcp` 2.3 takes a request whose id is null, a fraction or a list for a
                # notification, and the id is gone. Only the method can still tell the two
                # apart, so a method that MCP does not define is left alone. 2.4 checks the id.
                if (SDK_ANSWERS or not isinstance(message, JSONRPCNotification)
                        or message.method not in methods.SPEC_CLIENT_METHODS):
                    return item
                await self._replies.send(_error(None, ErrorData(
                    code=INVALID_REQUEST, message='Invalid request: "id" must be a text or a whole number. '
                                                  "Nothing was run.")))
                continue
            unread = _unread(item)
            if unread is None:
                continue
            message, error, answered = unread
            if SDK_ANSWERS and answered:
                continue
            id_ = _usable_id(message)
            if "method" not in message and ("result" in message or "error" in message) and id_ is not None:
                # The client's answer to a question of ours. Its id is ours too, so an
                # error goes to the tool that waits, not to the client.
                return _error(id_, error)
            if "method" in message and "id" not in message:
                _log_first("dropped a notification: %s", error.message)
                continue
            await self._replies.send(_error(id_, error))


def _error(id_: int | str | None, error: ErrorData) -> SessionMessage:
    return SessionMessage(JSONRPCError(jsonrpc="2.0", id=id_, error=error))


class Server(MCPServer):
    async def run_stdio_async(self) -> None:
        async with stdio_server() as (incoming, outgoing):
            replies = _Replies(outgoing)
            server = self._lowlevel_server
            await server.run(_Requests(incoming, replies), replies, server.create_initialization_options())
