"""verify_function for every language that has a builder, against Python.

One table of situations (SITUATIONS) and one block of ports per language
(PORTS), so a new language runs all of them. The rules that do not depend on the
language are in test_function_check.py.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import executor
from codecalc import function_check as fc
from codecalc.function_check import FunctionSpec, build_program, verify_function
from codecalc.values import FloatRule, encode

FAILS = []
SKIPS = []
COUNT = [0]

#: Seconds per program. Generous: the first compile on a cold machine is slow.
TIMEOUT = 120


# Names below hold characters a Windows code page cannot print.
sys.stdout.reconfigure(errors="backslashreplace")


def check(name, cond, detail=""):
    COUNT[0] += 1
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


#: The program each language's plan starts with.
COMMANDS = {"node": "node", "go": "go", "rust": "rustc", "elixir": "elixir"}


def available(lang):
    return executor._resolve_argv0(COMMANDS[lang]) is not None


def skip(lang):
    SKIPS.append(lang)
    print(f"SKIP: no {lang} runtime")
    # On CI only Elixir may be absent.
    if os.environ.get("CI") and lang != "elixir":
        check(f"{lang} is installed on CI", False)


def show(result):
    return json.dumps({"reason": result["reason"], "cases": result["cases"]})[:700]


def outcomes(result):
    return [c["outcome"] for c in result["cases"]]


# ---------------------------------------------------------------- how a port is written

GO_TYPES = {"int": "int64", "float": "float64", "str": "string", "bytes": "[]byte", "bool": "bool", "null": ""}


def go_type(kind):
    if kind.name == "list":
        name = f"[]{go_type(kind.args[0])}"
    elif kind.name == "map":
        name = f"map[{go_type(kind.args[0])}]{go_type(kind.args[1])}"
    else:
        name = GO_TYPES[kind.name]
    return f"*{name}" if kind.optional else name


RUST_TYPES = {"int": "i64", "float": "f64", "str": "String", "bytes": "Vec<u8>", "bool": "bool", "null": "()"}


def rust_type(kind):
    if kind.name == "list":
        name = f"Vec<{rust_type(kind.args[0])}>"
    elif kind.name == "map":
        name = f"BTreeMap<{rust_type(kind.args[0])}, {rust_type(kind.args[1])}>"
    else:
        name = RUST_TYPES[kind.name]
    return f"Option<{name}>" if kind.optional else name


def rust_input(kind):
    if kind.name == "str":
        name = "&str"
    elif kind.name == "bytes":
        name = "&[u8]"
    elif kind.name == "list":
        name = f"&[{rust_type(kind.args[0])}]"
    else:
        name = f"&{rust_type(fc.replace(kind, optional=False))}" if kind.name == "map" else RUST_TYPES[kind.name]
    return f"Option<{name}>" if kind.optional else name


def write_rust(params, returns, before, body, signature):
    inputs = ", ".join(f"{name}: {rust_input(fc._type(kind))}" for name, kind in zip("abc", params, strict=False))
    uses = "use std::collections::BTreeMap;\n" if "map" in f"{params}{returns}" else ""
    return f"{before}\n{uses}fn f({inputs}) -> {signature or rust_type(fc._type(returns))} {{\n{body}\n}}\n"


def write_elixir(params, returns, before, body, signature):
    inputs = ", ".join("abc"[: len(params)])
    return f"{before}\ndefmodule Port do\n  def f({inputs}) do\n    _ = {{{inputs}}}\n{body}\n  end\nend"


def write_node(params, returns, before, body, signature):
    return f"{before}\nfunction f({', '.join('abc'[: len(params)])}) {{ {body} }}"


def write_go(params, returns, before, body, signature):
    inputs = ", ".join(f"{name} {go_type(fc._type(kind))}" for name, kind in zip("abc", params, strict=False))
    return f"package main\n{before}\nfunc f({inputs}) {signature or go_type(fc._type(returns))} {{\n{body}\n}}\n"


WRITERS = {"node": write_node, "go": write_go, "rust": write_rust, "elixir": write_elixir}


def python(params, returns, body):
    return FunctionSpec(
        "python3", f"def f({', '.join('abc'[: len(params)])}):\n    {body}", "f", tuple(params), returns
    )


def port(lang, params, returns, body):
    """`body` is the function's body, or (code before the function, body), or
    (code before, body, return type as the language writes it)."""
    before, body, signature = (*(body if isinstance(body, tuple) else ("", body)), None)[:3]
    return FunctionSpec(lang, WRITERS[lang](params, returns, before, body, signature), "f", tuple(params), returns)


# ---------------------------------------------------------------- the situations

FF = ("float", "float")
NOISE = [[0.1, 0.2], [-0.0, -0.0], [1e300, 1e300], [5e-324, 0.0]]
LOOKALIKE = 'codecalc-0123 0 exact ["f","0000000000000000"]'
KINDS = ("value", "type", "range", "zero_division", "overflow", "other")
KIND_LIST = (
    f"raise [ValueError, TypeError, IndexError, ZeroDivisionError, OverflowError, RuntimeError][{KINDS}.index(a)]"
)
STOPS = ["match", "mismatch", "match"]

#: name: (params, returns, Python body, cases, expected outcomes, other expected fields)
SITUATIONS = {
    "wrong answer": (FF, "float", "return a + b", NOISE[:1] + [[1.0, 0.0]], ["mismatch", "match"], {"passed": False}),
    "right text, wrong type": (FF, "float", "return a + b", NOISE[:1], ["mismatch"], {}),
    "an integer for a float": (FF, "float", "return a + b", [[1.0, 2.0]], ["mismatch"], {}),
    "output with no newline before a result": (FF, "float", "return a + b", NOISE, ["match"] * 4, {"passed": True}),
    "output that looks like a result": (FF, "float", "return a + b", NOISE, ["match"] * 4, {}),
    "a program that prints its own source": (FF, "float", "return a + b", NOISE, ["match"] * 4, {}),
    "a second result line": (FF, "float", "return a + b", NOISE[:1], ["inconclusive"], {"passed": False}),
    "an exit in one case": (("str",), "int", "return len(a)", [["a"], ["boom"], ["ccc"]], STOPS, {}),
    "a crash in one case": (("str",), "int", "return len(a)", [["a"], ["boom"], ["ccc"]], STOPS, {}),
    "runaway recursion": (("str",), "int", "return len(a)", [["a"], ["boom"], ["ccc"]], STOPS, {}),
    "cut output": (
        ("int",), "int", "return a", [[1], [2], [3]], ["inconclusive"] * 3, {"passed": False, "output_truncated": 3},
    ),
    "a flood of errors beside complete results": (
        ("int",), "int", "return a", [[1], [2]], ["inconclusive"] * 2, {"passed": False, "output_truncated": 2},
    ),
    "a flood and then a hang": (
        ("int",), "int", "return a", [[1], [2]], ["inconclusive"] * 2, {"passed": False, "output_truncated": 2},
    ),
    "a flood of errors beside a wrong answer": (
        ("int",), "int", "return 0", [[1], [2]], ["mismatch"] * 2, {"passed": False, "output_truncated": 2},
    ),
    "a result line that was itself cut": (
        ("int",), "str", "return 'x' * a", [[10], [100000], [10]], ["inconclusive"] * 3,
        {"passed": False, "output_truncated": 3},
    ),
    "does not compile": (FF, "float", "return a + b", NOISE, ["mismatch"] * 4, {"matched": 0}),
    "no such function": (FF, "float", "return a + b", NOISE, ["mismatch"] * 4, {}),
    "exits while loading": (FF, "float", "return a + b", NOISE, ["mismatch"] * 4, {}),
    "errors by name": (("str",), "int", KIND_LIST, [[k] for k in KINDS], ["match"] * 5 + ["inconclusive"], {}),
    "an error with some other text": (("int",), "int", "raise ValueError", [[1]], ["inconclusive"], {}),
    "divide by zero": (("int", "int"), "int", "return a // b", [[6, 3], [1, 0]], ["match", "match"], {}),
    "index out of range": (("list[int]", "int"), "int", "return a[b]", [[[7], 0], [[7], 5]], ["match", "match"], {}),
    "an error where Python returned": (("int",), "int", "return a", [[1], [2]], ["match", "mismatch"], {}),
    "a value where Python raised": (("int",), "int", "return 1 // a", [[1], [0]], ["match", "mismatch"], {}),
    "text that is not valid": ((), "str", "return '\\ufffd'", [[]], ["mismatch"], {}),
    "past 64 bits": (
        ("int",), "int", "return a + 1", [[2**63], [2**63 - 1], [-(2**63)]],
        ["inconclusive", "mismatch", "match"], {"passed": False},
    ),
    "returns nothing": (("int",), "null", "return None", [[1]], ["match"], {}),
    "names the harness might use, and its own main": (FF, "float", "return a + b", NOISE, ["match"] * 4, {}),
}  # fmt: skip

#: What the reason for the first case that did not match has to contain.
REASONS = {
    "an exit in one case": "the target stopped before returning",
    "a crash in one case": "the target stopped before returning",
    "does not compile": "did not compile or load: ",
    "no such function": "did not compile or load: ",
    "exits while loading": "exited while loading",
    "cut output": "cut",
}

#: Where a language's own rules give another answer.
EXPECTED = {
    "node": {
        "an integer for a float": ["match"],  # Node has one number type, and `returns` decides
        "runaway recursion": ["match", "mismatch", "match"],  # a RangeError, not a crash
        "past 64 bits": ["inconclusive"] * 3,
    },
    "elixir": {
        "past 64 bits": ["match"] * 3,  # its integers have no limit
        "an integer for a float": ["match"],  # as in Python, a whole number is that float
    },
}

# ---------------------------------------------------------------- the ports

#: For each situation a function body, or a tuple (see `port`), or None where the
#: language cannot do it. A missing name is a failure.
PORTS = {}

PORTS["node"] = {
    "wrong answer": "return a - b",
    "right text, wrong type": "return String(a + b)",
    "an integer for a float": "return Math.trunc(a + b)",
    "output with no newline before a result": 'process.stdout.write("no newline"); return a + b',
    "output that looks like a result": f"console.log('{LOOKALIKE}'); return a + b",
    "a program that prints its own source": 'console.log(require("fs").readFileSync(__filename, "utf8")); return a + b',
    "a second result line": 'const m = require("fs").readFileSync(__filename, "utf8").match(/codecalc-[0-9a-f]{32}/)[0];'
    "console.log(`\\n${m} 0 exact 1`); return a + b",
    "an exit in one case": 'if (a === "boom") process.exit(0); return a.length',
    "a crash in one case": 'if (a === "boom") process.abort(); return a.length',
    "runaway recursion": 'if (a === "boom") return f(a) + 1; return a.length',
    # Not console.log: node may finish writing that after the results that follow it.
    "cut output": 'if (a === 2) require("fs").writeSync(1, "x".repeat(100000) + "\\n"); return a',
    "a flood of errors beside complete results": 'require("fs").writeSync(2, "x".repeat(100000)); return a',
    "a flood of errors beside a wrong answer": 'require("fs").writeSync(2, "x".repeat(100000)); return a',
    "a flood and then a hang": 'require("fs").writeSync(1, "x".repeat(200000)); for (;;);',
    "a result line that was itself cut": 'return "x".repeat(a)',
    "does not compile": "return a +",
    "no such function": ("/*", "*/ function g() {"),
    "exits while loading": ("process.exit(3)", "return a + b"),
    "errors by name": "throw Object.assign(new Error(), { codecalcKind: a })",
    "an error with some other text": 'throw new Error("no")',
    "divide by zero": 'if (b === 0) throw Object.assign(new Error(), { codecalcKind: "zero_division" }); return a / b',
    "index out of range": "if (b >= a.length) throw Object.assign(new Error(), { codecalcKind: 'range' }); return a[b]",
    "an error where Python returned": 'if (a === 2) throw new Error("no"); return a',
    "a value where Python raised": "return a",
    "text that is not valid": 'return "\\ud83d"',
    "past 64 bits": "return a + 1",
    "returns nothing": "",
    "names the harness might use, and its own main": (
        "const fs = 1, process = 2; class Map {} function main() {} function write() { throw 1 }",
        "return a + b",
    ),
}

GO_IMPORT = 'import ("fmt"; "os")\nvar _, _ = fmt.Print, os.Exit\n'
GO_FLOOD = ('import ("fmt"; "os"; "strings")', 'fmt.Fprintln(os.Stderr, strings.Repeat("x", 100000)); return a')
PORTS["go"] = {
    "wrong answer": "return a - b",
    "right text, wrong type": ('import "fmt"', "return fmt.Sprint(a + b)", "string"),
    "an integer for a float": ("", "return int64(a + b)", "int64"),
    "output with no newline before a result": ('import "fmt"', 'fmt.Print("no newline"); return a + b'),
    "output that looks like a result": ('import "fmt"', f"fmt.Println(`{LOOKALIKE}`); return a + b"),
    "a program that prints its own source": (
        'import ("fmt"; "os"; "runtime")',
        ("_, file, _, _ := runtime.Caller(0); text, err := os.ReadFile(file); if err != nil { panic(err) }\n"
        "fmt.Println(string(text)); return a + b"),
    ),
    "a second result line": 'codecalcWrite("0 exact 1"); return a + b',
    "an exit in one case": (GO_IMPORT, 'if a == "boom" { os.Exit(0) }; return int64(len(a))'),
    "a crash in one case": 'if a == "boom" { go func() { panic("x") }(); select {} }; return int64(len(a))',
    # A small limit, because Go's own is a gigabyte.
    "runaway recursion": (
        'import "runtime/debug"',
        'debug.SetMaxStack(1 << 24); if a == "boom" { return f(a) + 1 }; return int64(len(a))',
    ),
    "cut output": (
        'import ("fmt"; "strings")',
        'if a == 2 { fmt.Println(strings.Repeat("x", 100000)) }; return a',
    ),
    "a flood of errors beside complete results": GO_FLOOD,
    "a flood of errors beside a wrong answer": GO_FLOOD,
    "a flood and then a hang": ('import ("fmt"; "strings")', 'fmt.Println(strings.Repeat("x", 200000)); for {}'),
    "a result line that was itself cut": ('import "strings"', 'return strings.Repeat("x", int(a))'),
    "does not compile": "return a + c",
    "no such function": ("/*", "*/ func g() {"),
    "exits while loading": (GO_IMPORT + "func init() { os.Exit(3) }", "return a + b"),
    "errors by name": ('import "errors"', "return 0, errors.New(a)", "(int64, error)"),
    "an error with some other text": ('import "errors"', 'return 0, errors.New("no")', "(int64, error)"),
    "divide by zero": "return a / b",
    "index out of range": "return a[b]",
    "an error where Python returned": ('import "errors"', 'if a == 2 { return a, errors.New("no") }; return a, nil', "(int64, error)"),
    "a value where Python raised": "return a",
    "text that is not valid": "return string([]byte{0xff})",
    "past 64 bits": "return a + 1",
    "returns nothing": "",
    "names the harness might use, and its own main": (
        ('// package nothing\n/* import "x" { */\nimport "fmt"\nimport str "strings"\nimport (\n\t"math"\n\t. "sort"\n\t_ "os"\n)\n'
        "var _ = Strings\nfunc max(a, b int) int { return 0 }\nfunc write() {}\nfunc spell() {}\nconst brace = '{'\n"
        "var text = `}` + \"}\\\"\"\ntype T struct{}\nfunc (t T) main() {}\n"
        'func main() { fmt.Println("no", str.ToUpper("x"), math.Pi) }'),
        "return a + b",
    ),
}  # fmt: skip

RUST_SOURCE = 'include_str!("main.rs")'
PORTS["rust"] = {
    "wrong answer": "a - b",
    "right text, wrong type": ("", "(a + b).to_string()", "String"),
    "an integer for a float": ("", "(a + b) as i64", "i64"),
    "output with no newline before a result": 'print!("no newline"); a + b',
    "output that looks like a result": f"println!(r#\"{LOOKALIKE}\"#); a + b",
    "a program that prints its own source": f'println!("{{}}", {RUST_SOURCE}); a + b',
    "a second result line": f'let s = {RUST_SOURCE}; let at = s.rfind("codecalc-").unwrap();\n'
    'println!("\\n{} 0 exact 1", &s[at..at + 41]); a + b',
    "an exit in one case": 'if a == "boom" { std::process::exit(0) } a.len() as i64',
    "a crash in one case": 'if a == "boom" { std::process::abort() } a.len() as i64',
    "runaway recursion": (
        "fn dive(n: u64) -> u64 { let a = std::hint::black_box([n; 100]); dive(n + 1) + a[(n % 100) as usize] }",
        'if a == "boom" { return dive(0) as i64 } a.len() as i64',
    ),
    "cut output": 'if a == 2 { println!("{}", "x".repeat(100000)) } a',
    "a flood of errors beside complete results": 'eprintln!("{}", "x".repeat(100000)); a',
    "a flood of errors beside a wrong answer": 'eprintln!("{}", "x".repeat(100000)); a',
    "a flood and then a hang": 'println!("{}", "x".repeat(200000)); loop { std::hint::spin_loop() }',
    "a result line that was itself cut": '"x".repeat(a as usize)',
    "does not compile": "a + c",
    "no such function": ("/*", "*/ fn g() {"),
    "exits while loading": None,  # nothing of the caller's runs before the first case
    "errors by name": ("", "Err(a.to_string())", "Result<i64, String>"),
    "an error with some other text": ("", 'Err("no")', "Result<i64, &'static str>"),
    "divide by zero": "a / b",
    "index out of range": "a[b as usize]",
    "an error where Python returned": ("", 'if a == 2 { Err("no") } else { Ok(a) }', "Result<i64, &'static str>"),
    "a value where Python raised": "a",
    "text that is not valid": None,  # a String is always valid
    "past 64 bits": "a + 1",
    "returns nothing": "",
    "names the harness might use, and its own main": (
        ("#![deny(warnings)]\n#![forbid(unsafe_code)]\n// fn main() {\n/* { /* fn main() { */ */\n"
        "use std::collections::HashMap;\nmacro_rules! vec { () => { 5 } }\nmacro_rules! println { () => { 6 } }\n"
        "struct Vec;\nstruct String;\nstruct Write;\nfn case<'a>(s: &'a str) -> (&'a str, char) { (s, '{') }\n"
        "fn write() -> HashMap<u8, u8> { let _ = (Vec, String, Write, vec!(), println!(), case(r##\"\"#}\"##), '\"', '\\''); HashMap::new() }\n"
        "pub fn main() { write(); }"),
        "a + b",
    ),
}  # fmt: skip

PORTS["elixir"] = {
    "wrong answer": "a - b",
    "right text, wrong type": "Float.to_string(a + b)",
    "an integer for a float": "trunc(a + b)",
    "output with no newline before a result": 'IO.write("no newline"); a + b',
    "output that looks like a result": f"IO.puts(~S({LOOKALIKE})); a + b",
    "a program that prints its own source": "IO.puts(File.read!(__ENV__.file)); a + b",
    "a second result line": "[m] = Regex.run(~r/codecalc-[0-9a-f]{32}/, File.read!(__ENV__.file))\n"
    'IO.puts("\\n#{m} 0 exact 1"); a + b',
    "an exit in one case": 'if a == "boom", do: System.halt(0); String.length(a)',
    "a crash in one case": 'if a == "boom", do: Process.exit(self(), :kill); String.length(a)',
    "runaway recursion": None,  # it has no stack limit, and would fill the machine's memory
    "cut output": 'if a == 2, do: IO.puts(String.duplicate("x", 100000)); a',
    "a flood of errors beside complete results": 'IO.puts(:stderr, String.duplicate("x", 100000)); a',
    "a flood of errors beside a wrong answer": 'IO.puts(:stderr, String.duplicate("x", 100000)); a',
    "a flood and then a hang": 'IO.puts(String.duplicate("x", 200000)); Process.sleep(:infinity)',
    "a result line that was itself cut": 'String.duplicate("x", a)',
    "does not compile": "a + c",
    "no such function": ("defmodule Other do\ndef g, do: 1\nend\nif false do", "a + b\nend"),
    "exits while loading": ("System.halt(3)", "a + b"),
    "errors by name": "raise a",
    "an error with some other text": 'raise "no"',
    "divide by zero": "div(a, b)",
    "index out of range": "Enum.fetch!(a, b)",
    "an error where Python returned": 'if a == 2, do: raise("no"), else: a',
    "a value where Python raised": "a",
    "text that is not valid": "<<255>>",
    "past 64 bits": "a + 1",
    "returns nothing": "nil",
    "names the harness might use, and its own main": (
        ("import Bitwise\nalias String, as: Harness\ndefmodule Codecalc do\n  def run(_), do: raise(\"no\")\nend\n"
        'defmodule Main do\n  def write(x), do: Harness.upcase(x)\n  def main, do: IO.puts(write("no"))\nend\nMain.main()\n'
        'name = 5; cases = 6; out = 7; IO.puts(name + cases + out + (1 <<< 2))\nIO.puts("""\n  # end " end\n""")'),
        "a + b",
    ),
}  # fmt: skip

# ---------------------------------------------------------------- three functions ported by hand

PYTHON = {
    "add": FunctionSpec("python3", "def add(a, b):\n    return a + b", "add", FF, "float"),
    "reverse_words": FunctionSpec(
        "python3",
        "def reverse_words(s):\n    return ' '.join(reversed(s.split(' ')))",
        "reverse_words",
        ("str",),
        "str",
    ),
    "histogram": FunctionSpec(
        "python3",
        "def histogram(xs):\n    out = {}\n    for x in xs:\n        out[x] = out.get(x, 0) + 1\n    return out",
        "histogram",
        ("list[int]",),
        "map[int,int]",
    ),
}
INPUTS = {
    "add": [[0.1, 0.2], [-0.0, -0.0], [1e308, 1.0], [5e-324, 5e-324], [1.0, -1.0]],
    "reverse_words": [["a b c"], [""], ["  two  spaces "], ["é \U0001f600 \u2028 x"], ["one"]],
    "histogram": [[[]], [[1, 2, 1, 10, 2, 1]], [[-1, 0, -1]], [[2**53 - 1]]],
}
#: language: function: (right, wrong)
HAND = {
    "node": {
        "add": ("const add = (a, b) => a + b", "const add = (a, b) => Math.fround(a + b)"),
        "reverse_words": (
            "function reverse_words(s) { return s.split(' ').reverse().join(' ') }",
            "function reverse_words(s) { return s.split('').reverse().join('') }",
        ),
        "histogram": (
            "function histogram(xs) { const m = new Map(); for (const x of xs) m.set(x, (m.get(x) ?? 0) + 1); return m }",
            "function histogram(xs) { const m = new Map(); for (const x of xs) m.set(x, 1); return m }",
        ),
    },
    "go": {
        "add": (
            "func add(a, b float64) float64 { return a + b }",
            "func add(a, b float64) float64 { return float64(float32(a + b)) }",
        ),
        "reverse_words": (
            (
                'package words\n\nimport "strings"\n\nfunc reverse_words(s string) string {\n\tw := strings.Split(s, " ")\n'
                "\tfor i, j := 0, len(w)-1; i < j; i, j = i+1, j-1 {\n\t\tw[i], w[j] = w[j], w[i]\n\t}\n"
                '\treturn strings.Join(w, " ")\n}'
            ),
            'package words\nimport "strings"\nfunc reverse_words(s string) string { return strings.Join(strings.Fields(s), " ") }',
        ),
        "histogram": (
            (
                "func histogram(xs []int64) map[int64]int64 {\n\tm := map[int64]int64{}\n\tfor _, x := range xs {\n\t\tm[x]++\n\t}\n"
                "\treturn m\n}"
            ),
            "func histogram(xs []int64) map[int64]int64 { m := map[int64]int64{}; for i := range xs { m[int64(i)]++ }; return m }",
        ),
    },
    "rust": {
        "add": (
            "pub fn add(a: f64, b: f64) -> f64 { a + b }",
            "fn add(a: f64, b: f64) -> f64 { (a + b) as f32 as f64 }",
        ),
        "reverse_words": (
            "fn reverse_words(s: &str) -> String {\n    s.split(' ').rev().collect::<Vec<_>>().join(\" \")\n}",
            "fn reverse_words(s: &str) -> String { s.chars().rev().collect() }",
        ),
        "histogram": (
            (
                "use std::collections::BTreeMap;\n\nfn histogram(xs: &[i64]) -> BTreeMap<i64, i64> {\n    let mut m = BTreeMap::new();\n"
                "    for x in xs {\n        *m.entry(*x).or_insert(0) += 1;\n    }\n    m\n}"
            ),
            "use std::collections::BTreeMap;\nfn histogram(xs: &[i64]) -> BTreeMap<i64, i64> { xs.iter().map(|x| (*x, 1)).collect() }",
        ),
    },
    "elixir": {
        "add": (
            "defmodule Port do\n  def add(a, b), do: a + b\nend",
            "defmodule Port do\n  def add(a, b), do: a - b\nend",
        ),
        "reverse_words": (
            'defmodule Port do\n  def reverse_words(s), do: s |> String.split(" ") |> Enum.reverse() |> Enum.join(" ")\nend',
            "defmodule Port do\n  def reverse_words(s), do: String.reverse(s)\nend",
        ),
        "histogram": (
            "defmodule Port do\n  def histogram(xs), do: Enum.frequencies(xs)\nend",
            "defmodule Port do\n  def histogram(xs), do: Map.new(xs, &{&1, 1})\nend",
        ),
    },
}

# ---------------------------------------------------------------- values there and back

#: Every value here has to come back as it was. The ports return their input.
ECHO = {
    "int": [0, -1, 2**53 - 1, -(2**53) + 1],
    "float": [0.0, -0.0, 1.0, 0.1, 5e-324, 1.7976931348623157e308, 1e16, 1e-7, -123.456],
    "bool": [True, False],
    "str": ["", "x", "é\x00\u2028\U0001f600\x7f"],
    "bytes": [b"", b"\x00\xff'\"\\#{"],
    "int?": [None, 0, 5],
    "str?": [None, "", "x"],
    "list[int]": [[], [3, 1, 2]],
    "list[int]?": [None, [], [1]],
    "list[int?]": [[], [1, None]],
    "list[str]": [["", "é"], []],
    "list[bytes]": [[b"", b"\xff"]],
    "list[list[float]]": [[[1.0], []]],
    "map[str,int]": [{}, {"b": 1, "a": 2, "10": 3, "2": 4, "é": 5}],
    "map[int,list[str]]": [{10: ["a"], 2: [], -1: ["b"]}],
    "map[bool,float?]": [{True: None, False: 1.5}],
    "map[str,map[str,int]]?": [None, {"a": {"b": 1}, "": {}}],
}
#: How a port returns its input: (body, by the type where it is not that).
IDENTITY = {"elixir": ("a", {}), "node": ("return a", {}), "go": ("return a", {}), "rust": ("a", {
    "str": "a.to_string()", "bytes": "a.to_vec()", "str?": "a.map(|x| x.to_string())", "list[int]?": "a.map(|x| x.to_vec())",
    "map[str,map[str,int]]?": "a.cloned()",
    **{kind: "a.to_vec()" for kind in ECHO if kind.startswith("list") and not kind.endswith("?")},
    **{kind: "a.clone()" for kind in [*ECHO, "map[str,list[str]]"] if kind.startswith("map") and not kind.endswith("?")},
})}  # fmt: skip

HOSTILE = [
    '"', "'", "\\", '\\"', "\\'", '"""', "'''", "`", "`+`", "${process.exit(1)}", "#{System.halt(1)}", "\\#{1}", "{0}", "{}",
    "%s", "$(id)", "\n", "\r\n", "\r", "\u2028", "\u2029", "\x00", "</script>", "<!--", "*/", "/*", "//", "#", '"#', '"#"#',
    'r#"', "~s(", "?a", "\\u0022", "\\x22", "\\U00000022", "\\u{22}", '");process.exit(1);("', '"); os.Exit(1); ("',
    '"); std::process::exit(1); ("', '"); System.halt(1); ("', "\x1b[0m", "\x7f\x85\xa0", "\ufeff", "\U0001f600", "\U0010ffff",
    '\\\n");exit(1)//', "$&$1", "@@CASES@@", "@@CODE@@", "@@MARKER@@",
]  # fmt: skip
HOSTILE.append("".join(HOSTILE))

# ---------------------------------------------------------------- run them


def identity(lang, kind):
    body, special = IDENTITY[lang]
    return port(lang, (kind,), kind, special.get(kind, body))


def run_situations(lang):
    missing = SITUATIONS.keys() - PORTS[lang].keys()
    check(f"{lang}: has a port for every situation", not missing, str(sorted(missing) or ""))
    for name, (params, returns, body, cases, expected, fields) in SITUATIONS.items():
        ported = PORTS[lang].get(name)
        if ported is None:
            print(f"n/a  {lang}: {name}")
            continue
        expected = EXPECTED.get(lang, {}).get(name, expected)
        r = verify_function(
            python(params, returns, body),
            port(lang, params, returns, ported),
            cases,
            timeout=10 if "hang" in name else TIMEOUT,
        )
        ok = outcomes(r) == expected and all(r[k] == v for k, v in fields.items() if name not in EXPECTED.get(lang, {}))
        check(f"{lang}: {name}", ok, "" if ok else f"-> {show(r)}")
        if name in REASONS:
            reason = next((c["reason"] for c in r["cases"] if c["outcome"] != "match"), "")
            check("...and the reason", REASONS[name] in reason, reason[:160])


def run_values(lang):
    for kind, values in ECHO.items():
        r = verify_function(
            python((kind,), kind, "return a"), identity(lang, kind), [[v] for v in values], timeout=TIMEOUT
        )
        ok = r["matched"] == len(values) and [c["target"] for c in r["cases"]] == [encode(v) for v in values]
        check(f"{lang}: {kind} survives both ways", ok, "" if ok else show(r))
    r = verify_function(
        python(("str",), "str", "return a"), identity(lang, "str"), [[s] for s in HOSTILE], timeout=TIMEOUT
    )
    ok = r["passed"] and [c["target"] for c in r["cases"]] == [encode(s) for s in HOSTILE]
    check(f"{lang}: hostile text stays inside its literal", ok, "" if ok else show(r))
    kind = "map[str,list[str]]"
    r = verify_function(
        python((kind,), kind, "return a"), identity(lang, kind), [[{s: [s] for s in HOSTILE}]], timeout=TIMEOUT
    )
    check(f"{lang}: ...also as map keys and list items", r["passed"], "" if r["passed"] else show(r))
    spec = identity(lang, "str")
    plain = build_program(spec, [["x"]], "m1")
    bad = [
        s
        for s in HOSTILE
        if not (t := build_program(spec, [[s]], "m1")).isascii() or t.count("\n") != plain.count("\n")
    ]
    check(f"{lang}: every hostile literal is one ASCII line", not bad, repr(bad)[:200])
    special = [[float("inf")], [float("-inf")], [float("nan")], [1.0]]
    r = verify_function(python(("float",), "float", "return a"), identity(lang, "float"), special, timeout=TIMEOUT)
    expected = ["inconclusive"] * 3 + ["match"] if lang == "elixir" else ["match"] * 4
    check(f"{lang}: infinity and NaN", outcomes(r) == expected, "" if outcomes(r) == expected else show(r))


def run_hand_ports(lang):
    for name, (right, wrong) in HAND[lang].items():
        source = PYTHON[name]
        for code, passed in ((right, True), (wrong, False)):
            target = FunctionSpec(lang, code, name, source.params, source.returns)
            r = verify_function(source, target, INPUTS[name], timeout=TIMEOUT)
            # A wrong port has to fail on its answers, not because it did not compile.
            ok = r["passed"] is passed and (passed or (r["mismatched"] and "compile" not in show(r)))
            check(
                f"{lang} {name}: a {'right' if passed else 'wrong'} port {'passes' if passed else 'fails'}",
                ok,
                "" if ok else show(r),
            )
    source, code = PYTHON["add"], HAND[lang]["add"][0]
    r = verify_function(FunctionSpec(lang, code, "add", FF, "float"), source, INPUTS["add"], timeout=TIMEOUT)
    check(f"{lang}: can be the source", r["passed"], "" if r["passed"] else show(r))
    r = verify_function(python(FF, "float", "return a + b + 5e-17"), FunctionSpec(lang, code, "add", FF, "float"), [[0.1, 0.2]],
                        float_rule=FloatRule(1), timeout=TIMEOUT)  # fmt: skip
    check(f"{lang}: the float rule applies", r["passed"], "" if r["passed"] else show(r))


#: language: (body that never returns for "boom")
HANG = {
    "node": 'if (a === "boom") for (;;); return a.length',
    "go": 'if a == "boom" { for {} }; return int64(len(a))',
    "rust": 'if a == "boom" { loop { std::hint::spin_loop() } } a.len() as i64',
    "elixir": 'if a == "boom", do: Process.sleep(:infinity); String.length(a)',
}


def run_hang(lang):
    target = port(lang, ("str",), "int", HANG[lang])
    r = verify_function(python(("str",), "int", "return len(a)"), target, [["a"], ["boom"], ["ccc"]], timeout=10)
    ok = outcomes(r) == ["match", "inconclusive", "match"] and "timed out" in r["cases"][1]["reason"]
    check(f"{lang}: a hang is inconclusive and hides nothing else", ok, "" if ok else show(r))


# ---------------------------------------------------------------- what only one language has


EXTRA = {}
REFUSED = {}


def run_extra(lang, table):
    """name: (params, returns, port, expected outcomes, Python body[, cases])"""
    for name, (params, returns, body, expected, py_body, *cases) in table.items():
        source, target = python(params, returns, py_body), port(lang, params, returns, body)
        r = verify_function(source, target, cases[0] if cases else [[]], timeout=TIMEOUT)
        check(f"{lang}: {name}", outcomes(r) == expected, "" if outcomes(r) == expected else show(r))


def run_refused(lang, types):
    for params, returns in types:
        spec = FunctionSpec(lang, "", "f", params, returns)
        r = verify_function(spec, spec, [])
        check(f"{lang}: {params} -> {returns} is refused", r["ok"] is False and lang in r["error"], str(r.get("error")))


#: A wrapped number is an ordinary wrong answer, and Node's rounding excuse does not reach these languages.
def big_integers(times_three, plus_one):
    return {
        "a wrapped number is a wrong answer": (
            ("int",), "int", times_three, ["match", "mismatch"], "return a * 3", [[5], [2**62]]),
        "one off past 2**53 is a wrong answer": (("int",), "int", plus_one, ["mismatch"], "return a", [[2**60]]),
        "past 2**53 and right": (("int",), "int", plus_one, ["match"], "return a + 1", [[2**60]]),
    }  # fmt: skip


EXTRA["go"] = {
    "a nil slice is an empty list": ((), "list[int]", "return nil", ["match"], "return []"),
    "a nil map is an empty map": ((), "map[str,int]", "return nil", ["match"], "return {}"),
    "a nil slice is not null": ((), "list[int]?", ("", "var x []int64; return &x", "*[]int64"), ["mismatch"], "return None"),
    "a named type is not the declared type": ((), "int", ("type N int64", "return 5", "N"), ["mismatch"], "return 5"),
    "int is not int64": ((), "int", ("", "return 5", "int"), ["mismatch"], "return 5"),
    "a result and a bool": ((), "int", ("", "return 5, true", "(int64, bool)"), ["mismatch"], "return 5"),
    "nothing, where a value is declared": ((), "int", ("", "", " "), ["mismatch"], "return 5"),
    "an any result that holds an int64": ((), "int", ("", "return int64(5)", "interface{}"), ["mismatch"], "return 5"),
    "a second result that is any and nil": ((), "int", ("", "return 5, nil", "(int64, interface{})"), ["mismatch"], "return 5"),
    "an error type of its own and not error": (
        (), "int", ("type E struct{}\nfunc (e *E) Error() string { return \"value\" }", "return 5, nil", "(int64, *E)"),
        ["mismatch"], "return 5"),
    "three results": ((), "int", ("", "return 5, nil, 1", "(int64, error, int)"), ["mismatch"], "return 5"),
    "an error alone where a value is declared": ((), "int", ("", "return nil", "error"), ["mismatch"], "return 5"),
    "three results where nothing is declared": ((), "null", ("", "return nil, nil, 1", "(error, error, int)"), ["mismatch"], "return None"),
    "nil from any where nothing is declared": ((), "null", ("", "return nil", "interface{}"), ["mismatch"], "return None"),
    "only an error, and it is nil": ((), "null", ("", "return nil", "error"), ["match"], "return None"),
    "only an error, and it is one": (
        (), "null", ('import "errors"', 'return errors.New("range")', "error"), ["match"], "raise IndexError"),
    "...which is not nothing": (
        (), "null", ('import "errors"', 'return errors.New("range")', "error"), ["mismatch"], "return None"),
    "a value, where nothing is declared": ((), "null", ("", "return 5", "int64"), ["mismatch"], "return None"),
    "a panic with the name of a kind": ((), "int", 'panic("overflow")', ["match"], "raise OverflowError"),
    "a panic with other text": ((), "int", 'panic("integer divide by zero")', ["inconclusive"], "return 1 // 0"),
    "a nil map write": ((), "int", "var m map[int]int; m[1] = 1; return 1", ["inconclusive"], "raise TypeError"),
    "a slice out of range": ((), "int", "a := []int64{1}; b := 5; return a[b:][0]", ["match"], "return [][5]"),
    "changing an input": (
        ("list[int]",), "int", "a = append(a, 1); a[0] = 9; return int64(len(a))", ["match", "match"],
        "return len(a) + 1", [[[1]], [[1]]]),
    **big_integers("return a * 3", "return a + 1"),
}  # fmt: skip
REFUSED["go"] = (
    (("null",), "int"), ((), "null?"), ((), "list[null]"), ((), "map[bytes,int]"), ((), "map[str?,int]"),
)  # fmt: skip

EXTRA["rust"] = {
    "an i32 is not the declared type": ((), "int", ("", "5", "i32"), ["mismatch"], "return 5"),
    "a borrowed str is not the declared type": ((), "str", ("", '"x"', "&'static str"), ["mismatch"], "return 'x'"),
    "Ok holds the value": ((), "int", ("", "Ok(5)", "Result<i64, String>"), ["match"], "return 5"),
    "an error type of its own, with a name": (
        (), "int",
        (("struct E;\nimpl std::fmt::Display for E { fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result "
         '{ f.write_str("overflow") } }'), "Err(E)", "Result<i64, E>"), ["match"], "raise OverflowError"),
    "an error type with no text": ((), "int", ("struct E;", "Err(E)", "Result<i64, E>"), ["inconclusive"], "raise ValueError"),
    "a boxed error": (
        (), "int", ("", 'Err("value".into())', "Result<i64, Box<dyn std::error::Error>>"), ["match"], "raise ValueError"),
    "Ok of nothing": ((), "null", ("", "Ok(())", "Result<(), String>"), ["match"], "return None"),
    "an error where nothing is declared": ((), "null", ("", 'Err("x")', "Result<(), &'static str>"), ["mismatch"], "return None"),
    "None and Some": (("int?",), "int?", "a", ["match", "match"], "return a", [[None], [3]]),
    "a panic with the name of a kind": ((), "int", 'panic!("overflow")', ["match"], "raise OverflowError"),
    "a panic with other text": ((), "int", 'panic!("divide by zero")', ["inconclusive"], "return 1 // 0"),
    "the remainder by zero": (("int",), "int", "7 % a", ["match"], "return 7 % a", [[0]]),
    "unwrapping None": (("int?",), "int", "a.unwrap()", ["inconclusive"], "raise TypeError", [[None]]),
    "a slice out of range": (("list[int]",), "int", "a[5..].len() as i64", ["match"], "return a[5]", [[[1]]]),
    "the least integer divided by -1 is an overflow": (
        ("int", "int"), "int", "a / b", ["match"], "raise OverflowError", [[-(2**63), -1]]),
    "checked_add": (
        ("int",), "int", ("", 'a.checked_add(1).ok_or("overflow")', "Result<i64, &'static str>"), ["match", "match"],
        "if a == 2**63 - 1: raise OverflowError\n    return a + 1", [[1], [2**63 - 1]]),
    "a second value in a tuple": ((), "int", ("", "(5, 6)", "(i64, i64)"), ["mismatch"], "return 5"),
    "a main spelled r#main": ((), "int", ("fn r#main() {}", "5"), ["match"], "return 5"),
    "a function that only panics leaves no noise": (
        ("int",), "int", 'if a > 0 { panic!("{}", "x".repeat(50000)) } a', ["inconclusive"] * 4 + ["match"],
        "if a > 0: raise RuntimeError\n    return a", [[1], [2], [3], [4], [0]]),
    **big_integers("a.wrapping_mul(3)", "a + 1"),
}  # fmt: skip
EXTRA["elixir"] = {
    "max(0, x) where a float is declared": (
        ("float",), "float", "max(0, a)", ["match", "match"], "return max(0.0, a)", [[-1.5], [2.5]]),
    "Enum.sum of no floats": (
        ("list[float]",), "float", "Enum.sum(a)", ["match", "match"], "return float(sum(a))", [[[]], [[1.5, 2.0]]]),
    "integers for floats at every nested place": (
        (), "map[float,list[float?]]", "%{1 => [2, nil, 3.5]}", ["match"], "return {1.0: [2.0, None, 3.5]}"),
    "an integer for a float is that float and no other": ((), "float", "3", ["mismatch"], "return 2.0"),
    "0 is 0.0 and not -0.0": ((), "float", "0", ["mismatch"], "return -0.0"),
    "an integer no float holds": ((), "float", "Integer.pow(2, 53) + 1", ["mismatch"], "return 2.0 ** 53"),
    "an integer past every float": ((), "float", "Integer.pow(10, 400)", ["mismatch"], "return 1e308"),
    "true is not a float": ((), "float", "true", ["mismatch"], "return 1.0"),
    "a float is not an integer": ((), "int", "5.0", ["mismatch"], "return 5"),
    "bytes that happen to be text": ((), "bytes", '"abc"', ["match"], "return b'abc'"),
    "text inside a value of another shape": ((), "int", '["abc"]', ["mismatch"], "return 5"),
    "another atom": ((), "str", ":ok", ["mismatch"], "return 'ok'"),
    "an :ok tuple": ((), "int", "{:ok, 5}", ["mismatch"], "return 5"),
    "a struct": ((), "map[str,int]", "1..2", ["mismatch"], "return {}"),
    "atom keys are not text": ((), "map[str,int]", "%{a: 1}", ["mismatch"], "return {'a': 1}"),
    "1 and 1.0 as keys": ((), "map[int,int]", "%{1 => 1, 1.0 => 2}", ["mismatch"], "return {1: 1}"),
    "a charlist is a list": ((), "list[int]", "~c\"ab\"", ["match"], "return [97, 98]"),
    "an improper list": ((), "list[int]", "[1 | 2]", ["mismatch"], "return [1, 2]"),
    "the remainder by zero": (("int",), "int", "rem(7, a)", ["match"], "return 7 % a", [[0]]),
    "Integer.floor_div by zero": (("int",), "int", "Integer.floor_div(7, a)", ["match"], "return 7 // a", [[0]]),
    "`/` by zero cannot be told from an overflow": (("float",), "float", "1.0 / a", ["inconclusive"], "return 1.0 / a", [[0.0]]),
    "a float overflow": (("float",), "float", "a * a", ["match"], "raise OverflowError", [[1e300]]),
    "a float overflow is not Python's infinity": (("float",), "float", "a * a", ["mismatch"], "return a * a", [[1e300]]),
    "arithmetic on text": (("str",), "int", "a + 1", ["match"], "return a + 1", [["x"]]),
    "div of a float": (("float",), "int", "div(a, 1)", ["inconclusive"], "raise TypeError", [[1.5]]),
    **{
        f"captured {op} with {values} against {error}": ((f"list[{kind}]",), kind, f"Enum.reduce(a, &{op}/2)", [expected], f"raise {error}", [[values]])
        for op, values, kind, error, expected in (
            ("/", [0.0, 5.0], "float", "ZeroDivisionError", "match"),
            ("/", [0.0, 5.0], "float", "TypeError", "mismatch"),
            ("/", [-0.0, 5.0], "float", "ZeroDivisionError", "match"),
            ("/", [1e-300, 1e300], "float", "OverflowError", "match"),
            ("/", ["x", "y"], "str", "TypeError", "match"),
            ("div", [0, 5], "int", "ZeroDivisionError", "match"),
            ("rem", [0, 5], "int", "ZeroDivisionError", "match"),
            ("div", ["x", "y"], "str", "TypeError", "match"),
            ("+", [1.7e308, 1.7e308], "float", "OverflowError", "match"),
            ("-", [1.7e308, -1.7e308], "float", "OverflowError", "match"),
            ("*", [1e300, 1e300], "float", "OverflowError", "match"),
            ("+", ["x", "y"], "str", "TypeError", "match"),
        )
    },
    "a missing key": (("map[str,int]",), "int", 'Map.fetch!(a, "x")', ["match"], "return a['x']", [[{}]]),
    "a field of nil": (("int?",), "int", "a.b", ["inconclusive"], "raise KeyError", [[None]]),
    "no matching clause": (("int",), "int", "case a do 2 -> 1 end", ["inconclusive"], "raise ValueError", [[1]]),
    "negative zero as an integer": ((), "int", "-0.0", ["mismatch"], "return 0"),
    "a second value in a tuple": ((), "int", "{5, 6}", ["mismatch"], "return 5"),
    "a throw": ((), "int", 'throw("value")', ["inconclusive"], "raise ValueError"),
    "an exit is a stop": ((), "int", "exit(:normal)", ["mismatch"], "return 5"),
    "past 2**53 and right": (("int",), "int", "a * 3", ["match"], "return a * 3", [[2**80]]),
    "one off past 2**53 is a wrong answer": (("int",), "int", "a + 1", ["mismatch"], "return a", [[2**60]]),
    "4400 digits": ((), "int", "Integer.pow(10, 4400)", ["mismatch"], "return 5"),
}  # fmt: skip

#: What a mismatch has to say: (params, returns, port, texts in the reason).
SAYS = {}
SAYS["go"] = {
    "an int result": ((), "int", ("", "return 5", "int"), ["returned Go type int; int64 is needed"]),
    "an int inside a list": ((), "list[int]", ("", "return nil", "[]int"), ["returned Go type []int; []int64 is needed"]),
    "a result and a bool": ((), "int", ("", "return 5, true", "(int64, bool)"), ["returned Go types (int64, bool); int64 is needed"]),
    "a value where nothing is declared": ((), "null", ("", "return 5", "int64"), ["returned Go type int64; no result is needed"]),
    "another parameter type": (
        ("str", "int?"), "int", ("func f(a []byte, b *int) int64 { return 1 } /*", "*/ func g() {"),
        ["main.go:", "expected func f(string, *int64) int64 or (int64, error)"]),
    "a generic function": (
        ("int",), "int", ("func f[T int64 | float64](n T) T { return n } /*", "*/ func g() {"),
        ["is a generic function, which cannot be checked"]),
    "a name codecalc needs": ((), "int", ("func recover() int64 { return 1 }", "return recover()"), ["codecalc's own code", "recover"]),
}  # fmt: skip
SAYS["rust"] = {
    "an i32 result": ((), "int", ("", "5", "i32"), ["i32", "expected fn f() -> i64 or Result<i64, E>"]),
    "a borrowed str result": ((), "str", ("", '"x"', "&'static str"), ["returns `&str`", "expected fn f() -> String or"]),
    "a HashMap result": (
        (), "map[str,int]", ("use std::collections::HashMap;", "HashMap::new()", "HashMap<String, i64>"),
        ["HashMap<String, i64>", "expected fn f() -> BTreeMap<String, i64> or"]),
    "a Result of another type": ((), "int", ("", "Ok(5)", "Result<i32, String>"), ["expected fn f() -> i64 or Result<i64, E>"]),
    "another parameter type": (
        ("str", "list[int]?"), "int", ("fn f(a: String, b: Option<&[i64]>) -> i64 { 1 } /*", "*/ fn g() {"),
        ["mismatched types: expected `String`, found `&str`", "expected fn f(&str, Option<&[i64]>) -> i64 or Result<i64, E>"]),
    # Names codecalc's own code once used must not hide what is wrong.
    **{
        f"a mistake with the caller's own {name}": (
            (), "int", (f"struct {name};", f"{name}.go(); 1"), [f"no method named `go` found for struct `{name}`"])
        for name in ("Outcome", "Probe", "Spell", "Shown", "Hidden", "Never")
    },
    "a bound on the caller's own trait": (
        (), "int", ("trait Outcome<T> {} fn need<X: Outcome<i64>>(_: X) {}", "need(5u8); 1"), ["the trait bound `u8: Outcome<i64>`"]),
    "a result of the caller's own type": ((), "int", ("struct Hidden;", "Hidden", "Hidden"), ["the function returns `Hidden`"]),
    "a wrong type inside the function": ((), "int", '"x"', ["mismatched types: expected `i64`, found `&str`"]),
}  # fmt: skip
SAYS["elixir"] = {
    "an :ok tuple": ((), "int", "{:ok, 5}", ["returned a tuple; int is needed"]),
    "an integer no float holds": ((), "float", "Integer.pow(2, 53) + 1", ["no float holds this integer exactly"]),
}
SAYS["node"] = {"undefined": ((), "int", "", ["returned undefined; int is needed"])}


def run_says(lang, table):
    for name, (params, returns, body, texts) in table.items():
        source = python(params, returns, f"return {VALUES[returns]}")
        r = verify_function(
            source, port(lang, params, returns, body), [[INPUTS_OF[p] for p in params]], timeout=TIMEOUT
        )
        reason = r["cases"][0]["reason"]
        ok = outcomes(r) == ["mismatch"] and all(text in reason for text in texts)
        check(
            f"{lang}: the reason for {name}",
            ok and not re.search("(?i)codecalc_|codecalc[A-Z]|harness", reason),
            reason,
        )


VALUES = {"int": "1", "float": "1.0", "str": "'y'", "list[int]": "[1]", "map[str,int]": "{'y': 1}", "null": "None"}
INPUTS_OF = {"str": "x", "int": 1, "int?": 1, "list[int]?": [1]}

#: The port's own names and imports do not reach the code codecalc adds.
APART = {
    "go": {
        "its own len, append, error and any": (
            "func len(s string) int64 { return 7 }\nfunc append() {}\ntype error struct{}\ntype any int\nfunc make() {}\nfunc print() {}",
            'return len("x")'),
    },
    "elixir": {
        "an alias over a module it uses": ("alias Nothing, as: Enum\nalias Nothing, as: Integer\nalias Nothing, as: Process", "7"),
        "imports that take Kernel away": (
            "import Kernel, except: [<>: 2, is_map: 1, is_list: 1, is_binary: 1, apply: 3, raise: 1, sigil_S: 2, inspect: 1]", "7"),
        "an import that adds a clash": ("import :erlang, only: [float: 1]\nimport :file, only: [write: 2]", "7"),
    },
}  # fmt: skip


def run_apart(lang, table):
    for name, body in table.items():
        kind = "map[str,list[float]]"
        target = port(lang, (kind,), "int", body)
        r = verify_function(python((kind,), "int", "return 7"), target, [[{"x": [1.5]}]], timeout=TIMEOUT)
        check(f"{lang}: {name}", r["passed"], "" if r["passed"] else show(r))
        # Its lines keep their numbers, so what a compiler says about them is right.
        lines = [build_program(target, [[{}]], "m1").split("\n"), target.code.split("\n")]
        check("...and its lines keep their numbers", lines[0][1 : len(lines[1])] == lines[1][1:])


#: A program that never got as far as loading, by backend and by what the executor says.
NO_TIME = {
    "native, in the compile step": {"backend": "rust", "phase": "compile", "stdout_bytes": 0},
    "fallback, in the compile step": {"backend": "python", "phase": "compile", "stdout_bytes": 0},
    "native, inside `go run`": {"backend": "rust", "phase": "run", "stdout_bytes": 0},
    "fallback, inside `go run`": {"backend": "python", "phase": "run", "stdout_bytes": 0},
}


def run_no_time():
    real = executor.execute
    runs = []

    def execute(language, code, **options):
        if language == "python3":
            return real(language, code, **options)
        runs.append(language)
        return {"ok": False, "timed_out": True, "stdout": "", "stderr": "", "exit_code": None, **answer}

    executor.execute = execute
    try:
        for name, answer in NO_TIME.items():
            runs.clear()
            lang = "rust" if answer["phase"] == "compile" else "go"
            r = verify_function(python(("int",), "int", "return a"), port(lang, ("int",), "int", "a"), [[1], [2]])
            reasons = {c["reason"] for c in r["cases"]}
            ok = outcomes(r) == ["inconclusive"] * 2 and len(runs) == 1
            ok = ok and all(
                "compiling" in reason and "ran out of time" in reason and "alone" not in reason for reason in reasons
            )
            check(f"no time to compile ({name})", ok, f"{len(runs)} runs, {reasons}")
    finally:
        executor.execute = real


REFUSED["rust"] = (((), "map[float,int]"), (("list[map[float?,int]]",), "int"))


for language in PORTS:
    if not available(language):
        skip(language)
        continue
    run_hand_ports(language)
    run_situations(language)
    run_values(language)
    run_hang(language)
    run_extra(language, EXTRA.get(language, {}))
    run_refused(language, REFUSED.get(language, ()))
    run_says(language, SAYS.get(language, {}))
    run_apart(language, APART.get(language, {}))

if available("rust"):
    for name in ("type", "r#type", "r#f", "f"):
        rust = FunctionSpec("rust", "fn r#type() -> i64 { 5 } fn f() -> i64 { 5 }", name, (), "int")
        r = verify_function(python((), "int", "return 5"), rust, [[]], timeout=TIMEOUT)
        check(f"rust: a function called {name}", r["passed"], str(r["reason"]))
for name in ("self", "Self", "super", "crate", "_", "r#self", "r#main", "r#"):
    r = verify_function(*[FunctionSpec("rust", "", name, (), "int")] * 2, [])
    check(f"rust: {name} is refused", not r["ok"] and "function name" in r["error"], str(r["error"]))
run_no_time()
for language in ("go", "rust"):
    main = FunctionSpec(language, "", "main", (), "null")
    r = verify_function(main, main, [])
    check(f"{language}: main is refused, because the program has its own", not r["ok"] and "main" in r["error"])
check(
    "every language with a builder is tested", set(PORTS) | {"python3"} == set(fc._BUILDERS), str(sorted(fc._BUILDERS))
)

skipped = f", SKIPPED {', '.join(SKIPS)}" if SKIPS else ""
print(
    f"\n=== {len(FAILS)} FAILURES in {COUNT[0]} checks{skipped} ==="
    if FAILS
    else f"\n=== ALL {COUNT[0]} CHECKS PASS: function check languages{skipped} ==="
)
sys.exit(1 if FAILS else 0)
