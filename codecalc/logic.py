"""Logic layer: symbolic math (SymPy), truth tables, SMT solving (Z3).

sympy and z3 are imported lazily inside the functions that need them — they
are the two heaviest imports in the project (~600ms together), so lazy loading
keeps server startup and pure-execution calls fast on older machines.
"""

from __future__ import annotations

import functools
import itertools
from collections.abc import Callable

from . import errors, solver_process
from .guarded import guarded_call
from .optional import require
from .safe_expr import classify_unsafe, join_notes, names_alone, read_names, safe_parse
from .smt_screen import screen as screen_smt
from .z3_isolated import IsolatedZ3


def _sympy():
    """Lazy sympy import; returns the module."""
    return require("sympy")


def evaluate_expression(expression: str, **variables) -> dict:
    """Evaluate/simplify a math or boolean expression symbolically.

    The work runs in a process that can be KILLED (see `guarded`), because the
    screens below are denylists and a denylist cannot bound what it did not
    anticipate. Everything the screens do still happens — they are cheap, they
    give better error messages, and they stop hostile input before it reaches
    an evaluator at all — but the bound no longer depends on them being
    complete.
    """
    _warm_sympy()
    return guarded_call(_evaluate_expression, expression, **variables)


@functools.cache
def _warm_sympy() -> None:
    """Touch the lazy paths ONCE, in the parent, before anything is forked.

    Measured, and the reason this exists: guarding made `2+2` take 291ms
    against 0.68ms unguarded, while a HARDER expression cost only 19ms more.
    Backwards, and the explanation is that SymPy imports submodules lazily and
    caches them. In a forked child that warming happens, is used once, and dies
    with the child — so every call re-imported, and the first call paid the
    most because it warmed the most.

    Doing it here means children inherit a warm parent through copy-on-write
    and pay for none of it. It runs the same path a real call takes rather than
    importing a list of module names, because what needs warming is whatever
    simplify/expand actually reach, which is not something to guess at.
    """
    try:
        # A REPRESENTATIVE SET, not one expression. Warming with "1+1" alone
        # left `sin(x)**2 + cos(x)**2` at 196ms of overhead, because trig
        # simplification pulls in modules arithmetic never touches and each
        # child was importing them again. These cover the paths the tool is
        # actually asked for: integer arithmetic, polynomial expansion, trig
        # identities and radicals.
        for _seed in ("1+1", "x**2 + 2*x + 1", "sin(x)**2 + cos(x)**2", "sqrt(8)"):
            _evaluate_expression(_seed)
    except Exception:
        # Warming is an optimisation. A failure here must not take out the call
        # the user actually made — that one runs guarded a moment later and
        # will report its own error properly.
        pass


def _evaluate_expression(expression: str, **variables) -> dict:
    """The actual evaluation. Runs inside the guard, never called directly."""
    if len(expression) > _MAX_EXPR_LEN:
        return {"ok": False, "error": f"expression too long (max {_MAX_EXPR_LEN} chars)"}
    # parse_expr EVALUATES what it parses, and its default global_dict is
    # populated from vars(builtins) on purpose — 967 names on sympy 1.14.0,
    # __import__ among them. The length cap above bounds work, not reach:
    # `__import__('os').system('id')` is 31 characters. See safe_expr. A
    # SUCCESSFUL block is a policy refusal, not a codecalc defect —
    # but the screen returns TWO different kinds of "no" (a jail refusal like
    # `__import__` vs a heavy-argument ceiling like `factorial(100000)`, see
    # classify_unsafe's own comment), so the code is chosen from WHICH kind
    # this is rather than assumed.
    #
    # this used to hand-roll its own copy of classify_unsafe ->
    # parse_expr(evaluate=False) -> reject_explosive -> parse_expr — the same
    # three steps `safe_parse` now does in one place. `local_dict=variables`
    # carries this function's own **variables kwargs through unchanged (the
    # one thing `_parse_solve_piece`/`_parse_entry` never needed, which is
    # why `safe_parse` grew that parameter).
    sp = _sympy()
    notes: list = []
    expr, _err = safe_parse(expression, local_dict=variables, notes=notes)
    if _err:
        _category, _message = _err
        return errors.error_result(errors.code_for_safe_expr_category(_category), _message)
    note, refusal = read_names([expression], bound=variables)
    if refusal:
        return errors.error_result(errors.VALIDATION, refusal)

    # NOT EVERY SymPy CALL RETURNS A SymPy OBJECT. `nextprime(100)` returns a
    # plain int, `primefactors(60)` and `divisors(12)` return lists, and
    # `factorint(60)` returns a dict. The code below assumed `.is_number` and
    # `sp.simplify`, so every one of those ordinary, entirely legitimate
    # queries crashed the tool with an uncaught AttributeError:
    #
    #     nextprime(100)   -> 'int' object has no attribute 'is_number'
    #     primefactors(60) -> 'list' object has no attribute 'replace'
    #
    # They are answered here rather than merely not-crashing: the value IS the
    # result, there is just nothing to simplify.
    if not isinstance(expr, sp.Basic):
        return {
            "ok": True,
            "expression": str(expr),
            "simplified": str(expr),
            "type": type(expr).__name__,
            "value": str(expr),
            **join_notes(notes, note),
        }

    # Building the result is itself unbounded work, and it used to sit outside
    # any try: `factorial(99999)` parsed fine and then raised
    # `ValueError: Exceeds the limit (4300 digits) for integer string
    # conversion` out of str(expr), from inside SymPy's printer. The tool
    # CRASHED rather than returning the {"ok": False, "error": ...} shape every
    # other path uses, so a caller saw a transport-level failure instead of a
    # result. The bounds above make that far less reachable; this makes it
    # survivable when it is reached anyway.
    try:
        result = {
            "ok": True,
            "expression": str(expr),
            "simplified": str(sp.simplify(expr)),
            "type": str(type(expr).__name__),
        }
        if expr.is_number:
            result["value"] = str(expr.evalf(12))
        result.update(join_notes(notes, note))
    except _RESOURCE_ERRORS as exc:
        return {"ok": False,
                "error": f"expression exceeded a resource limit while evaluating: {errors.describe(exc)}"}
    try:
        result["expanded"] = str(sp.expand(expr))
    except Exception:
        # Expanded form is supplementary; simplified result suffices if expand fails.
        pass
    return result


#: Raised when an expression is well-formed and simply too big. Distinguished
#: from a parse error because the caller's fix is different: this one means
#: "ask for less", not "fix your syntax".
#:
#: RecursionError is in here because a deeply nested expression exhausts the
#: interpreter stack inside SymPy's own recursion, and OverflowError because
#: float conversion of a large exact value raises rather than returning inf.
_RESOURCE_ERRORS = (ValueError, RecursionError, OverflowError, MemoryError)


_MAX_VARS = 16          # 2^16 = 65536 rows ceiling for truth tables
_MAX_EXPR_LEN = 2000    # cap on expression size (sympy/parser DoS guard)


def _tokenize(text: str) -> list[str]:
    """Tokenize a boolean expression: identifiers, parens, and keyword ops."""
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c.isalpha() or c == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            tokens.append(text[i:j].lower())
            i = j
        elif c == "(" or c == ")":
            tokens.append(c)
            i += 1
        else:
            raise ValueError(f"unexpected character {c!r} at position {i}")
    return tokens


class _BoolParser:
    """Recursive-descent parser for boolean expressions. NO eval — the input
    is parsed into an AST and evaluated by walking the tree. The old
    implementation used eval() with a restricted globals dict, which was
    escapable via `().__class__.__base__.__subclasses__()` (host RCE)."""

    _OPS: frozenset = frozenset({"and", "or", "not", "xor", "implies", "iff"})
    #: Parenthesis-nesting cap. Each "(" recurses through six mutually
    #: recursive _parse_* methods before reaching _parse_primary again, so
    #: `"(" * 999 + "a" + ")" * 999` (1999 chars — under _MAX_EXPR_LEN, so
    #: the length guard never fires) drove ~6000 stack frames and raised a
    #: bare RecursionError out of truth_table. This is comfortably below
    #: CPython's default recursion limit even with the six-frame multiplier,
    #: so the tool's own bound is what fires, not the interpreter's.
    _MAX_NESTING = 100

    def __init__(self, text: str):
        self.tokens = _tokenize(text)
        self.pos = 0
        self._depth = 0

    def parse(self) -> tuple:
        if not self.tokens:
            raise ValueError("empty expression")
        node = self._parse_iff()
        if self.pos != len(self.tokens):
            raise ValueError(f"unexpected token {self.tokens[self.pos]!r}")
        return node

    def _peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _parse_iff(self):
        node = self._parse_implies()
        while self._peek() == "iff":
            self.pos += 1
            node = ("iff", node, self._parse_implies())
        return node

    def _parse_implies(self):
        # Right-associative: `a implies b implies a` means `a -> (b -> a)`,
        # the conventional reading. A `while` loop here (as `_parse_iff`
        # above genuinely wants, since `iff` IS associative) folds LEFT
        # instead: `(a -> b) -> a`, which is Peirce's formula — a different,
        # non-tautologous statement for the example above. Recursing on the
        # right operand instead of looping builds the tree right-associated.
        node = self._parse_xor()
        if self._peek() == "implies":
            self.pos += 1
            node = ("implies", node, self._parse_implies())
        return node

    def _parse_xor(self):
        node = self._parse_or()
        while self._peek() == "xor":
            self.pos += 1
            node = ("xor", node, self._parse_or())
        return node

    def _parse_or(self):
        node = self._parse_and()
        while self._peek() == "or":
            self.pos += 1
            node = ("or", node, self._parse_and())
        return node

    def _parse_and(self):
        node = self._parse_not()
        while self._peek() == "and":
            self.pos += 1
            node = ("and", node, self._parse_not())
        return node

    def _parse_not(self):
        if self._peek() == "not":
            self.pos += 1
            return ("not", self._parse_not())
        return self._parse_primary()

    def _parse_primary(self):
        tok = self._peek()
        if tok == "(":
            self.pos += 1
            self._depth += 1
            if self._depth > self._MAX_NESTING:
                raise ValueError(f"expression nesting too deep (max {self._MAX_NESTING})")
            node = self._parse_iff()
            self._depth -= 1
            if self._peek() != ")":
                raise ValueError("missing closing parenthesis")
            self.pos += 1
            return node
        if tok == "true":
            self.pos += 1
            return ("const", True)
        if tok == "false":
            self.pos += 1
            return ("const", False)
        if tok is not None and tok not in self._OPS:
            self.pos += 1
            return ("var", tok)
        raise ValueError(f"unexpected token {tok!r}")


def _eval_bool(node: tuple, env: dict[str, bool]) -> bool:
    op = node[0]
    if op == "const":
        return node[1]
    if op == "var":
        if node[1] not in env:
            raise ValueError(f"unknown variable {node[1]!r}")
        return env[node[1]]
    if op == "not":
        return not _eval_bool(node[1], env)
    if op == "and":
        return _eval_bool(node[1], env) and _eval_bool(node[2], env)
    if op == "or":
        return _eval_bool(node[1], env) or _eval_bool(node[2], env)
    if op == "xor":
        return _eval_bool(node[1], env) != _eval_bool(node[2], env)
    if op == "implies":
        return (not _eval_bool(node[1], env)) or _eval_bool(node[2], env)
    if op == "iff":
        return _eval_bool(node[1], env) == _eval_bool(node[2], env)
    raise ValueError(f"unknown operator {op!r}")


def _collect_vars(node: tuple) -> set[str]:
    if node[0] == "var":
        return {node[1]}
    if node[0] == "const":
        return set()
    if node[0] == "not":
        return _collect_vars(node[1])
    return _collect_vars(node[1]) | _collect_vars(node[2])


def truth_table(expression: str) -> dict:
    """Build the truth table for a boolean expression (and/or/not/xor/implies/iff).

    Parsed with a recursive-descent parser — user input is NEVER eval'd, so no
    code execution is possible from the expression (CVE fix: the old eval-based
    implementation allowed host RCE via __subclasses__()).
    """
    if len(expression) > _MAX_EXPR_LEN:
        return {"ok": False, "error": f"expression too long (max {_MAX_EXPR_LEN} chars)"}
    try:
        tree = _BoolParser(expression).parse()
    except ValueError as exc:
        return {"ok": False, "error": f"parse error: {exc}"}
    except RecursionError as exc:
        # The nesting cap on `(` above should catch this first, but it is a
        # cap on ONE recursive path (parenthesis depth); this is the
        # backstop for any other input shape that recurses too deep, same
        # spirit as the length cap two lines up.
        return {"ok": False, "error": f"expression too deeply nested to parse: {exc}"}

    vars_ = sorted(_collect_vars(tree))
    if len(vars_) > _MAX_VARS:
        return {
            "ok": False,
            "error": f"too many variables ({len(vars_)} > {_MAX_VARS}); table would have 2^{len(vars_)} rows",
        }

    if not vars_:
        val = _eval_bool(tree, {})
        return {
            "ok": True, "expression": expression, "variables": [],
            "row_count": 1, "rows": [{"result": val}],
            "satisfiable": val, "tautology": val,
        }

    rows = []
    for combo in itertools.product([False, True], repeat=len(vars_)):
        env = dict(zip(vars_, combo))
        rows.append(env | {"result": _eval_bool(tree, env)})

    return {
        "ok": True,
        "expression": expression,
        "variables": vars_,
        "row_count": len(rows),
        "rows": rows,
        "satisfiable": any(r["result"] for r in rows),
        "tautology": all(r["result"] for r in rows),
    }


def z3_check(smt2: str, timeout_ms: int = 5000) -> dict:
    """Check satisfiability of an SMT-LIB2 script; return sat/unsat/unknown + model.

    An EMPTY script is not a satisfiable one. z3 answers `sat` for a script with
    no constraints, which is vacuously true and a terrible thing to hand back:
    empty input, whitespace, a comment, and a script missing `(check-sat)` all
    returned `{"ok": true, "result": "sat"}`. A caller whose generator produced
    nothing — or who forgot the check — was told YES. `truth_table` has always
    rejected an empty expression; this now matches it.

    The script is screened here and runs in a process of its own (see
    `solver_process`), which bounds its memory and the whole of its time;
    `timeout_ms` is the solving part.
    """
    refusal = screen_smt(smt2 or "")
    if refusal is not None:
        return refusal
    return solver_process.run("z3_check", {"smt2": smt2, "timeout_ms": timeout_ms},
                              solving_seconds=timeout_ms / 1000)


def _z3_check(smt2: str, timeout_ms: int, solving: Callable[[], None]) -> dict:
    """The check itself. Runs in the solver process, never called directly.
    `solving` is called once the script has been read.
    """
    try:
        z3 = IsolatedZ3(require("z3"))
        solver = z3.Solver()
        solver.set("timeout", timeout_ms)
        solver.from_string(smt2)
        solving()
        verdict = solver.check()
        model = None
        if verdict == z3.sat:
            m = solver.model()
            model = {str(d): str(m[d]) for d in m}
        elif verdict == z3.unsat:
            core = None
            try:
                core = [str(c) for c in solver.unsat_core()]
            except Exception:
                # Some solver configurations do not populate an unsat core; report None.
                pass
            model = {"unsat_core": core}
        return {
            "ok": True,
            "result": str(verdict),
            "model": model,
            "assertions": len(solver.assertions()),
            # Evidence for codecalc/grades.py: WHICH engine decided
            # this and within WHAT bound. Recorded here because z3_check is
            # the only place that knows either — grades.py only reads them.
            "engine": f"z3 {z3.get_version_string()}",
            "timeout_ms": timeout_ms,
        }
    except MemoryError:
        raise  # the worker reports it as the memory limit
    except Exception as exc:
        return {"ok": False, "error": f"z3 error: {exc}"}


def _parse_solve_piece(piece: str, evaluate: bool, alone: frozenset, notes: list):
    """Parse one already-`classify_unsafe`-clean piece of a solve_linear
    system through the same safe pipeline `_evaluate_expression` uses:
    `parse_expr(global_dict=safe_global_dict())` instead of bare `sp.sympify`,
    with `reject_explosive` run on the unevaluated shape before anything is
    computed.

    `classify_unsafe` refuses `.`/`[`/leading-underscore/string-literal
    syntax, but a screened, non-denylisted NAME can still be a live Python
    builtin: `input`/`breakpoint`/`quit` carry none of that syntax. A plain
    `sp.sympify(piece)` parses with SymPy's DEFAULT global_dict (`vars(
    builtins)` copied in), so `sympify("input()")` called the REAL `input()`
    — reading the child's stdin, shared fd 0 with a stdio MCP server — and
    `sympify("breakpoint()")` dropped into pdb and hung the child until the
    wall clock killed it. `safe_global_dict()` has no Python builtins in it,
    so parsing through it turns an undefined name into a harmless symbolic
    Function or a clean parse error instead of a live call.

    Separately, `evaluate=False` on the parse (cheap: 1ms on a power tower)
    lets `reject_explosive` inspect the shape BEFORE any arithmetic runs, so
    `9**9**9**9` is refused in milliseconds instead of burning CPU seconds
    (and eventually the 15s guarded_call timeout) evaluating it blind.

    Mirrors `linalg._parse_entry`'s per-cell version of the same fix;
    this is solve_linear's per-piece version.

    Returns (parsed value, error dict); exactly one of the two is not None.
    `evaluate` selects whether the returned value is the unevaluated shape
    (matching the original `sp.sympify(raw, evaluate=False)` path) or a
    freshly-reparsed, evaluated value (matching the original bare
    `sp.sympify(lhs)` / `sp.sympify(rhs)` default-evaluate path).

    delegates to the shared `safe_expr.safe_parse`, which runs
    exactly these steps (`classify_unsafe` is re-run here too, redundantly
    but harmlessly, since the piece is already screened by the caller before
    this is reached — see `_solve_linear` below). Kept as a thin wrapper so
    this function's existing `(value, error dict)` return shape —
    `errors.RESOURCE_EXHAUSTED` on an explosive shape, no `code` key on a
    plain parse error (left for `ensure_code`'s message-match fallback, same
    as before this change) — does not change for `_solve_linear`'s callers.
    """
    value, err = safe_parse(piece, evaluate=evaluate, alone=alone, notes=notes)
    if err is None:
        return value, None
    category, message = err
    if category == "ceiling":
        return None, errors.error_result(errors.RESOURCE_EXHAUSTED, message)
    if category == "security":
        # Unreachable in normal use — the piece is already classify_unsafe-
        # clean by the time `_solve_linear` calls this — kept as a correct
        # fallback rather than silently mapping it wrong to a bare error.
        return None, errors.error_result(errors.PERMISSION_DENIED, message)
    # A parse error (category "validation"): the pre-889 shape for this path
    # carried no explicit code, left for ensure_code's message-match fallback.
    # That fallback only knows SymPy's own errors; a refusal over how a name
    # reads (safe_expr._make_explicit) would come out as `internal`.
    if not message.startswith("parse error"):
        return None, errors.error_result(errors.VALIDATION, message)
    return None, {"ok": False, "error": message}


def _solve_linear(system: str, variables: str | list[str]) -> dict:
    """Solve a ';'-separated system of equations ('x + y = 10; x - y = 2')."""
    try:
        # The DoS length cap, same as _evaluate_expression and truth_table above
        #. solve_linear reached sp.sympify below with only classify_unsafe
        # (a safety screen, not a length gate), so a 120k-char system blew the
        # parser's recursion limit and rode the "stack overflow" message hint to
        # resource_exhausted — the fragile, interpreter-wording-dependent path the
        # cap exists to eliminate. Cap the whole system string before any parse.
        if len(system) > _MAX_EXPR_LEN:
            return {"ok": False, "error": f"expression too long (max {_MAX_EXPR_LEN} chars)"}
        sp = _sympy()
        if isinstance(variables, str):
            variables = [v.strip() for v in variables.split(",") if v.strip()]
        # sp.symbols("x") returns a bare Symbol, not a 1-tuple —
        # only a MULTI-name string ("x,y") or a trailing comma ("x,") gets a
        # tuple back. `list(syms)` below then raised `'Symbol' object is not
        # iterable` for the single-variable case, which is not a rare shape:
        # it is the ordinary `solve_linear('2*x = 4', 'x')` call. `seq=True`
        # makes symbols() always return a sequence, one name or many, so
        # every downstream `list(syms)` / iteration is uniform.
        syms = sp.symbols(",".join(variables), seq=True)
        sides = [side for raw in system.split(";") for side in raw.strip().split("=", 1)]
        asked = [str(s) for s in syms]
        alone = names_alone(sides, asked)
        eqs, notes = [], []
        for raw in system.split(";"):
            raw = raw.strip()
            if not raw:
                continue
            # Screened per PIECE: this splits on ';' and '=' before sympify,
            # and the screen refuses both, so the whole system string would
            # never pass. What reaches the parser is what must be checked.
            if "=" in raw:
                lhs, rhs = raw.split("=", 1)
                for _part in (lhs, rhs):
                    _cls = classify_unsafe(_part)
                    if _cls:
                        return errors.error_result(
                            errors.code_for_safe_expr_category(_cls[0]), _cls[1])
                lhs_val, err = _parse_solve_piece(lhs, evaluate=True, alone=alone, notes=notes)
                if err:
                    return err
                rhs_val, err = _parse_solve_piece(rhs, evaluate=True, alone=alone, notes=notes)
                if err:
                    return err
                eqs.append(sp.Eq(lhs_val, rhs_val))
            else:
                _cls = classify_unsafe(raw)
                if _cls:
                    return errors.error_result(
                        errors.code_for_safe_expr_category(_cls[0]), _cls[1])
                val, err = _parse_solve_piece(raw, evaluate=False, alone=alone, notes=notes)
                if err:
                    return err
                eqs.append(val)
        names, refusal = read_names(sides, asked)
        if refusal:
            return errors.error_result(errors.VALIDATION, refusal)
        sol = sp.solve(eqs, list(syms), dict=True)
        # A variable the caller ASKED for and the system does not constrain is
        # dropped by sympy without comment: solve("x+y=10; x-y=2", "x, y, z")
        # returned {x: 6, y: 4}, count 1, and never mentioned z. Naming the
        # unsolved ones turns a silently partial answer into a stated one.
        requested = [str(s) for s in (syms if isinstance(syms, (list, tuple)) else [syms])]
        solved = {k for s in sol for k in map(str, s)}
        unsolved = [v for v in requested if v not in solved]
        out = {"ok": True, "solutions": [str(s) for s in sol], "count": len(sol)}
        if unsolved and sol:
            out["unsolved"] = unsolved
            notes.append(f"the system does not determine {', '.join(unsolved)}; "
                         f"the solution covers the remaining variable(s) only")
        return {**out, **join_notes(notes, names)}
    except Exception as exc:
        return {"ok": False, "error": errors.describe(exc)}


def solve_linear(system: str, variables: str | list[str]) -> dict:
    """Solve a system of equations for the named variables.

    Despite the name (kept for compatibility — see server.py's `symbolic`
    docstring, GH #329), this reaches sympy's general `solve()`, so
    non-linear polynomial systems ('x**2 + y**2 = 5; x - y = -1') work the
    same way as linear ones ('x + y = 10; x - y = 2').

    Guarded (#84): the body is unchanged, it just runs somewhere the parent can
    kill it. Warmed through the same set evaluate_expression uses, because both
    reach SymPy's core solving and simplification paths.
    """
    _warm_sympy()
    return guarded_call(_solve_linear, system, variables)
