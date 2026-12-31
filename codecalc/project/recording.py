"""Cases for a shared project: what the original function really does.

    inputs = [*inputs_from_tests(tests, spec).inputs, *edge_inputs(spec), *generated_inputs(spec, 40, seed)]
    with db.transaction() as tx:
        saved = saved_split(tx, unit)    # what agents have seen of it before
    plan = record(unit, inputs, saved=saved)  # runs the original; sends nothing
    plan.preview()                       # every value that would be sent, for the person only
    plan = mask_field(plan, (0, "email"))
    confirmed = confirm(plan, digest)    # the digest the person was shown
    with db.transaction() as tx:
        save(tx, confirmed)

NOTHING IS SENT BEFORE A PERSON CONFIRMS. `save` is the only function that writes
cases, and it takes a ConfirmedPlan, which only `confirm` makes. A plan holds
encoded text (values.py), never live objects, and `save` works out the digest
again from exactly what it writes, so a plan that changed since is refused.

THE ORIGINAL IS UNTRUSTED. It runs only in codecalc's sandbox, through
function_check, with the network blocked. Where the host cannot block it, the
plan says so (`unenforced`). Its tests are parsed and never run.

A CASE IS ALWAYS SOMETHING THE ORIGINAL DID. Masking changes an input and then
runs the original on it again; nobody edits an expected result. A result that the
judge could never call a match (an error of kind "other", an integer that may be
rounded) is left out, with the reason, because a full pass needs every case.

AN ANSWER HAS TO COME FROM THE INPUTS ALONE. The original runs again in another
order, alone, many times over, and with another clock, time zone and folders
(_measure). What differs is refused. Some dependence cannot be found this way, and
the preview says that too.

An error is recorded as its kind only. In Go, Rust and Elixir the program in the
sandbox compares the message with the names of the kinds; no message is ever sent.
The text of a failure to compile or load can appear in `left_out`, which stays here.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import itertools
import json
import math
import random
import re
import secrets
import time
import weakref
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal
from uuid import UUID

from codecalc import errors as codes
from codecalc import function_check as fc
from codecalc.function_check import FunctionSpec
from codecalc.values import ErrorValue, FloatRule, decode, encode

from . import record as rows
from .database import Tx, to_json
from .errors import ProjectError

#: Distinct inputs one unit may have, and the longest input or result, in characters.
MAX_INPUTS = 1000
MAX_TEXT = 64 * 1024

#: Cases in one program. Few enough that one cut output does not cost them all.
_CHUNK = 50

#: Seconds between the first and last run, so a clock read in whole seconds moves
#: where it cannot be set.
_CLOCK_GAP_S = 1.1

#: How many inputs run in a program of their own: all of them up to this, else a
#: random sample. Fewer where each program has to be compiled or starts slowly.
_ALONE = 20
_ALONE_SLOW = 8

#: The repeats. Python picks the order of a set once for each process, so it gets
#: many programs; the others pick in the middle of one, so they get many calls. A
#: Go map of two comes out in the rarer order about once in eight.
_PYTHON_PROGRAMS = 12
_CALLS_EACH = 40

#: What one program of repeats may hold: calls, characters of code and of output.
_REPEAT_CALLS, _REPEAT_CODE, _REPEAT_OUTPUT = 1000, 200_000, 40_000

LIMITS = (
    "Codecalc cannot find every answer that depends on the date, on chance or on this computer: one that "
    "changes rarely, or only on another computer, can still be among these."
)

_MAX_TRAPS = 3

#: In a mask_field path: every element of a list, or every value of a map.
EACH: Any = type("EACH", (), {"__repr__": lambda self: "EACH"})()

#: mask_field's default replacement: a stand-in of the same type.
PLACEHOLDER: Any = type("PLACEHOLDER", (), {"__repr__": lambda self: "PLACEHOLDER"})()

InputOrigin = Literal["real", "generated", "edge"]


class PlanRefused(ProjectError):
    """The plan is not the one that was confirmed, or cannot be changed that way."""

    code = codes.VALIDATION


class AlreadyShown(ProjectError):
    """The plan holds back `count` inputs that agents could already see."""

    code = codes.VALIDATION

    def __init__(self, count: int) -> None:
        super().__init__(
            f"{count} held-back case(s) have an input that was visible before; record again with saved=saved_split(tx, unit)"
        )
        self.count = count


class HeldBackBefore(ProjectError):
    """The plan shows `count` inputs to agents that were held back from them, and does
    not name them as inputs that the owner agreed to show."""

    code = codes.VALIDATION

    def __init__(self, count: int) -> None:
        super().__init__(
            f"{count} visible case(s) have an input that was held back before; record again with "
            "saved=saved_split(tx, unit), and also with show_held_back=True if agents may see them from now on"
        )
        self.count = count


class ChangedMeanwhile(ProjectError):
    """The function is not recorded as it was when the person looked. Nothing was
    saved: a yes to what was shown is no yes to what is there now."""

    code = codes.VALIDATION

    def __init__(self) -> None:
        super().__init__("somebody else recorded this function meanwhile, so what was shown is out of date. Nothing was "
                         "saved. Record it again")


class ExistingCases(ProjectError):
    """The unit has `count` cases that the plan does not. Saving removes them only
    with `replace_existing=True`."""

    code = codes.VALIDATION

    def __init__(self, count: int) -> None:
        super().__init__(
            f"this function already has {count} recorded case(s) that are not in the plan; "
            "pass replace_existing=True to remove them"
        )
        self.count = count


@dataclass(frozen=True)
class Unit:
    """The original function and where it lives. `spec.code` has to run by itself.
    It is never sent. `source_hash` is record.source_hash(spec.code). `first_line`
    is the line of the file where it starts."""

    project_id: UUID
    spec: FunctionSpec
    file_path: str
    git_commit: str
    source_hash: str
    position: int = 0
    depends_on: tuple[UUID, ...] = ()
    first_line: int = 1


@dataclass(frozen=True)
class Input:
    args: list[Any]
    origin: InputOrigin


@dataclass(frozen=True)
class FoundInputs:
    inputs: list[Input]
    #: (line in the test file, why the call could not be used)
    skipped: list[tuple[int, str]]


@dataclass(frozen=True)
class PlannedCase:
    """One case as it would be sent. `id` stays the same while a plan is edited,
    except for a trap, which is made again each time."""

    id: int
    input: str
    expected: str
    origin: rows.Origin
    held_back: bool = False
    #: Whether it also ran in a program of its own. Not sent.
    alone: bool = False
    #: Whether `record` made the input, to hold it back. Not sent.
    made: bool = False


@dataclass(frozen=True)
class LeftOut:
    """An input that is not in the plan, and why. Never sent."""

    input: str
    origin: str
    reason: str


@dataclass(frozen=True)
class SavedSplit:
    """What the project already says about a unit's inputs, from saved_split."""

    unit_id: UUID | None = None
    #: _shown_key of every input that was ever visible.
    shown: frozenset[str] = frozenset()
    #: (encoded input, origin) of the held-back cases.
    hidden: tuple[tuple[str, str], ...] = ()
    #: _shown_key of every input that was ever held back.
    held: frozenset[str] = frozenset()

    def was_shown(self, text: str) -> bool:
        return self.unit_id is not None and _shown_key(self.unit_id, text) in self.shown

    def was_held(self, text: str) -> bool:
        """And never visible, so agents have not seen it."""
        return self.unit_id is not None and not self.was_shown(text) and (
            _shown_key(self.unit_id, text) in self.held or text in dict(self.hidden))


@dataclass(frozen=True)
class Recorded:
    """All that `save` would replace, from `recorded`: the settings of the unit and
    its cases as (hash, encoded input, encoded answer, origin, hidden), in order."""

    unit_id: UUID | None = None
    source_hash: str = ""
    position: int = 0
    depends_on: tuple[UUID, ...] = ()
    float_rule: FloatRule = FloatRule()  # noqa: RUF009 - frozen, so one shared default is safe
    #: The rest that a save writes over: the types, the commit, and the two reports.
    others: tuple[str | None, ...] = ()
    cases: tuple[tuple[str, str, str, str, bool], ...] = ()

    def besides(self, plan: Plan) -> list[str]:
        """The cases that are not in the plan, for the PERSON to read: hidden ones too."""
        planned = {rows.case_hash(c.input, c.expected, c.origin, c.held_back) for c in plan.cases}
        return [_readable(plan.unit.spec.name, PlannedCase(0, given, answer, origin)) + (" (held back)" if hidden and origin != "trap" else "")
                for text, given, answer, origin, hidden in self.cases if text not in planned]


def _shown_key(unit_id: UUID, text: str) -> str:
    """As in migrations/m0004_shown_inputs.py."""
    return hashlib.sha256(f"{unit_id}:{text}".encode()).hexdigest()


@dataclass(frozen=True)
class _Settings:
    held_back: float
    seed: int
    timeout: int
    saved: SavedSplit
    #: The inputs that were held back before and that the owner agreed to show.
    #: Never more than those that were known when the owner said so.
    agreed: frozenset[str] = frozenset()

    def keeps_back(self, case: PlannedCase) -> bool:
        """Whether it was held back before and has to stay so."""
        return ((case.held_back or self.saved.was_held(case.input)) and case.input not in self.agreed
                and not self.saved.was_shown(case.input))


@dataclass(frozen=True)
class Plan:
    """What would be sent for one unit, and what the person should know about it.
    Editing one returns another; the old one stays as it was."""

    unit: Unit
    float_rule: FloatRule
    cases: tuple[PlannedCase, ...]
    #: Why the function cannot be recorded, or None. Sent; it never holds a value.
    not_recordable_reason: str | None
    #: Line ranges of the file that no case reaches. () only when everything was
    #: measured and reached; None when it was not measured. Sent.
    unexercised: tuple[tuple[int, int], ...] | None
    #: How `unexercised` was measured, or why it was not.
    coverage: str
    left_out: tuple[LeftOut, ...]
    warnings: tuple[str, ...]
    #: Limits the original ran without, in the executor's words.
    unenforced: tuple[str, ...]
    _settings: _Settings
    _masked: tuple[str, ...] = ()
    #: Warnings from running it, which stay while the plan is edited.
    _notes: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        return _digest(_content(self))

    def preview(self) -> dict[str, Any]:
        """Everything that would be sent under `sent`, and nothing else there.
        `digest` stands for exactly that. The rest stays on this machine.

        FOR THE PERSON ONLY. It holds the held-back cases and the traps, and an
        agent that sees them can write a port that passes without being right.
        Even the digest lets one check a guess. Give agents `agent_view()`."""
        content = _content(self)
        return {
            "sent": content,
            "digest": _digest(content),
            "readable": [
                {"id": c.id, "origin": c.origin, "held_back": c.held_back, "shows": _readable(self.unit.spec.name, c)}
                for c in self.cases
            ],
            "errors": "an error is sent as its kind only, never its message",
            "ran_alone": [c.id for c in _real(self) if c.alone],
            "limits": LIMITS,
            "left_out": [asdict(item) for item in self.left_out],
            "coverage": self.coverage,
            "warnings": list(self.warnings),
            "unenforced": list(self.unenforced),
        }

    def agent_view(self) -> dict[str, Any]:
        """The plan without anything that depends on hidden cases: not how many
        there are, nor the lines that no case reaches, the digest, the warnings
        or what was left out."""
        content = _content(self)
        del content["unexercised"], content["shown_after_held_back"]
        content["cases"] = [
            {name: case[name] for name in ("input", "expected", "origin")}
            for case in content["cases"] if not case["held_back"] and case["origin"] != "trap"
        ]  # fmt: skip
        return {"visible": content, "coverage": self.coverage, "limits": LIMITS}


def _content(plan: Plan) -> dict[str, Any]:
    """What `save` writes, and the only place that decides it."""
    unit = plan.unit
    return {
        "project_id": str(unit.project_id),
        "name": unit.spec.name,
        "params": list(unit.spec.params),
        "returns": unit.spec.returns,
        "file_path": unit.file_path,
        "git_commit": unit.git_commit,
        "source_hash": unit.source_hash,
        "position": unit.position,
        "depends_on": [str(other) for other in unit.depends_on],
        "float_rule": asdict(plan.float_rule),
        "not_recordable_reason": plan.not_recordable_reason,
        "unexercised": None if plan.unexercised is None else [list(lines) for lines in plan.unexercised],
        "cases": [
            {"input": c.input, "expected": c.expected, "origin": c.origin, "held_back": c.held_back} for c in plan.cases
        ],
        # Each one by name, so that a yes to the plan is a yes to these and to no other.
        "shown_after_held_back": sorted(
            c.input for c in _real(plan) if not c.held_back and c.input in plan._settings.agreed),
    }


def _digest(content: dict[str, Any]) -> str:
    text = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(text.encode("ascii")).hexdigest()


def _readable(name: str, case: PlannedCase) -> str:
    args = ", ".join(map(repr, decode(case.input)))
    expected = decode(case.expected)
    result = f"raises an error of kind {expected.kind}" if isinstance(expected, ErrorValue) else f"returns {expected!r}"
    return f"{name}({args}) {result}" + (" (deliberately wrong)" if case.origin == "trap" else "")


# ── inputs ──────────────────────────────────────────────────────────────────


def inputs_from_tests(test_code: str, spec: FunctionSpec) -> FoundInputs:
    """The inputs that a Python test file calls the function with, for a Python
    original. The file is parsed, not run, so only literal arguments are found,
    and literal rows of pytest.mark.parametrize. Everything else is in `skipped`.
    ValueError for another language or a file that does not parse."""
    function = fc._checked(spec)
    if function.language != "python3":
        raise ValueError(f"inputs can only be read from Python tests, not {function.language}; pass them yourself")
    tree, original = _parsed(test_code, "the test file"), _parsed(spec.code, "the function's code")
    names = next(
        ([a.arg for a in (*n.args.posonlyargs, *n.args.args)] for n in original.body
         if isinstance(n, ast.FunctionDef) and n.name == spec.name), [],
    )  # fmt: skip
    direct, modules = {spec.name}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                (direct if alias.name == spec.name else modules).add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            modules |= {alias.asname or alias.name for alias in node.names}

    def calls_it(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        if isinstance(node.func, ast.Attribute):
            return node.func.attr == spec.name and ast.unparse(node.func.value) in modules
        return isinstance(node.func, ast.Name) and node.func.id in direct

    found: list[Input] = []
    skipped: list[tuple[int, str]] = []
    done: set[ast.AST] = set()
    # Functions first: a call inside one may use the names of its parametrize rows.
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for scope in [*functions, tree]:
        calls = [n for n in ast.walk(scope) if calls_it(n) and n not in done]
        done.update(calls)
        tables = _parametrized(scope) if calls and scope is not tree else [{}]
        for call in calls:
            why = None
            for table in tables:
                try:
                    found.append(Input(_call_args(call, names, table, function), "real"))
                except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError) as exc:
                    why = str(exc) if type(exc) is ValueError and "malformed" not in str(exc) else "not all literals"
            if why:
                skipped.append((call.lineno, why))
    return FoundInputs(found, sorted(skipped))


def _parsed(code: str, what: str) -> ast.Module:
    try:
        return ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise ValueError(f"{what} is not Python that can be read: {type(exc).__name__}") from None


def _parametrized(function: ast.AST) -> list[dict[str, ast.expr]]:
    """One table of names for each combination of parametrize rows."""
    tables: list[dict[str, ast.expr]] = [{}]
    for mark in function.decorator_list:
        if not (isinstance(mark, ast.Call) and isinstance(mark.func, ast.Attribute) and mark.func.attr == "parametrize"
                and len(mark.args) >= 2 and isinstance(mark.args[1], (ast.List, ast.Tuple))):  # fmt: skip
            continue
        try:
            given = ast.literal_eval(mark.args[0])
        except (ValueError, TypeError):
            continue
        names = [n.strip() for n in given.split(",") if n.strip()] if isinstance(given, str) else list(given)
        # Only one name alone takes the row as it is. (Before pytest 9.1, "x," did too.)
        whole = isinstance(given, str) and "," not in given
        each = []
        for row in mark.args[1].elts:
            if isinstance(row, ast.Call) and isinstance(row.func, ast.Attribute) and row.func.attr == "param":
                cells = row.args
            else:
                cells = [row] if whole else getattr(row, "elts", [])
            if len(cells) == len(names):
                each.append(dict(zip(names, cells, strict=True)))
        combined = itertools.product(tables, each)
        tables = [{**a, **b} for a, b in itertools.islice(combined, MAX_INPUTS)] or tables
    return tables


def _call_args(call: ast.Call, names: list[str], table: dict[str, ast.expr], function: fc._Function) -> list[Any]:
    given = list(call.args)
    if any(isinstance(a, ast.Starred) for a in given) or any(k.arg is None for k in call.keywords):
        raise ValueError("the call uses * or **")
    by_name = {k.arg: k.value for k in call.keywords}
    while len(given) < len(names) and names[len(given)] in by_name:
        given.append(by_name.pop(names[len(given)]))
    if by_name or len(given) != len(function.params):
        raise ValueError("the call does not give exactly the declared parameters")
    cells = [table.get(a.id, a) if isinstance(a, ast.Name) else a for a in given]
    args = [_as_declared(ast.literal_eval(a), kind) for a, kind in zip(cells, function.params, strict=True)]
    function.literals(args)
    encode(args)
    return args


def _as_declared(value: Any, kind: fc._Type) -> Any:
    """Python tests write 1 for a float and a tuple for a list. The rest of
    codecalc does not mix them, so say what the declared type says."""
    if kind.name == "float" and type(value) is int and fc._is_float(value):
        return float(value)
    if kind.name == "list" and isinstance(value, (list, tuple)):
        return [_as_declared(item, kind.args[0]) for item in value]
    if kind.name == "map" and isinstance(value, dict):
        return {_as_declared(k, kind.args[0]): _as_declared(v, kind.args[1]) for k, v in value.items()}
    return value


_EDGES: dict[str, list[Any]] = {
    "int": [0, 1, -1, 2, 10, -10, 2**31 - 1, 2**31, -(2**31), 2**53 - 1, -(2**53) + 1],
    "float": [0.0, -0.0, 1.0, -1.0, 0.5, 0.1, -2.5, 1e16, 5e-324, 1.7976931348623157e308, math.inf, -math.inf, math.nan],
    "str": ["", "a", " ", "0", "Az 09", " a\t\n", "é", "e\u0301", "ß", "\u0130", "日本", "😀", '"\\'],
    "bytes": [b"", b"\x00", b"\xff", b"abc"],
    "bool": [False, True],
    "null": [None],
}


def edge_inputs(spec: FunctionSpec, *, languages: Iterable[str] | None = None) -> list[Input]:
    """Edge values for the declared types: each parameter goes through its own
    while the others stay plain. Only values that every one of `languages` can be
    given, because a case that a port cannot be given can never match. The default
    is every language that a function can be checked in."""
    function, others = fc._checked(spec), _others(spec, languages)
    edges = [_edges(kind) for kind in function.params]
    plain = [next((v for v in values if v), values[0]) for values in edges]
    tried = [list(plain)]
    for place, values in enumerate(edges):
        tried += [[*plain[:place], value, *plain[place + 1 :]] for value in values]
    tried += [[values[i % len(values)] for values in edges] for i in range(max(map(len, edges), default=0))]
    return _usable(tried, "edge", [function, *others])


def generated_inputs(
    spec: FunctionSpec, count: int, seed: int | str | None = None, *, languages: Iterable[str] | None = None
) -> list[Input]:
    """Up to `count` different random inputs of the declared types. `languages` is as
    for edge_inputs. The same seed gives the same inputs, held-back ones too, so
    leave it out except in tests: then nobody can work them out."""
    if type(count) is not int or not 0 <= count <= MAX_INPUTS:
        raise ValueError(f"count must be a whole number from 0 to {MAX_INPUTS}")
    function, others = fc._checked(spec), _others(spec, languages)
    rng = random.Random(secrets.randbits(128) if seed is None else seed)  # noqa: S311 - test inputs, not a key
    tried = [[_random_value(kind, rng, 0) for kind in function.params] for _ in range(count * 4)]
    return _usable(tried, "generated", [function, *others])[:count]


def _others(spec: FunctionSpec, languages: Iterable[str] | None) -> list[fc._Function]:
    """The function's types in each language that has them all."""
    found = []
    for language in fc._BUILDERS if languages is None else languages:
        try:  # nothing is run, so any name that every language accepts will do
            found.append(fc._checked(replace(spec, language=language, code="", name="f")))
        except ValueError:
            if languages is not None:
                raise
    return found


def _usable(tried: list[list[Any]], origin: InputOrigin, functions: list[fc._Function]) -> list[Input]:
    found: dict[str, Input] = {}
    for args in tried:
        try:
            for function in functions:
                function.literals(args)
            found.setdefault(encode(args), Input(args, origin))
        except ValueError:
            continue
    return list(found.values())


def _edges(kind: fc._Type) -> list[Any]:
    values: list[Any]
    if kind.name == "list":
        items = _edges(kind.args[0])
        values = [[], *([item] for item in items[:6]), items[1:4], [items[-1], items[0], items[-1]]]
    elif kind.name == "map":
        keys, items = _edges(kind.args[0]), _edges(kind.args[1])
        values = [{}, {keys[0]: items[0]}, dict(zip(keys[1:4], itertools.cycle(items[1:] or items), strict=False))]
    else:
        values = list(_EDGES[kind.name])
    return [*values, None] if kind.optional else values


def _random_value(kind: fc._Type, rng: random.Random, depth: int) -> Any:
    if kind.optional and rng.random() < 0.2:
        return None
    if kind.name == "int":
        limit = 10 ** rng.choice((1, 2, 3, 6, 12))
        return rng.randint(-limit, limit)
    if kind.name == "float":
        return rng.choice((round(rng.uniform(-100, 100), 2), rng.uniform(-1, 1), rng.uniform(-1e12, 1e12)))
    if kind.name == "str":
        return "".join(rng.choice("abcxyzABC019 .,-_éß日😀") for _ in range(rng.randint(0, 12)))
    if kind.name == "bytes":
        return rng.randbytes(rng.randint(0, 12))
    if kind.name == "bool":
        return rng.random() < 0.5
    size = rng.randint(0, 6 if depth == 0 else 3)
    if kind.name == "list":
        return [_random_value(kind.args[0], rng, depth + 1) for _ in range(size)]
    if kind.name == "map":
        return {_random_value(kind.args[0], rng, depth + 1): _random_value(kind.args[1], rng, depth + 1)
                for _ in range(size)}  # fmt: skip
    return None


# ── names that mean the result can change ───────────────────────────────────

_PYTHON_MODULES = {"random", "secrets", "time", "socket", "ssl", "requests", "httpx", "aiohttp", "urllib3", "ftplib",
                   "smtplib", "urllib.request", "http.client"}  # fmt: skip
_PYTHON_NAMES = {"now", "today", "utcnow", "urandom", "getrandom", "uuid1", "uuid4", "uuid6", "uuid7"}
_NODE_TOKEN = re.compile(
    r"""//[^\n]*|/\*.*?\*/|\s+|("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|[\w$]+|.)""", re.DOTALL)  # fmt: skip
_ELIXIR_TOKEN = re.compile(
    r"""\#[^\n]*|\s+|(\"\"\".*?\"\"\"|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\w+[?!]?|.)""", re.DOTALL)  # fmt: skip

# Tokens are joined by one space, so `Date.now` is `Date . now`. Strings are gone,
# except the name in an import. What a string interpolates is still there. A match
# is sent as the reason, so every pattern can match only words written here.
_CHANGING = {
    "node": (r"Date \. now|new Date(?= \( \)| [^(]|$)|(?<!new )Date \( \)|performance \. now|hrtime|Temporal \. Now"
             r"|Math \. random|getRandomValues|random(?:UUID|Bytes|Int|FillSync|Fill)|fetch(?= \()"
             r"|XMLHttpRequest|WebSocket|<(?:node:)?(?:https?|http2|net|dgram|tls|dns)>"),
    "go": (r"<(?:math/rand(?:/v2)?|crypto/rand|net|net/(?:http|rpc|smtp))>|(?<= \. )(?:Now|Since|Until)"),
    "rust": (r"SystemTime|Instant|RandomState|TcpStream|TcpListener|UdpSocket|UnixStream"
             r"|ToSocketAddrs|rand(?= : :)|reqwest"),
    "elixir": (r"utc_now|utc_today|local_now|(?<=DateTime \. )now!?|system_time|os_time|monotonic_time"
               r"|(?<=erlang \. )(?:date|time|now|localtime|universaltime|timestamp)"
               r"|(?<=calendar \. )(?:local_time|universal_time)|(?<=os \. )timestamp"
               r"|unique_integer|make_ref|strong_rand_bytes|(?<=: )(?:rand|random)"
               r"|(?<=Enum \. )(?:random|shuffle|take_random)|(?<=: )(?:httpc|gen_tcp|gen_udp|ssl)|HTTPoison|Req|Finch"),
}  # fmt: skip

#: Names that lead to something about the computer. A result that depends on one
#: may look steady here, so they are worth a warning and not a refusal.
_PYTHON_MACHINE = {"environ", "getenv", "cpu_count", "process_cpu_count", "gethostname", "uname", "getpid", "getlogin",
                   "getuser", "expanduser", "getcwd", "open", "read_text", "read_bytes", "listdir", "scandir", "iterdir",
                   "platform", "locale", "version_info", "tzname"}  # fmt: skip
_MACHINE = {
    "node": (r"process \. (?:env|platform|arch|pid|cwd|versions?)|<(?:node:)?(?:os|fs|fs/promises|child_process)>"
             r"|toLocale(?:\w*String|LowerCase|UpperCase)|Intl|navigator"),
    "go": r"<(?:os|os/exec|os/user|io/ioutil|runtime|syscall)>|(?<=time \. )Local",
    "rust": r"env(?= : :)|fs(?= : :)|File|available_parallelism|Command|hostname",
    "elixir": r"System|File|Node|Application|(?<=: )(?:inet|os|file)",
}  # fmt: skip
_TOKENS = {"node": _NODE_TOKEN, "go": fc._GO_TOKEN, "rust": fc._RUST_TOKEN, "elixir": _ELIXIR_TOKEN}
_MACHINE_PATH = re.compile(r"/(?:etc|proc|sys|usr|var|home|root|opt|run)/|[A-Za-z]:\\")


def _changing_name(language: str, code: str) -> str | None:
    """A clock, random or network name that the code uses, or None. Comments and
    strings do not count. It finds the usual names, not every way to say them. The
    answer is one of the names in this file, never text of the code."""
    if language == "python3":
        return _changing_python_name(code)
    names = _names(language, _CHANGING[language], code)
    return names[0] if names else None


def _machine_names(language: str, code: str) -> list[str]:
    """Names in the code that lead to something about the computer."""
    if language == "python3":
        try:
            nodes = list(ast.walk(ast.parse(code)))
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return []
        words = {word for n in nodes for word in (getattr(n, "id", None), getattr(n, "attr", None))}
        words |= {a.name for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        found = sorted(words & _PYTHON_MACHINE)
        strings = [n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    else:
        found = _names(language, _MACHINE[language], code)
        strings = [text.lstrip("bcr#\"'`") for text, _, _ in fc._tokens(_TOKENS[language], code) if text[-1] in "\"'`#"]
    return found + ["a file path"] * any(map(_MACHINE_PATH.match, strings))


def _names(language: str, pattern: str, code: str) -> list[str]:
    # `(?<!\S)` and `(?!\S)`: whole tokens, so `fetchRow` is not `fetch`.
    found = re.findall(rf"(?<!\S)(?:{pattern})(?!\S)", _plain(language, _TOKENS[language], code))
    return list(dict.fromkeys(re.sub(r" ?(\W) ?", r"\1", text).strip("<>()") for text in found))


def _plain(language: str, token: re.Pattern[str], code: str) -> str:
    words: list[str] = []
    in_import = False  # inside Go's import ( ... )
    for text, _, _ in fc._tokens(token, code):
        if language == "go" and text in ("import", ")"):
            in_import = text == "import"
        if text[0] not in "\"'`" or (language == "rust" and not text.endswith("'")):
            quoted = language == "rust" and re.match(r"(?:b|c)?r?#*\"|b'", text)
            words.append('""' if quoted else text)
            if language == "go" and in_import and text not in ("import", "(") and not re.fullmatch(r"\w+|[.;]", text):
                in_import = False
        elif in_import or (language == "node" and (words[-1:] in (["from"], ["import"])
                                                   or words[-2:] in (["require", "("], ["import", "("]))):  # fmt: skip
            words.append(f"<{text[1:-1]}>")
        else:
            opening = {"node": r"\$\{" if text[0] == "`" else None, "elixir": r"#\{" if text[0] == '"' else None}
            inside = re.findall(opening[language] + r"([^}]*)\}", text) if opening.get(language) else []
            words += ['""', *(_plain(language, token, part) for part in inside)]
    return " ".join(words)


def _changing_python_name(code: str) -> str | None:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None  # it will not load either
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [name for a in node.names for name in (a.name, a.name.split(".")[0]) if name in _PYTHON_MODULES]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [name for name in (node.module, node.module.split(".")[0]) if name in _PYTHON_MODULES]
            names += [f"{node.module}.{a.name}" for a in node.names if f"{node.module}.{a.name}" in _PYTHON_MODULES]
            names += [a.name for a in node.names if a.name in _PYTHON_NAMES]
        elif isinstance(node, ast.Attribute) and (node.attr in _PYTHON_NAMES or node.attr == "random"):
            names = [node.attr]
        found += [(node.lineno, name) for name in names]
    return min(found)[1] if found else None


# ── another computer, on another day ────────────────────────────────────────

# Statements that run in the program before the function is called. They move the
# clock where a language allows it, and change the time zone, the language, the
# home folder and the working folder. The folder is inside the one the executor made.

# Without its C part, Python's own datetime asks the time module, so one shifted
# clock is enough and the types stay what they are.
_PYTHON_MOVED = r"""
import os as moved_os, sys as moved_sys, time as moved_time
def moved(shift):
    folder = moved_os.path.join(moved_os.getcwd(), "codecalc-elsewhere", "home")
    try:
        moved_os.makedirs(folder, exist_ok=True)
        moved_os.chdir(folder)
    except OSError:
        pass
    for name in ("HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP"):
        moved_os.environ[name] = folder
    for name in ("USER", "LOGNAME", "USERNAME", "HOSTNAME", "COMPUTERNAME"):
        moved_os.environ[name] = "codecalc-elsewhere"
    for name in ("LANG", "LC_ALL", "LANGUAGE"):
        moved_os.environ[name] = "de_DE.UTF-8"
    moved_os.environ["TZ"] = "XXX-13:45"
    if hasattr(moved_time, "tzset"):
        moved_time.tzset()
    if not shift:
        return
    t = moved_time
    old = {name: getattr(t, name) for name in dir(t)}
    def seconds(name):
        return lambda *a: old[name](*a) + shift
    def nanoseconds(name):
        return lambda *a: old[name](*a) + shift * 10**9
    for name in ("time", "monotonic", "perf_counter", "clock_gettime"):
        if name in old:
            setattr(t, name, seconds(name))
        if name + "_ns" in old:
            setattr(t, name + "_ns", nanoseconds(name + "_ns"))
    for name in ("localtime", "gmtime", "ctime"):
        setattr(t, name, lambda s=None, f=old[name]: f(t.time() if s is None else s))
    t.strftime = lambda form, at=None: old["strftime"](form, t.localtime() if at is None else at)
    t.asctime = lambda at=None: old["asctime"](t.localtime() if at is None else at)
    for name in ("datetime", "_pydatetime", "zoneinfo"):
        moved_sys.modules.pop(name, None)
    moved_sys.modules["_datetime"] = moved_sys.modules["_zoneinfo"] = None
moved(@@SHIFT@@)
"""

_NODE_MOVED = r"""
;(() => {
  const { process, Date, Reflect, Intl, Object, performance } = globalThis;
  try {
    const folder = process.cwd() + "/codecalc-elsewhere/home";
    process.getBuiltinModule("fs").mkdirSync(folder, { recursive: true });
    process.chdir(folder);
  } catch {}
  for (const name of ["HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP"]) process.env[name] = process.cwd();
  for (const name of ["USER", "LOGNAME", "USERNAME", "HOSTNAME", "COMPUTERNAME"]) process.env[name] = "codecalc-elsewhere";
  for (const name of ["LANG", "LC_ALL", "LANGUAGE"]) process.env[name] = "de_DE.UTF-8";
  process.env.TZ = "Pacific/Chatham";
  const shift = @@SHIFT@@ * 1000;
  if (!shift) return;
  const now = Date.now, tick = performance.now;
  Date.now = () => now() + shift;
  performance.now = () => tick.call(performance) + shift;
  const moved = new Proxy(Date, {
    construct: (t, a, n) => Reflect.construct(t, a.length ? a : [Date.now()], n === moved ? t : n),
    apply: () => new Date(Date.now()).toString(),
  });
  Date.prototype.constructor = moved;
  globalThis.Date = moved;
  const form = Intl.DateTimeFormat.prototype;
  const format = Object.getOwnPropertyDescriptor(form, "format"), parts = form.formatToParts;
  Object.defineProperty(form, "format", { ...format, get() {
    const write = format.get.call(this);
    return (at) => write(at === undefined ? Date.now() : at);
  } });
  form.formatToParts = function (at) { return parts.call(this, at === undefined ? Date.now() : at); };
})();
"""

# As the value of the first variable: Go sets those in order, before any init(), so
# what the original keeps from the start of the program sees it too.
_GO_FIRST = "; var _ = codecalcMoved()"
_GO_MOVED = """
func codecalcMoved() bool {
	if folder, err := codecalcMovedOs.Getwd(); err == nil {
		folder += "/codecalc-elsewhere/home"
		if codecalcMovedOs.MkdirAll(folder, 0o755) == nil {
			codecalcMovedOs.Chdir(folder)
		}
		for _, name := range []string{"HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP"} {
			codecalcMovedOs.Setenv(name, folder)
		}
	}
	for _, name := range []string{"USER", "LOGNAME", "USERNAME", "HOSTNAME", "COMPUTERNAME"} {
		codecalcMovedOs.Setenv(name, "codecalc-elsewhere")
	}
	for _, name := range []string{"LANG", "LC_ALL", "LANGUAGE"} {
		codecalcMovedOs.Setenv(name, "de_DE.UTF-8")
	}
	codecalcMovedOs.Setenv("TZ", "Pacific/Chatham")
	codecalcMovedTime.Local = codecalcMovedTime.FixedZone("XXX", 49500)
	return true
}
"""

_RUST_MAIN = "fn main() {\n"
_RUST_MOVED = """    if let Ok(mut folder) = ::std::env::current_dir() {
        folder.push("codecalc-elsewhere");
        folder.push("home");
        let _ = ::std::fs::create_dir_all(&folder);
        let _ = ::std::env::set_current_dir(&folder);
        for name in ["HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP"] {
            ::std::env::set_var(name, &folder);
        }
    }
    for name in ["USER", "LOGNAME", "USERNAME", "HOSTNAME", "COMPUTERNAME"] {
        ::std::env::set_var(name, "codecalc-elsewhere");
    }
    for name in ["LANG", "LC_ALL", "LANGUAGE"] {
        ::std::env::set_var(name, "de_DE.UTF-8");
    }
    ::std::env::set_var("TZ", "Pacific/Chatham");
"""

_ELIXIR_MOVED = """(fn ->
  folder = Path.join(File.cwd!(), "codecalc-elsewhere/home")
  File.mkdir_p(folder)
  File.cd(folder)
  for name <- ~w(HOME USERPROFILE TMPDIR TEMP TMP), do: System.put_env(name, folder)
  for name <- ~w(USER LOGNAME USERNAME HOSTNAME COMPUTERNAME), do: System.put_env(name, "codecalc-elsewhere")
  for name <- ~w(LANG LC_ALL LANGUAGE), do: System.put_env(name, "de_DE.UTF-8")
  System.put_env("TZ", "Pacific/Chatham")
end).()
"""


@dataclass(frozen=True)
class _Moved(fc._Function):
    """The same program, on what looks like another computer. `shift` moves the
    clock by that many seconds, in Python and Node; 0 leaves it."""

    shift: int = 0

    def program(self, calls: list[list[str]], marker: str) -> str:
        program = super().program(calls, marker)
        if self.language == "python3":
            return fc._fill(_PYTHON_MOVED, SHIFT=str(self.shift)) + program
        if self.language == "node":
            tokens = fc._tokens(_NODE_TOKEN, "" if program.startswith("#!") else program)
            strict = '"use strict";' if tokens and tokens[0][0][1:-1] == "use strict" else ""
            return strict + fc._fill(_NODE_MOVED, SHIFT=str(self.shift)) + program
        if self.language == "go":
            more = f'{fc._GO_IMPORTS}; import codecalcMovedOs "os"; import codecalcMovedTime "time"'
            program = program.replace(fc._GO_IMPORTS, more, 1)
            at = _after_go_imports(program)
            return program[:at] + _GO_FIRST + program[at:] + _GO_MOVED
        if self.language == "rust":
            before, main, after = program.rpartition(_RUST_MAIN)
            return before + main + _RUST_MOVED + after
        return _ELIXIR_MOVED + program


def _after_go_imports(program: str) -> int:
    """Where the last import ends. Nothing else may stand before one."""
    end, open_at = 0, None
    for text, start, depth in fc._tokens(fc._GO_TOKEN, program):
        if text == "import" and depth == 0:
            open_at = start
        elif open_at is not None and depth == 0 and (text == ")" or text[0] in "\"`"):
            end, open_at = start + len(text), None
    return end


def _elsewhere(function: fc._Function, shift: int) -> _Moved:
    return _Moved(**{name: getattr(function, name) for name in fc._Function.__dataclass_fields__}, shift=shift)


# ── running the original ────────────────────────────────────────────────────


#: One year, three months, a weekday and eleven hours, about: enough to change every
#: part of a date and of a time of day.
_SHIFT_S = 463 * 86400 + 11 * 3600 + 7 * 60 + 13

_CHANGES = "its result changes between runs"
_NOT_STEADY = "its result is not always the same for the same input: it depends on the calls before it, or on chance"
_ELSEWHERE = (
    "its result depends on something that is not in its inputs: the clock, the time zone, the language, "
    "the home folder or the working folder"
)


@dataclass(frozen=True)
class _Measured:
    #: Encoded input -> its encoded result.
    results: dict[str, str]
    #: Encoded input -> why it has none.
    problems: dict[str, str]
    #: Why the function cannot be recorded, or None.
    changing: str | None
    unenforced: tuple[str, ...]
    #: The inputs that also ran in a program of their own.
    alone: frozenset[str] = frozenset()
    notes: tuple[str, ...] = ()


def _measure(function: fc._Function, inputs: Sequence[str], timeout: int) -> _Measured:
    """Run every input in order, and then again in every way that could show that
    the answer is not the function's own:

    * alone, in a program of its own (all, or a sample);
    * many times over in random order, some of them elsewhere (_Moved);
    * in the same order elsewhere, which is the pass that has to work;
    * in the same order as at first, a second or more later.

    One answer that differs anywhere, and the function cannot be recorded. An input
    that gives no usable result the first time is not run again."""
    problems: dict[str, str] = {}
    calls: dict[str, list[str]] = {}
    for text in inputs:
        try:
            calls[text] = function.literals(decode(text))
        except ValueError as exc:
            problems[text] = f"the input cannot be used: {exc}"
    unenforced: dict[str, None] = {}
    notes: list[str] = []
    rng = random.Random(secrets.randbits(128))  # noqa: S311 - an order, not a key

    def run(program: fc._Function, order: list[str], size: int = _CHUNK) -> dict[str, fc._Result]:
        found: dict[str, fc._Result] = {}
        for start in range(0, len(order), size):
            part = dict(enumerate(order[start : start + size]))
            answers, _ = fc._run_side(program, {i: calls[text] for i, text in part.items()}, timeout, no_net=True)
            for i, text in part.items():
                found[text] = answers[i]
                unenforced.update(dict.fromkeys(u for u in answers[i].unenforced if u.startswith("no_net")))
        return found

    began = time.monotonic()
    first = run(function, list(calls))
    problems |= {text: why for text, answer in first.items() if (why := _unusable(answer))}
    kept = [text for text in calls if text not in problems]
    if not kept:
        return _Measured({}, problems, None, tuple(unenforced))

    slow = function.builder.compiles_when_run or function.language == "elixir"
    sample = min(len(kept), _ALONE_SLOW if slow else _ALONE)
    alone = run(function, rng.sample(kept, sample), 1)
    moved = run(_elsewhere(function, _SHIFT_S), kept)
    if not any(answer.text for answer in moved.values()):
        # A library may not load without the C part of datetime.
        moved = run(_elsewhere(function, 0), kept)
        notes.append("the code did not run with another clock, so a dependence on the date may not have been found")
        if not any(answer.text for answer in moved.values()):
            moved = {}
            notes.append("the code did not run in another folder and time zone, so a dependence on them may not have been found")
    weights = {text: len(first[text].text or "") + 70 for text in kept}
    steady, steady_elsewhere, whole = _repeat(function, calls, weights, timeout, rng)
    if not whole:
        notes.append("there was no time to repeat every input, so rare changes may not have been found")
    time.sleep(max(0.0, _CLOCK_GAP_S - (time.monotonic() - began)))
    last = run(function, kept)

    def differ(answers: Iterable[tuple[str, str | None]]) -> set[str]:
        return {text for text, answer in answers if answer is not None and answer != first[text].text}

    def texts(answers: dict[str, fc._Result]) -> Iterable[tuple[str, str | None]]:
        return ((text, answer.text) for text, answer in answers.items())

    for reason, changed in (
        (_CHANGES, differ(texts(last))),
        (_NOT_STEADY, differ(texts(alone)) | differ(steady)),
        (_ELSEWHERE, differ(texts(moved)) | differ(steady_elsewhere)),
    ):
        if changed:
            reason += f" ({len(changed)} of {len(kept)} inputs)"
            return _Measured({}, problems, reason, tuple(unenforced))
    for text in kept:
        why = next((w for answers in (alone, moved, last) if text in answers and (w := _unusable(answers[text]))), None)
        if why:
            problems[text] = f"it did not give a result every time: {why}"
    results = {t: first[t].text or "" for t in kept if t not in problems}
    return _Measured(results, problems, None, tuple(unenforced), frozenset(alone), tuple(notes))


def _repeat(
    function: fc._Function, calls: dict[str, list[str]], weights: dict[str, int], timeout: int, rng: random.Random
) -> tuple[set[tuple[str, str]], set[tuple[str, str]], bool]:
    """Every (input, answer) seen when each input runs many times in random order,
    here and elsewhere, and whether there was time for all of it. A result that does
    not arrive is no evidence, because a program of repeats may well be cut short."""
    python = function.language == "python3"
    each = 3 if python else _CALLS_EACH
    groups: list[list[str]] = [[]]
    for text in weights:
        group = [*groups[-1], text]
        code = sum(len(literal) for t in group for literal in calls[t])
        if groups[-1] and (len(group) * each > _REPEAT_CALLS or code * each > _REPEAT_CODE
                           or sum(weights[t] for t in group) * each > _REPEAT_OUTPUT):  # fmt: skip
            groups.append([])
        groups[-1].append(text)
    here: set[tuple[str, str]] = set()
    elsewhere: set[tuple[str, str]] = set()
    deadline = time.monotonic() + 4 * timeout
    for turn in range(_PYTHON_PROGRAMS if python else 2):
        away = turn % 2 == 1
        for group in groups:
            if time.monotonic() > deadline:
                return here, elsewhere, False
            order = group * min(each, max(1, _REPEAT_OUTPUT // sum(weights[t] for t in group)))
            rng.shuffle(order)
            shift = rng.choice((-1, 1)) * rng.randrange(86400, 3000 * 86400)
            program = _elsewhere(function, shift) if away else function
            run = fc._run(program, [calls[text] for text in order], timeout, no_net=True)
            for position, lines in run.lines.items():
                if position < len(order) and (answer := fc._read(lines, function)).text is not None:
                    (elsewhere if away else here).add((order[position], answer.text))
            if run.raw.get("timed_out"):
                return here, elsewhere, False
    return here, elsewhere, True


def _unusable(answer: fc._Result) -> str | None:
    """Why the judge could not hold a port to this answer, or None."""
    if answer.problem:
        return f"the original {answer.problem}"
    if answer.gap:
        return f"the original's run cannot be trusted: {answer.gap}"
    if isinstance(answer.value, ErrorValue) and answer.value.kind == "other":
        return "the original raised an error of a kind that cannot be compared between languages"
    if fc._holds_rounded(answer.value):
        return "the result has an integer past 2^53 - 1 that may have been rounded"
    if len(answer.text or "") > MAX_TEXT:
        return f"the result is longer than {MAX_TEXT} characters"
    return None


# ── coverage ────────────────────────────────────────────────────────────────

# Both programs report `<marker> reach <json>`. The code under test runs next to
# the measurement and could disturb it, like every result here (function_check.py).

_PYTHON_REACH_START = r"""
import sys as reach_sys, threading as reach_threading
reach_hits = set()
def reach_line(frame, event, arg):
    reach_hits.add((frame.f_code.co_name, frame.f_code.co_firstlineno, frame.f_lineno))
    return reach_line
def reach_call(frame, event, arg):
    return reach_line(frame, event, arg) if frame.f_code.co_filename == "port.py" else None
reach_threading.settrace(reach_call)
reach_sys.settrace(reach_call)
"""

_PYTHON_REACH_END = r"""
reach_sys.settrace(None)
def reach_report(name):
    def lines(code):
        own = {line for _, _, line in code.co_lines() if line}
        return own.union(*(lines(c) for c in code.co_consts if isinstance(c, types.CodeType)))
    def functions(code):
        for c in code.co_consts:
            if isinstance(c, types.CodeType):
                yield c
                yield from functions(c)
    whole = compile(@@CODE@@, "port.py", "exec", dont_inherit=True)
    entered = {hit[:2] for hit in reach_hits}
    reached = {hit[2] for hit in reach_hits}
    mine = [c for c in whole.co_consts if isinstance(c, types.CodeType) and c.co_name == name]
    called = [c for c in mine if (c.co_name, c.co_firstlineno) in entered]
    if not called:
        return None
    wanted = set().union(*(lines(c) for c in called))
    for c in functions(whole):
        if c.co_flags & 2 and (c.co_name, c.co_firstlineno) in entered:
            wanted |= lines(c)
    return [sorted(wanted), sorted(wanted & reached)]
write("reach " + json.dumps(reach_report("@@NAME@@")))
"""

# It starts after the caller's code has loaded, so directives and imports there
# keep working. codecalcReachMark is where V8's positions are checked against ours.
_NODE_REACH_START = r"""
;function codecalcReachMark() {}
globalThis.codecalcReach = new (process.getBuiltinModule("node:inspector").Session)();
codecalcReach.connect();
codecalcReach.post("Profiler.enable");
codecalcReach.post("Profiler.startPreciseCoverage", { callCount: true, detailed: true });
"""

_NODE_REACH_END = r"""
;codecalcReachMark(); // V8 leaves out a function that never ran
codecalcReach.post("Profiler.takePreciseCoverage", (error, found) => {
  const script = found.result.find((s) => s.functions.some((f) => f.functionName === "codecalcReachMark"));
  const text = "\n@@MARKER@@ reach " + JSON.stringify(script.functions.map(
    (f) => [f.functionName, f.isBlockCoverage, f.ranges.map((r) => [r.startOffset, r.endOffset, r.count])])) + "\n";
  const data = Buffer.from(text.replace(/[\u007f-\uffff]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")), "latin1");
  for (let at = 0; at < data.length;) {
    try { at += process.getBuiltinModule("fs").writeSync(1, data, at); } catch (e) { if (e.code !== "EAGAIN") throw e; }
  }
});
"""


class _Watched(fc._Function):
    """The same program, which also reports what it reached."""

    def program(self, calls: list[list[str]], marker: str) -> str:
        if self.language == "python3":
            end = fc._fill(_PYTHON_REACH_END, CODE=ascii(self.spec.code), NAME=self.spec.name)
            return _PYTHON_REACH_START + super().program(calls, marker) + end
        spec = replace(self.spec, code=self.spec.code + _NODE_REACH_START)
        program = self.builder.program(spec, self.params, self.returns, calls, marker)
        return program + fc._fill(_NODE_REACH_END, MARKER=marker)


def _coverage(
    function: fc._Function, inputs: Sequence[str], timeout: int, first_line: int
) -> tuple[tuple[tuple[int, int], ...] | None, str]:
    """The line ranges that no input reaches, and how that was measured. None, and
    why, whenever any part of the measurement is missing."""
    if not inputs:
        return None, "not measured: there are no cases"
    if function.language not in ("python3", "node"):
        return None, f"not measured: codecalc cannot measure this for {function.language}"
    watched = _Watched(**{name: getattr(function, name) for name in fc._Function.__dataclass_fields__})
    # Kept as places in the code and added up over the programs, because a helper
    # that only one program reaches is only in that program's report.
    wanted: set[int] = set()
    reached: set[int] = set()
    for start in range(0, len(inputs), _CHUNK):
        calls = [function.literals(decode(text)) for text in inputs[start : start + _CHUNK]]
        run = fc._run(watched, calls, timeout, no_net=True)
        if run.gap or len(run.lines) != len(calls):
            return None, "not measured: the measuring run did not finish"
        reports = re.findall(r"^codecalc-[0-9a-f]{32} reach (.*?)\r?$", run.raw.get("stdout") or "", re.MULTILINE)
        try:
            report = json.loads(reports[0]) if len(reports) == 1 else None
            if report and function.language == "node":
                report = _node_reach(function.spec, report)
            elif report:
                report = [{int(line) for line in part} for part in report]
        except (ValueError, TypeError, IndexError, KeyError, RecursionError):
            report = None
        if not report:
            return None, "not measured: the function ran while its code loaded, or is not a plain function"
        wanted |= report[0]
        reached |= report[1]
    if function.language == "node":
        breaks = [at for at, unit in enumerate(_utf16(function.spec.code)) if unit == "\n"]
        lines = {bisect.bisect_left(breaks, at) + 1 for at in wanted - reached}
    else:
        lines = wanted - reached
    ranges: list[list[int]] = []
    for line in sorted(lines):
        if ranges and ranges[-1][1] == line - 1:
            ranges[-1][1] = line
        else:
            ranges.append([line, line])
    unit = "line" if function.language == "python3" else "block"
    note = f"measured by {unit}, for the function and the functions it reached"
    note += "; a line that is only partly reached counts as " + ("reached" if unit == "line" else "not reached")
    return tuple((a + first_line - 1, b + first_line - 1) for a, b in ranges), note


def _utf16(code: str) -> list[str]:
    """One character for each UTF-16 unit, which is what V8 counts in."""
    data = code.encode("utf-16-le")
    return [chr(int.from_bytes(data[at : at + 2], "little")) for at in range(0, len(data), 2)]


def _node_reach(spec: FunctionSpec, functions: list[Any]) -> list[set[int]] | None:
    """The places in the code that count, and those of them that V8 counted. None
    where V8 only knows that a function ran and not which parts, because it was
    compiled before counting began."""
    units = _utf16(spec.code)
    mark = len(units) + _NODE_REACH_START.index("function codecalcReachMark")
    if [ranges[0][0] for name, _, ranges in functions if name == "codecalcReachMark"] != [mark]:
        return None
    inside = [f for f in functions if f[2][0][0] >= 0 and f[2][0][1] <= len(units)]
    entered = [f for f in inside if f[2][0][2]]
    if not any(name == spec.name for name, _, _ in entered) or not all(block for _, block, _ in entered):
        return None
    counts: dict[int, int] = {}
    # Outer functions first, so that an inner one has the last word on its part.
    for _, _, ranges in sorted(inside, key=lambda f: (f[2][0][0], -f[2][0][1])):
        first, last, _ = ranges[0]
        if any(o[2][0][0] <= first and last <= o[2][0][1] for o in entered):
            for start, end, count in ranges:
                counts.update(dict.fromkeys(range(start, end), count))
    # Brackets and spaces around a part are often counted differently from the part.
    wanted = {at for at in counts if units[at] not in " \t\r\n{}();"}
    return [wanted, {at for at in wanted if counts[at]}]


# ── traps ───────────────────────────────────────────────────────────────────


def _wrong_answers(value: Any, kind: fc._Type | None) -> Iterable[Any]:
    """Answers near `value`, nearest first. The last one is never the same as it."""
    if isinstance(value, ErrorValue):
        yield ErrorValue("type" if value.kind != "type" else "value")
        return
    if isinstance(value, bool):
        yield not value
    elif isinstance(value, int):
        yield from (value + 1, value - 1, -value, 0, 1)
    elif isinstance(value, float):
        yield from (value + 1, value * 2, -value, 0.0, 1.0, math.inf)
    elif isinstance(value, str):
        yield from (value + "x", "x")
    elif isinstance(value, bytes):
        yield value + b"x"
    elif isinstance(value, list) and value:
        yield from ([*value[:-1], wrong] for wrong in _wrong_answers(value[-1], None))
        yield value[:-1]
    elif isinstance(value, dict) and value:
        last = list(value)[-1]
        yield from ({**value, last: wrong} for wrong in _wrong_answers(value[last], None))
        yield {k: v for k, v in value.items() if k != last}
    elif kind and kind.name in ("list", "map") and value is not None:
        yield next(edge for edge in _edges(replace(kind, optional=False)) if edge)
    yield ErrorValue("value")


def _trap_answer(expected: str, kind: fc._Type, rule: FloatRule) -> str:
    """A wrong answer that the judge calls a mismatch, whether or not the port's
    language may round big integers."""
    right = decode(expected)
    for wrong in _wrong_answers(right, kind):
        if isinstance(wrong, ErrorValue) or not _holds_error(wrong):
            pairs = ((right, wrong), (_rounded(right), _rounded(wrong)))
            if all(fc._classify(fc._Result(value=a), fc._Result(value=b), rule)[0] == "mismatch" for a, b in pairs):
                return encode(wrong)
    raise AssertionError("an error always differs from a value")


def _holds_error(value: Any) -> bool:
    items = value if isinstance(value, list) else value.values() if isinstance(value, dict) else ()
    return isinstance(value, ErrorValue) or any(map(_holds_error, items))


def _rounded(value: Any) -> Any:
    """`value` as if its language kept every integer in a double."""
    if isinstance(value, list):
        return [_rounded(item) for item in value]
    if isinstance(value, dict):
        return {_rounded(k): _rounded(v) for k, v in value.items()}
    return fc._Rounded(value) if fc._is_int(value) else value


# ── making and changing a plan ──────────────────────────────────────────────


def record(
    unit: Unit,
    inputs: Iterable[Input],
    *,
    float_rule: FloatRule = FloatRule(),  # noqa: B008 - frozen, so one shared default is safe
    held_back: float = 0.2,
    seed: int | None = None,
    timeout: int = 15,
    assume_stable: bool = False,
    saved: SavedSplit = SavedSplit(),
    show_held_back: bool = False,
) -> Plan:
    """Run the original on every input and plan what to send. Sends nothing.

    A function whose result differs between runs, or depends on earlier calls, is
    not recordable, and neither is one that names a clock, a random source or the
    network. `assume_stable` lifts the second rule only, for a use that does not
    affect the result; the plan then carries a warning.

    `held_back` is the share of cases that agents never see. Half of them are inputs
    made here, which nobody can guess, where those give more than an error; the others are picked at random, edge values
    last, because anyone can list those. `seed` is for tests. `saved` keeps what the
    project already says: an input that was ever visible stays visible, and a
    held-back one stays held back, whatever the share. PlanRefused if that leaves
    nothing for agents to see. With `show_held_back`, those of `inputs` that `saved`
    says were held back count like any other, so agents may see them; only the owner
    can decide that. The preview names those that they will see, under
    `shown_after_held_back`, and `save` accepts no other.

    `timeout` is seconds for each program. A program holds up
    to 50 cases, and one that hangs costs that long for itself alone too, so a
    function with many hanging inputs takes minutes.

    ValueError if an argument, not the function, is wrong.
    """
    unit = replace(
        unit, spec=replace(unit.spec, params=tuple(unit.spec.params)), depends_on=tuple(map(_uuid, unit.depends_on)),
        project_id=_uuid(unit.project_id))  # fmt: skip
    function = fc._checked(unit.spec)
    if unit.source_hash != rows.source_hash(unit.spec.code):
        raise ValueError("source_hash is not the hash of spec.code; use record.source_hash(spec.code)")
    if not isinstance(float_rule, FloatRule):
        raise ValueError("float_rule must be a FloatRule")
    if type(timeout) is not int or not 1 <= timeout <= fc.MAX_TIMEOUT:
        raise ValueError(f"timeout must be a whole number of seconds from 1 to {fc.MAX_TIMEOUT}")
    if not 0 <= held_back < 1:
        raise ValueError("held_back must be from 0 up to, but not including, 1")
    distinct: dict[str, InputOrigin] = {}
    left_out: list[LeftOut] = []
    for item in inputs:
        if item.origin not in ("real", "generated", "edge"):
            raise ValueError(f"{item.origin!r:.40} is not where an input can come from")
        try:
            text = encode(item.args)
        except (TypeError, ValueError) as exc:
            left_out.append(LeftOut("", item.origin, f"the input cannot be encoded: {exc}"))
            continue
        if len(text) > MAX_TEXT:
            left_out.append(LeftOut(text, item.origin, f"the input is longer than {MAX_TEXT} characters"))
        elif item.origin == "real" or text not in distinct:
            distinct[text] = item.origin
    if len(distinct) > MAX_INPUTS:
        raise ValueError(f"{len(distinct)} different inputs; at most {MAX_INPUTS} for one function")
    if not distinct and not left_out:
        raise ValueError("there are no inputs")

    settings = _Settings(held_back, secrets.randbits(128) if seed is None else seed, timeout, saved,
                         frozenset(filter(saved.was_held, distinct)) if show_held_back else frozenset())
    empty = Plan(unit, float_rule, (), None, None, "", tuple(left_out), (), (), settings)
    if (name := _changing_name(function.language, unit.spec.code)) and not assume_stable:
        reason = f"it uses {name}, which can change between runs"
        return replace(empty, not_recordable_reason=reason, coverage="not measured: nothing was run")
    cases = [PlannedCase(i, text, "", origin) for i, (text, origin) in enumerate(distinct.items(), 1)]
    if held_back:
        kept = [text for text, origin in saved.hidden if origin == "generated" and text not in distinct]
        short = _share(held_back, len(distinct)) - len(saved.hidden)
        fresh = generated_inputs(unit.spec, min(200, 2 * short + 2), f"{settings.seed} made") if short > 0 else []
        made = dict.fromkeys([*kept, *(text for i in fresh if (text := encode(i.args)) not in distinct)])
        cases += [PlannedCase(i, text, "", "generated", made=True) for i, text in enumerate(made, len(cases) + 1)]
    cases = [replace(c, held_back=saved.was_held(c.input)) for c in cases]
    return _finish(empty, _rerun(empty, cases, {c.id for c in cases}), first=True)


def saved_split(tx: Tx, unit: Unit) -> SavedSplit:
    """What agents could ever see of this unit's inputs, and what is held back now.
    For an owner's key. Pass it to `record`."""
    unit_id = tx.value("select id from codecalc.units where project_id = %s and file_path = %s and name = %s",
                       _uuid(unit.project_id), unit.file_path, unit.spec.name)  # fmt: skip
    if unit_id is None:
        return SavedSplit()
    shown = tx.rows("select hash from codecalc.shown_inputs where unit_id = %s", unit_id)
    held = tx.rows("select hash from codecalc.held_inputs where unit_id = %s", unit_id)
    hidden = tx.rows("select input, origin from codecalc.hidden_cases where unit_id = %s and origin <> 'trap' "
                     "order by hash collate \"C\"", unit_id)  # fmt: skip
    return SavedSplit(unit_id, frozenset(row["hash"] for row in shown),
                      tuple((row["input"], row["origin"]) for row in hidden), frozenset(row["hash"] for row in held))  # fmt: skip


def recorded(tx: Tx, project_id: UUID, file_path: str, name: str) -> Recorded:
    """What the project holds of this function now. For an owner's key. An empty one if
    there is none."""
    found = tx.row("select id, source_hash, position, float_rule, params::text as params, returns, git_commit, "
                   "not_recordable_reason, unexercised::text as unexercised from codecalc.units "
                   "where project_id = %s and file_path = %s and name = %s", project_id, file_path, name)  # fmt: skip
    if found is None:
        return Recorded()
    calls = tx.rows("select depends_on from codecalc.unit_dependencies where unit_id = %s order by depends_on", found["id"])
    cases = tx.rows("select hash, input, expected, origin, false as hidden from codecalc.cases where unit_id = %s union all "
                    "select hash, input, expected, origin, true from codecalc.hidden_cases where unit_id = %s "
                    "order by 1", found["id"], found["id"])  # fmt: skip
    return Recorded(found["id"], found["source_hash"], found["position"], tuple(row["depends_on"] for row in calls),
                    FloatRule(**found["float_rule"]),
                    tuple(found[name] for name in ("params", "returns", "git_commit", "not_recordable_reason", "unexercised")),
                    tuple(tuple(row.values()) for row in cases))


def drop_cases(plan: Plan, ids: Iterable[int], *, show_held_back: bool = False) -> Plan:
    """The plan without these cases. Traps are made again from what is left.
    PlanRefused if only held-back ones would be left, unless `show_held_back` says
    that agents may see one of them. The preview then names it."""
    ids = _known(plan, ids)
    dropped = [LeftOut(c.input, c.origin, "removed by the person reviewing") for c in _real(plan) if c.id in ids]
    kept = [c for c in _real(plan) if c.id not in ids]
    return _finish(replace(plan, left_out=(*plan.left_out, *dropped)), _Rerun(kept, empty="every case was removed"),
                   show=show_held_back)


def mask_field(plan: Plan, path: Sequence[Any], replacement: Any = PLACEHOLDER, ids: Iterable[int] | None = None, *,
               show_held_back: bool = False) -> Plan:
    """The plan with one field of the inputs replaced, in all cases or in `ids`.

    `path` starts with the position of the argument, from 0: `(0, "email")`,
    `(1, EACH, "name")`. Cases without that field stay as they are. Without a
    `replacement`, equal values get equal stand-ins of the same type and different
    ones get different ones, none of which any case already has there. They are
    random, so that a visible one does not give a held-back one away. Inputs that
    `record` made hold no data and change only if `ids` names them.

    The original then runs again on every changed input, so the case is still what
    it does. One that no longer gives a usable result is left out, and so is one that
    became the same as another. If a held-back case and a visible one meet, the
    held-back one goes, but not when the visible one was changed into it.
    `show_held_back` as in `drop_cases`. To hide something in a result only, drop
    the case.
    """
    if not path:
        raise ValueError("the path starts with the position of an argument")
    chosen = {c.id for c in _real(plan) if not c.made} if ids is None else _known(plan, ids)
    real = _real(plan)
    taken = {encode(value) for c in real for value in _at(decode(c.input), path)}
    stand_ins: dict[str, Any] = {}

    def swap(value: Any) -> Any:
        if replacement is not PLACEHOLDER:
            return replacement
        text = encode(value)
        if text not in stand_ins:
            options = _stand_ins(value)
            stand_ins[text] = next((o for o in options if encode(o) not in taken), _stand_in_any(value))
            taken.add(encode(stand_ins[text]))
        return stand_ins[text]

    changed: set[int] = set()
    masked: dict[str, None] = dict.fromkeys(plan._masked)
    matched = False
    cases: list[PlannedCase] = []
    for case in real:
        args = decode(case.input)
        if case.id in chosen and (values := _at(args, path)):
            matched = True
            text = encode(_swapped(args, path, swap))
            if text != case.input:
                if why := _does_not_fit(plan.unit.spec, decode(text)):
                    raise ValueError(f"the replacement cannot go there: {why}")
                changed.add(case.id)
                gone = [leaf for value in values if value != replacement for leaf in _leaves(value)]
                masked.update(dict.fromkeys(map(encode, gone)))
                case = replace(case, input=text, expected="")
        cases.append(case)
    if not matched:
        raise ValueError(f"no chosen case has a field at {tuple(path)!r:.200}")

    # The first of the same wins: a held-back one that stays as it is, or the visible
    # one would show it; then visible before held back, and unchanged before changed.
    unique: dict[str, PlannedCase] = {}
    left_out = []
    for case in sorted(cases, key=lambda c: (not c.held_back or c.id in changed, c.held_back, c.id in changed)):
        if case.input in unique:
            left_out.append(LeftOut(case.input, case.origin, "after masking it is the same as another case"))
        else:
            unique[case.input] = case
    plan = replace(plan, left_out=(*plan.left_out, *left_out), _masked=tuple(masked))
    return _finish(plan, _rerun(plan, sorted(unique.values(), key=lambda c: c.id), changed), show=show_held_back)


def _uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _real(plan: Plan) -> list[PlannedCase]:
    return [case for case in plan.cases if case.origin != "trap"]


def _known(plan: Plan, ids: Iterable[int]) -> set[int]:
    ids = set(ids)
    if unknown := ids - {c.id for c in _real(plan)}:
        raise ValueError(f"not a case of this plan, or a trap: {sorted(unknown)}")
    return ids


def _children(value: Any, step: Any) -> list[Any]:
    """The keys or positions of `value` that `step` names."""
    if isinstance(value, list):
        if step is EACH:
            return list(range(len(value)))
        return [step] if type(step) is int and 0 <= step < len(value) else []
    if isinstance(value, dict):
        return list(value) if step is EACH else [k for k in value if type(k) is type(step) and k == step]
    return []


def _at(value: Any, path: Sequence[Any]) -> list[Any]:
    if not path:
        return [value]
    return [found for key in _children(value, path[0]) for found in _at(value[key], path[1:])]


def _swapped(value: Any, path: Sequence[Any], swap: Any) -> Any:
    if not path:
        return swap(value)
    value = value.copy() if isinstance(value, (list, dict)) else value
    for key in _children(value, path[0]):
        value[key] = _swapped(value[key], path[1:], swap)
    return value


def _leaves(value: Any, keys: bool = False) -> list[Any]:
    """The single values inside `value`; with `keys`, the keys of maps too."""
    if isinstance(value, list):
        return [leaf for item in value for leaf in _leaves(item, keys)]
    if isinstance(value, dict):
        return [leaf for k, v in value.items() for leaf in (*([k] if keys else []), *_leaves(v, keys))]
    return [value] if isinstance(value, (str, bytes, float)) or fc._is_int(value) else []


def _as_text(value: Any) -> str:
    return (value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)).casefold()


def _still_in(masked: Any, leaves: list[Any]) -> bool:
    """Whether a masked value is one of `leaves` or part of the text of one, upper
    or lower case. Too short to mean anything inside other text: only if equal."""
    needle = _as_text(masked)
    number = not isinstance(masked, (str, bytes))
    if len(needle) < (2 if number else 3):
        return len(needle) > 1 and any(type(leaf) is type(masked) and leaf == masked for leaf in leaves)
    pattern = re.compile(rf"(?<![\d.]){re.escape(needle)}(?![\d])" if number else re.escape(needle))
    raw = masked.hex() if isinstance(masked, bytes) else None
    return any(pattern.search(_as_text(leaf)) or (raw and raw in _as_text(leaf)) for leaf in leaves)


def _stand_ins(value: Any) -> Iterable[Any]:
    while True:
        number = secrets.randbelow(10**9)
        if isinstance(value, str):
            yield f"masked-{number:09}"
        elif isinstance(value, bytes):
            yield b"masked-%09d" % number
        elif isinstance(value, float) or fc._is_int(value):
            yield type(value)(number)
        else:
            return


def _stand_in_any(value: Any) -> Any:
    """For the types with too few values to keep different ones apart."""
    return False if isinstance(value, bool) else type(value)() if isinstance(value, (list, dict)) else None


def _does_not_fit(spec: FunctionSpec, args: list[Any]) -> str | None:
    try:
        fc._checked(spec).literals(args)
    except ValueError as exc:
        return str(exc)
    return None


@dataclass(frozen=True)
class _Rerun:
    cases: list[PlannedCase]
    left_out: tuple[LeftOut, ...] = ()
    changing: str | None = None
    unenforced: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    #: Why, when there are no cases at all.
    empty: str = "no input gave a result that a port can be held to"


def _rerun(plan: Plan, cases: list[PlannedCase], ids: set[int]) -> _Rerun:
    """`cases` with the original's results for those in `ids`."""
    todo = [c.input for c in cases if c.id in ids]
    found = _measure(fc._checked(plan.unit.spec), todo, plan._settings.timeout)
    kept, left_out = [], []
    for case in cases:
        if case.id not in ids:
            kept.append(case)
        elif case.input in found.results:
            kept.append(replace(case, expected=found.results[case.input], alone=case.input in found.alone))
        elif case.input in found.problems and not case.made:
            left_out.append(LeftOut(case.input, case.origin, found.problems[case.input]))
    return _Rerun(kept, tuple(left_out), found.changing, found.unenforced, found.notes)


def _finish(plan: Plan, rerun: _Rerun, first: bool = False, show: bool = False) -> Plan:
    """Everything that depends on which cases there are, worked out again."""
    settings, spec = plan._settings, plan.unit.spec
    function = fc._checked(spec)
    left_out = (*plan.left_out, *rerun.left_out)
    unenforced = tuple(dict.fromkeys((*plan.unenforced, *rerun.unenforced)))
    if plan.not_recordable_reason and not rerun.cases and not rerun.left_out:
        return replace(plan, left_out=left_out)
    if rerun.changing or not rerun.cases:
        reason = rerun.changing or rerun.empty
        return replace(plan, cases=(), not_recordable_reason=reason, unexercised=None, left_out=left_out,
                       coverage="not measured: there are no cases", warnings=(), unenforced=unenforced)  # fmt: skip
    before = {c.id for c in rerun.cases if settings.keeps_back(c)}
    cases = _split(rerun.cases, settings, first, show)
    settings = replace(settings, agreed=settings.agreed | {c.input for c in cases if c.id in before and not c.held_back})
    # Always the same ones, so that recording again does not change the set.
    bases = sorted(cases, key=lambda c: hashlib.sha256(c.input.encode()).digest())[:_MAX_TRAPS]
    traps = [
        replace(case, id=-n, origin="trap", held_back=False, alone=False, made=False, expected=_trap_answer(case.expected, function.returns, plan.float_rule))
        for n, case in enumerate(bases, 1)
    ]  # fmt: skip
    unexercised, coverage = _coverage(function, [c.input for c in cases], settings.timeout, plan.unit.first_line)
    plan = replace(plan, cases=(*cases, *traps), _settings=settings, not_recordable_reason=None, unexercised=unexercised,
                   coverage=coverage, left_out=left_out, unenforced=unenforced,
                   _notes=tuple(dict.fromkeys((*plan._notes, *rerun.notes))))  # fmt: skip
    return replace(plan, warnings=tuple(_warnings(plan)))


def _share(held_back: float, count: int) -> int:
    return max(1, round(held_back * count)) if held_back else 0


def _split(cases: list[PlannedCase], settings: _Settings, first: bool, show: bool) -> list[PlannedCase]:
    """Decide which cases are held back. The first time, up to the share that was
    asked for; later only if none is left. Never one that was visible before, and
    never all of them. One that was held back before stays so, or it is an error,
    unless the owner agreed to it, or `show` allows one now. A made input that is not needed is dropped."""
    rng = random.Random(settings.seed)  # noqa: S311 - a choice, and the seed is random
    before = {c.id for c in cases if settings.keeps_back(c)}
    held = set(before)
    free = [c for c in cases if c.id not in held and not settings.saved.was_shown(c.input)]
    # A made input that only raises an error says little: `{"x": 1}` for a function
    # that wants "email". So those come after the inputs that were given.
    made = [c.id for c in free if c.made and not c.expected.startswith('["e"')]
    errors = [c.id for c in free if c.made and c.expected.startswith('["e"')]
    given = [c.id for c in free if not c.made and c.origin != "edge"]
    edges = [c.id for c in free if not c.made and c.origin == "edge"]
    want = _share(settings.held_back, sum(not c.made for c in cases))
    need = max(0, want - len(held)) if first else int(bool(want) and not held)
    for pool in (made, errors, given, edges):
        rng.shuffle(pool)
    half = min(len(made), (need + 1) // 2)
    held |= {*[*made[:half], *given, *made[half:], *errors, *edges][:need]}
    cases = [c for c in cases if c.id in held or not c.made]
    if len(held) == len(cases):
        may_show = [c for c in cases if show or c.id not in before]
        if not may_show:
            raise PlanRefused("every case that is left was held back before, and agents must see at least one. Give an "
                              "input that is new, or say show_held_back=True: then agents see what was held back")
        held.discard(min(may_show, key=lambda c: (c.made, c.id)).id)
    return [replace(c, held_back=c.id in held) for c in cases]


def _warnings(plan: Plan) -> Iterable[str]:
    spec = plan.unit.spec
    if name := _changing_name(fc._checked(spec).language, spec.code):
        yield f"it uses {name}, which can change between runs; recorded because assume_stable was set"
    if names := _machine_names(fc._checked(spec).language, spec.code):
        yield f"it uses {', '.join(names)}, so its answers may be different on another computer"
    yield from plan._notes
    if plan.unenforced:
        yield "this machine could not fully block the network while the original ran"
    if now := [c.id for c in _real(plan) if not c.held_back and c.input in plan._settings.agreed]:
        yield f"case(s) {_short(now)} were held back before, and agents will see them from now on"
    held = [c for c in _real(plan) if c.held_back]
    if not plan._settings.held_back and not held:
        yield "no case is held back, because held_back is 0: a port that only knows the visible answers would pass"
    elif len(held) < _share(plan._settings.held_back, sum(not c.made for c in _real(plan))):
        yield f"only {len(held)} case(s) are held back, fewer than asked: the others were visible before, or there are too few"
    if any(c.origin == "edge" for c in held):
        yield "some held-back cases are edge values, which are easy to guess; give more inputs"
    for language, function in ((f.language, f) for f in _others(spec, None)):
        unable = []
        for case in _real(plan):
            try:
                function.literals(decode(case.input))
            except ValueError:
                unable.append(case.id)
        if unable:
            yield f"a {language} port cannot be given the input of case(s) {_short(unable)}, so it can never match them all"
    for masked in map(decode, plan._masked):
        where = [c.id for c in plan.cases if _still_in(masked, _leaves([decode(c.input), decode(c.expected)], keys=True))]
        if where:
            yield f"a value that was masked is still in case(s) {_short(where)}"
        if _still_in(masked, [plan.unit.file_path, spec.name]):
            yield "a value that was masked is also in the file's path or the function's name"


def _short(ids: list[int]) -> str:
    return ", ".join(map(str, ids[:10])) + (f" and {len(ids) - 10} more" if len(ids) > 10 else "")


# ── confirming and saving ───────────────────────────────────────────────────


class ConfirmedPlan:
    """A plan that a person agreed to send. Only `confirm` makes one that `save`
    accepts; a copy, or one made any other way, is refused."""

    __slots__ = ("__weakref__", "plan")

    def __init__(self) -> None:
        raise PlanRefused("only confirm(plan, digest) makes a confirmed plan")


_confirmed: weakref.WeakKeyDictionary[ConfirmedPlan, str] = weakref.WeakKeyDictionary()


def confirm(plan: Plan, digest: str) -> ConfirmedPlan:
    """Say yes to a plan. `digest` is the one from the preview that the person saw,
    so a yes to an older version of the plan does not count for this one."""
    if type(plan) is not Plan or digest != plan.digest:
        raise PlanRefused("the plan is not the one that was shown; show it again")
    made = object.__new__(ConfirmedPlan)
    made.plan = plan
    _confirmed[made] = digest
    return made


@dataclass(frozen=True)
class Saved:
    unit_id: UUID
    added: int
    removed: int


def save(tx: Tx, confirmed: ConfirmedPlan, *, replace_existing: bool = False, seen: Recorded | None = None) -> Saved:
    """Write the confirmed plan. Never commits. Call it through
    OwnerDatabase.run, or a guest that holds a job locked can keep it out.

    Afterwards the unit's cases are exactly the plan's. If it has others now,
    ExistingCases is raised and nothing is written, unless `replace_existing`.
    AlreadyShown if a case that is to be held back was visible before, and
    HeldBackBefore for the opposite, but for the inputs that the plan names.
    `seen` is what `recorded` said when the person was shown what would be replaced:
    ChangedMeanwhile if it is not so any more.
    A changed set of cases makes the unit's matched jobs stale.
    """
    digest = _confirmed.get(confirmed) if type(confirmed) is ConfirmedPlan else None
    if digest is None:
        raise PlanRefused("this plan has not been confirmed")
    content = _content(confirmed.plan)
    if _digest(content) != digest:
        raise PlanRefused("the plan changed after it was confirmed; show it again")

    project_id = UUID(content["project_id"])
    planned = {
        rows.case_hash(c["input"], c["expected"], c["origin"], c["held_back"]): c for c in content["cases"]
    }  # fmt: skip
    with tx.savepoint():
        if seen is not None:
            # As put_unit does first, so nobody else writes to the project's units from here on.
            tx.execute("select 1 from codecalc.projects where id = %s for no key update", project_id)
            if recorded(tx, project_id, content["file_path"], content["name"]) != seen:
                raise ChangedMeanwhile
        # put_unit locks the row, so the count sees what another machine saved a
        # moment ago, and nobody adds a case between the count and the insert.
        unit_id = rows.put_unit(
            tx, project_id, name=content["name"], params=content["params"], returns=content["returns"],
            float_rule=FloatRule(**content["float_rule"]), file_path=content["file_path"],
            git_commit=content["git_commit"], source_hash=content["source_hash"], position=content["position"],
            depends_on=[UUID(other) for other in content["depends_on"]])  # fmt: skip
        held = [_shown_key(unit_id, c["input"]) for c in content["cases"] if c["held_back"]]
        shown = tx.value("select count(*) from codecalc.shown_inputs where unit_id = %s and hash = any(%s::text[])",
                         unit_id, held)  # fmt: skip
        if shown:
            raise AlreadyShown(shown)
        agreed = set(content["shown_after_held_back"])
        seen = [_shown_key(unit_id, c["input"]) for c in content["cases"]
                if not c["held_back"] and c["origin"] != "trap" and c["input"] not in agreed]
        kept = tx.value("select count(*) from codecalc.held_inputs h where unit_id = %s and hash = any(%s::text[]) and not "
                        "exists (select 1 from codecalc.shown_inputs s where s.unit_id = h.unit_id and s.hash = h.hash)",
                        unit_id, seen)  # fmt: skip
        if kept:
            raise HeldBackBefore(kept)
        removed = rows.cases_besides(tx, unit_id, planned)
        if removed and not replace_existing:
            raise ExistingCases(removed)
        if removed:
            removed = rows._delete_cases_besides(tx, unit_id, planned)
        added = rows._insert_cases(
            tx, unit_id,
            [rows.NewCase(decode(c["input"]), decode(c["expected"]), c["origin"], c["held_back"])
             for c in planned.values()])  # fmt: skip
        unexercised = content["unexercised"]
        tx.execute(
            "update codecalc.units set not_recordable_reason = %s::text, unexercised = %s::jsonb, updated_at = now() "
            "where id = %s",
            content["not_recordable_reason"], None if unexercised is None else to_json(unexercised), unit_id)  # fmt: skip
    return Saved(unit_id, added, removed)
