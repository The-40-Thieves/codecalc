"""Whether two programs' outputs say the same, and whether this module would
notice if they did not. Pure text in, plain values out: nothing here runs a
program or imports another codecalc module.
"""

from __future__ import annotations

import decimal
import re
import time

#: What stands for the text that a mask covers.
MARKER = "<masked>"

#: How much of each compared text `compare` returns, to be shown.
_SHOWN = 400

#: How much of that is before the first difference, where the start is not shown.
_BEFORE = 200

#: How many characters `compare` changes, one at a time, spread over the text.
_PROBES = 8

#: The ONLY cross-platform differences `normalize` tolerates. Kept as one
#: named constant rather than left implicit in the function body, so there is
#: a single place that says what "the same output" means here.
#:
#: `str.splitlines()` used to be the implementation, and it splits on far more
#: than `\n`: VT (0x0B), FF (0x0C), FS/GS/RS (0x1C-0x1E), NEL (0x85), U+2028
#: LINE SEPARATOR and U+2029 PARAGRAPH SEPARATOR are ALL line boundaries to
#: Python, and the old `"\n".join(...)` rewrote every one of them to `\n` —
#: seven distinct characters silently canonicalised into one, so a source
#: printing a real `\n` and a port printing U+2028 compared equal (codecalc
#: issue #286). Almost no language treats those seven as line terminators on
#: output; they are DATA a program chose to emit, and a difference in them is
#: a difference this tool exists to catch, not a formatting quirk to smooth
#: over. `str.rstrip()`/`str.strip()` have the same problem one level down:
#: bare `.rstrip()` trims the same VT/FF/NEL/U+2028-class whitespace off the
#: end of a line as SPACE ALSO. `split("\n")` and `rstrip(" \t")` below name
#: exactly what is tolerated instead of reaching for "whitespace" in general.
NORMALIZE_TOLERANCE = (
    "\\r\\n and \\r are folded to \\n (line-ending convention); trailing "
    "spaces/tabs are trimmed per line; trailing blank lines at the end of "
    "the whole output are trimmed. Nothing else — leading spaces, tabs and "
    "blank lines count, and no other character "
    "Python calls a line or whitespace boundary is touched."
)


def normalize(s: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip(" \t") for line in s.split("\n")).rstrip("\n")


def _changed(text: str, at: int) -> str:
    """`text` with the character at `at` replaced by another of its kind."""
    old = text[at]
    new = str((int(old) + 5) % 10) if old in "0123456789" else "y" if old == "x" else "x"
    return text[:at] + new + text[at + 1:]


def _spans(text: str, masks: list[str]) -> list[tuple[int, int]]:
    """What the masks cover, in order, overlapping matches as one. Each mask
    sees the text itself, not what another left of it. An empty match covers
    nothing."""
    found = sorted(m.span() for mask in masks for m in re.finditer(mask, text) if m.group())
    merged: list[tuple[int, int]] = []
    for start, end in found:
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _hide(text: str, masks: list[str], marker: str) -> str:
    return _cover(text, _spans(text, masks), marker)


def _cover(text: str, spans: list[tuple[int, int]], marker: str) -> str:
    kept, at = [], 0
    for start, end in spans:
        kept += [text[at:start], marker]
        at = end
    return "".join([*kept, text[at:]])


#: A float that stands alone: with a decimal point, and not glued to a letter, a
#: digit or a dot, or by a hyphen or plus to a word, as in a version, an address or
#: an identifier. The tolerance is for these only. `1e5` is not one: nothing tells
#: it from a commit's hash, such as 123456e7.
_FLOAT = re.compile(r"(?<![\w.+-])[-+]?[0-9]*\.[0-9]+(?:[eE][-+]?[0-9]+)?(?![\w.]|[-+]\w)")


def _within(x: str, y: str, rel: str, abs_: str) -> bool:
    """Are two floats, as printed, no further apart than allowed? Exact, on the
    digits that were printed. Zero and minus zero differ."""
    if x == y:
        return True
    # Enough digits for every step to be exact; one that is not raises. What is not
    # a method of `context` rounds to the digits of the ambient one, `abs()` too.
    context = decimal.Context(prec=2 * (len(x) + len(y)) + 1000, Emax=decimal.MAX_EMAX,
                              Emin=decimal.MIN_EMIN, traps=[decimal.InvalidOperation, decimal.Inexact])
    try:
        a, b = context.create_decimal(x), context.create_decimal(y)
        if not a and not b:
            return a.is_signed() == b.is_signed()
        absolute, relative = context.create_decimal(abs_), context.create_decimal(rel)
        small, large = sorted((a, b), key=decimal.Decimal.copy_abs)
        size = large.copy_abs()
        # The last place that `large` or a bound near its size can have. All that
        # matters of a number below it is its sign, so any other as small will do,
        # and numbers far apart in size need no digits for the gap between them.
        place = min(_exponent(large), _exponent(large) + _exponent(relative))
        if size.adjusted() <= absolute.adjusted() + 1:
            place = min(place, _exponent(absolute))
        if small and small.adjusted() < place - 1:
            small = decimal.Decimal((small.is_signed(), (1,), place - 1))
        distance = context.subtract(large, small).copy_abs()
        return distance <= absolute or distance <= context.multiply(relative, size)
    except (decimal.DecimalException, MemoryError):  # an exponent no number has
        return False


def _exponent(number: decimal.Decimal) -> int:
    return int(number.as_tuple().exponent)


def _close(a: str, b: str, rel: str, abs_: str) -> bool:
    """The same text, but for floats that are close enough."""
    return a == b or (
        _FLOAT.split(a) == _FLOAT.split(b)
        and all(_within(x, y, rel, abs_)
                for x, y in zip(_FLOAT.findall(a), _FLOAT.findall(b), strict=True)))


def _uncovered(at: int, spans: list[tuple[int, int]], marker: str) -> int:
    """Where in a text the character is that is at `at` in what `_cover` made of it."""
    more = 0        # how much longer the text is, up to there
    for start, end in spans:
        if at < start - more:
            break
        if at < start - more + len(marker):
            return start
        more += end - start - len(marker)
    return at + more


def _first_difference(a: str, b: str, rel: str, abs_: str) -> tuple[int, int]:
    """Where two texts that are not the same first differ, in each: under a
    tolerance, numbers that are close enough can have different lengths."""
    at_a = at_b = 0
    if rel != "0" or abs_ != "0":
        for x, y in zip(_FLOAT.finditer(a), _FLOAT.finditer(b), strict=False):
            if a[at_a:x.start()] != b[at_b:y.start()] or not _within(x.group(), y.group(), rel, abs_):
                break
            at_a, at_b = x.end(), y.end()
    a, b = a[at_a:], b[at_b:]
    alike = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    return at_a + alike, at_b + alike


def difference(a: str, b: str, spans: tuple[list[tuple[int, int]], list[tuple[int, int]]] = ([], []),
               marker: str = MARKER, rel: str = "0", abs_: str = "0") -> list[dict]:
    """Where two normalized texts that are not the same first differ, for each:
    `at`, the place in the text without what its `spans` cover; `shown`, the part
    around it, which begins at `start`; and `written`, the place in the text itself."""
    texts = [_cover(text, found, marker) for text, found in zip((a, b), spans, strict=True)]
    places = _first_difference(*texts, rel, abs_)
    return [{"at": at, "start": max(0, at - _BEFORE), "shown": text[max(0, at - _BEFORE):][:_SHOWN],
             "written": _uncovered(at, found, marker)}
            for text, at, found in zip(texts, places, spans, strict=True)]


def written_around(raw: str, text: str, at: int) -> str:
    """The part of an output around `at`, a place in `text`, its normalized form:
    that keeps the lines, and what is before the spaces at the end of each."""
    before = text[:at]
    line, column = before.count("\n"), at - (before.rfind("\n") + 1)
    starts = [0, *(m.end() for m in re.finditer(r"\r\n|\r|\n", raw))]
    return raw[max(0, starts[line] + column - _BEFORE):][:_SHOWN]


def _changes(text: str, masks: list[str], loose: bool) -> list[str]:
    """`text` with one thing changed that the comparison has to notice, in several
    places: characters from the first to the last, the first one after the first
    line, and a line more at the end. None that `masks` cover. Under a tolerance
    (`loose`) a float becomes another far away, since one digit may be allowed.
    """
    covered = bytearray(len(text))
    for start, end in _spans(text, masks):
        covered[start:end] = b"\1" * (end - start)
    # what `normalize` can drop is no place; other white space is output like any
    places = [i for i, ch in enumerate(text) if ch not in " \t\n" and not covered[i]]
    if not places:
        return []
    chosen = {places[k * (len(places) - 1) // (_PROBES - 1)] for k in range(_PROBES)}
    first_line = text.find("\n")
    if first_line >= 0:
        chosen.update([i for i in places if i > first_line][:1])
    floats = {}
    if loose:
        # what a mask covers is no part of a number, as in the comparison
        bare = "".join(" " if hidden else ch for ch, hidden in zip(text, covered, strict=True))
        floats = {i: m.span() for m in _FLOAT.finditer(bare) if "." in m.group()
                  for i in range(*m.span())}
    changed = []
    for at in sorted(chosen):
        if at in floats:
            start, end = floats[at]
            far = "7.5e99" if text[start] == "-" else "-7.5e99"
            changed.append(text[:start] + far + text[end:])
        else:
            changed.append(_changed(text, at))
    longer = text + "\nx"
    if not any(end == len(longer) for _, end in _spans(longer, masks)):
        changed.append(longer)
    return changed


def compare(a: str, b: str, masks: list[str] | tuple[str, ...] = (),
            rel: str = "0", abs_: str = "0") -> dict:
    """Compare two outputs, already normalized.

    `same` is the comparison, after `masks` (regular expressions whose matches
    do not count) and, unless both are "0", a tolerance for floats. `noticed` is
    the check on the comparison itself: with any one of `_changes` made to `a`, it
    no longer calls them the same. False where the masks leave nothing to change.
    Only meaningful where `same` is true. `undecoded`: what is left has U+FFFD,
    which stands for any byte that is not UTF-8. `a` and `b` are the start of the
    compared texts. `difference` is None where they are the same.

    A mask can take forever: with any, call this where it can be stopped.
    """
    marker = MARKER
    while marker in a or marker in b:  # printing it is not being masked
        marker = f"<{marker}>"
    spans = _spans(a, masks), _spans(b, masks)
    hidden_a, hidden_b = _cover(a, spans[0], marker), _cover(b, spans[1], marker)
    loose = rel != "0" or abs_ != "0"

    def same(x: str) -> bool:
        return _close(x, hidden_b, rel, abs_) if loose else x == hidden_b

    changes = _changes(a, list(masks), loose)
    alike = same(_hide(normalize(a), masks, marker))
    return {"same": alike,
            "difference": None if alike else difference(a, b, spans, marker, rel, abs_),
            "undecoded": "\ufffd" in hidden_a or "\ufffd" in hidden_b,
            "noticed": bool(changes) and not any(
                same(_hide(normalize(text), masks, marker)) for text in changes),
            "a": hidden_a[:_SHOWN], "b": hidden_b[:_SHOWN]}


def timed_compare(*args) -> dict:
    """`compare`, and how many seconds it took: a caller's masks have a limit."""
    started = time.perf_counter()
    found = compare(*args)
    return {"found": found, "seconds": time.perf_counter() - started}
