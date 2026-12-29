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
#: Text as files end it: with a line end after the last line.
_ENDED = ["2\n3\n1\n"]
_WHOLE = ["42", "7", "65", "2024", "-17", "12", "88"]
_DECIMAL = ["2.5", "-0.75", "3.5"]
_FORMATS = ["a,b\n1,2\n3,4\n", '{"b": [1, 2.5], "a": null}', "x = 1\ny=two\n"]
#: This one has characters of one, two and four bytes, both cases, a tab and commas.
_TEXT = ["h\u00c9llo  bIG\tb\u00e9 1,234,567 \U0001f600"]
_ODD = ["\n", "abc", "   ", "\n\n1\n", "1,2", "12abc", "1\n\n2", "1 2 3", "0x10", "\u00e9", "1e3", "--1"]


def generated(given: list[str], total: int) -> list[str]:
    """New inputs that bring `given` up to `total`: boundaries, huge ones, lines
    in an unusual order, ordinary numbers, common formats, blank and malformed
    lines, a kind at a time: there may be room for one round of them only."""
    rng = random.Random(_SEED)  # noqa: S311  # nosec B311 -- repeatable test data
    numbers = [str(rng.randint(-10**6, 10**6)) for _ in range(2000)]
    huge = ["\n".join(numbers), "9" * 400, "x" * 10000]
    order = []
    for text in [*given, "3\n1\n2", "5\n-2\n5\n0"]:
        lines = text.split("\n")
        if len(lines) > 1:
            shuffled = rng.sample(lines, len(lines))
            order += ["\n".join(lines[::-1]), "\n".join(sorted(lines)), "\n".join(shuffled)]
    more = ("\n".join(str(rng.randint(-1000, 1000)) for _ in range(rng.randint(1, 6)))
            for _ in itertools.count())
    seen, found = set(given), []
    kinds = itertools.zip_longest(_BOUNDARY, _ENDED, _TEXT, huge, _WHOLE, _FORMATS, _DECIMAL, order, _ODD)
    for text in itertools.chain((t for row in kinds for t in row if t is not None), more):
        if len(given) + len(found) >= total:
            return found
        if text not in seen:
            seen.add(text)
            found.append(text)
    return found
