"""Test inputs nobody chose: stdin texts for programs that read numbers or lines.

The same call always gives the same inputs, so a result can be repeated.
"""

from __future__ import annotations

import itertools
import random

#: Fixed on purpose: not secret, only repeatable.
_SEED = 20261228

#: The first is past 32 bits, 64 bits and what a double holds: there may be room for one only.
_BOUNDARY = ["9223372036854775809", "2147483647", "2147483648", "-2147483649", "9007199254740993",
             "9223372036854775807", "9223372036854775808", "-9223372036854775809", "-0.0", "1e308", "0.1", "2.675"]
_WHOLE = ["42", "7", "65", "2024", "-17", "12", "88"]
_DECIMAL = ["2.5", "-0.75", "3.5"]
_FORMATS = ["a,b\n1,2\n3,4\n", '{"b": [1, 2.5], "a": null}', "x = 1\ny=two\n"]
#: This one has characters of one, two and four bytes, both cases, a tab and commas.
_TEXT = ["h\u00c9llo  bIG\tb\u00e9 1,234,567 \U0001f600"]
_ODD = ["\n", "abc", "   ", "\n\n1\n", "1,2", "12abc", "1\n\n2", "1 2 3", "0x10", "\u00e9", "1e3", "--1"]


def _reordered(text: str, rng: random.Random) -> list[str]:
    """The lines of `text` backwards, sorted and shuffled. A line end after the
    last line stays there: it ends the text and is no line of its own."""
    end = "\n" if text.endswith("\n") else ""
    lines = text.removesuffix("\n").split("\n")
    if len(lines) < 2:
        return []
    return ["\n".join(some) + end for some in (lines[::-1], sorted(lines), rng.sample(lines, len(lines)))]


def generated(given: list[str], total: int, own: list[str] | None = None) -> list[str]:
    """New inputs that bring the different ones in `given` up to `total`: boundaries, huge ones, lines
    in an unusual order, ordinary numbers, common formats, blank and malformed
    lines, a kind at a time: there may be room for one round of them only."""
    rng = random.Random(_SEED)  # noqa: S311  # nosec B311 -- repeatable test data
    numbers = [str(rng.randint(-10**6, 10**6)) for _ in range(2000)]
    huge = ["\n".join(numbers), "9" * 400, "x" * 10000]
    texts = given if own is None else own
    # the caller's own lines first, then lines as files have them
    order = [new for text in dict.fromkeys([*texts, "3\n1\n2\n", "5\n-2\n5\n0\n", *given]) for new in _reordered(text, rng)]
    more = ("\n".join(str(rng.randint(-1000, 1000)) for _ in range(rng.randint(1, 6)))
            for _ in itertools.count())
    seen, found = set(given), []
    # the core kinds first: a boundary, lines in another order, text that is no
    # number, a huge input and an ordinary number
    kinds = itertools.zip_longest(_BOUNDARY, order, _TEXT, huge, _WHOLE, _FORMATS, _DECIMAL, _ODD)
    for text in itertools.chain((t for row in kinds for t in row if t is not None), more):
        if len(seen) >= total:
            return found
        if text not in seen:
            seen.add(text)
            found.append(text)
    return found
