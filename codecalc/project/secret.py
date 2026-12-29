"""Database keys, held so that they cannot be printed by accident.

A `Secret` shows as `***` everywhere: str, repr, format, an f-string, a
dataclass that holds it. It refuses to be pickled, and json.dumps refuses it.
The only way to the text is `.reveal()`, so a search for that word lists every
place that handles a key.

`mask` is the second line: it replaces every secret made in this process, in
its plain and its URL-escaped spelling, wherever it turns up in a text. Use it
on anything that came from outside, such as an error message. A secret shorter
than 8 characters is replaced only where an address holds it (`:key@`): replacing
every "a" would garble the message and give the key away.
"""

from __future__ import annotations

import json
import re
from typing import NoReturn
from urllib.parse import quote, quote_plus

_SHOWN = "***"
_SHORT = 8

#: Every spelling of every secret made in this process, and what replaces it. Never emptied: a key
#: that was replaced can still turn up in a late error message.
_spellings: dict[str, str] = {}


class Secret:
    __slots__ = ("_text",)

    def __init__(self, text: str) -> None:
        """Registers `text` with `mask`. ValueError if it is empty."""
        if not isinstance(text, str) or not text:
            raise ValueError("a secret is text, and not empty")
        self._text = text
        for spelled in {text, quote(text, safe=""), quote(text), quote_plus(text), repr(text)[1:-1],
                        json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}:
            for form in (spelled, re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), spelled)):
                if len(text) < _SHORT:
                    _spellings[f":{form}@"] = f":{_SHOWN}@"
                else:
                    _spellings[form] = _SHOWN

    def reveal(self) -> str:
        return self._text

    def __repr__(self) -> str:
        return _SHOWN

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return format(_SHOWN, spec)

    def __eq__(self, other: object) -> bool:
        return self._text == other._text if isinstance(other, Secret) else NotImplemented

    def __hash__(self) -> int:
        return hash((Secret, self._text))

    def __copy__(self) -> Secret:
        return self

    def __deepcopy__(self, memo: dict) -> Secret:
        return self

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError("a Secret cannot be pickled")


def mask(text: str) -> str:
    """`text` with every known secret replaced by `***`."""
    # Longest first, or a secret that begins another would leave its tail.
    for spelled in sorted(_spellings, key=len, reverse=True):
        text = text.replace(spelled, _spellings[spelled])
    return text
