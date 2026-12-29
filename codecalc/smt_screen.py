"""Refuse the SMT-LIB2 scripts z3_check must not run or cannot answer.

WHY. z3 runs a script's commands, not only its assertions, and some of them act
beyond the question asked: most `set-option`s write z3's process-wide parameters
(the limits the call itself runs under among them), others open files, and tactic
commands take parameters that do. A script that asks for any of this is refused
before z3 sees it. Memory and time are bounded elsewhere, by the process the
script then runs in (see `solver_process`).

Both lists are allowlists: a command or option z3 adds later is refused until
someone has checked it. The script is read with z3's own token rules, so a
comment, string or |quoted symbol| neither hides a command nor looks like one.
Those rules are checked against the z3 versions pyproject.toml allows.

z3 loads the whole script and z3_check then checks the final state once, so a
script is also refused when that one check would not answer it: assumptions,
optimization, a second `check-sat`, a change of state after `check-sat`, an
`exit` before the end, or no `check-sat` at all.

Scope counts and parenthesis depth are limited too. A quoted |push| or |pop|
followed by a number is read as the command even inside an expression: a rare
refusal, on the safe side.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from . import errors

#: Commands that stay inside the call's own parser context and can be answered.
_COMMANDS = frozenset({
    "assert", "check-sat", "declare-const", "declare-datatype",
    "declare-datatypes", "declare-fun", "declare-sort", "declare-type-var", "define-const",
    "define-fun", "define-fun-rec", "define-funs-rec", "define-sort", "echo", "exit",
    "get-info", "get-model", "get-option", "get-proof", "get-unsat-assumptions",
    "get-unsat-core", "get-value", "pop", "push",
    "reset", "reset-assertions", "set-info", "set-logic", "set-option",
})

#: z3 skips these on this path, so the answer would pass for an optimum.
_OPTIMIZATION = frozenset({"assert-soft", "get-objectives", "maximize", "minimize"})
#: z3 raises an error on these on this path, which fails the whole call.
_FAILING = frozenset({"get-assertions", "get-assignment", "labels"})
#: Commands that open, close or drop scopes.
_SCOPES = frozenset({"pop", "push", "reset", "reset-assertions"})

_ASSUMPTIONS = ("assumptions are not supported: assert the assumption with (assert ...) "
                "and end the script with (check-sat)")
_ONE_QUESTION = "z3_check answers once, for the final state: send one script per question"
_EXIT = ("(exit) is allowed only as the last command, after (check-sat), because z3 stops "
         "reading there: remove it or move it to the end")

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


def _unsupported(why: str) -> dict:
    return errors.error_result(errors.PERMISSION_DENIED, why)


def _screen_command(name: str, checked: bool, stated: bool) -> dict | None:
    """Check a top-level command by name. `checked` once `check-sat` has been read;
    `stated` once something has been asserted, declared, defined or pushed.
    """
    if name == "check-sat-assuming":
        return _unsupported(f"the command {name!r} is not supported by z3_check; {_ASSUMPTIONS}")
    if name in _OPTIMIZATION:
        return _unsupported(
            f"the command {name!r} is not supported: z3_check does not optimize. " + (
                "use (assert ...) if it must hold, or remove it" if name == "assert-soft" else
                "Remove it, and to ask whether a better value exists, assert that bound and "
                "check again"))
    if name in _FAILING:
        return _unsupported(f"the command {name!r} is not supported by z3_check: remove it")
    if name not in _COMMANDS:
        return _unsupported(f"the command {name!r} is not supported by z3_check")
    if checked and name == "check-sat":
        return _unsupported(f"a second (check-sat) is not supported; {_ONE_QUESTION}")
    # Moving a scope command before the check could change the verdict.
    if checked and name in _SCOPES:
        return _unsupported(
            f"{name!r} after (check-sat) is not supported: remove it and everything after it, "
            "and send later questions as separate scripts")
    if checked and name == "assert":
        return _unsupported(
            "'assert' after (check-sat) is not supported: if it belongs to this question, "
            "move it before (check-sat); otherwise send it in a separate script")
    if checked and name.startswith(("declare-", "define-")):
        return _unsupported(
            f"{name!r} after (check-sat) is not supported: move it before (check-sat); "
            f"{_ONE_QUESTION}")
    if stated and name == "set-logic":
        return _unsupported("'set-logic' is not supported here: move it to the top")
    return None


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
    """The error result for a script z3_check must not answer, or None if it may."""
    if "\x00" in script:  # z3 stops reading here, so the rest would go unchecked
        return _invalid("it contains a NUL byte")
    if script.startswith("p c"):  # z3 switches to its DIMACS parser on this prefix
        return _invalid("DIMACS input is not supported; z3_check takes SMT-LIB2")
    depth = 0
    head = False
    counted = ""  # "push" or "pop" while the next token may be its count
    commands = checked = stated = False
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
                    refusal = _screen_command(text, checked, stated)
                    if refusal:
                        return refusal
                    if text in ("assert", "push") or text.startswith(("declare-", "define-")):
                        stated = True
                    elif text == "reset":
                        stated = False
                    if text in ("check-sat", "exit"):
                        end = next(tokens, ("", ""))[0]
                        if not end:
                            raise ValueError("unbalanced parentheses: the script ends inside a command")
                        if text == "check-sat":
                            if end != "close":  # z3 drops what `check-sat` is given
                                return _unsupported(f"(check-sat) takes no arguments here; {_ASSUMPTIONS}")
                            checked = True
                        elif not (checked and end == "close" and next(tokens, None) is None):
                            return _unsupported(_EXIT)
                        depth -= 1  # the closing paren is consumed
                        continue
            if kind == "open":
                depth += 1
                head = commands = True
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
    if not commands:
        return errors.error_result(
            errors.VALIDATION,
            "empty SMT-LIB2 script: nothing to check. An empty script is trivially "
            "satisfiable, which is not an answer to any question.")
    if not checked:
        return errors.error_result(
            errors.VALIDATION,
            "script has no (check-sat); z3 would report the state of an unchecked solver, "
            "not a verdict: end the script with (check-sat)")
    return None
