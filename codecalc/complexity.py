"""Complexity analyzer: static heuristic Big-O estimation.

Language-agnostic structural scan:
  - loop constructs per nesting depth  -> O(n^k) base
  - recursion detection                -> exponential / nlogn flags
  - linear-scan builtins (sort etc.)   -> n log n adjustments
  - hash/constant-time ops             -> n^1 stays n

Structural only: a tree-sitter parse plus growth heuristics. There is no LLM
in this path and no network call. An optional LLM "second opinion" used to sit
behind CODECALC_COMPLEXITY_LLM; it is gone, because a static analyser that can
make a network call is a different kind of tool, and the deterministic estimate
was always the product.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right

from . import errors, parsing

#: The most the regex analyser reads. Its time grows with the length of the
#: source, and this keeps the slowest shapes well inside the tool's deadline.
MAX_FALLBACK_CHARS = 200_000

LOOP_RE = re.compile(
    r"\b(?:for|while|foreach|until|loop|repeat)\b(?!\s*=[^=])"
    r"|\bfor\s*\("          # C-style for(
    r"|\.(?:forEach|map|filter|reduce)\s*\("       # JS/iterable methods
    r"|(?<!\.)\b(?:map|reduce)\s*\("                 # bare map()/reduce()
    r"|for\s+\w+\s+in\b"    # python/ruby for x in
    r"|for\s+\w+\s*:="      # go for x :=
    r"|for\s+\w+\s+of\b"    # JS for x of
)
RECURSION_RE = re.compile(
    r"\b(def|func(?:tion)?|fn|sub)\s+(\w+)\s*\("
    r"|public\s+(?:static\s+)?\w+\s+(\w+)\s*\("
)
_LAMBDA_DECL_RE = re.compile(r"^\s*(\w+)\s*=\s*lambda\b[^:\n]*:")
_ARROW_DECL_RE = re.compile(r"^\s*(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?(?:\([^)]*\)|\w+)\s*=>")
_ITER_METHOD_RE = re.compile(r"\.(?:forEach|map|filter|reduce)\s*\(")
CALL_RE = re.compile(r"\b(\w+)\s*\(")
SORT_RE = re.compile(r"\.sort\(|\.sort_by\(|\bsort\(|\bsorted\(|\bsort_by\b")
BINARY_RE = re.compile(r"\bbinary_search|bisect|\bmid\s*=\s*\(|while\s+\w+\s*<=\s*\w+.*(?:mid|lo|hi)")
HASH_RE = re.compile(r"\bdict\b|\bHashMap\b|\bMap\b|\bHashSet\b|\bSet\b|\b{}|\bHash\b")
NESTED_RE = re.compile(r"^\s+")   # indentation marker


def _scan_quoted(code: str, start: int, quote: str) -> tuple[str, int]:
    """Blank a quoted string or triple-quoted literal, preserving newlines."""
    n = len(code)
    qlen = len(quote)
    out = [" " * qlen]
    i = start + qlen
    while i < n:
        ch = code[i]
        if ch == "\\" and i + 1 < n:
            nxt = code[i + 1]
            out.append("\n" if nxt == "\n" else "  ")
            i += 2
            continue
        if qlen == 1 and ch == "\n":
            out.append("\n")
            return "".join(out), i + 1
        if code.startswith(quote, i):
            out.append(" " * qlen)
            return "".join(out), i + qlen
        out.append("\n" if ch == "\n" else " ")
        i += 1
    return "".join(out), i


def _scan_block_comment(code: str, start: int, closer: str = "*/") -> tuple[str, int]:
    """Blank a block comment that ends at `closer`, preserving internal newlines."""
    end = code.find(closer, start + 2)
    stop = len(code) if end == -1 else end + len(closer)
    chunk = code[start:stop]
    return "".join("\n" if c == "\n" else " " for c in chunk), stop


#: Which comments a grammar has, beside `#`. `//` divides in Python and Lua, joins
#: text in Fortran and gives a default in Perl and jq, so it is no comment there.
_DASH_COMMENTS = ("lua", "haskell", "sql")
_SLASH_COMMENTS = ("c", "cpp", "csharp", "gleam", "go", "java", "javascript", "kotlin",
                   "php", "rust", "swift", "typescript", "zig", None)
_HASKELL_BLOCK_RE = re.compile(r"\{-|-\}")
_BASH_EXPANSION_RE = re.compile(r"\$\{(?:(?!\$\()[^{}`\n])*\}")  # with no command in it
_CLAUSE_RE = re.compile(r"\s*(?:async\s+)?for\b")
_CLOSED_CLAUSE_RE = re.compile(r"([)\]}]+)\s*(?:async\s+)?for\b")
_LUA_LONG_RE = re.compile(r"(?:--)?\[(=*)\[")


def _starts_bash_word(code: str, at: int) -> bool:
    """Bash reads `#` as a comment only where a word can start. A `)` ends one,
    unless it closes a command inside `${...}`, which then goes on."""
    before = code[at - 1] if at else "\n"
    if before == ")":
        line = code[code.rfind("\n", 0, at) + 1:at]
        return line.count("${") <= line.count("}")
    return before in " \t\n;&|(<>"


def _strip_strings_and_comments(code: str, grammar: str | None = None) -> str:
    """Replace strings and comments with spaces while keeping line breaks and indents."""
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    dashes, slashes = grammar in _DASH_COMMENTS, grammar in _SLASH_COMMENTS
    out: list[str] = []
    i = 0
    n = len(code)
    while i < n:
        if grammar == "lua" and code[i] in "-[" and (m := _LUA_LONG_RE.match(code, i)):
            blk, i = _scan_block_comment(code, i, f"]{m.group(1)}]")
            out.append(blk)
        elif grammar == "bash" and code[i] == "$" and (m := _BASH_EXPANSION_RE.match(code, i)):
            out.append(" " * len(m.group()))  # text to replace, or `#`, is no code
            i = m.end()
        elif grammar == "haskell" and code.startswith("{-", i):
            depth = 0
            for m in _HASKELL_BLOCK_RE.finditer(code, i):  # these comments nest
                depth += 1 if m.group() == "{-" else -1
                if depth == 0:
                    break
            stop = m.end() if depth == 0 else n
            out.append("".join("\n" if c == "\n" else " " for c in code[i:stop]))
            i = stop
        elif code.startswith(('"""', "'''"), i):
            blk, i = _scan_quoted(code, i, code[i : i + 3])
            out.append(blk)
        elif code[i] in ('"', "'", "`"):
            blk, i = _scan_quoted(code, i, code[i])
            out.append(blk)
        elif grammar == "bash" and code[i] == "#" and not _starts_bash_word(code, i):
            out.append(" ")  # `$#`, `a#b` or `${a#b}`
            i += 1
        elif (code.startswith("--", i) if dashes
              else code[i] == "#" or (slashes and code.startswith("//", i))):
            end = code.find("\n", i)
            i = n if end == -1 else end
        elif (slashes or grammar == "sql") and code.startswith("/*", i):
            blk, i = _scan_block_comment(code, i)
            out.append(blk)
        else:
            out.append(code[i])
            i += 1
    return "".join(out)


def _closers(text: str, opener: str, closer: str) -> dict[int, int]:
    """Position of each matched `opener` -> position of its `closer`."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for i, ch in enumerate(text):
        if ch == opener:
            stack.append(i)
        elif ch == closer and stack:
            pairs[stack.pop()] = i
    return pairs


def _collapse_iterator_chains(text: str) -> str:
    """Drop the method name of every link after the first in .map().filter().reduce()."""
    links = list(_ITER_METHOD_RE.finditer(text))
    if not links:
        return text
    closers = _closers(text, "(", ")")
    ends = {closers[m.end() - 1] + 1 for m in links if m.end() - 1 in closers}
    out: list[str] = []
    copied = 0
    for m in links:
        before = m.start()
        while before > copied and text[before - 1] in " \t":
            before -= 1
        if before in ends:
            out.append(text[copied:before])
            copied = m.end() - 1
    out.append(text[copied:])
    return "".join(out)


def _join_clause_lines(cleaned: str) -> str:
    """Join a `for`/`if` line inside brackets to the line its clauses began on.

    Python only: the scan below reads nesting from indentation, and the clauses of
    one comprehension are written at the same indent, so they read as siblings.
    """
    out: list[list[str]] = []
    homes = [0]  # per open bracket: the line in `out` that its text belongs to
    for line in cleaned.split("\n"):
        text = line.lstrip()
        if len(homes) > 1 and not text:
            continue  # blank, or only a comment: the clauses around it still nest
        closed = _CLOSED_CLAUSE_RE.match(text)
        above = homes[-1 - len(closed[1])] if closed and len(homes) > len(closed[1]) else None
        if (above is not None and re.search(r"\bfor\b", " ".join(out[above]))
                # a loop in that iterable would seem to be inside this clause
                and not any(re.search(r"\bfor\b", " ".join(parts)) for parts in out[above + 1:])):
            row = above  # it ends the iterable of one clause and starts the next
            out[row].append(text)
        elif len(homes) > 1 and text.startswith(("for ", "async for ", "if ")):
            row = homes[-1]
            out[row].append(text)
        else:
            row = len(out)
            out.append([line])
            if text[:1] not in (")", "]", "}"):  # those end what began further up
                homes[-1] = row
        for i, ch in enumerate(text):
            if ch in "([{":
                homes.append(row)
            elif ch in ")]}" and len(homes) > 1:
                homes.pop()
                if _CLAUSE_RE.match(text, i + 1):
                    homes[-1] = row  # the first clause starts here, not further up
    return "\n".join(" ".join(parts) for parts in out)


def _count_loops(code: str, grammar: str | None = None) -> tuple[int, int]:
    """Return (loop_count, max_nesting_depth) via brace- and indentation-aware scan."""
    cleaned = _strip_strings_and_comments(code, grammar)
    if grammar in ("python", "mojo"):
        cleaned = _join_clause_lines(cleaned)
    elif grammar == "lua":
        # `until` closes a `repeat`, which is already counted.
        cleaned = re.sub(r"\buntil\b", "", cleaned)
    stack: list[tuple[int, int]] = []  # (indent, brace_depth)
    loops = 0
    max_depth = 0
    brace_depth = 0
    for raw in cleaned.splitlines():
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip())
        norm = _collapse_iterator_chains(raw)
        for seg in re.split(r"([{}])", norm):
            if seg == "{":
                brace_depth += 1
            elif seg == "}":
                brace_depth = max(0, brace_depth - 1)
                while stack and stack[-1][1] >= brace_depth:
                    stack.pop()
            elif seg.strip():
                while stack and (stack[-1][1] > brace_depth or (
                    stack[-1][1] == brace_depth and indent <= stack[-1][0]
                )):
                    stack.pop()
                hits = len(LOOP_RE.findall(seg))
                if hits:
                    loops += hits
                    for k in range(hits):
                        stack.append((indent + k, brace_depth))
                    max_depth = max(max_depth, len(stack))
    return loops, max_depth


def _indented_ends(lines: list[str], starts: list[int], size: int,
                   queries: dict[int, list[tuple[int, int]]]) -> dict[int, int]:
    """For each (indent, key) asked at a line: where the first later non-blank
    line indented no deeper starts. One pass from the bottom."""
    ends: dict[int, int] = {}
    indents: list[int] = []  # rising; the nearest line is last
    offsets: list[int] = []
    for i in range(len(lines) - 1, -1, -1):
        for indent, key in queries.get(i, ()):
            at = bisect_right(indents, indent)
            ends[key] = offsets[at - 1] if at else size
        stripped = lines[i].lstrip()
        if stripped:
            indent = len(lines[i]) - len(stripped)
            while indents and indents[-1] >= indent:
                indents.pop()
                offsets.pop()
            indents.append(indent)
            offsets.append(starts[i])
    return ends


def _function_spans(cleaned: str) -> tuple[list[tuple[str, int, int]], dict[int, list]]:
    """Where each body is: (name, start, end) for defs and brace functions, and
    the same per line number for lambdas and arrows. Offsets rather than
    copies, so many functions cost no more than the text."""
    lines = cleaned.split("\n")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    parens = _closers(cleaned, "(", ")")
    braces = _closers(cleaned, "{", "}")
    opening = [i for i, ch in enumerate(cleaned) if ch == "{"]

    funcs: list[tuple[str, int, int]] = []
    indented: dict[int, list[tuple[int, int]]] = {}
    for m in RECURSION_RE.finditer(cleaned):
        name = m.group(2) or m.group(3)
        close = parens.get(m.end() - 1)
        sig_end = len(cleaned) if close is None else close + 1
        row = bisect_right(starts, sig_end) - 1
        at = bisect_left(opening, sig_end)
        if at < len(opening) and opening[at] < starts[row] + len(lines[row]):
            brace = opening[at]
            funcs.append((name, brace + 1, braces.get(brace, len(cleaned))))
        else:
            head = lines[bisect_right(starts, m.start()) - 1]
            indent = len(head) - len(head.lstrip())
            indented.setdefault(row, []).append((indent, len(funcs)))
            funcs.append((name, sig_end, len(cleaned)))
    for key, end in _indented_ends(lines, starts, len(cleaned), indented).items():
        funcs[key] = (funcs[key][0], funcs[key][1], end)

    inline: dict[int, list[tuple[str, int, int]]] = {}
    for row, line in enumerate(lines):
        for rx in (_LAMBDA_DECL_RE, _ARROW_DECL_RE):
            m = rx.match(line)
            if m:
                inline.setdefault(row, []).append(
                    (m.group(1), starts[row] + m.end(), starts[row] + len(line)))
    return funcs, inline


def _call_graph(cleaned: str) -> dict[str, dict[str, None]]:
    """Which declared functions each one calls.

    A call counts for the innermost def around it. Outer defs still reach it:
    the inner header, `inner(`, reads as a call from the one around it.
    """
    funcs, inline = _function_spans(cleaned)
    graph: dict[str, dict[str, None]] = {name: {} for name, _, _ in funcs}
    for found in inline.values():
        graph.update({name: graph.get(name, {}) for name, _, _ in found})
    funcs.sort(key=lambda f: f[1])
    active: list[tuple[str, int, int]] = []
    pending = 0
    row = counted = 0
    for m in CALL_RE.finditer(cleaned):
        # The bracket's place counts: `return f` at the end of a body, with a
        # `(` on the line below it, is no call from that body.
        callee, pos = m.group(1), m.end() - 1
        if callee not in graph:
            continue
        while pending < len(funcs) and funcs[pending][1] <= pos:
            active.append(funcs[pending])
            pending += 1
        while active and active[-1][2] <= pos:
            active.pop()
        if active:
            graph[active[-1][0]][callee] = None
        row += cleaned.count("\n", counted, pos)
        counted = pos
        for name, start, end in inline.get(row, ()):
            if start <= m.start() and pos < end:
                graph[name][callee] = None
    return graph


def _find_recursion_cycle(graph: dict[str, dict[str, None]]) -> str:
    """Return the first function name involved in a direct or mutual call cycle."""
    state: dict[str, int] = {}  # absent=unvisited, 1=visiting, 2=done
    for root in graph:
        if root in state:
            continue
        state[root] = 1
        path = [(root, iter(graph[root]))]  # a stack of our own: chains are long
        while path:
            node, rest = path[-1]
            for nxt in rest:
                if state.get(nxt) == 1:
                    return nxt
                if nxt not in state:
                    state[nxt] = 1
                    path.append((nxt, iter(graph[nxt])))
                    break
            else:
                state[node] = 2
                path.pop()
    return ""


def _detect_recursion(code: str, grammar: str | None = None) -> tuple[bool, str]:
    """Detect direct or mutual recursion across declarations, lambdas, and arrows."""
    hit = _find_recursion_cycle(_call_graph(_strip_strings_and_comments(code, grammar)))
    return (True, hit) if hit else (False, "")


def analyze(code: str, language: str = "python3") -> dict:
    """Estimate asymptotic complexity from the code's STRUCTURE.

    Loop counting and recursion detection come from a real parser
    (`codecalc.parsing`). They used to come from regexes, which counted the word
    "for" inside strings, comments and identifiers like `format()`, read a
    chained `.map().filter().reduce()` as three loops, and called a docstring
    mentioning a function's own name "recursion". tests/test_parsing_vs_regex.py
    holds the divergent cases with the correct answer for each.

    `analysis` in the result says which path produced the numbers, so a caller
    can tell a parse from a fallback instead of assuming.
    """
    facts = parsing.analyse(code, language)
    if facts.too_deep:
        # A pathologically nested source (GH #324, THE-1089: 4000-deep
        # parens raised an uncaught RecursionError before parsing.analyse
        # gained a depth cap) is refused rather than handed to the
        # regex-fallback path below. Every OTHER `parsed=False` reason (no
        # grammar for the language, a grammar that rejected the input)
        # still falls through to that fallback unchanged — this one is
        # different because running `_count_loops`/`_detect_recursion` over
        # thousands of characters of adversarial nesting would silently
        # produce a heuristic answer (typically "O(1), no loops") for input
        # that is not a normal program, which is worse than saying so.
        # RESOURCE_EXHAUSTED because depth is a ceiling here exactly the way
        # errors.classify() already treats a bare RecursionError elsewhere:
        # the remedy is to simplify the input, not to retry as-is.
        return errors.error_result(errors.RESOURCE_EXHAUSTED, facts.reason)
    if facts.parsed:
        loops, depth = facts.loops, facts.max_loop_depth
        recursive = bool(facts.recursive_functions)
        fn = facts.recursive_functions[0] if recursive else ""
        analysis = "tree-sitter"
    elif len(code) > MAX_FALLBACK_CHARS:
        return errors.error_result(
            errors.RESOURCE_EXHAUSTED,
            f"source is {len(code)} characters, over the {MAX_FALLBACK_CHARS} the "
            f"regex analyser reads ({facts.reason})")
    else:
        # No grammar for this language, or the parser rejected the input. Say so
        # rather than reporting a heuristic as though it were a parse.
        loops, depth = _count_loops(code, facts.grammar)
        recursive, fn = _detect_recursion(code, facts.grammar)
        analysis = "regex-fallback"

    # These two stay textual: "does this call a sort" and "does this use a hash
    # map" are library questions, not grammar ones, and a parser has no more
    # authority over them than a regex does.
    has_sort = bool(SORT_RE.search(code))
    has_hash = bool(HASH_RE.search(code))

    # base estimate
    if recursive:
        estimate = "O(2^n) — recursion detected"
        basis = f"recursive function '{fn}'"
    elif depth >= 2:
        estimate = f"O(n^{depth})"
        basis = f"{depth} nested loop levels ({loops} loop constructs)"
    elif loops >= 1:
        estimate = "O(n) — with sort: O(n log n)"
        basis = "1 loop level"
    elif has_sort and loops == 0:
        estimate = "O(n log n)"
        basis = "sorting call, no loops"
    else:
        estimate = "O(1)"
        basis = "no loops, no recursion"

    notes = []
    if has_sort:
        notes.append("sort/builtin detected (O(n log n) worst case)")
    if has_hash:
        notes.append("hash structures → average-case O(1) lookups")
    if loops == 0 and not recursive and not has_sort:
        notes.append("constant-time surface; may hide loops in library calls")

    if analysis == "regex-fallback" and facts.reason:
        notes.append(f"structural heuristic only ({facts.reason})")
    if facts.parsed and facts.has_error:
        notes.append("source has syntax errors; the parse is partial")

    result = {
        "ok": True,
        "estimate": estimate,
        "basis": basis,
        "loops": loops,
        "max_nesting": depth,
        "recursion": recursive,
        # TWO ORTHOGONAL FACTS, and only one of them was reported before.
        # `analysis` says how the source was READ — parsed by tree-sitter, or
        # guessed by regex when no grammar was available. `method` says whether
        # the answer was MEASURED at all, and it never was: this counts loops
        # and detects recursion. A caller could previously see
        # analysis="tree-sitter" and reasonably hear "we determined the
        # complexity", when the truth is "we read the structure accurately and
        # inferred from it". `benchmark` is the empirical counterpart and
        # reports method="empirical".
        "method": "static-estimate",
        "analysis": analysis,
        "grammar": facts.grammar,
        "functions": facts.functions if facts.parsed else [],
        "notes": notes,
    }

    return result


