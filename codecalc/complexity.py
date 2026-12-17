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

from . import errors, parsing

LOOP_RE = re.compile(
    r"\b(?:for|while|foreach|until|loop|repeat)\b(?!\s*=[^=])"
    r"|\bfor\s*\("          # C-style for(
    r"|\.forEach\(|\.map\(|\.filter\(|\.reduce\("   # JS/iterable methods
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


def _scan_block_comment(code: str, start: int) -> tuple[str, int]:
    """Blank a /* ... */ block comment, preserving internal newlines."""
    end = code.find("*/", start + 2)
    stop = len(code) if end == -1 else end + 2
    chunk = code[start:stop]
    return "".join("\n" if c == "\n" else " " for c in chunk), stop


def _strip_strings_and_comments(code: str) -> str:
    """Replace strings and comments with spaces while keeping line breaks and indents."""
    out: list[str] = []
    i = 0
    n = len(code)
    while i < n:
        if code.startswith(('"""', "'''"), i):
            blk, i = _scan_quoted(code, i, code[i : i + 3])
            out.append(blk)
        elif code[i] in ('"', "'", "`"):
            blk, i = _scan_quoted(code, i, code[i])
            out.append(blk)
        elif code[i] == "#" or code.startswith("//", i):
            end = code.find("\n", i)
            i = n if end == -1 else end
        elif code.startswith("/*", i):
            blk, i = _scan_block_comment(code, i)
            out.append(blk)
        else:
            out.append(code[i])
            i += 1
    return "".join(out)


def _skip_parens(text: str, open_idx: int) -> int:
    """Return index just after the ')' matching text[open_idx]."""
    depth = 1
    i = open_idx + 1
    while i < len(text) and depth > 0:
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
        i += 1
    return i


def _collapse_iterator_chains(text: str) -> str:
    """Collapse fluent .map().filter().reduce() chains into one marker while keeping inner calls."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        m = _ITER_METHOD_RE.search(text, i)
        if not m:
            out.append(text[i:])
            break
        out.append(text[i : m.start()])
        end = _skip_parens(text, m.end() - 1)
        inner = _collapse_iterator_chains(text[m.end() : end - 1])
        out.append(".map(" + inner + ")")
        j = end
        while j < n:
            while j < n and text[j] in " \t":
                j += 1
            nxt = _ITER_METHOD_RE.match(text, j)
            if not nxt:
                break
            nxt_end = _skip_parens(text, nxt.end() - 1)
            nxt_inner = _collapse_iterator_chains(text[nxt.end() : nxt_end - 1])
            if nxt_inner.strip():
                out.append("(" + nxt_inner + ")")
            j = nxt_end
        i = j
    return "".join(out)


def _count_loops(code: str) -> tuple[int, int]:
    """Return (loop_count, max_nesting_depth) via brace- and indentation-aware scan."""
    cleaned = _strip_strings_and_comments(code)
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


def _extract_brace_body(code: str, brace_idx: int) -> str:
    """Return interior slice of the balanced {...} block starting at brace_idx."""
    depth = 1
    i = brace_idx + 1
    while i < len(code) and depth > 0:
        if code[i] == "{":
            depth += 1
        elif code[i] == "}":
            depth -= 1
        i += 1
    return code[brace_idx + 1 : max(brace_idx + 1, i - 1)]


def _extract_indented_body(code: str, sig_end: int, line_indent: int) -> str:
    """Return lines below sig_end indented strictly deeper than line_indent."""
    nl = code.find("\n", sig_end)
    if nl == -1:
        return code[sig_end:]
    after = code[sig_end:nl].strip()
    lines: list[str] = [after] if after and after != ":" else []
    for raw in code[nl + 1 :].splitlines():
        if not raw.strip():
            lines.append(raw)
            continue
        ind = len(raw) - len(raw.lstrip())
        if ind <= line_indent:
            break
        lines.append(raw)
    return "\n".join(lines)


def _extract_functions(cleaned: str) -> list[tuple[str, str]]:
    """Collect (name, body) pairs for defs, brace functions, lambdas, and arrows."""
    funcs: list[tuple[str, str]] = []
    for m in RECURSION_RE.finditer(cleaned):
        name = m.group(2) or m.group(3)
        if not name:
            continue
        ls = cleaned.rfind("\n", 0, m.start()) + 1
        ind = len(cleaned[ls : m.start()]) - len(cleaned[ls : m.start()].lstrip())
        sig_end = _skip_parens(cleaned, cleaned.find("(", m.start()) or m.end() - 1)
        nl = cleaned.find("\n", sig_end)
        hdr_tail = cleaned[sig_end : len(cleaned) if nl == -1 else nl]
        if "{" in hdr_tail:
            body = _extract_brace_body(cleaned, cleaned.find("{", sig_end))
        else:
            body = _extract_indented_body(cleaned, sig_end, ind)
        funcs.append((name, body))
    for raw in cleaned.splitlines():
        for rx in (_LAMBDA_DECL_RE, _ARROW_DECL_RE):
            lm = rx.match(raw)
            if lm:
                funcs.append((lm.group(1), raw[lm.end() :]))
    return funcs


def _find_recursion_cycle(graph: dict[str, set[str]]) -> str:
    """Return the first function name involved in a direct or mutual call cycle."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def dfs(node: str) -> str:
        state[node] = 1
        for nxt in graph.get(node, ()):
            if state.get(nxt) == 1:
                return nxt
            if state.get(nxt, 0) == 0:
                hit = dfs(nxt)
                if hit:
                    return hit
        state[node] = 2
        return ""

    for fn in graph:
        if state.get(fn, 0) == 0:
            hit = dfs(fn)
            if hit:
                return hit
    return ""


def _detect_recursion(code: str) -> tuple[bool, str]:
    """Detect direct or mutual recursion across declarations, lambdas, and arrows."""
    cleaned = _strip_strings_and_comments(code)
    funcs = _extract_functions(cleaned)
    if not funcs:
        return False, ""
    names = [fn for fn, _ in funcs]
    graph: dict[str, set[str]] = {fn: set() for fn in names}
    call_patterns = {callee: re.compile(rf"\b{re.escape(callee)}\s*\(") for callee in names}
    for fn, body in funcs:
        for callee, pat in call_patterns.items():
            if pat.search(body):
                graph[fn].add(callee)
    hit = _find_recursion_cycle(graph)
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
    else:
        # No grammar for this language, or the parser rejected the input. Say so
        # rather than reporting a heuristic as though it were a parse.
        loops, depth = _count_loops(code)
        recursive, fn = _detect_recursion(code)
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
    elif loops == 1:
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


