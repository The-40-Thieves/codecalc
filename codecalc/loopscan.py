"""Loops in Bash and Python source, without a tree-sitter grammar (THE-2221).

`complexity.py` counts loops with patterns where no grammar is installed. In these
two languages a pattern cannot tell code from text: whether `#` starts a comment in
Bash, or which clause a Python `for` nests in, depends on every quote, expansion,
here-document and bracket before it. So these scanners keep track of them.

Both return (loops, deepest nesting), count what `parsing.analyse` counts, take time
linear in the source and never raise. Like the parser, they count no loop inside a
double-quoted Bash string or a Python f-string.
"""

from __future__ import annotations

import ast
import re
from bisect import bisect_left
from dataclasses import dataclass

# ── Bash ────────────────────────────────────────────────────────────────────
#: Tokens that mean the same in code and in text. `${x#` is taken with its operator:
#: a single quote after one does quote, even where `${x:-'}` has a plain character.
_EXPANSION = r"`|\$\(\(|\$\(|\$\{(?:\w{1,80}(?:\[[^\]\n]{0,80}\])?[#%/^,])?"
_QUOTES = r"\$'(?:[^'\\]|\\.)*'?|'[^']*'|"
_CODE_RE = re.compile(
    r"\n|[^\S\n]+|\\.?|" + _QUOTES + _EXPANSION +
    r"|\(\(|;;&?|;&|<<<"
    r"|<<(?P<dash>-?)[ \t]*(?P<end>(?:[^\s;&|()<>\"'\\`$]|\\.|\$?'[^'\n]*'"
    r"|\$?\"(?:[^\"\\\n]|\\.)*\"|\$(?!\())+)"
    r"|[^\s;&|()<>\"'`$\\](?:[^\s;&|()<>\"'`$\\]|\\\n)*|.", re.S)
_DELIMITER_QUOTE_RE = re.compile(r"\\(.)|\$?'([^'\n]*)'|\$?\"((?:[^\"\\\n]|\\.)*)\"", re.S)
#: What may stand between a word and the reserved word after it.
_BETWEEN_RE = {word: re.compile(rest) for word, rest in (
    ("function", r"[ \t]+[^\s;&|()<>\"'`$\\]+"),
    ("for", r"[ \t]+\w+[ \t]+(?=do\s)"), ("select", r"[ \t]+\w+[ \t]+(?=do\s)"),
    ("time", r"(?:[ \t]+-p(?=\s))?(?:[ \t]+--(?=\s))?"),
    ("coproc", (r"[ \t]+(?!(?:while|until|for|select|if|case|time)\s)\w+"
                r"(?=[ \t]*\(|[ \t]+(?:\{|\[\[|while|until|for|select|if|case)[\s(])")))}
#: Two operands side by side: `((while ready` is a command, `((while + 1` a sum.
_OPERAND_RE = re.compile(r"[ \t]*\(|[ \t]+(?:[\w$\"'\[~.]|![ \t]|:[ \t]*;)"
                         r"|[ \t]*<[ \t]*[\w./]{1,80}[ \t]+\w")
#: Kinds of text, and what matters in each. `text'` is `${...}` in a string or a
#: here-document, where a single quote is an ordinary character.
_TEXT_RE = {kind: re.compile(r"\\.?|" + rest + _EXPANSION, re.S) for kind, rest in (
    ("string", '"|'), ("heredoc", ""), ("text", _QUOTES + '["}]|'), ("text'", '["}]|'))}
#: A command can start right after these words.
_BEFORE_COMMAND = {"if", "then", "elif", "else", "fi", "do", "done", "esac", "!", "{", "}",
                   "time", "coproc", "while", "until"}


@dataclass(slots=True)
class _Frame:
    """Something still open. `paren` and `tick` are the places in the stack of what
    the next `)` and the next backtick close, or -1."""

    kind: str
    depth: int = 0         # loops open here
    paren: int = -1
    tick: int = -1
    nested: int = 0        # `$( )`, `<( )` and backticks around this
    quiet: bool = False    # in a double-quoted string
    command: bool = False  # a command can follow the closing bracket
    pattern: bool = False  # `case`: before the `)` of a pattern
    limit: int = 0         # here-document: where the text around it ends
    resume: int = 0        # ... and where the line after it starts


def _unquoted(m: re.Match) -> str:
    """A quoted piece of a here-document's delimiter, without its quotes."""
    return m[1] or m[2] or re.sub(r"\\([\\\"$`])", r"\1", m[3] or "")


def _line_index(s: str, joined: bool) -> dict[str, list[tuple[int, int]]]:
    index: dict[str, list[tuple[int, int]]] = {}
    start = at = 0
    parts: list[str] = []
    for line in s.split("\n"):
        at += len(line) + 1
        if joined and (len(line) - len(line.rstrip("\\"))) % 2:
            parts.append(line[:-1])
            continue
        text = "".join([*parts, line])
        index.setdefault(text, []).append((start, at))
        if text[:1] == "\t":  # `<<-` takes any number of tabs
            index.setdefault("\t\n" + text.lstrip("\t"), []).append((start, at))
        start, parts = at, []
    return index


def _starts_with_line(s: str, at: int, name: str, dash: str) -> tuple[int, int]:
    """Where the line at `at`, joined to those after it, ends if it is `name`. It reads
    no further than `name` is long."""
    i = at
    while dash and s[i:i + 1] == "\t" and i - at < 99:
        i += 1
    joins = len(name) + 1
    for ch in name + "\n":
        while joins and s[i:i + 2] == "\\\n":
            i, joins = i + 2, joins - 1
        if s[i:i + 1] not in (ch, "" if ch == "\n" else ch):
            return len(s), len(s)
        i += 1
    return at, i


def bash_loops(code: str) -> tuple[int, int]:
    s = code.replace("\r\n", "\n").replace("\r", "\n")
    i, limit = 0, len(s)
    loops = deepest = 0
    stack = [_Frame("code")]
    command, word = True, False  # can a command start here; are we inside a word
    # Here-documents: announced on this line, and (last first) those to be read now.
    pending: list[tuple[str, str, int]] = []
    due: list[tuple[str, str, int]] = []
    line_start = False
    # Where lines start and the next one does, by their text; the second is for
    # here-documents without quotes, where a backslash joins a line to the next.
    lines: list[dict[str, list[tuple[int, int]]]] = []

    def push(kind: str, command: bool = False) -> _Frame:
        top, at = stack[-1], len(stack)
        new = _Frame(kind, top.depth, top.paren, top.tick, top.nested, top.quiet, command)
        if kind in ("(", "((", "list", "case"):
            new.paren = at
        elif kind not in ("for", "loop", "{", "[["):
            new.paren = -1
        if kind in ("`", "heredoc"):
            new.tick = at if kind == "`" else -1
            new.nested += 1
        new.nested += kind in ("(", "((") and not command
        new.quiet = top.quiet or kind == "string"
        stack.append(new)
        return new

    def not_a_sum() -> None:
        """`((cd x; y); z)`: the innermost `((` turn out to be two brackets."""
        for frame in stack[-2:]:
            frame.kind = "(" if frame.kind == "((" else frame.kind

    while True:
        # `cat <<E $(` goes on over the lines of the `$( )`; its text starts after them.
        while line_start and pending and pending[-1][2] >= stack[-1].nested:
            due.append(pending.pop())
        if line_start and due and due[-1][2] >= stack[-1].nested:
            dash, end, _ = due.pop()
            name = _DELIMITER_QUOTE_RE.sub(_unquoted, end)
            lines = lines or [_line_index(s, False), _line_index(s, True)]
            keys = (name, "\t\n" + name)[:1 + len(dash)]
            found = [at[k] for key in keys if (at := lines[name == end].get(key))
                     and (k := bisect_left(at, (i, 0))) < len(at)]
            if name == end and s[i - 2:i] == "\\\n":  # after `# \`, no join from the line before
                found.append(_starts_with_line(s, i, name, dash))
            stop, resume = min(found, default=(limit, limit))
            if stop < limit:  # one that never ends is read as code
                resume = min(resume, limit)
                if name == end:  # not quoted, so its expansions are run
                    body = push("heredoc")
                    body.limit, body.resume = limit, resume
                    limit, line_start = stop, False
                else:
                    i = resume
            continue
        if i >= limit:
            while stack and stack[-1].kind != "heredoc":
                stack.pop()
            if not stack:
                return loops, deepest
            body = stack.pop()
            i, limit = body.resume, body.limit
            command, word, line_start = True, False, True
            continue

        top = stack[-1]
        in_text = top.kind in _TEXT_RE
        m = _TEXT_RE[top.kind].search(s, i, limit) if in_text else _CODE_RE.match(s, i, limit)
        if not m:
            i = limit
            continue
        part, start, i = m.group(), m.start(), m.end()
        could_start, in_word = command, word
        command, word, line_start = False, True, False  # as after most tokens

        if part == "\\\n":
            command, word = could_start, in_word
        elif part[0] in "\\'" or part[:2] == "$'":
            pass
        elif part == '"':
            stack.pop() if top.kind == "string" else push("string")
        elif part == "}" and in_text:
            stack.pop()
        elif part == "`" and top.tick >= 0:
            del stack[top.tick:]
        elif part[:2] == "${":
            plain = top.kind in ("string", "heredoc", "text'") and part[-1] == "{"
            push("text'" if plain else "text")
        elif part in ("`", "$(", "$(("):
            push(part.lstrip("$"))
            if part == "$((":
                push("((")
            command, word = True, False
        elif part[0] == "$":
            pass
        elif part.isspace():
            command, word = could_start, False
            if part == "\n":
                command, line_start = top.kind not in ("list", "[["), True
        elif part[0] == "#" and not in_word and top.kind != "((":
            i = s.find("\n", start, limit)
            i = limit if i < 0 else i
        elif part[0] == "(":
            before = s[start - 1:start]
            command, word = True, False
            if top.kind == "((":
                for _ in part:
                    push("((")
            elif before in ("<", ">"):
                push("(")
                i = start + 1
            elif top.pattern:
                command = False  # `case x in (a)`
            elif top.kind in ("[[", "list") or (in_word and before in tuple("=@?*+!")):
                # An array, a pattern, or a group in `[[ ]]`: `( x )]]` ends there too, but
                # not `=~ (x)]]`, which is one word.
                push("list", not in_word and s[max(0, start - 9):start].rstrip()[-1:] not in ("~", "="))
                command, i = False, start + 1
            else:  # after `( )` or `f()` a command can start
                push(part, True)
                if part == "((":
                    push(part)
        elif part == ")":
            command, word = True, False
            if top.paren >= 0:
                closed = stack[top.paren]
                if closed.kind == "case":
                    closed.pattern = False
                    del stack[top.paren + 1:]
                else:
                    command, word = closed.command, not closed.command
                    del stack[top.paren:]
        elif part[0] in ";&|":
            command = top.kind not in ("list", "[[") and not (top.pattern and part == "|")
            word = False
            if part == ";" and top.kind == "[[":
                stack.pop()  # never closed: `;` cannot stand in it
            if len(part) > 1 and top.kind == "case":
                top.pattern = True
            elif part == ";" and top.kind == "((" and not (
                    stack[-2].command and stack[-3].kind == "for"):  # `for ((a; b; c))`
                not_a_sum()
        elif part[0] in "<>":
            word = False
            if m["end"] and top.kind != "((":
                pending.append((m["dash"], m["end"], top.nested))
        elif part == "in" and top.pattern and not in_word:
            command, word = True, False  # `case x in esac`
        elif part == "]]" and top.kind == "[[" and not in_word:
            stack.pop()
            command, word = True, False
        elif could_start and not in_word and s[i:i + 1] not in tuple("\"'`$\\"):
            part = part.replace("\\\n", "")
            if top.kind == "((":
                if part == "!":
                    command = True
                if not (part[-1] == "_" or part[-1].isalnum() or part in ("{", "[[")) or not _OPERAND_RE.match(s, i, limit):
                    continue
                not_a_sum()
            # A word where a command can start: is it a reserved one?
            if part == "esac" and top.kind == "case":
                stack.pop()
            elif top.pattern:
                continue
            elif part == "[[":
                push("[[")
                word = False
            elif part == "case":
                push("case").pattern = True
            elif part in ("for", "select", "while", "until"):
                if s[i:i + 1] in tuple(";&|)<>" if part in ("for", "select") else ";&|)"):
                    continue  # `for)` in a `case`; but `while<file read x` is a loop
                new = push("for" if part in ("for", "select") else "loop")
                if not new.quiet:
                    new.depth += 1
                    loops += 1
                    deepest = max(deepest, new.depth)
            elif part == "do" and top.kind == "for":
                top.kind = "loop"
            elif part == "done" and top.kind in ("for", "loop"):
                stack.pop()
            elif part == "{" and top.kind == "for":  # `for ((;;)) { ...; }` has no `do`
                top.kind = "for{"
            elif part == "{":
                push("{")
            elif part == "}" and top.kind in ("{", "for{"):
                stack.pop()
            if part in _BETWEEN_RE and (between := _BETWEEN_RE[part].match(s, i, limit)):
                i, command, word = between.end(), True, False
            if part in _BEFORE_COMMAND:
                command, word = True, False


# ── Python ──────────────────────────────────────────────────────────────────
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_PY_TOKEN_RE = re.compile(
    r'"""[^"\\]*(?:(?:\\.|"(?!""))[^"\\]*)*(?:"""|\\?\Z)'
    r"|'''[^'\\]*(?:(?:\\.|'(?!''))[^'\\]*)*(?:'''|\\?\Z)"
    r'|"(?:[^"\\\n]|\\.)*"?'
    r"|'(?:[^'\\\n]|\\.)*'?"
    r"|#[^\n]*|\\\n|\n[ \t\f]*|[^\W\d]\w*|[^\s\\]", re.S)
#: These start a statement, so a bracket still open before one was never closed.
_STATEMENTS = {"def", "class", "while", "with", "try", "except", "finally", "return",
               "import", "raise", "elif"}


def python_loops(code: str, mojo: bool = False) -> tuple[int, int]:
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return _scan_python(code, mojo)
    loops = deepest = 0
    todo: list[tuple[ast.AST, int]] = [(tree, 0)]
    while todo:
        node, depth = todo.pop()
        if type(node).__name__ in ("JoinedStr", "TemplateStr"):
            continue
        if isinstance(node, _COMPREHENSIONS):
            # Each clause runs inside the ones before it, the element inside all.
            clauses = node.generators
            loops += len(clauses)
            deepest = max(deepest, depth + len(clauses))
            for k, clause in enumerate(clauses):
                todo.append((clause.iter, depth + k))
                todo += [(part, depth + k + 1) for part in (clause.target, *clause.ifs)]
            todo += [(part, depth + len(clauses)) for part in ast.iter_child_nodes(node)
                     if not isinstance(part, ast.comprehension)]
            continue
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            loops += 1
            depth += 1
            deepest = max(deepest, depth)
        todo += [(child, depth) for child in ast.iter_child_nodes(node)]
    return loops, deepest


def _scan_python(code: str, mojo: bool = False) -> tuple[int, int]:
    """For source that does not parse: statements nest by indent, clauses by bracket."""
    loops = deepest = 0
    indents: list[int] = []  # of the loop statements around this line
    # Per open bracket: clauses so far, deepest nesting before the first clause
    # (it runs inside them all) and after it, and where in a clause this is: 2 up to
    # its `in`, 1 in the iterable, 0 elsewhere.
    brackets: list[list[int]] = []
    indent, first = 0, True
    statements = _STATEMENTS | {"fn", "struct"} if mojo else _STATEMENTS

    def close() -> None:
        nonlocal deepest
        clauses, body, rest, _ = brackets.pop()
        inner = max(rest, body + clauses)
        if not brackets:
            deepest = max(deepest, len(indents) + inner)
        elif brackets[-1][0]:
            outer = brackets[-1]
            outer[2] = max(outer[2], outer[0] - (outer[3] == 1) + inner)
        else:
            brackets[-1][1] = max(brackets[-1][1], inner)

    for m in _PY_TOKEN_RE.finditer(code):
        part = m.group()
        if part[0] == "\n":
            indent, first = len(part) - 1, True
            continue
        if part[0] in "#\\":
            continue
        if first and part in statements:
            while brackets:
                close()
        if first and not brackets:
            while indents and indents[-1] >= indent + (part == "else"):  # `for ... else`
                indents.pop()
        if part in ("for", "while") and not brackets:
            loops += 1
            indents.append(indent if first else max([indent, *indents[-1:]]) + 1)
            deepest = max(deepest, len(indents))
        elif part == "for":
            loops += 1
            brackets[-1][0] += 1
            brackets[-1][3] = 2
        elif part == "if" and brackets:
            brackets[-1][3] = 0
        elif part == "in" and brackets and brackets[-1][3] == 2:
            brackets[-1][3] = 1
        elif part in ("(", "[", "{"):
            brackets.append([0, 0, 0, 0])
        elif part in (")", "]", "}") and brackets:
            close()
        first = first and part == "async"
    while brackets:
        close()
    return loops, deepest
