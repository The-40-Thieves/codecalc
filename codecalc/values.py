"""A text format for values that keeps their type, so results from different
languages can be compared.

Small generated programs WRITE this format and only this module reads it. Each
value is one line of ASCII JSON with no spaces:

    null      ["n"]
    bool      ["b",true]
    integer   ["i","123"]                 decimal, no leading zeros, no "-0"
    float     ["f","3ff8000000000000"]    the 64 bits, big-endian lowercase hex
    text      ["s","\\u00e9"]
    bytes     ["y","00ff"]                lowercase hex
    list      ["l",[value,...]]
    map       ["m",[[key,value],...]]
    error     ["e","zero_division"]       one of ERROR_KINDS

Rules a writer has to follow, because every value has exactly ONE spelling:

* Text: printable ASCII stands for itself, except `\\"` and `\\\\`. Then `\\b`,
  `\\t`, `\\n`, `\\f` and `\\r`. Everything else, DEL included, is `\\uXXXX` in
  lowercase hex, one per UTF-16 unit, so an emoji is two. `/`, `<`, `>` and `&`
  are not escaped.
* Text is made of whole Unicode characters. A lone surrogate is refused, by
  encode and by decode: Go, Rust and Elixir cannot hold one, so there is nothing
  it could be compared with. A writer must not replace it with U+FFFD, which
  would turn broken text into text that can match.
* NaN is always 7ff8000000000000.
* Map entries are sorted by the encoded key, as plain bytes. No key repeats.
  A key is never a list or a map.
* A map cannot hold two keys that Python treats as equal: 1 and 1.0, 1 and true,
  0.0 and -0.0. Such a map has no encoding, even where the other language keeps
  both keys, and decode refuses it.
* Values nest at most MAX_DEPTH deep.
"""

from __future__ import annotations

import json
import math
import re
import struct
from dataclasses import dataclass

ERROR_KINDS = ("value", "type", "range", "zero_division", "overflow", "other")

#: How many values may sit inside each other, the outermost included. Far below
#: Python's recursion limit, so hostile nesting is a ValueError, not a crash.
MAX_DEPTH = 100

_NAN_HEX = "7ff8000000000000"
_INF_BITS = 0x7FF0000000000000
_SIGN_BIT = 1 << 63


class UnholdableError(ValueError):
    """Well-formed text for a value this module cannot hold: nested past
    MAX_DEPTH, an integer past Python's digit limit, or a map whose keys Python
    would merge. The program that wrote it did nothing wrong."""


@dataclass(frozen=True)
class ErrorValue:
    """A call that ended in an error. `kind` is one of ERROR_KINDS."""

    kind: str

    def __post_init__(self) -> None:
        # Exactly str: a str-enum equals its text but prints as "Kind.VALUE".
        if type(self.kind) is not str or self.kind not in ERROR_KINDS:
            raise ValueError(f"unknown error kind: {self.kind!r:.80}")


@dataclass(frozen=True)
class FloatRule:
    """How far apart two floats may be, in representable steps, and still match."""

    ulps: int = 0

    def __post_init__(self) -> None:
        if type(self.ulps) is not int or self.ulps < 0:
            raise ValueError(f"ulps must be a whole number, 0 or more, not {self.ulps!r:.80}")


def encode(value) -> str:
    """The one encoded spelling of `value`.

    TypeError for a type the format does not have (a tuple, a set). ValueError
    for a value it cannot hold: a lone surrogate, an integer past Python's own
    digit limit, two NaN keys in one map, or nesting past MAX_DEPTH.
    """
    return _encode(value, 1)


def _encode(value, depth: int) -> str:
    if depth > MAX_DEPTH:
        raise ValueError(f"value is nested more than {MAX_DEPTH} deep")
    if value is None:
        return '["n"]'
    if isinstance(value, bool):  # before int: True is an int
        return '["b",true]' if value else '["b",false]'
    if isinstance(value, int):
        return f'["i","{int(value)}"]'
    if isinstance(value, float):
        return f'["f","{_NAN_HEX if math.isnan(value) else struct.pack(">d", value).hex()}"]'
    if isinstance(value, str):
        if any("\ud800" <= ch <= "\udfff" for ch in value):
            raise ValueError("text contains a lone surrogate")
        return f'["s",{json.dumps(value)}]'
    if isinstance(value, bytes):
        return f'["y","{value.hex()}"]'
    if isinstance(value, list):
        return f'["l",[{",".join(_encode(item, depth + 1) for item in value)}]]'
    if isinstance(value, dict):
        entries = {_encode(key, depth + 1): _encode(item, depth + 1) for key, item in value.items()}
        if len(entries) != len(value):  # Python lets a dict hold NaN twice
            raise ValueError("map has the same key twice")
        return f'["m",[{",".join(f"[{key},{entries[key]}]" for key in sorted(entries))}]]'
    if isinstance(value, ErrorValue):
        return f'["e","{value.kind}"]'
    raise TypeError(f"cannot encode a value of type {type(value).__name__}")


def decode(text: str) -> object:
    """The value `text` encodes. ValueError for anything `encode` would not write,
    and its subclass UnholdableError when the text itself is well formed.

    The text comes from untrusted programs. After the shape is checked the value
    is encoded again and must give back the same text. That one comparison is
    what refuses spaces, uppercase hex, "007", "-0", needless escapes, a NaN with
    a payload, unsorted or repeated keys, and keys that a dict would merge.
    """
    if not isinstance(text, str):
        raise ValueError("encoded value must be text")
    value = _build(_parse(text), 1)
    if encode(value) != text:
        raise ValueError("not in the one accepted spelling")
    return value


def _parse(text: str):
    try:
        return json.loads(text)
    except RecursionError:
        raise UnholdableError(f"value is nested more than {MAX_DEPTH} deep") from None
    except ValueError as exc:
        raise ValueError(f"not valid JSON: {exc}") from None


def _build(node, depth: int):
    if depth > MAX_DEPTH:
        raise UnholdableError(f"value is nested more than {MAX_DEPTH} deep")
    if node == ["n"]:
        return None
    if not isinstance(node, list) or len(node) != 2 or not isinstance(node[0], str):
        raise ValueError("expected a [tag, value] pair")
    tag, body = node
    if tag == "b" and isinstance(body, bool):
        return body
    if tag == "l" and isinstance(body, list):
        return [_build(item, depth + 1) for item in body]
    if tag == "m" and isinstance(body, list):
        return _build_map(body, depth)
    if isinstance(body, str):
        if tag == "s":
            return body
        if tag == "i":
            return _build_int(body)
        if tag == "y":
            return bytes.fromhex(body)
        if tag == "f" and len(raw := bytes.fromhex(body)) == 8:
            return struct.unpack(">d", raw)[0]
        if tag == "e":
            return ErrorValue(body)
    raise ValueError(f"unknown tag or wrong value for tag {tag!r:.80}")


def _build_int(digits: str) -> int:
    try:
        return int(digits)
    except ValueError:
        if re.fullmatch(r"-?[1-9][0-9]*", digits):
            raise UnholdableError(f"integer has too many digits: {len(digits)}") from None
        raise


def _build_map(entries: list, depth: int) -> dict:
    result = {}
    for position, entry in enumerate(entries):
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("a map entry must be a [key, value] pair")
        key = _build(entry[0], depth + 1)
        if isinstance(key, (list, dict)):
            raise ValueError("a map key cannot be a list or a map")
        if key in result and not any(earlier[0] == entry[0] for earlier in entries[:position]):
            raise UnholdableError("map has two keys that Python treats as equal")
        result[key] = _build(entry[1], depth + 1)
    return result


def same(a: str, b: str, rule: FloatRule) -> bool:
    """Whether two encoded values match: same types, same values, and floats
    within `rule`. Map keys are always compared exactly. ValueError if either
    text is malformed.
    """
    decode(a)
    decode(b)
    # Compared as tagged nodes, not as Python values, where 1 == 1.0 == True.
    return _same(json.loads(a), json.loads(b), rule.ulps)


def _same(a: list, b: list, ulps: int) -> bool:
    if a == b:
        return True
    if a[0] != b[0]:
        return False
    if a[0] == "f":
        return _floats_match(int(a[1], 16), int(b[1], 16), ulps)
    if a[0] == "l":
        return len(a[1]) == len(b[1]) and all(_same(x, y, ulps) for x, y in zip(a[1], b[1], strict=True))
    if a[0] == "m":
        return len(a[1]) == len(b[1]) and all(
            x[0] == y[0] and _same(x[1], y[1], ulps) for x, y in zip(a[1], b[1], strict=True)
        )
    return False


def _floats_match(a: int, b: int, ulps: int) -> bool:
    """Two unequal bit patterns. NaN and the infinities match only themselves:
    a result that overflowed is not "one step" from the largest float."""
    if a & _INF_BITS == _INF_BITS or b & _INF_BITS == _INF_BITS:
        return False
    return abs(_position(a) - _position(b)) <= ulps


def _position(bits: int) -> int:
    """Where a float stands among all floats in order. -0.0 is one before 0.0."""
    return bits if bits < _SIGN_BIT else _SIGN_BIT - 1 - bits
