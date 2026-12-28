"""The typed value format (codecalc/values.py): what encode writes, what decode
refuses, and when two encoded values count as the same.

Small programs in Python, Node, Go, Rust and Elixir write this format and only
Python reads it, so the exact text is pinned here, byte for byte, and decode is
driven with the malformed text an untrusted program could print.
"""

from __future__ import annotations

import enum
import json
import math
import pathlib
import random
import struct
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc.values import ERROR_KINDS, MAX_DEPTH, ErrorValue, FloatRule, UnholdableError, decode, encode, same

FAILS = []
COUNT = [0]


# Names below hold characters a Windows code page cannot print.
sys.stdout.reconfigure(errors="backslashreplace")


def check(name, cond, detail=""):
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def raised(fn, *args):
    """The exception `fn` raises, or None."""
    try:
        fn(*args)
    except Exception as exc:  # the TYPE is what is under test
        return exc
    return None


def refuses(name, text, kind=ValueError):
    exc = raised(decode, text)
    check(f"decode refuses {name}", type(exc) is kind, f"-> {exc!r}"[:120])


EXACT = FloatRule()
NAN = float("nan")
INF = float("inf")

# ---------------------------------------------------------------- the brief's checks

for v in (
    None, True, 0, -1, 2**80, 1.5, -0.0, INF, "é\x00\u2028", b"\x00\xff", [1, "1", [None]], {"b": 1, "a": 2.0},
):  # fmt: skip
    check(f"round trip {v!r}", encode(decode(encode(v))) == encode(v))
check("1 and '1' differ", not same(encode(1), encode("1"), FloatRule()))
check("1 and 1.0 differ", not same(encode(1), encode(1.0), FloatRule()))
check("True and 1 differ", not same(encode(True), encode(1), FloatRule()))
check("-0.0 and 0.0 differ", not same(encode(-0.0), encode(0.0), FloatRule()))
check("NaN equals NaN", same(encode(NAN), encode(NAN), FloatRule()))
check("one step apart: exact says no", not same(encode(0.3), encode(0.1 + 0.2), FloatRule()))
check("one step apart: ulps=1 says yes, inside a list", same(encode([0.3]), encode([0.1 + 0.2]), FloatRule(1)))
check("map order does not matter", encode({"a": 1, "b": 2}) == encode({"b": 2, "a": 1}))

# ---------------------------------------------------------------- the exact text

for value, text in (
    (None, '["n"]'),
    (True, '["b",true]'),
    (False, '["b",false]'),
    (123, '["i","123"]'),
    (-7, '["i","-7"]'),
    (1.5, '["f","3ff8000000000000"]'),
    (-0.0, '["f","8000000000000000"]'),
    (NAN, '["f","7ff8000000000000"]'),
    (struct.unpack(">d", bytes.fromhex("fff8000000000001"))[0], '["f","7ff8000000000000"]'),
    ("é", '["s","\\u00e9"]'),
    ('"\\/<&\x7f', '["s","\\"\\\\/<&\\u007f"]'),
    ("\b\t\n\f\r\x00\x1b", '["s","\\b\\t\\n\\f\\r\\u0000\\u001b"]'),
    ("\U0001f600", '["s","\\ud83d\\ude00"]'),
    (b"\x00\xff", '["y","00ff"]'),
    (b"", '["y",""]'),
    ([], '["l",[]]'),
    ([1, [None]], '["l",[["i","1"],["l",[["n"]]]]]'),
    ({}, '["m",[]]'),
    # Encoded text sorts "10" before "2", and an integer key before a text key.
    ({"a": None, 2: None, 10: None}, '["m",[[["i","10"],["n"]],[["i","2"],["n"]],[["s","a"],["n"]]]]'),
    (ErrorValue("zero_division"), '["e","zero_division"]'),
):
    got = encode(value)
    check(f"encode {value!r}", got == text, got)
    back = decode(text)
    check(f"decode {text}", type(back) is type(value) and encode(back) == text, repr(back))

check("decode gives plain Python values", decode(encode({"a": [1, 2.5, b"x", True]})) == {"a": [1, 2.5, b"x", True]})
check("decode gives an ErrorValue", decode('["e","overflow"]') == ErrorValue("overflow"))
check(
    "the error kinds", ERROR_KINDS == ("value", "type", "range", "zero_division", "overflow", "other"), str(ERROR_KINDS)
)

# ---------------------------------------------------------------- encode refuses

cycle: list = []
cycle.append(cycle)
two_nans = {float("nan"): 1, float("nan"): 2}
check("(setup) a Python dict can hold two NaN keys", len(two_nans) == 2)
for name, value, kind in (
    ("a set", {1}, TypeError),
    ("a tuple", (1,), TypeError),
    ("a complex number", 1j, TypeError),
    ("an object inside a list", [object()], TypeError),
    ("a lone surrogate", "a\ud800", ValueError),
    ("a surrogate pair held as two characters", "\ud83d\ude00", ValueError),
    ("two NaN keys", two_nans, ValueError),
    ("a list that contains itself", cycle, ValueError),
):
    exc = raised(encode, value)
    check(f"encode refuses {name}", type(exc) is kind, repr(exc)[:120])
KindEnum = enum.Enum("KindEnum", {"VALUE": "value"}, type=str)
check("a str-enum error kind is refused", type(raised(ErrorValue, KindEnum.VALUE)) is ValueError)
check("an unhashable error kind is refused", type(raised(ErrorValue, ["value"])) is ValueError)
check("an unknown error kind is refused", type(raised(ErrorValue, "nope")) is ValueError)

# ---------------------------------------------------------------- decode refuses

for name, text in (
    ("empty text", ""),
    ("text that is not JSON", "hello"),
    ("a cut-off value", '["i","12'),
    ("two values", '["n"]["n"]'),
    ("a trailing newline", '["n"]\n'),
    ("a leading space", ' ["n"]'),
    ("a space after a comma", '["i", "1"]'),
    ("a bare number", "1"),
    ("a bare NaN", "NaN"),
    ("an object", '{"i":"1"}'),
    ("an empty array", "[]"),
    ("an unknown tag", '["x","1"]'),
    ("an uppercase tag", '["I","1"]'),
    ("a tag that is not text", '[["i"],"1"]'),
    ("null with a value", '["n",null]'),
    ("a tag with no value", '["i"]'),
    ("a tag with two values", '["i","1","2"]'),
    ("a bool written as 1", '["b",1]'),
    ("a bool written as text", '["b","true"]'),
    ("an integer written as a number", '["i",1]'),
    ("007", '["i","007"]'),
    ("-0", '["i","-0"]'),
    ("+1", '["i","+1"]'),
    ("an empty integer", '["i",""]'),
    ("1_000", '["i","1_000"]'),
    ("an integer with a space", '["i"," 1"]'),
    ("an integer with a fraction", '["i","1.0"]'),
    ("an integer in other digits", '["i","\\u0661"]'),
    ("a raw number past Python's digit limit", '["i",' + "9" * 5000 + "]"),
    ("uppercase float hex", '["f","3FF8000000000000"]'),
    ("short float hex", '["f","3ff8"]'),
    ("long float hex", '["f","3ff800000000000000"]'),
    ("float hex with a space", '["f","3ff80000 00000000"]'),
    ("float hex that is not hex", '["f","3ff800000000000g"]'),
    ("float hex with a minus sign", '["f","-3ff800000000000"]'),
    ("float hex with a prefix", '["f","0x3ff80000000000"]'),
    ("a float written as a number", '["f",1.5]'),
    ("a negative NaN", '["f","fff8000000000000"]'),
    ("a NaN with a payload", '["f","7ff8000000000001"]'),
    ("a signalling NaN", '["f","7ff0000000000001"]'),
    ("raw non-ASCII text", '["s","é"]'),
    ("an uppercase escape", '["s","\\u00E9"]'),
    ("a needless escape", '["s","\\u0041"]'),
    ("an escaped slash", '["s","\\/"]'),
    ("the long form of a newline", '["s","\\u000a"]'),
    ("a raw control character", '["s","\n"]'),
    ("text that is not a string", '["s",1]'),
    ("a lone high surrogate", '["s","\\ud800"]'),
    ("a lone low surrogate", '["s","\\udc80"]'),
    ("surrogates in the wrong order", '["s","\\ude00\\ud83d"]'),
    ("uppercase bytes", '["y","00FF"]'),
    ("half a byte", '["y","0"]'),
    ("bytes with a space", '["y","00 ff"]'),
    ("a list that is not an array", '["l","1"]'),
    ("a list of bare values", '["l",[1]]'),
    ("a map that is not an array", '["m",{}]'),
    ("a map entry that is not a pair", '["m",[[["i","1"]]]]'),
    ("a map entry of three", '["m",[[["i","1"],["n"],["n"]]]]'),
    ("unsorted map keys", '["m",[[["s","b"],["n"]],[["s","a"],["n"]]]]'),
    ("duplicate map keys", '["m",[[["s","a"],["n"]],[["s","a"],["n"]]]]'),
    ("duplicate NaN keys", '["m",[[["f","7ff8000000000000"],["n"]],[["f","7ff8000000000000"],["n"]]]]'),
    ("a list as a map key", '["m",[[["l",[]],["n"]]]]'),
    ("a map as a map key", '["m",[[["m",[]],["n"]]]]'),
    ("an unknown error kind", '["e","boom"]'),
    ("an error kind that is not text", '["e",["value"]]'),
):
    refuses(name, text)
refuses("bytes instead of text", b'["n"]')

# Random damage to real encoded text: a ValueError, or text that is itself canonical.
rng = random.Random(7)  # noqa: S311 - a seeded test generator, not a secret
sample = encode({"k\n": [1, -20, 1.5, NAN, "é\U0001f600"], b"\x0f": {True: None}, 3: ErrorValue("type")})
ALPHABET = '[]{},:"\\-+_ .0123456789abcdefABCDEFilmnsuxy\u00e9'
bad = []
for _ in range(20_000):
    chars = list(sample)
    for _ in range(rng.randint(1, 3)):
        at = rng.randrange(len(chars))
        chars[at : at + rng.randint(0, 2)] = rng.choices(ALPHABET, k=rng.randint(0, 2))
    text = "".join(chars)
    exc = raised(decode, text)
    if type(exc) not in (ValueError, UnholdableError) and (exc is not None or encode(decode(text)) != text):
        bad.append((text, exc))
check("20,000 damaged texts: refused with ValueError or canonical", not bad, repr(bad[:1])[:300])

nested = '["l",[]]'
for _ in range(MAX_DEPTH - 1):
    nested = '["l",[' + nested + "]]"
check("nesting at the limit is accepted", raised(decode, nested) is None and encode(decode(nested)) == nested)
refuses("nesting one past the limit", '["l",[' + nested + "]]", UnholdableError)

# Well-formed text for a value Python cannot hold is told apart from malformed text.
check("UnholdableError is a ValueError", issubclass(UnholdableError, ValueError))
for name, text in (
    ("nesting past the JSON parser", "[" * 200_000),
    ("balanced nesting past the JSON parser", '["l",[' * 50_000 + "]]" * 50_000),
    ("an integer past Python's digit limit", '["i","-' + "9" * 5000 + '"]'),
    ("1 and true as keys", '["m",[[["b",true],["n"]],[["i","1"],["n"]]]]'),
    ("0.0 and -0.0 as keys", '["m",[[["f","0000000000000000"],["n"]],[["f","8000000000000000"],["n"]]]]'),
):
    refuses(name, text, UnholdableError)
refuses("too many digits after a leading zero", '["i","0' + "9" * 5000 + '"]')
check("encode has the same limit", type(raised(encode, [decode(nested)])) is ValueError)

# ---------------------------------------------------------------- same: floats

MAX_FLOAT = sys.float_info.max
TINY = math.ulp(0.0)


def close(a, b, ulps):
    forward = same(encode(a), encode(b), FloatRule(ulps))
    if forward != same(encode(b), encode(a), FloatRule(ulps)):
        raise AssertionError(f"same is not symmetric for {a!r}, {b!r}")
    return forward


two_up = math.nextafter(math.nextafter(1.0, 2), 2)
check("two steps apart: ulps=1 says no", not close(1.0, two_up, 1))
check("two steps apart: ulps=2 says yes", close(1.0, two_up, 2))
check("negative floats count steps too", close(-1.0, -two_up, 2) and not close(-1.0, -two_up, 1))
check("-0.0 and 0.0 are one step apart", close(-0.0, 0.0, 1))
check("steps are counted across zero", close(-TINY, TINY, 3) and not close(-TINY, TINY, 2))
check("1.0 and -1.0 are far apart", not close(1.0, -1.0, 1000))
check("infinity equals itself", close(INF, INF, 0) and close(-INF, -INF, 0))
check("infinity is not one step from the largest float", not close(MAX_FLOAT, INF, 1))
check("NaN equals only NaN, at any ulps", not close(NAN, INF, 2**64) and not close(NAN, 1.0, 2**64))
check("ulps never makes an integer match a float", not close(1, 1.0, 2**64))
check("ulps never makes different integers match", not close(1, 2, 2**64))

# ---------------------------------------------------------------- same: containers

check("ulps reaches map values", close({"a": [0.3]}, {"a": [0.1 + 0.2]}, 1))
check("ulps does not reach map keys", not close({0.3: 1}, {0.1 + 0.2: 1}, 1))
check("lists of different lengths differ", not close([1], [1, 1], 0))
check("list order matters", not close([1, 2], [2, 1], 0))
check("maps with an extra key differ", not close({"a": 1}, {"a": 1, "b": 1}, 0))
check("maps with a different value differ", not close({"a": 1}, {"a": 2}, 0))
check("null and an empty list differ", not close(None, [], 0))
check("text and bytes differ", not close("00", b"\x00", 0))
check("the same error kind is the same", close(ErrorValue("range"), ErrorValue("range"), 0))
check("different error kinds differ", not close(ErrorValue("range"), ErrorValue("value"), 0))
check("same refuses malformed text on the left", type(raised(same, '["i","007"]', encode(7), EXACT)) is ValueError)
check("same refuses malformed text on the right", type(raised(same, encode(7), '["i","007"]', EXACT)) is ValueError)
for bad in (-1, 1.5, True, None):
    check(f"FloatRule refuses {bad!r}", type(raised(FloatRule, bad)) is ValueError)

# ---------------------------------------------------------------- the text rule, for the other writers


def write_text(s):
    """The escaping rule as another language would spell it out, unit by unit."""
    short = {8: "\\b", 9: "\\t", 10: "\\n", 12: "\\f", 13: "\\r", 34: '\\"', 92: "\\\\"}
    units = struct.unpack(f">{len(s.encode('utf-16-be')) // 2}H", s.encode("utf-16-be"))
    return '["s","' + "".join(short.get(u) or (chr(u) if 32 <= u < 127 else f"\\u{u:04x}") for u in units) + '"]'


every = "".join(map(chr, [*range(0xD800), *range(0xE000, 0x10000), 0x10000, 0x1F600, 0x10FFFF]))
check("the written-out text rule matches encode for every BMP character", write_text(every) == encode(every))
check("encoded text is ASCII on one line", encode(every).isascii() and encode(every).isprintable())
check("encoded text is JSON", json.loads(encode(every)) == ["s", every])

print(
    f"\n=== {len(FAILS)} FAILURES in {COUNT[0]} checks ==="
    if FAILS
    else f"\n=== ALL {COUNT[0]} CHECKS PASS: typed values ==="
)
sys.exit(1 if FAILS else 0)
