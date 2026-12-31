"""Compare one function in two languages by running it. No LLM in this module.

verify_function builds a small program per language around the caller's own code,
runs both on the same inputs through the executor, and compares the results as
typed values (values.py), not as printed text.

How a result gets out: the program prints one line per case, `<marker> <case
number> <flag> <encoded value>`, always starting on a fresh line. The flag is
`exact`, or `rounded:` and a list of numbers, which say what integers in the
value the language may have rounded before they were written: 0 is the first
integer in the text, map keys included. The marker is random for every run and
every other line is ignored, so nothing the code happens to print is read as a
result.

VALUES ARE COMPARED, NOT CLASSES. A Python IntEnum member is its integer, a
Counter is a map and a str subclass is text, because that is all the other
language could be asked to return. Go and Rust are held to the declared type
because their compilers are.

A match needs the whole output. If a run's output was cut at the size limit or
could not all be read, no case of that run is a match and the check does not pass:
a second result, or an error, may be in the part that is missing. A wrong answer
in the part that arrived is still a mismatch.

THE CODE UNDER TEST CAN FORGE A RESULT. It runs in the same program as the
marker, so a port written to cheat could find the marker and print any answer it
likes. That is accepted at this stage: the check catches honest mistakes, not a
hostile author. A forged line that repeats a case number is only noticed because
there are then two, which makes that case inconclusive.

Inputs are written into the program as literals. That is an injection boundary:
each builder's `literal` must return text that no input can end early, on one
ASCII line.

The function is expected not to depend on earlier calls. Cases share a program
until one of them stops it or hangs; the cases left without a result then run
alone, where nothing an earlier call kept exists. Their reasons say so.

A timer or a thread that the code leaves running keeps its program alive until
the timeout. Results already printed still count (except on the Python fallback
executor, which drops them), but the check takes that long.

A new language is one more `_Builder` in `_BUILDERS`. Nothing else here knows
what language it is running.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import math
import re
import secrets
import struct
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from typing import ClassVar

from . import executor, registry
from .values import ERROR_KINDS, MAX_DEPTH, ErrorValue, FloatRule, UnholdableError, decode, encode, same


@dataclass(frozen=True)
class FunctionSpec:
    """One function in one language. `params` and `returns` are type names:
    int, float, str, bytes, bool, null, list[T], map[K,V], and T? for "or null".

    `code` has to define the function with exactly these types:

    * Python: the types of the same names (dict for map).
    * Node: numbers, strings, Uint8Array, arrays and Map. To say which kind of
      error it raises, a thrown object has a `codecalcKind`. Without one, only a
      TypeError has a kind (`type`).
    * Go: int64, float64, string, []byte, bool, []T, map[K]V, and *T for T?. It may
      return (T, error). It cannot be generic.
    * Rust (edition 2021, no crates): i64, f64, bool, Vec<T>, BTreeMap<K, V>,
      Option<T>, String and Vec<u8>. Whole inputs are borrowed: &str, &[u8], &[T],
      &BTreeMap<K, V>, and Option of those. It may return Result<T, E>.
    * Elixir: a function of `defmodule Port`, with integers, floats, binaries,
      lists, maps, true, false and nil.

    In Go, Rust and Elixir an error whose text is one of ERROR_KINDS is of that
    kind, and so are the runtime's own divide by zero and index out of range.
    Everything else is `other`, which never counts as the same error.
    """

    language: str
    code: str
    name: str
    params: tuple[str, ...]
    returns: str


# ── types ───────────────────────────────────────────────────────────────────

_SCALARS = {"int": int, "float": float, "str": str, "bytes": bytes, "bool": bool, "null": type(None)}

#: Bounds the recursion in _parse_type. Real types are a few dozen characters.
_MAX_TYPE_LENGTH = 200


@dataclass(frozen=True)
class _Type:
    name: str
    args: tuple[_Type, ...] = ()
    optional: bool = False


def _type(text: str) -> _Type:
    """The parsed type. ValueError if `text` is not a type this module knows."""
    if isinstance(text, str) and len(text) <= _MAX_TYPE_LENGTH:
        parsed, rest = _parse_type(re.sub(r"(?<=[\[,]) +", "", text))
        if parsed is not None and not rest:
            return parsed
    raise ValueError(f"unknown type {text!r:.80}")


def _parse_type(text: str) -> tuple[_Type | None, str]:
    """A type at the start of `text`, and what follows it. (None, _) if there is none."""
    name = re.match(r"[a-z]*", text).group()
    rest = text[len(name) :]
    args: list[_Type] = []
    if name in ("list", "map"):
        for opening in "[" if name == "list" else "[,":
            if not rest.startswith(opening):
                return None, rest
            arg, rest = _parse_type(rest[1:])
            if arg is None:
                return None, rest
            args.append(arg)
        if not rest.startswith("]") or (name == "map" and args[0].name not in _SCALARS):
            return None, rest
        rest = rest[1:]
    elif name not in _SCALARS:
        return None, rest
    optional = rest.startswith("?")
    return _Type(name, tuple(args), optional), rest[optional:]


def _is_float(value: int) -> bool:
    """Whether some float is exactly this integer."""
    try:
        return int(float(value)) == value
    except OverflowError:
        return False


def _misfit(value, kind: _Type) -> str | None:
    """Why `value` is not a `kind`, or None. Exact types only: 1 is not a float."""
    if value is None and kind.optional:
        return None
    if kind.name in _SCALARS:
        if type(value) is _SCALARS[kind.name]:
            return None
        if kind.name == "float" and type(value) is int and not _is_float(value):
            return "no float holds this integer exactly"
        if kind.name == "int" and type(value) is float and str(value) == "-0.0":
            return "negative zero is not an integer"
        return f"a value of type {type(value).__name__} is not {kind.name}"
    if kind.name == "list":
        if type(value) is not list:
            return f"a value of type {type(value).__name__} is not a list"
        return next((why for item in value if (why := _misfit(item, kind.args[0]))), None)
    if type(value) is not dict:
        return f"a value of type {type(value).__name__} is not a map"
    key_type, item_type = kind.args
    return next(
        (why for k, v in value.items() if (why := _misfit(k, key_type) or _misfit(v, item_type))),
        None,
    )


# ── one builder per language ────────────────────────────────────────────────


#: Every integer up to this one, either sign, is exactly a double.
_EXACT_LIMIT = 2**53 - 1


class _Builder(ABC):
    """Turns a function and its inputs into a program in one language.

    The program calls the function once per case, in order, and prints:

    * `<marker> ready`, once the caller's code has loaded and the function exists;
    * `<marker> <n> <flag> <encoded value>` as soon as case n returns or raises.
      The flag is `exact`, except in a language whose ordinary integers are
      doubles: there it is `rounded:` and the place of each one past 2^53 - 1.
      Only Node does that, and not for a BigInt.

    Each is written in one piece as "\\n" + line + "\\n", past any output buffer
    the caller's code may have replaced. The leading newline ends whatever the
    function printed. A returned value the format has no spelling for is written
    as text that `decode` refuses, never as something that could match.
    """

    #: What a function may be called. The name goes into the program as is.
    name = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

    #: Finds the lines of a failed program's error output that say what went wrong,
    #: and which of them to show: interpreters put it last, compilers first.
    complaint = re.compile(r"[\w.]*(?:Error|Exception)\b.*")
    complaint_index = -1

    #: Whether the executor compiles this language as part of running it.
    compiles_when_run = False

    def refusal(self, kind: _Type, whole_result: bool) -> str | None:
        """Why this language has no version of `kind`, or None. The types inside it
        are asked about separately. `whole_result` is True for a return type."""
        return None

    def complaint_in(self, lines: list[str], code: str) -> str | None:
        """What a failed program's error output says went wrong, or None. `lines`
        has no empty ones. `code` is the caller's."""
        named = [line for line in lines if self.complaint.fullmatch(line)]
        return named[self.complaint_index] if named else None

    def signature(self, spec: FunctionSpec, params: list[_Type], returns: _Type) -> str:
        """The signature the function has to have, for a language that checks it."""
        return ""

    def needed(self, returns: _Type, declared: str) -> str:
        """What to call the declared return type when something else came back."""
        return declared

    @abstractmethod
    def literal(self, value, kind: _Type) -> str:
        """`value` as source text. ValueError, saying why, if this language's
        version of `kind` cannot hold it. `value` already fits `kind`."""

    @abstractmethod
    def program(
        self, spec: FunctionSpec, params: list[_Type], returns: _Type, calls: list[list[str]], marker: str
    ) -> str:
        """The whole program. `calls` holds one list of literals per case."""


def _quoted(value: str, escape: Callable[[int], str]) -> str:
    """`value` in double quotes, for a language that spells any character by its
    number, as `escape` does. Only plain ASCII stands for itself, and not the
    characters that end a literal or start an interpolation somewhere."""
    return '"' + "".join(c if " " <= c <= "~" and c not in '"\\#${' else escape(ord(c)) for c in value) + '"'


def _fill(template: str, **parts: str) -> str:
    """Replace each @@NAME@@ once, in one pass, so text that comes in through one
    part is never searched for another."""
    return re.sub(r"@@([A-Z]+)@@", lambda found: parts[found.group(1)], template)


# The caller's code is a string that this child program runs in a module of its
# own, so its names cannot clash with the ones here, a syntax error in it is an
# ordinary "did not load", and `if __name__ == "__main__"` does not run. The exec
# is in the sandboxed child, never in codecalc's own process.
_PYTHON = r"""
import json, os, struct, sys, types

MARKER = "@@MARKER@@"
RETURNS = json.loads(@@RETURNS@@)
KINDS = ((ZeroDivisionError, "zero_division"), (OverflowError, "overflow"), (IndexError, "range"),
         (KeyError, "range"), (TypeError, "type"), (ValueError, "value"))

def write(text, out=os.write):
    data = f"\n{MARKER} {text}\n".encode("ascii")
    while data:
        data = data[out(1, data):]

# `kind` is the declared type at this place, or None where the value has already
# left the declared shape. It only turns a whole number into the float it is.
def spell(v, kind, depth):
    if v is None or depth > @@DEEPEST@@:
        return '["n"]'
    name, inner = (kind["name"], kind["args"]) if kind else ("", ())
    if name == "float" and isinstance(v, int) and not isinstance(v, bool):
        try:
            v = float(v) if int(float(v)) == v else v
        except OverflowError:
            pass
    if isinstance(v, bool):
        return '["b",true]' if v else '["b",false]'
    if isinstance(v, int):
        return f'["i","{int(v)}"]'
    if isinstance(v, float):
        return '["f","%s"]' % ("7ff8000000000000" if v != v else struct.pack(">d", v).hex())
    if isinstance(v, str):
        # Two halves of a pair must not join up into a real character.
        broken = any("\ud800" <= c <= "\udfff" for c in v)
        return '["s",%s]' % json.dumps("\ud800" if broken else v)
    if isinstance(v, bytes):
        return f'["y","{v.hex()}"]'
    if isinstance(v, list):
        item = inner[0] if name == "list" else None
        return '["l",[%s]]' % ",".join([spell(x, item, depth + 1) for x in v])
    if isinstance(v, dict):
        key, item = inner if name == "map" else (None, None)
        pairs = sorted((spell(k, key, depth + 1), spell(x, item, depth + 1)) for k, x in v.items())
        return '["m",[%s]]' % ",".join([f"[{k},{x}]" for k, x in pairs])
    return '["?",%s]' % json.dumps("Python type " + type(v).__name__)

def result(value):
    limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        return spell(value, RETURNS, 1)
    except Exception as exc:
        return '["?",%s]' % json.dumps("a value that cannot be read: " + type(exc).__name__)
    finally:
        sys.set_int_max_str_digits(limit)

module = sys.modules["codecalc_port"] = types.ModuleType("codecalc_port")
exec(compile(@@CODE@@, "port.py", "exec", dont_inherit=True), module.__dict__)
port = getattr(module, "@@NAME@@")
if not callable(port):
    raise TypeError("@@NAME@@ is not a function")
write("ready")
for index, case in enumerate([
@@CASES@@
]):
    try:
        value = port(*case)
    except Exception as exc:
        kind = next((k for t, k in KINDS if isinstance(exc, t)), "other")
        write(f'{index} exact ["e","{kind}"]')
    else:
        write(f"{index} exact {result(value)}")
"""


class _Python(_Builder):
    def literal(self, value, kind: _Type) -> str:
        if isinstance(value, str):
            return ascii(value)
        if isinstance(value, float):
            # repr of an infinity or a NaN is a bare name, not a literal
            return f"float({str(value)!r})"
        if isinstance(value, list):
            return f"[{', '.join(self.literal(item, kind.args[0]) for item in value)}]"
        if isinstance(value, dict):
            key_type, item_type = kind.args
            pairs = (f"{self.literal(k, key_type)}: {self.literal(v, item_type)}" for k, v in value.items())
            return f"{{{', '.join(pairs)}}}"
        return repr(value)

    def program(self, spec, params, returns, calls, marker) -> str:
        return _fill(
            _PYTHON,
            MARKER=marker,
            DEEPEST=str(MAX_DEPTH + 1),
            CODE=ascii(spec.code),
            RETURNS=repr(json.dumps(asdict(returns))),
            NAME=spec.name,
            CASES="\n".join(f"[{', '.join(call)}]," for call in calls),
        )


# The caller's code comes first and as is, so that directives, imports and
# exports in it keep working. The harness is one function after it. It takes the
# built-ins it needs from globalThis, because the caller may have reused a name.
_NODE = r"""@@CODE@@
;(function (port) {
  const { Array, BigInt, Buffer, DataView, ArrayBuffer, JSON, Map, Number, Object, String, TypeError, Uint8Array, process } = globalThis;
  const fs = typeof require === "function" ? require("fs") : process.getBuiltinModule("fs");
  const KINDS = @@KINDS@@;
  function write(text) {
    const data = Buffer.from(`\n@@MARKER@@ ${text}\n`, "latin1");
    for (let at = 0; at < data.length;) {
      try {
        at += fs.writeSync(1, data, at);
      } catch (e) {
        if (e.code !== "EAGAIN") throw e; // a full pipe: try again
      }
    }
  }
  const quote = (s) =>
    JSON.stringify(s).replace(/[\u007f-\uffff]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
  function float(v) {
    if (v !== v) return '["f","7ff8000000000000"]';
    const view = new DataView(new ArrayBuffer(8));
    view.setFloat64(0, v);
    return `["f","${view.getBigUint64(0).toString(16).padStart(16, "0")}"]`;
  }
  // A Number past 2^53 - 1 is written with a ~ first, which `report` takes out
  // again. No text can hold this start of an integer, because quotes in it are
  // escaped.
  const unmarked = (s) => s.replace(/\["i","~/g, '["i","');
  const odd = (what) => `["?",${quote(what)}]`;
  // `type` is the declared type at this place, or undefined where the value has
  // already left the declared shape. It only decides how a number is written.
  function spell(v, type, depth) {
    if (depth > @@DEEPEST@@) return '["n"]';
    const name = type ? type.name : "";
    const inner = type ? type.args : [];
    if (v === null || (v === undefined && type && (type.optional || name === "null"))) return '["n"]';
    if (typeof v === "boolean") return `["b",${v}]`;
    if (typeof v === "bigint") return `["i","${v}"]`;
    if (typeof v === "number") {
      // -0 is not an integer, and BigInt(-0) would hide that.
      if (name !== "int" || !Number.isInteger(v) || Object.is(v, -0)) return float(v);
      return `["i","${Number.isSafeInteger(v) ? "" : "~"}${BigInt(v)}"]`;
    }
    if (typeof v === "string") return `["s",${quote(v)}]`;
    if (v instanceof Uint8Array) return `["y","${Buffer.from(v).toString("hex")}"]`;
    if (Array.isArray(v)) {
      const items = [];
      for (let i = 0; i < v.length; i++) {
        const hole = !Object.prototype.hasOwnProperty.call(v, i);
        items.push(hole ? odd("a missing array element") : spell(v[i], name === "list" ? inner[0] : undefined, depth + 1));
      }
      return `["l",[${items.join(",")}]]`;
    }
    const plain = typeof v === "object" && [null, Object.prototype].includes(Object.getPrototypeOf(v));
    if (v instanceof Map || plain) {
      const [key, item] = name === "map" ? inner : [];
      const pairs = (plain ? Object.entries(v) : Array.from(v)).map(
        ([k, x]) => `[${spell(k, key, depth + 1)},${spell(x, item, depth + 1)}]`,
      );
      // Plain code-unit order. No encoded key is the start of another, so
      // sorting whole pairs sorts by key.
      const order = pairs.map((pair) => [unmarked(pair), pair]).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
      return `["m",[${order.map(([, pair]) => pair).join(",")}]]`;
    }
    return odd(typeof v === "object" ? String(v.constructor && v.constructor.name) : typeof v);
  }
  function result(v) {
    try {
      return spell(v, @@RETURNS@@, 1);
    } catch (e) {
      return '["?","a value that cannot be read"]';
    }
  }
  function kindOf(e) {
    if (e === null || typeof e !== "object") return "other";
    if (KINDS.includes(e.codecalcKind)) return e.codecalcKind;
    // Not RangeError: indexing never throws one, but endless recursion does.
    return e instanceof TypeError ? "type" : "other";
  }
  if (typeof port !== "function") throw new TypeError("@@NAME@@ is not a function");
  write("ready");
  [
@@CASES@@
  ].forEach((inputs, index) => {
    let value;
    try {
      value = port(...inputs());
    } catch (e) {
      write(`${index} exact ["e","${kindOf(e)}"]`);
      return;
    }
    const text = result(value);
    const rounded = [];
    let count = 0;
    for (const [, mark] of text.matchAll(/\["i","(~?)/g)) {
      if (mark) rounded.push(count);
      count++;
    }
    write(`${index} ${rounded.length ? "rounded:" + rounded.join(",") : "exact"} ${unmarked(text)}`);
  });
})(@@NAME@@);
"""


class _Node(_Builder):
    name = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")

    def literal(self, value, kind: _Type) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            if abs(value) > _EXACT_LIMIT:
                raise ValueError("the integer is past 2^53 - 1, the largest that node holds exactly")
            return str(value)
        if isinstance(value, float):
            return f"Number({json.dumps(str(value).replace('inf', 'Infinity'))})"
        if isinstance(value, str):
            return json.dumps(value)
        if isinstance(value, bytes):
            return f"new Uint8Array([{','.join(map(str, value))}])"
        if isinstance(value, list):
            return f"[{', '.join(self.literal(item, kind.args[0]) for item in value)}]"
        if any(isinstance(k, float) and str(k) == "-0.0" for k in value):
            raise ValueError("a node Map turns the key -0.0 into 0.0")
        key_type, item_type = kind.args
        pairs = (f"[{self.literal(k, key_type)}, {self.literal(v, item_type)}]" for k, v in value.items())
        return f"new Map([{', '.join(pairs)}])"

    def program(self, spec, params, returns, calls, marker) -> str:
        return _fill(
            _NODE,
            CODE=spec.code,
            KINDS=json.dumps(ERROR_KINDS),
            MARKER=marker,
            DEEPEST=str(MAX_DEPTH + 1),
            RETURNS=json.dumps(asdict(returns)),
            NAME=spec.name,
            CASES="\n".join(f"    () => [{', '.join(call)}]," for call in calls),
        )


# ── Go and Rust: finding the caller's own main ──


def _tokens(pattern: re.Pattern, code: str) -> list[tuple[str, int, int]]:
    """(text, start, bracket depth) for each token. Group 1 of `pattern` is a token
    that is not a comment or a space, so a bracket in a string is not a bracket."""
    found = []
    depth = 0
    for match in pattern.finditer(code):
        text = match[1]
        if text is None:
            continue
        if text in ("}", ")", "]"):
            depth -= 1
        found.append((text, match.start(1), depth))
        if text in ("{", "(", "["):
            depth += 1
    return found


def _rename_main(pattern: re.Pattern, code: str, keyword: str, renamed: str) -> tuple[str, bool]:
    """`code` with its top-level function main renamed, so that the program can have
    its own, and whether there was one. Renamed and not removed, because it may be
    all that uses an import or another function."""
    tokens = _tokens(pattern, code)
    starts = [
        (start, len(name))
        for (word, _, depth), (name, start, _) in itertools.pairwise(tokens)
        if word == keyword and name in ("main", "r#main") and depth == 0
    ]
    for start, length in reversed(starts):
        code = f"{code[:start]}{renamed}{code[start + length :]}"
    return code, bool(starts)


def _int64(value: int) -> int:
    if not -(2**63) <= value < 2**63:
        raise ValueError("the integer does not fit in 64 bits")
    return value


def _float_bits(value: float) -> str:
    return f"0x{struct.pack('>d', value).hex()}"


# ── Go ──

_GO_TOKEN = re.compile(
    r"""//[^\n]*|/\*.*?\*/|\s+
    |("(?:\\.|[^"\\\n])*"|`[^`]*`|'(?:\\.|[^'\\\n])+'|\w+|.)""",
    re.DOTALL | re.VERBOSE,
)

# Go refuses an unused import, but not one package imported twice under two names.
# So the caller's imports stay as they are, and the harness has its own, under
# names of its own, on the line of the package clause.
_GO_IMPORTS = "".join(
    f'; import codecalc{path.rpartition("/")[2].title()} "{path}"'
    for path in (
        "encoding/hex", "fmt", "math", "os", "reflect", "runtime", "sort", "strings", "unicode/utf16", "unicode/utf8",
    )
)  # fmt: skip

# The harness shares one scope with the caller's code, and a caller may well have
# its own `len`, `append`, `min` or `error`. So it does without every predeclared
# name but these.
_GO_NEEDS = frozenset(
    ["string", "bool", "int", "int64", "float64", "byte", "rune", "comparable", "nil", "true", "false", "recover"]
)

_GO = r"""
var codecalcOut = codecalcOs.Stdout

func codecalcWrite(text string) { codecalcOut.WriteString("\n@@MARKER@@ " + text + "\n") }

func codecalcBool(v bool) string    { return codecalcFmt.Sprintf(`["b",%t]`, v) }
func codecalcInt(v int64) string    { return codecalcFmt.Sprintf(`["i","%d"]`, v) }
func codecalcBytes(v []byte) string { return `["y","` + codecalcHex.EncodeToString(v) + `"]` }
func codecalcFloat(v float64) string {
	if v != v {
		return `["f","7ff8000000000000"]`
	}
	return codecalcFmt.Sprintf(`["f","%016x"]`, codecalcMath.Float64bits(v))
}
func codecalcQuote(v string) string {
	if !codecalcUtf8.ValidString(v) {
		return `"\ud800"` // the reader refuses it; []rune would turn it into U+FFFD
	}
	var b codecalcStrings.Builder
	b.WriteByte('"')
	for _, u := range codecalcUtf16.Encode([]rune(v)) {
		switch {
		case u == '"' || u == '\\':
			b.WriteByte('\\')
			b.WriteByte(byte(u))
		case u >= 32 && u < 127:
			b.WriteByte(byte(u))
		case u == '\b':
			b.WriteString(`\b`)
		case u == '\t':
			b.WriteString(`\t`)
		case u == '\n':
			b.WriteString(`\n`)
		case u == '\f':
			b.WriteString(`\f`)
		case u == '\r':
			b.WriteString(`\r`)
		default:
			codecalcFmt.Fprintf(&b, `\u%04x`, u)
		}
	}
	b.WriteByte('"')
	return b.String()
}
func codecalcStr(v string) string { return `["s",` + codecalcQuote(v) + `]` }
func codecalcList[T interface{}](item func(T) string) func([]T) string {
	return func(v []T) string {
		var b codecalcStrings.Builder
		for i, x := range v {
			if i > 0 {
				b.WriteString(",")
			}
			b.WriteString(item(x))
		}
		return `["l",[` + b.String() + `]]`
	}
}
func codecalcMap[K comparable, V interface{}](key func(K) string, item func(V) string) func(map[K]V) string {
	return func(v map[K]V) string {
		var b codecalcStrings.Builder
		for k, x := range v {
			b.WriteString("\n[" + key(k) + "," + item(x) + "]")
		}
		if b.String() == "" {
			return `["m",[]]`
		}
		pairs := codecalcStrings.Split(b.String()[1:], "\n") // no encoded value holds a newline
		codecalcSort.Strings(pairs)
		return `["m",[` + codecalcStrings.Join(pairs, ",") + `]]`
	}
}
func codecalcOptional[T interface{}](item func(T) string) func(*T) string {
	return func(v *T) string {
		if v == nil {
			return `["n"]`
		}
		return item(*v)
	}
}
func codecalcPtr[T interface{}](v T) *T { return &v }

func codecalcOdd(what string) string { return `["?",` + codecalcQuote(what) + `]` }

func codecalcAs[T interface{}](spell func(T) string) func(interface{}) string {
	return func(v interface{}) string { return spell(v.(T)) }
}

func codecalcError(kind string) string { return `["e","` + kind + `"]` }
func codecalcKind(text string) string {
	for _, kind := range []string{@@KINDS@@} {
		if text == kind {
			return kind
		}
	}
	return "other"
}
func codecalcPanic(p interface{}) string {
	if e, ok := p.(codecalcRuntime.Error); ok {
		text := e.Error()
		switch {
		case codecalcStrings.HasSuffix(text, "integer divide by zero"):
			return "zero_division"
		case codecalcStrings.Contains(text, "index out of range"), codecalcStrings.Contains(text, "slice bounds out of range"):
			return "range"
		}
		return "other"
	}
	return codecalcKind(codecalcFmt.Sprint(p))
}

// Go hands a call's results straight on, however many there are.
func codecalcAll(results ...interface{}) []interface{} { return results }

func codecalcCount(results interface{}) int { return codecalcReflect.ValueOf(results).Len() }

// For a function declared to return null. It may return nothing, which cannot be
// handed on, or an error, which must not be lost.
func codecalcCall(f interface{}, inputs ...codecalcReflect.Value) []interface{} {
	results := codecalcReflect.ValueOf(f).Call(inputs)
	if codecalcCount(results) == 0 {
		return codecalcAll()
	}
	return codecalcAll(results[0].Interface())
}

// What the function is declared to return, if that is not the wanted type, alone
// or with an error, or else "". This asks the function and not its results: an
// `any` that holds an int64 looks like an int64, and a nil says nothing about its
// type. `wanted` is nil for null.
func codecalcMisdeclared(f interface{}, wanted codecalcReflect.Type) string {
	t := codecalcReflect.TypeOf(f)
	n := t.NumOut()
	rest := n
	if wanted != nil && n > 0 && t.Out(0) == wanted {
		rest = n - 1
	}
	if wanted == nil || rest < n {
		if rest == 0 || rest == 1 && t.Out(n-1) == codecalcReflect.TypeOf(codecalcFmt.Errorf).Out(0) {
			return ""
		}
	}
	switch n {
	case 0:
		return "nothing"
	case 1:
		return "Go type " + t.Out(0).String()
	}
	types := t.Out(0).String()
	for i := 1; i < n; i++ {
		types += ", " + t.Out(i).String()
	}
	return "Go types (" + types + ")"
}

var codecalcMistake string

// `values` is how many results there are besides the error a function may add.
func codecalcCase(index int, values int, spell func(interface{}) string, call func() []interface{}) {
	text := ""
	func() {
		defer func() {
			if p := recover(); p != nil {
				text = codecalcError(codecalcPanic(p))
			}
		}()
		if codecalcMistake != "" {
			text = codecalcOdd(codecalcMistake)
			return
		}
		results := call()
		if codecalcCount(results) > values && results[values] != nil {
			text = codecalcError(codecalcKind(results[values].(interface{ Error() string }).Error()))
		} else if values == 0 {
			text = `["n"]`
		} else {
			text = spell(results[0])
		}
	}()
	codecalcWrite(codecalcFmt.Sprint(index) + " exact " + text)
}

func main() {
	codecalcMistake = codecalcMisdeclared(@@NAME@@, @@WANTED@@)
	codecalcWrite("ready")
@@CASES@@
}
"""


#: The program has a main of its own.
_NOT_MAIN = re.compile(r"(?!main$)[A-Za-z_][A-Za-z0-9_]*")


class _Go(_Builder):
    name = _NOT_MAIN
    complaint = re.compile(r"\S*main\.go:\d+(?::\d+)?: .*|panic: .*")
    complaint_index = 0
    compiles_when_run = True
    _scalars: ClassVar = {"int": "int64", "float": "float64", "str": "string", "bytes": "[]byte", "bool": "bool"}

    def refusal(self, kind: _Type, whole_result: bool) -> str | None:
        if kind.name == "null" and (kind.optional or not whole_result):
            return "in go, null can only be a function's whole result"
        if kind.name == "map" and (kind.args[0].name == "bytes" or kind.args[0].optional):
            return "a go map key cannot be bytes or optional"
        return None

    def complaint_in(self, lines: list[str], code: str) -> str | None:
        complaint = super().complaint_in(lines, code)
        tokens = _tokens(_GO_TOKEN, code)
        clash = next(
            (
                name
                for (word, _, depth), (name, _, _) in itertools.pairwise(tokens)
                if depth == 0 and word in ("func", "type", "var", "const") and name in _GO_NEEDS
            ),
            None,
        )
        if complaint and clash:
            return f"the code defines its own {clash}, which codecalc's own code needs: {complaint}"
        return complaint

    def signature(self, spec: FunctionSpec, params: list[_Type], returns: _Type) -> str:
        inputs = ", ".join(map(self._go_type, params))
        if returns.name == "null":
            return f"func {spec.name}({inputs}) with no result, or only an error"
        result = self._go_type(returns)
        return f"func {spec.name}({inputs}) {result} or ({result}, error)"

    def needed(self, returns: _Type, declared: str) -> str:
        return "no result" if returns.name == "null" else self._go_type(returns)

    def _go_type(self, kind: _Type) -> str:
        if kind.name == "list":
            name = f"[]{self._go_type(kind.args[0])}"
        elif kind.name == "map":
            name = f"map[{self._go_type(kind.args[0])}]{self._go_type(kind.args[1])}"
        else:
            name = self._scalars[kind.name]
        return f"*{name}" if kind.optional else name

    def _speller(self, kind: _Type) -> str:
        """The Go expression for the function that writes a `kind`."""
        inner = ", ".join(self._speller(arg) for arg in kind.args)
        name = f"codecalc{kind.name.title()}" + (f"({inner})" if inner else "")
        return f"codecalcOptional({name})" if kind.optional else name

    def literal(self, value, kind: _Type) -> str:
        if kind.optional:
            if value is None:
                return f"({self._go_type(kind)})(nil)"
            return f"codecalcPtr({self.literal(value, replace(kind, optional=False))})"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return f"int64({_int64(value)})"
        if isinstance(value, float):
            return f"codecalcMath.Float64frombits({_float_bits(value)})"
        if isinstance(value, str):
            return _quoted(value, lambda code: f"\\U{code:08x}")
        if isinstance(value, bytes):
            items = map(str, value)
        elif isinstance(value, list):
            items = (self.literal(item, kind.args[0]) for item in value)
        else:
            items = (f"{self.literal(k, kind.args[0])}: {self.literal(v, kind.args[1])}" for k, v in value.items())
        return f"{self._go_type(kind)}{{{', '.join(items)}}}"

    def program(self, spec, params, returns, calls, marker) -> str:
        code, _ = _rename_main(_GO_TOKEN, spec.code, "func", "codecalcUserMain")
        tokens = _tokens(_GO_TOKEN, code)
        if len(tokens) > 1 and tokens[0][0] == "package":
            name, start, _ = tokens[1]
            code = f"{code[:start]}main{_GO_IMPORTS}{code[start + len(name) :]}"
        else:
            code = f"package main{_GO_IMPORTS}\n{code}"
        cases = []
        for index, inputs in enumerate(calls):
            if returns.name == "null":
                how, call = (
                    "0, nil",
                    f"codecalcCall({', '.join([spec.name, *(f'codecalcReflect.ValueOf({x})' for x in inputs)])})",
                )
            else:
                how, call = f"1, codecalcAs({self._speller(returns)})", f"codecalcAll({spec.name}({', '.join(inputs)}))"
            cases.append(f"\tcodecalcCase({index}, {how}, func() []interface{{}} {{ return {call} }})")
        kinds = ", ".join(json.dumps(kind) for kind in ERROR_KINDS)
        null = returns.name == "null"
        wanted = "nil" if null else f"codecalcReflect.TypeOf((*{self._go_type(returns)})(nil)).Elem()"
        return code + _fill(_GO, MARKER=marker, KINDS=kinds, NAME=spec.name, WANTED=wanted, CASES="\n".join(cases))


# ── Rust ──


def _nested_comment(depth: int) -> str:
    """Rust's block comments nest, which a regular expression can follow only to a
    fixed depth."""
    inner = _nested_comment(depth - 1) + "|" if depth else ""
    return rf"/\*(?:{inner}[^*/]|\*(?!/)|/(?!\*))*\*/"


_RUST_TOKEN = re.compile(
    rf"""//[^\n]*|{_nested_comment(4)}|\s+
    |((?:b|c)?r(?P<hashes>\#*)".*?"(?P=hashes)|(?:b|c)?"(?:\\.|[^"\\])*"
      |b?'(?:\\[^\n][^'\n]*|[^'\\\n])'|'\w+|r\#\w+|\w+|.)""",
    re.DOTALL | re.VERBOSE,
)

# The harness is a module of its own at the end, so it sees neither the caller's
# types nor the caller's functions unless it asks for them. It uses no macro,
# because a macro_rules! of the caller's would reach into the module.
_RUST = r"""
#[allow(warnings)]
mod codecalc_harness {
    use std::any::Any;
    use std::collections::BTreeMap;
    use std::fmt::Display;
    use std::io::Write;
    use std::panic::{catch_unwind, set_hook, AssertUnwindSafe};

    fn write(text: &str) {
        let mut line = String::from("\n@@MARKER@@ ");
        line.push_str(text);
        line.push('\n');
        let mut out = ::std::io::stdout();
        let _ = out.write_all(line.as_bytes());
        let _ = out.flush();
    }

    fn hex(mut n: u64, digits: usize) -> String {
        let mut text = Vec::new();
        for _ in 0..digits {
            text.push(b"0123456789abcdef"[(n & 15) as usize] as char);
            n >>= 4;
        }
        text.into_iter().rev().collect()
    }

    fn wrap(tag: &str, body: &str) -> String {
        ["[\"", tag, "\",", body, "]"].concat()
    }

    pub trait CodecalcSpell {
        fn spell(&self) -> String;
    }
    impl CodecalcSpell for () {
        fn spell(&self) -> String {
            String::from("[\"n\"]")
        }
    }
    impl CodecalcSpell for bool {
        fn spell(&self) -> String {
            wrap("b", if *self { "true" } else { "false" })
        }
    }
    impl CodecalcSpell for i64 {
        fn spell(&self) -> String {
            wrap("i", &["\"", &self.to_string(), "\""].concat())
        }
    }
    impl CodecalcSpell for f64 {
        fn spell(&self) -> String {
            let bits = if self.is_nan() { 0x7ff8000000000000 } else { self.to_bits() };
            wrap("f", &["\"", &hex(bits, 16), "\""].concat())
        }
    }
    impl CodecalcSpell for String {
        fn spell(&self) -> String {
            let mut text = String::from("\"");
            for unit in self.encode_utf16() {
                match unit {
                    0x22 => text.push_str("\\\""),
                    0x5c => text.push_str("\\\\"),
                    0x08 => text.push_str("\\b"),
                    0x09 => text.push_str("\\t"),
                    0x0a => text.push_str("\\n"),
                    0x0c => text.push_str("\\f"),
                    0x0d => text.push_str("\\r"),
                    0x20..=0x7e => text.push(unit as u8 as char),
                    _ => {
                        text.push_str("\\u");
                        text.push_str(&hex(unit as u64, 4));
                    }
                }
            }
            text.push('"');
            wrap("s", &text)
        }
    }
    impl CodecalcSpell for Vec<u8> {
        fn spell(&self) -> String {
            let text: Vec<String> = self.iter().map(|b| hex(*b as u64, 2)).collect();
            wrap("y", &["\"", &text.concat(), "\""].concat())
        }
    }
    impl<T: CodecalcSpell> CodecalcSpell for Vec<T> {
        fn spell(&self) -> String {
            let items: Vec<String> = self.iter().map(|x| x.spell()).collect();
            wrap("l", &["[", &items.join(","), "]"].concat())
        }
    }
    impl<K: CodecalcSpell, V: CodecalcSpell> CodecalcSpell for BTreeMap<K, V> {
        fn spell(&self) -> String {
            let mut pairs: Vec<String> =
                self.iter().map(|(k, v)| ["[", &k.spell(), ",", &v.spell(), "]"].concat()).collect();
            pairs.sort();
            wrap("m", &["[", &pairs.join(","), "]"].concat())
        }
    }
    impl<T: CodecalcSpell> CodecalcSpell for Option<T> {
        fn spell(&self) -> String {
            match self {
                Some(v) => v.spell(),
                None => ().spell(),
            }
        }
    }

    // A function declared to return T may return T or Result<T, E>, and nothing else.
    pub enum CodecalcNever {}
    pub trait CodecalcOutcome<T> {
        type Error;
        fn outcome(self) -> Result<T, Self::Error>;
    }
    impl<T> CodecalcOutcome<T> for T {
        type Error = CodecalcNever;
        fn outcome(self) -> Result<T, CodecalcNever> {
            Ok(self)
        }
    }
    impl<T, E> CodecalcOutcome<T> for Result<T, E> {
        type Error = E;
        fn outcome(self) -> Result<T, E> {
            self
        }
    }

    // The error's text if its type has one. `(&CodecalcProbe(e)).text()` finds
    // CodecalcShown first and falls back to CodecalcHidden, so an error without
    // Display still compiles.
    pub struct CodecalcProbe<'a, E: 'a>(&'a E);
    pub trait CodecalcShown {
        fn text(&self) -> String;
    }
    impl<'a, E: Display> CodecalcShown for CodecalcProbe<'a, E> {
        fn text(&self) -> String {
            self.0.to_string()
        }
    }
    pub trait CodecalcHidden {
        fn text(&self) -> String;
    }
    impl<'a, 'b, E> CodecalcHidden for &'b CodecalcProbe<'a, E> {
        fn text(&self) -> String {
            String::new()
        }
    }

    fn failed(text: &str) -> String {
        let kinds = [@@KINDS@@];
        let kind = if kinds.contains(&text) { text } else { "other" };
        wrap("e", &["\"", kind, "\""].concat())
    }

    fn panicked(payload: &(dyn Any + Send)) -> String {
        let text = match (payload.downcast_ref::<&'static str>(), payload.downcast_ref::<String>()) {
            (Some(text), _) => text,
            (_, Some(text)) => text.as_str(),
            _ => "",
        };
        if text == "attempt to divide by zero" || text == "attempt to calculate the remainder with a divisor of zero" {
            failed("zero_division")
        } else if text.starts_with("attempt to ") && text.ends_with(" with overflow") {
            failed("overflow")
        } else if text.starts_with("index out of bounds: ")
            || (text.starts_with("range ") && text.contains(" out of range for slice of length "))
            || text.starts_with("slice index starts at ")
        {
            failed("range")
        } else {
            failed(text)
        }
    }

    fn case<F: FnOnce() -> String>(index: usize, call: F) {
        let text = match catch_unwind(AssertUnwindSafe(call)) {
            Ok(text) => text,
            Err(payload) => panicked(&*payload),
        };
        write(&[&index.to_string(), " exact ", &text].concat());
    }

    pub fn run() {
        set_hook(Box::new(|_| {}));
        write("ready");
@@CASES@@
    }
@@KEEP@@}

fn main() {
    codecalc_harness::run()
}
"""


class _Rust(_Builder):
    # `r#type` is how Rust names a function `type`. These few words have no
    # such form, except `main`, which the program needs for itself.
    name = re.compile(r"(?!(?:r#)?(?:main|crate|self|super|Self|_)$)(?:r#)?[A-Za-z_][A-Za-z0-9_]*")
    _error = re.compile(r"error(?:\[E\d+\])?: .*")
    _scalars: ClassVar = {
        "int": "i64",
        "float": "f64",
        "str": "String",
        "bytes": "Vec<u8>",
        "bool": "bool",
        "null": "()",
    }

    def refusal(self, kind: _Type, whole_result: bool) -> str | None:
        if kind.name == "map" and kind.args[0].name == "float":
            return "a rust BTreeMap key cannot be a float"
        return None

    def complaint_in(self, lines: list[str], code: str) -> str | None:
        """rustc's first error, with the "expected ..., found ..." it puts under the
        source line, and in terms of the caller's function and not the harness."""
        errors = [at for at, line in enumerate(lines) if self._error.fullmatch(line)]
        if not errors:
            return None
        first, *others = errors
        complaint = lines[first].replace(" in module `super`", "")
        if returned := re.search(r"the trait bound `(.+): (?:\w+::)*CodecalcOutcome<.*` is not satisfied", complaint):
            return f"the function returns `{returned[1]}`"
        if re.search(r"\bCodecalc[A-Z]|\bcodecalc_harness\b", complaint):
            return "the function does not have the types it needs"
        for line in lines[first + 1 : others[0] if others else None]:
            if (detail := re.search(r"expected .+, found .+", line)) and detail[0] not in complaint:
                return f"{complaint}: {detail[0]}"
        return complaint

    def signature(self, spec: FunctionSpec, params: list[_Type], returns: _Type) -> str:
        inputs = (f"Option<{self._borrowed(p)}>" if p.optional else self._borrowed(p) for p in params)
        result = self._owned(returns)
        return f"fn {spec.name}({', '.join(inputs)}) -> {result} or Result<{result}, E>"

    def _owned(self, kind: _Type) -> str:
        if kind.name == "list":
            name = f"Vec<{self._owned(kind.args[0])}>"
        elif kind.name == "map":
            name = f"BTreeMap<{self._owned(kind.args[0])}, {self._owned(kind.args[1])}>"
        else:
            name = self._scalars[kind.name]
        return f"Option<{name}>" if kind.optional else name

    def _borrowed(self, kind: _Type) -> str:
        """The type a parameter has, inside the Option if it is optional."""
        if kind.name == "str":
            return "&str"
        if kind.name in ("bytes", "list"):
            return f"&[{self._owned(replace(kind, optional=False))[4:-1]}]"
        return f"&{self._owned(replace(kind, optional=False))}" if kind.name == "map" else self._scalars[kind.name]

    def literal(self, value, kind: _Type) -> str:
        """A whole input: text, bytes, lists and maps are borrowed."""
        plain = replace(kind, optional=False)
        if value is None:
            return f"None::<{self._borrowed(plain)}>" if kind.optional else "()"
        if isinstance(value, str):
            text = self._text(value)
        elif isinstance(value, (bytes, list)):
            text = f"&{self._value(value, plain)}[..]"
        elif isinstance(value, dict):
            text = f"&{self._value(value, plain)}"
        else:
            text = self._value(value, plain)
        return f"Some({text})" if kind.optional else text

    def _text(self, value: str) -> str:
        return _quoted(value, lambda code: f"\\u{{{code:x}}}")

    def _value(self, value, kind: _Type) -> str:
        """An owned value, as it is inside a list or a map."""
        if kind.optional:
            plain = replace(kind, optional=False)
            return f"None::<{self._owned(plain)}>" if value is None else f"Some({self._value(value, plain)})"
        if value is None:
            return "()"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return f"({_int64(value)}i64)"
        if isinstance(value, float):
            return f"f64::from_bits({_float_bits(value)})"
        if isinstance(value, str):
            return f"String::from({self._text(value)})"
        name = self._owned(kind).replace("<", "::<", 1)
        if not value:
            return f"{name}::new()"
        if isinstance(value, bytes):
            return f"{name}::from([{', '.join(map(str, value))}])"
        if isinstance(value, list):
            return f"{name}::from([{', '.join(self._value(item, kind.args[0]) for item in value)}])"
        pairs = (f"({self._value(k, kind.args[0])}, {self._value(v, kind.args[1])})" for k, v in value.items())
        return f"{name}::from([{', '.join(pairs)}])"

    def program(self, spec, params, returns, calls, marker) -> str:
        code, had_main = _rename_main(_RUST_TOKEN, spec.code, "fn", "codecalc_user_main")
        # Without this a main that nothing calls is an error under deny(warnings).
        keep = "    fn keep() {\n        let _ = super::codecalc_user_main;\n    }\n" if had_main else ""
        # Raw, so that a keyword works. For any other name it means the same.
        function = f"r#{spec.name.removeprefix('r#')}"
        cases = (
            f"        case({index}, || match CodecalcOutcome::<{self._owned(returns)}>::outcome(super::{function}({', '.join(inputs)})) "
            "{ Ok(v) => v.spell(), Err(e) => failed(&(&CodecalcProbe(&e)).text()) });"
            for index, inputs in enumerate(calls)
        )
        kinds = ", ".join(json.dumps(kind) for kind in ERROR_KINDS)
        return code + _fill(_RUST, MARKER=marker, KINDS=kinds, KEEP=keep, CASES="\n".join(cases))


# ── Elixir ──

# The caller's code comes first and defines `Port`. This is evaluated after it, from
# a string, because an alias or an import at the top of a file holds for the rest
# of that file. An exit is not caught: like System.halt, it ends the program, and
# the case is one that stopped.
_ELIXIR = r"""
defmodule Codecalc.Harness do
  def write(out, text), do: :io.put_chars(out, ["\n@@MARKER@@ ", text, "\n"])

  def float(bits) do
    <<value::float-64>> = <<bits::64>>
    value
  end

  # `type` is the declared type, {name, inner types}, or nil where the value has
  # already left the declared shape. It decides between text and bytes, which are
  # the same thing to Elixir, and turns a whole number into the float it is.
  def spell(_, _, depth) when depth > @@DEEPEST@@, do: ~S(["n"])
  def spell(nil, _, _), do: ~S(["n"])
  def spell(true, _, _), do: ~S(["b",true])
  def spell(false, _, _), do: ~S(["b",false])

  def spell(v, type, depth) when is_integer(v) do
    case type == {"float", []} and exact(v) do
      value when is_float(value) -> spell(value, type, depth)
      _ -> ~S(["i",") <> Integer.to_string(v) <> ~S("])
    end
  end

  def spell(v, _, _) when is_float(v) do
    ~S(["f",") <> Base.encode16(<<v::float-64>>, case: :lower) <> ~S("])
  end

  def spell(v, type, _) when is_binary(v) do
    if type != {"bytes", []} and (String.valid?(v) or type == {"str", []}) do
      ~S(["s",) <> quoted(v) <> "]"
    else
      ~S(["y",") <> Base.encode16(v, case: :lower) <> ~S("])
    end
  end

  def spell(v, type, depth) when is_list(v) do
    item = with {"list", [item]} <- type, do: item, else: (_ -> nil)
    ~S(["l",[) <> Enum.map_join(v, ",", &spell(&1, item, depth + 1)) <> "]]"
  end

  def spell(v, type, depth) when is_map(v) and not is_struct(v) do
    {key, item} = with {"map", [key, item]} <- type, do: {key, item}, else: (_ -> {nil, nil})
    pairs = for {k, x} <- v, do: "[" <> spell(k, key, depth + 1) <> "," <> spell(x, item, depth + 1) <> "]"
    ~S(["m",[) <> Enum.join(Enum.sort(pairs), ",") <> "]]"
  end

  def spell(v, _, _) when is_atom(v), do: odd("the atom " <> Atom.to_string(v))
  def spell(v, _, _) when is_struct(v), do: odd("a struct")
  def spell(v, _, _) when is_tuple(v), do: odd("a tuple")
  def spell(_, _, _), do: odd("a value of another kind")

  # The float that is exactly this integer, or false.
  defp exact(v) do
    value = :erlang.float(v)
    trunc(value) == v and value
  rescue
    ArgumentError -> false
  end

  defp odd(what), do: ~S(["?",) <> quoted(what) <> "]"

  # Text that is not valid is written as text the reader refuses.
  defp quoted(v) do
    if String.valid?(v) do
      units = for <<unit::16 <- :unicode.characters_to_binary(v, :utf8, {:utf16, :big})>>, do: unit(unit)
      IO.iodata_to_binary([?", units, ?"])
    else
      ~S("\ud800")
    end
  end

  defp unit(?"), do: ~S(\")
  defp unit(?\\), do: "\\\\"
  defp unit(8), do: ~S(\b)
  defp unit(9), do: ~S(\t)
  defp unit(10), do: ~S(\n)
  defp unit(12), do: ~S(\f)
  defp unit(13), do: ~S(\r)
  defp unit(c) when c in 32..126, do: c
  defp unit(c), do: [~S(\u), Base.encode16(<<c::16>>, case: :lower)]

  # Elixir has one ArithmeticError for everything. The failed operation and its
  # inputs are on top of the stack for every operator, except `/` when it is
  # compiled in place and not passed as a function.
  defp kind(%ArithmeticError{}, [{:erlang, op, inputs, _} | _]) when is_list(inputs) do
    case {op, inputs} do
      {:/, [a, b]} when is_number(a) and is_number(b) -> if b == 0, do: "zero_division", else: "overflow"
      {op, [a, 0]} when op in [:div, :rem] and is_integer(a) -> "zero_division"
      {op, [a, b]} when op in [:+, :-, :*] and is_number(a) and is_number(b) -> "overflow"
      _ -> if Enum.all?(inputs, &is_number/1), do: "other", else: "type"
    end
  end

  defp kind(%KeyError{term: term}, _) when is_map(term) or is_list(term), do: "range"
  defp kind(%Enum.OutOfBoundsError{}, _), do: "range"

  defp kind(error, _) do
    message = Exception.message(error)
    if message in [@@KINDS@@], do: message, else: "other"
  end

  defp call(name, inputs) do
    {:returned, apply(Port, name, inputs)}
  rescue
    error -> {:raised, kind(error, __STACKTRACE__)}
  catch
    :throw, _ -> {:raised, "other"}
  end

  defp result({:raised, kind}, _), do: ~S(["e",") <> kind <> ~S("])

  defp result({:returned, value}, returns) do
    spell(value, returns, 1)
  rescue
    _ -> odd("a value that cannot be read")
  end

  def run(name, arity, returns, cases) do
    out = Process.group_leader()

    unless Code.ensure_loaded?(Port) and function_exported?(Port, name, arity) do
      raise "Port.#{name}/#{arity} is not defined"
    end

    write(out, "ready")

    for {inputs, index} <- Enum.with_index(cases) do
      write(out, [Integer.to_string(index), " exact ", result(call(name, inputs.()), returns)])
    end
  end
end

Codecalc.Harness.run(:"@@NAME@@", @@ARITY@@, @@RETURNS@@, [
@@CASES@@
])
"""


class _Elixir(_Builder):
    name = re.compile(r"[a-z_][A-Za-z0-9_]*[?!]?")
    complaint = re.compile(r"error: .*|\*\* \([\w.]+\) .*")
    complaint_index = 0

    def literal(self, value, kind: _Type) -> str:
        if value is None:
            return "nil"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("elixir has no infinity and no NaN")
            return f"Codecalc.Harness.float({_float_bits(value)})"
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, bytes):
            return f"<<{', '.join(map(str, value))}>>"
        if isinstance(value, list):
            return f"[{', '.join(self.literal(item, kind.args[0]) for item in value)}]"
        if isinstance(value, dict):
            pairs = (f"{self.literal(k, kind.args[0])} => {self.literal(v, kind.args[1])}" for k, v in value.items())
            return f"%{{{', '.join(pairs)}}}"
        return str(value)

    def _declared(self, kind: _Type) -> str:
        return f'{{"{kind.name}", [{", ".join(self._declared(arg) for arg in kind.args)}]}}'

    def program(self, spec, params, returns, calls, marker) -> str:
        harness = _fill(
            _ELIXIR,
            MARKER=marker,
            DEEPEST=str(MAX_DEPTH + 1),
            KINDS=", ".join(json.dumps(kind) for kind in ERROR_KINDS),
            NAME=spec.name,
            ARITY=str(len(params)),
            RETURNS=self._declared(returns),
            CASES=",\n".join(f"  fn -> [{', '.join(inputs)}] end" for inputs in calls),
        )
        # The module's full name, which no alias can change.
        return f'{spec.code}\n:"Elixir.Code".eval_string({self._text(harness)})\n'

    def _text(self, value: str) -> str:
        return _quoted(value, lambda code: f"\\u{{{code:x}}}")


_BUILDERS: dict[str, _Builder] = {
    "python3": _Python(),
    "node": _Node(),
    "go": _Go(),
    "rust": _Rust(),
    "elixir": _Elixir(),
}


# ── programs ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Function:
    """A FunctionSpec that has been checked: known language, parsed types."""

    spec: FunctionSpec
    language: str
    builder: _Builder
    params: list[_Type]
    returns: _Type

    def literals(self, case) -> list[str]:
        """The case as source text. ValueError, saying why, if it does not fit."""
        if type(case) is not list:
            raise ValueError("the case is not a list of inputs")
        if len(case) != len(self.params):
            raise ValueError(f"the function takes {len(self.params)} input(s) and the case has {len(case)}")
        for position, (value, kind) in enumerate(zip(case, self.params, strict=True)):
            if why := _misfit(value, kind):
                raise ValueError(f"input {position + 1}: {why}")
        return [self.builder.literal(value, kind) for value, kind in zip(case, self.params, strict=True)]

    def program(self, calls: list[list[str]], marker: str) -> str:
        return self.builder.program(self.spec, self.params, self.returns, calls, marker)


def _checked(spec: FunctionSpec) -> _Function:
    """ValueError for a spec that no program should be built from."""
    if not isinstance(spec, FunctionSpec):
        raise ValueError("a function must be given as a FunctionSpec")
    for field in ("language", "code", "name"):
        if not isinstance(getattr(spec, field), str):
            raise ValueError(f"{field} must be text, not {type(getattr(spec, field)).__name__}")
    if not isinstance(spec.params, (list, tuple)):
        raise ValueError(f"params must be a tuple of type names, not {type(spec.params).__name__}")
    language = registry.canonical(spec.language)
    if language not in _BUILDERS:
        raise ValueError(f"cannot check functions in {spec.language!r:.40}; choose from {', '.join(_BUILDERS)}")
    builder = _BUILDERS[language]
    if not builder.name.fullmatch(spec.name):
        raise ValueError(f"{spec.name!r:.80} is not a function name")
    if any("\ud800" <= ch <= "\udfff" for ch in spec.code):
        raise ValueError("the code contains a lone surrogate")
    params, returns = [_type(p) for p in spec.params], _type(spec.returns)
    for kind, whole_result in [*((p, False) for p in params), (returns, True)]:
        if why := _refusal(builder, kind, whole_result):
            raise ValueError(why)
    return _Function(spec, language, builder, params, returns)


def _refusal(builder: _Builder, kind: _Type, whole_result: bool) -> str | None:
    return builder.refusal(kind, whole_result) or next(
        (why for arg in kind.args if (why := _refusal(builder, arg, False))), None
    )


def build_program(spec: FunctionSpec, cases: list[list], marker: str) -> str:
    """The program that runs `spec` on every case. ValueError if the spec is not
    usable, or a case does not fit the declared types or this language."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", marker):
        raise ValueError("a marker is letters, digits and dashes")
    function = _checked(spec)
    for case in cases:
        encode(case)
    return function.program([function.literals(case) for case in cases], marker)


# ── running one side ────────────────────────────────────────────────────────

#: The longest `timeout` verify_function accepts, in seconds. An hour is far past
#: any compile, and one check may run many programs.
MAX_TIMEOUT = 3600


@dataclass(frozen=True)
class _Result:
    """What one side did on one case: an encoded value, or a problem, or both
    when the value is not of the declared type.

    `value` is what the text encodes. `wrong` says that no right port could do
    this. On the target side that is a mismatch. Everything else is a measurement
    that did not happen. `alone` says the case ran in a program of its own after an
    earlier one stopped or hung. `gap` says why that program's output is not all
    there, and `cut` that it was cut. `unenforced` holds the limits that program
    was asked for and ran without. `unstarted` says that the caller's code never
    came as far as its first call; without `wrong`, that need not be its fault.
    """

    text: str | None = None
    value: object = None
    problem: str = ""
    wrong: bool = False
    alone: bool = False
    gap: str = ""
    cut: bool = False
    unenforced: tuple[str, ...] = ()
    unstarted: bool = False


@dataclass(frozen=True)
class _Run:
    raw: dict
    loaded: bool
    lines: dict[int, list[str]]

    @property
    def cut(self) -> bool:
        return bool(self.raw.get("output_truncated"))

    @property
    def gap(self) -> str:
        """Why the output is not all there, or ""."""
        if self.cut:
            return "its output was cut at the size limit"
        # The fallback leaves a count out when it gave up waiting for the end of the
        # output. One with no exit code never started or timed out,
        # and is reported for that instead.
        counted = all(self.raw.get(name, 0) is not None for name in ("stdout_bytes", "stderr_bytes"))
        if self.raw.get("output_error") or (not counted and self.raw.get("exit_code") is not None):
            return "its output could not all be read"
        return ""

    @property
    def never_loaded(self) -> bool:
        """Whether the caller's code certainly never finished loading. The Python
        fallback executor throws away what a program printed before a timeout, but
        it still says how much that was."""
        if self.loaded:
            return False
        kept = not self.raw.get("timed_out") or self.raw.get("backend") == "rust"
        return kept or self.raw.get("phase") == "compile" or self.raw.get("stdout_bytes") == 0


#: What runs the programs instead of executor.execute, if anything. See `running_with`.
_execute: ContextVar[Callable[..., dict] | None] = ContextVar("execute", default=None)


@contextlib.contextmanager
def running_with(execute: Callable[..., dict]) -> Iterator[None]:
    """In this block every program goes to `execute`, called like
    executor.execute. An owner command hands them to another process this way,
    because the one that holds the key starts none (project/confined.py)."""
    before = _execute.set(execute)
    try:
        yield
    finally:
        _execute.reset(before)


def _run(function: _Function, calls: list[list[str]], timeout: int, no_net: bool = False) -> _Run:
    marker = f"codecalc-{secrets.token_hex(16)}"
    execute = _execute.get() or executor.execute
    raw = execute(function.language, function.program(calls, marker), timeout=timeout, no_net=no_net)
    stdout = raw.get("stdout") or ""
    if raw.get("output_truncated"):
        # The executor ends a cut stream with "\n...[truncated]". That newline is
        # not the program's, and would make half a result look like a whole one.
        stdout = re.sub(r"\n(?:\.\.\.|…)\[truncated\]\Z", "", stdout)
    loaded = False
    lines: dict[int, list[str]] = {}
    # The last piece is not a line: nothing ended it.
    for line in stdout.split("\n")[:-1]:
        found = re.fullmatch(rf"{marker} (?:(ready)|(\d{{1,9}}) (.*?))\r?", line)
        if found and found[1]:
            loaded = True
        elif found:
            lines.setdefault(int(found[2]), []).append(found[3])
    return _Run(raw, loaded, lines)


def _read(lines: list[str], function: _Function) -> _Result:
    if len(lines) > 1:
        return _Result(problem="printed more than one result for this case")
    flag, _, text = lines[0].partition(" ")
    if not re.fullmatch(r"exact|rounded:\d{1,9}(?:,\d{1,9})*", flag):
        text = ""  # not a result line, so not a value either
    try:
        value = decode(text)
        marked = _mark_rounded(text, [int(n) for n in re.findall(r"\d+", flag)])
    except UnholdableError as exc:
        # Wrong for a target: the source is read first, and a value it could
        # hold cannot equal one that Python cannot.
        return _Result(problem=f"returned a value that cannot be held here: {exc}", wrong=True)
    except ValueError:
        # Quotes inside text are escaped, so text cannot look like this.
        if odd := re.search(r'\["\?",("(?:[^"\\]|\\.)*")\]', text):
            needed = function.builder.needed(function.returns, function.spec.returns)
            where = "" if odd[0] == text else "a value that holds "
            problem = f"returned {where}{json.loads(odd[1]):.200}; {needed} is needed"
        else:
            problem = f"returned something that is not a value of these types: {lines[0]:.200}"
        return _Result(problem=problem, wrong=True)
    if not isinstance(value, ErrorValue) and (why := _misfit(value, function.returns)):
        return _Result(text, value, f"returned something other than its declared type: {why}", wrong=True)
    return _Result(text, marked)


class _Rounded(int):
    """An integer that the program says it may have rounded."""


def _mark_rounded(text: str, places: list[int]):
    """The value of `text`, with the integers at `places` as _Rounded. ValueError
    if there is not an integer past 2^53 - 1 at each place."""
    if not places:
        return decode(text)
    count = itertools.count()
    left = set(places)

    def build(node: list):
        tag = node[0]
        if tag == "i":
            place, value = next(count), int(node[1])
            if place not in left or abs(value) <= _EXACT_LIMIT:
                return value
            left.remove(place)
            return _Rounded(value)
        if tag == "l":
            return [build(item) for item in node[1]]
        if tag == "m":
            return {build(key): build(item) for key, item in node[1]}
        return decode(json.dumps(node, separators=(",", ":")))

    value = build(json.loads(text))
    if left or len(places) != len(set(places)):
        raise ValueError("a rounded integer that is not there")
    return value


def _holds_rounded(value) -> bool:
    if isinstance(value, list):
        return any(map(_holds_rounded, value))
    if isinstance(value, dict):
        return any(_holds_rounded(k) or _holds_rounded(v) for k, v in value.items())
    return isinstance(value, _Rounded)


def _why_missing(run: _Run, function: _Function) -> _Result:
    """Why a case has no result line in `run`."""
    raw = run.raw
    if run.gap:
        return _Result(problem=f"lost this result: {run.gap}")
    if raw.get("timed_out"):
        if raw.get("phase") == "compile":
            return _Result(problem="ran out of time compiling", unstarted=True)
        if function.builder.compiles_when_run and run.never_loaded:
            return _Result(problem="ran out of time compiling or loading", unstarted=True)
        return _Result(problem="timed out")
    if raw.get("error"):
        # `was_running`: it was ended from inside, so it had started (project/confined.py).
        return _Result(problem=f"could not be run: {raw['error']!s:.200}", unstarted=not (run.loaded or raw.get("was_running")))
    if raw.get("ok") and not raw.get("stdout"):
        # _run_side has already tried twice. Silence is not evidence either way.
        return _Result(problem="succeeded and printed nothing, not even that it had loaded, so its output may be lost",
                       unstarted=True)
    if not run.loaded:
        return _Result(problem=_why_not_loaded(raw, function), wrong=True, unstarted=True)
    return _Result(problem="stopped before returning", wrong=True)


def _why_not_loaded(raw: dict, function: _Function) -> str:
    lines = [line.strip() for line in (raw.get("stderr") or "").splitlines() if line.strip()]
    complaint = None if raw.get("ok") else function.builder.complaint_in(lines, function.spec.code)
    if complaint is None and raw.get("phase") == "compile":
        complaint = lines[-1] if lines else "it printed no error"
    # Go words this in two ways, depending on its version.
    if complaint and "codecalcMisdeclared" in complaint and re.search("cannot infer|without instantiation", complaint):
        return "is a generic function, which cannot be checked; add a wrapper with concrete types"
    if complaint is not None:
        signature = function.builder.signature(function.spec, function.params, function.returns)
        return f"did not compile or load: {complaint:.300}" + (f"; expected {signature}" if signature else "")
    code = raw.get("exit_code")
    return "exited while loading, before any case ran" + ("" if code is None else f" (exit code {code})")


def _run_side(
    function: _Function, calls: dict[int, list[str]], timeout: int, no_net: bool = False
) -> tuple[dict[int, _Result], str]:
    """Every case's result on one side, and why some output is missing, or "".

    All cases run in one program. A case that program gave no result for runs
    again alone, because the one before it may have ended the program. That is
    not done when the code never loaded (every case would end the same way) or
    when output is missing (the program did not stop; its result was lost).

    After a timeout on the Python fallback executor, what the program printed is
    gone, so if it printed anything every case runs again.
    """
    if not calls:
        return {}, ""
    batch = _run(function, list(calls.values()), timeout, no_net)
    if not batch.loaded and batch.raw.get("ok") and not batch.raw.get("stdout"):
        # Success with no output at all can be output that was lost (#42).
        batch = _run(function, list(calls.values()), timeout, no_net)
    again = not batch.never_loaded and not batch.gap and len(calls) > 1
    gap = batch.gap
    results = {}
    for position, (index, call) in enumerate(calls.items()):
        lines = batch.lines.get(position)
        run = batch
        alone = not lines and again
        if alone:
            run = _run(function, [call], timeout, no_net)
            gap = gap or run.gap
            lines = run.lines.get(0)
        result = _read(lines, function) if lines else _why_missing(run, function)
        unenforced = tuple(run.raw.get("unenforced") or ())
        results[index] = replace(result, alone=bool(alone), gap=run.gap, cut=run.cut, unenforced=unenforced)
    return results, gap


# ── the verdict ─────────────────────────────────────────────────────────────


_SAME, _ROUNDED, _DIFFERENT = range(3)

#: How many double steps rounding may move an integer in _compare_ints.
_ROUNDING_STEPS = 4


def _compare_ints(a: int, b: int) -> int:
    """Exactly equal or not, unless one of the two is a _Rounded.

    Then, for a pair with either one past 2^53 - 1, the answer is _ROUNDED if
    rounding to doubles could explain what we see, so the pair is no evidence
    either way. The rule: they are at most 4 steps apart, a step being the gap
    between neighbouring doubles at the larger of the two (2 just past 2^53, 256
    just past 2^60). One rounded addition or multiplication moves a result by at
    most half a step to one step, so 4 allows for a handful of them. More than that
    is called different: the answers really do differ, and a wider rule would start
    to excuse ordinary mistakes.

    So a small difference on a huge rounded number is inconclusive, not a mismatch,
    even when it is a real mistake: an answer that is off by one past 2^53 looks
    just like rounding. Equal integers are _ROUNDED too, because a rounded number
    can land on the right one by luck.

    Each integer is judged by its own flag. In a list with a rounded Number and a
    BigInt, the BigInt has to be exactly right.
    """
    largest = max(abs(a), abs(b))
    if largest <= _EXACT_LIMIT or not (isinstance(a, _Rounded) or isinstance(b, _Rounded)):
        return _SAME if a == b else _DIFFERENT
    step = 1 << max(0, largest.bit_length() - 53)
    return _ROUNDED if abs(a - b) <= _ROUNDING_STEPS * step else _DIFFERENT


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _compare(a, b, rule: FloatRule) -> int:
    """Walk two decoded values together. One place that differs decides it, so a
    big integer never hides a wrong value next to it."""
    if _is_int(a) and _is_int(b):
        return _compare_ints(a, b)
    if type(a) is not type(b):
        return _DIFFERENT
    if isinstance(a, (list, dict)) and len(a) != len(b):
        return _DIFFERENT
    if isinstance(a, list):
        return max((_compare(x, y, rule) for x, y in zip(a, b, strict=True)), default=_SAME)
    if isinstance(a, dict):
        return _compare_maps(a, b, rule)
    return _SAME if same(encode(a), encode(b), rule) else _DIFFERENT


def _compare_maps(a: dict, b: dict, rule: FloatRule) -> int:
    # An exact integer key that both have pairs with itself. The other integer keys
    # pair up in number order, which rounding keeps between them. Every other key
    # pairs with its exact equal.
    exact = [{k for k in m if _is_int(k) and not isinstance(k, _Rounded)} for m in (a, b)]
    shared = exact[0] & exact[1]
    numbers = [sorted(k for k in m if _is_int(k) and k not in shared) for m in (a, b)]
    others = [{encode(k): k for k in m if not _is_int(k)} for m in (a, b)]
    if others[0].keys() != others[1].keys():
        return _DIFFERENT
    pairs = [(k, k) for k in shared] + list(zip(*numbers, strict=True)) + [(k, others[1][text]) for text, k in others[0].items()]
    outcome = _SAME
    for x, y in pairs:
        if _is_int(x):
            outcome = max(outcome, _compare_ints(x, y))
        outcome = max(outcome, _compare(a[x], b[y], rule))
    return outcome


def _classify(a: _Result, b: _Result, rule: FloatRule) -> tuple[str, str]:
    """(outcome, reason) for one case. Pure.

    The source goes first: with nothing to compare against, what the target did
    says nothing about the port.
    """
    if a.problem:
        return "inconclusive", f"the source {a.problem}"
    if b.problem:
        return ("mismatch" if b.wrong else "inconclusive"), f"the target {b.problem}"
    left, right = a.value, b.value
    if isinstance(left, ErrorValue) and isinstance(right, ErrorValue):
        if "other" in (left.kind, right.kind):
            return "inconclusive", (
                f"both raised an error ({left.kind} and {right.kind}), and an error of kind other cannot be compared"
            )
        if left != right:
            return "mismatch", f"different errors: the source raised {left.kind}, the target {right.kind}"
        return "match", ""
    if isinstance(left, ErrorValue):
        return "mismatch", f"the source raised {left.kind} and the target returned a value"
    if isinstance(right, ErrorValue):
        return "mismatch", f"the target raised {right.kind} and the source returned a value"
    compared = _compare(left, right, rule)
    if compared == _SAME:
        return "match", ""
    if compared == _ROUNDED:
        return "inconclusive", (
            f"the result has an integer past {_EXACT_LIMIT} that was held as a double, and rounding could explain "
            "what came back"
        )
    if _holds_rounded(left) or _holds_rounded(right):
        return "mismatch", (
            f"different values; an integer past {_EXACT_LIMIT} was held as a double, so accumulated rounding may be the cause"
        )
    return "mismatch", "different values"


def _need_whole_output(outcome: str, reason: str, a: _Result, b: _Result) -> tuple[str, str]:
    """A match only where both programs' output is all there."""
    if outcome == "match":
        for side, result in (("source", a), ("target", b)):
            if result.gap:
                return (
                    "inconclusive",
                    f"both gave the same result, but the {side}'s run cannot be trusted: {result.gap}",
                )
    return outcome, reason


def _with_note(reason: str, a: _Result, b: _Result) -> str:
    sides = [name for name, result in (("source", a), ("target", b)) if result.alone]
    if not sides:
        return reason
    note = f"the {' and the '.join(sides)} ran this case alone after an earlier program stopped or hung, without anything kept from earlier calls"
    return f"{reason}; {note}" if reason else note


def _summary(outcomes: list[str], cut_cases: int, gaps: list[str]) -> dict:
    """The verdict over all cases. Same rule as translation.aggregate: a pass
    needs at least one match, no mismatch and no output that is missing."""
    matched, mismatched = outcomes.count("match"), outcomes.count("mismatch")
    total = len(outcomes)
    if mismatched:
        reason = f"{mismatched} of {total} case(s) showed different behaviour"
    elif gaps:
        reason = f"could not verify: one of the programs did not give a whole answer: {gaps[0]}"
    elif not matched:
        reason = "could not verify: no case gave a result on both sides, so nothing was actually compared"
    else:
        reason = None
    return {
        "ok": True,
        "passed": reason is None,
        "reason": reason,
        "matched": matched,
        "mismatched": mismatched,
        "inconclusive": outcomes.count("inconclusive"),
        "total": total,
        "output_truncated": cut_cases,
    }


def verify_function(
    source: FunctionSpec,
    target: FunctionSpec,
    cases: list[list],
    *,
    float_rule: FloatRule = FloatRule(),  # noqa: B008 - frozen, so one shared default is safe
    timeout: int = 15,
) -> dict:
    """Run `source` and `target` on the same cases and decide whether they agree.

    Returns `ok`, `passed`, `reason`, `matched`, `mismatched`, `inconclusive`,
    `total`, `output_truncated` (how many cases ran in a program whose output was cut),
    `float_rule`, and `cases`: `index`, `input`, `outcome`, `reason`, `source` and
    `target`. `input` is the whole case as one encoded list. `input`, `source` and
    `target` are encoded values (values.py), or None where there is none.

    `ok` is False, with an `error`, only when an argument was refused and nothing
    ran.
    An inconclusive case does not stop a pass, but it is counted and explained.

    A result is held to its declared type. In Python and Elixir a whole number
    returned where `float` is declared counts as that float, if a float holds it
    exactly. So 0 is 0.0, which does not match -0.0. Any
    other value of the wrong type is a mismatch from the target and inconclusive
    from the source.

    Integers are compared exactly, except where Node returned a Number past
    2^53 - 1 and may have rounded it; see _compare_ints. A BigInt is exact.

    The functions are expected not to depend on earlier calls: a case may run in
    the same program as the others or alone.

    `timeout` is in whole seconds, at most MAX_TIMEOUT. It is per program, not in total: a program holds all the cases, and
    each case left without a result then runs in a program of its own.
    """
    rule = asdict(float_rule) if isinstance(float_rule, FloatRule) else None
    try:
        functions = (_checked(source), _checked(target))
        if not isinstance(cases, (list, tuple)):
            raise ValueError(f"cases must be a list, not {type(cases).__name__}")
        # Whole seconds: the native executor does not read a fraction.
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
            raise ValueError(f"timeout must be a whole number of seconds from 1 to {MAX_TIMEOUT}")
        if rule is None:
            raise ValueError("float_rule must be a FloatRule")
    except ValueError as exc:
        refused = {**_summary([], 0, []), "ok": False, "passed": False, "reason": str(exc)}
        total = len(cases) if isinstance(cases, (list, tuple)) else 0
        return {**refused, "error": str(exc), "total": total, "float_rule": rule, "cases": []}

    inputs: dict[int, str | None] = {}
    misfits: dict[int, str] = {}
    calls: tuple[dict[int, list[str]], dict[int, list[str]]] = ({}, {})
    for index, case in enumerate(cases):
        inputs[index] = None
        try:
            inputs[index] = encode(case)
            literals = [function.literals(case) for function in functions]
        except (TypeError, ValueError) as exc:
            misfits[index] = f"the input cannot be used: {exc}"
            continue
        for side, call in zip(calls, literals, strict=True):
            side[index] = call

    (left, left_gap), (right, right_gap) = (
        _run_side(function, side, timeout) for function, side in zip(functions, calls, strict=True)
    )
    rows = []
    cut_cases = 0
    for index, text in inputs.items():
        a, b = left.get(index, _Result()), right.get(index, _Result())
        cut_cases += a.cut or b.cut
        if index in misfits:
            outcome, reason = "inconclusive", misfits[index]
        else:
            outcome, reason = _need_whole_output(*_classify(a, b, float_rule), a, b)
        rows.append(
            {
                "index": index,
                "input": text,
                "outcome": outcome,
                "reason": _with_note(reason, a, b),
                "source": a.text,
                "target": b.text,
            }
        )
    summary = _summary([row["outcome"] for row in rows], cut_cases, [gap for gap in (left_gap, right_gap) if gap])
    return {**summary, "float_rule": rule, "cases": rows}
