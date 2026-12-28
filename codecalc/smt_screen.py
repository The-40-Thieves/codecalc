"""Refuse the parts of an SMT-LIB2 script that reach beyond its own call.

WHY. z3 runs a script's commands, not only its assertions, and some of them act
on the whole process: most `set-option`s write z3's global parameters (every
later call's limits and models), others open files, and tactic commands take
parameters that do. Saving and restoring parameters would race with other
calls, so a script that asks for any of this is refused before z3 sees it.

Both lists are allowlists: a command or option z3 adds later is refused until
someone has checked it. The script is read with z3's own token rules, so a
comment, string or |quoted symbol| neither hides a command nor looks like one.
Those rules are checked against the z3 versions pyproject.toml allows.

Scope counts and parenthesis depth are limited too.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from . import errors

#: Commands that stay inside the call's own parser context. The last four are
#: unknown to z3 on this path and skipped by it; scripts often carry them.
_COMMANDS = frozenset({
    "assert", "check-sat", "check-sat-assuming", "declare-const", "declare-datatype",
    "declare-datatypes", "declare-fun", "declare-sort", "declare-type-var", "define-const",
    "define-fun", "define-fun-rec", "define-funs-rec", "define-sort", "echo", "exit",
    "get-assertions", "get-assignment", "get-info", "get-model", "get-option", "get-proof",
    "get-unsat-assumptions", "get-unsat-core", "get-value", "labels", "pop", "push",
    "reset", "reset-assertions", "set-info", "set-logic", "set-option",
    "assert-soft", "get-objectives", "maximize", "minimize",
})

#: Options z3 keeps on the script's own context. Every other one is either
#: written to the process-wide parameters, opens a file, or changes how errors are
#: handled.
_FLAG_OPTIONS = frozenset({
    ":expand-definitions", ":int-real-coercions", ":numeral-as-real", ":print-success",
    ":produce-assignments", ":produce-models", ":produce-proofs",
    ":produce-unsat-assumptions", ":produce-unsat-cores",
})
_NUMBER_OPTIONS = frozenset({":random-seed"})

#: Scopes one `push` or `pop` may open or close.
_MAX_SCOPES = 1000
#: Parenthesis depth, kept well inside z3's own limits.
_MAX_NESTING = 2000

_SYMBOL_CHARS = r"A-Za-z0-9~!@$%^&*_\-+=<>.?/,"
_TOKEN = re.compile(rf"""
      (?P<skip>  [ \t\r\n]+ | ;[^\n]* | \#\| .*? (?: \|\# | \Z ) )
    | (?P<open>  \( )
    | (?P<close> \) )
    | (?P<quoted> \| [^|\\]* \| )
    | (?P<string> " (?: "" | [^"] )* " (?!") )
    | (?P<number> -?[0-9]+ (?: \.[0-9]* )? | \#x[0-9A-Fa-f]+ | \#b[01]+ )
    | (?P<keyword> : [{_SYMBOL_CHARS}]* )
    | (?P<symbol> \#f[0-9m\-]* | [{_SYMBOL_CHARS}]+ )
""", re.VERBOSE | re.DOTALL)


def _tokens(script: str) -> Iterator[tuple[str, str]]:
    """`(kind, text)` pairs; a quoted symbol comes back as the symbol it names."""
    pos = 0
    while pos < len(script):
        match = _TOKEN.match(script, pos)
        if match is None:
            line = script.count("\n", 0, pos) + 1
            raise ValueError(f"cannot read the script at line {line}: {script[pos:pos + 20]!r}")
        pos = match.end()
        kind, text = str(match.lastgroup), match.group()
        if kind == "quoted":
            yield "symbol", text[1:-1]
        elif kind != "skip":
            yield kind, text


def _invalid(why: str) -> dict:
    return errors.error_result(errors.VALIDATION, f"invalid SMT-LIB2 script: {why}")


def _over_limit(what: str) -> dict:
    return errors.error_result(
        errors.RESOURCE_EXHAUSTED,
        f"{what}: z3_check allows at most {_MAX_SCOPES} scopes in one push or pop, "
        f"and parentheses nested at most {_MAX_NESTING} deep",
    )


def _refuse_option(key: str, value: str) -> dict:
    what = f"set-option {key} {value}".rstrip()
    if key == ":timeout":
        advice = "remove the line; each call already has a 5-second solving limit"
    else:
        advice = f"allowed options: {', '.join(sorted(_FLAG_OPTIONS | _NUMBER_OPTIONS))}"
    return errors.error_result(errors.PERMISSION_DENIED, f"{what} is not allowed: {advice}")


def _screen_option(tokens: Iterator[tuple[str, str]]) -> dict | None:
    """Check `:key value )`, the rest of a `set-option`."""
    none = ("", "")
    (key_kind, key), (value_kind, value), (end, _) = (next(tokens, none) for _ in range(3))
    flag = key in _FLAG_OPTIONS and value_kind == "symbol" and value in ("true", "false")
    number = key in _NUMBER_OPTIONS and value_kind == "number" and value.isdigit()
    if key_kind == "keyword" and end == "close" and (flag or number):
        return None
    return _refuse_option(key, value)


def screen(script: str) -> dict | None:
    """The error result for a script that must not run, or None if it may."""
    if "\x00" in script:  # z3 stops reading here, so the rest would go unchecked
        return _invalid("it contains a NUL byte")
    if script.startswith("p c"):  # z3 switches to its DIMACS parser on this prefix
        return _invalid("DIMACS input is not supported; z3_check takes SMT-LIB2")
    depth = 0
    head = False
    counted = ""  # "push" or "pop" while the next token may be its count
    tokens = _tokens(script)
    try:
        for kind, text in tokens:
            # At any depth, for the same reason as `set-option` below.
            if counted and kind == "number" and text.isdigit():
                # Length first: int() refuses very long digit strings itself.
                digits = text.lstrip("0") or "0"
                if len(digits) > len(str(_MAX_SCOPES)) or int(digits) > _MAX_SCOPES:
                    return _over_limit(f"{counted} {digits[:20]}")
            counted = text if head and kind == "symbol" and text in ("push", "pop") else ""
            if head:
                head = False
                # `set-option` at ANY depth: after a parse error z3 carries on
                # with what follows, so nesting is no proof it will not run.
                if kind == "symbol" and text == "set-option":
                    refusal = _screen_option(tokens)
                    if refusal:
                        return refusal
                    depth -= 1  # `_screen_option` consumed the closing paren
                    continue
                if depth == 1:
                    if kind != "symbol":
                        raise ValueError(f"expected a command name after '(', got {text!r}")
                    if text not in _COMMANDS:
                        return errors.error_result(
                            errors.PERMISSION_DENIED,
                            f"the command {text!r} is not supported by z3_check")
            if kind == "open":
                depth += 1
                head = True
                if depth > _MAX_NESTING:
                    return _over_limit("the script is nested too deeply")
            elif kind == "close":
                depth -= 1
            elif depth == 0:
                raise ValueError(f"expected '(', got {text[:20]!r}")
            if depth < 0:
                raise ValueError("unbalanced parentheses: unexpected ')'")
        if depth:
            raise ValueError("unbalanced parentheses: the script ends inside a command")
    except ValueError as exc:
        return _invalid(str(exc))
    return None
