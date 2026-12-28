"""extract_function reports a pass only when the call ran (THE-2127).

Two ways it used to claim more than it had shown. A non-python function with a
`call` was "run" as the bare definition, without the call, and reported as
passed. A python function lost the constants and classes it needs.
"""

from __future__ import annotations

import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from codecalc import executor
from codecalc.optimization import _py_extract, extract_function

FAILS = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def out(result, i=0):
    runs = result.get("runs") or []
    return runs[i]["stdout"].strip() if len(runs) > i else None


# ── other languages: extracted, never run ───────────────────────────────────
r = extract_function("function f(x){ return x*K }", "node", "f", call="console.log(f(2))")
check("node is not reported as passed", r.get("passed", 0) is None and r.get("executed") is False, f"-> {r.get('passed')}")
check("node result carries no runs", "runs" not in r)
check("node result says what to check", "K" not in r.get("extracted_program", "K x")
      or "constant" in r.get("warning", ""), f"-> {r.get('warning')}")
r = extract_function("function f(x){ return x }", "node", "f")
check("node without a call is the same shape",
      r["ok"] and r.get("passed", 0) is None and r.get("executed") is False and "runs" not in r
      and bool(r.get("warning")))

# ── python: everything the function needs ───────────────────────────────────
r = extract_function("K = 3\ndef f(x): return x*K", "python3", "f", test_inputs=["2"])
check("a constant is kept", r["passed"] and out(r) == "6", f"-> {out(r)}")
check("a python result says it ran", r.get("executed") is True)
r = extract_function("K: int = 3\ndef f(x): return x*K", "python3", "f", test_inputs=["2"])
check("an annotated constant is kept", out(r) == "6", f"-> {out(r)}")
r = extract_function("A, B = 1, 2\ndef f(x): return x + A + B", "python3", "f", test_inputs=["2"])
check("an unpacked constant is kept", out(r) == "5", f"-> {out(r)}")
r = extract_function("K = 3\nK += 1\ndef f(x): return x*K", "python3", "f", test_inputs=["2"])
check("a constant's later update is kept", out(r) == "8", f"-> {out(r)}")
r = extract_function("N = 0\ndef f():\n    global N\n    N += 1\n    return N", "python3", "f", test_inputs=[""])
check("a global the function only writes is kept", out(r) == "1", f"-> {out(r)}")
r = extract_function("class P:\n    n = 4\ndef g(): return P.n\ndef f(x): return x + g()",
                     "python3", "f", test_inputs=["1"])
check("a class used by a helper is kept", out(r) == "5", f"-> {out(r)}")
r = extract_function("def a(): return b()\ndef b(): return 7\ndef f(): return a()",
                     "python3", "f", test_inputs=[""])
check("a helper's helper is kept", out(r) == "7", f"-> {out(r)}")
r = extract_function("BASE = 10\nSTEP = BASE * 2\ndef f(x): return x + STEP\nUNUSED = 1/0",
                     "python3", "f", test_inputs=["1"])
check("a constant's own constant is kept, in order", out(r) == "21", f"-> {out(r)}")
check("an unused assignment is left out, and named since it is not a literal",
      "UNUSED" not in r["extracted_program"] and r["passed"] is None and "UNUSED" in r.get("warning", ""))

# ── nothing that matters is left out ────────────────────────────────────────
# Each program is judged against itself run whole: the extraction either gives
# the same answer or does not claim a pass.
def agrees(name, code, must_pass=False, call="f()"):
    whole = executor.execute("python3", f"{code}\nprint({call})")
    r = extract_function(code, "python3", "f", call=call, test_inputs=[""])
    same = out(r) == (whole.get("stdout") or "").strip()
    if must_pass:
        check(f"{name}: passes with the original's answer", r.get("passed") is True and same,
              f"-> passed={r.get('passed')} {out(r)!r} {r.get('warning', '')}")
    else:
        check(f"{name}: no pass for a different answer", whole["ok"] and (same or r.get("passed") is not True),
              f"-> passed={r.get('passed')} {out(r)!r} whole={whole.get('stdout')!r}")
    return r


agrees("item assignment", "T = {}\nT['a'] = 5\ndef f(): return T.get('a')", True)
agrees("method call", "L = []\nL.append(5)\ndef f(): return L", True)
agrees("for loop", "T = 0\nfor i in range(5): T += i\ndef f(): return T", True)
agrees("conditional rebinding", "K = 1\nif True: K = 2\ndef f(): return K", True)
r = agrees("setup() sets a global",
           "K = 1\ndef setup():\n    global K\n    K = 2\nsetup()\ndef f(): return K")
check("  ...and the warning names the left-out line",
      r.get("passed") is None and "setup()" in r.get("warning", ""), f"-> {r.get('warning')}")
agrees("init() appends to a list", "L = []\ndef init(): L.append(1)\ninit()\ndef f(): return len(L)")
agrees("attribute assignment", "class C: n = 1\nC.n = 7\ndef f(): return C.n", True)
agrees("registering decorator",
       "R = []\ndef reg(fn):\n    R.append(fn)\n    return fn\n@reg\ndef h(): pass\ndef f(): return len(R)")
agrees("try import", "try:\n    from math import pow\nexcept ImportError:\n    pass\ndef f(): return pow(2, 3)", True)
agrees("shadowed builtin", "if True:\n    def round(x): return 99\ndef f(): return round(1.2)", True)
agrees("import fallback",
       "try:\n    import no_such_module as json\nexcept ImportError:\n    import json\ndef f(): return json.dumps([1])",
       True)
agrees("last definition wins", "def f(): return 1\ndef f(): return 2", True)
agrees("earlier definition still used", "def f(): return 1\ng = f\ndef f(): return g() + 1")
agrees("names used by call", "def h(x): return x + 1\nK = 4\ndef f(x): return x", True, call="h(f(K))")
r = extract_function("def f(): return 1\nif __name__ == '__main__':\n    print(f())", "python3", "f", test_inputs=[""])
check("main guard is left out without a warning", r["passed"] is True and out(r) == "1" and "warning" not in r)
r = extract_function("'''doc'''\nimport os\nN = -1\nPAIR = (1, [2])\nclass E(Exception): pass\n"
                     "def unused(a=1): return a\ndef f(): return 1", "python3", "f", test_inputs=[""])
check("harmless leftovers raise no warning", r["passed"] is True and "warning" not in r, f"-> {r.get('warning')}")
agrees("name looked up at run time", "K = 2\ndef f(): return globals().get('K', 0)")
r = extract_function("def f(): return missing", "python3", "f", test_inputs=[""])
check("an unresolved name is listed and there is no verdict",
      r["passed"] is None and "missing" in r.get("warning", ""), f"-> {r.get('passed')} {r.get('warning')}")


# ── looked up through the module ────────────────────────────────────────────
_HANDLER = ("def handle_a(): return 1\n"
            "def f(x='a'):\n"
            "    h = getattr(@MOD@, 'handle_' + x, None)\n"
            "    return h() if h else 0")
for _name, _head, _mod in (
        ("sys.modules", "import sys", "sys.modules[__name__]"),
        ("renamed sys", "import sys as s", "s.modules[__name__]"),
        ("imported modules", "from sys import modules as m", "m[__name__]"),
        ("sys passed around", "import sys", "getattr(sys, 'mod' + 'ules')[__name__]"),
        ("sys through os", "import os", "os.sys.modules[__name__]"),
        ("__main__", "import __main__", "__main__"),
        ("renamed __main__", "import __main__ as here", "here"),
        ("importlib", "import importlib", "importlib.import_module(__name__)"),
        ("imported import_module", "from importlib import import_module as load", "load(__name__)"),
        ("__import__", "", "__import__(__name__)")):
    r = agrees(f"{_name} lookup", _head + "\n" + _HANDLER.replace("@MOD@", _mod))
    check(f"  ...{_name} gives no verdict", r.get("passed") is None and bool(r.get("warning")),
          f"-> {r.get('passed')}")
agrees("a literal read through sys.modules",
       "import sys\nK = 2\ndef f(): return getattr(sys.modules[__name__], 'K', 0)")
agrees("inspect lookup",
       "import inspect\nK = 2\ndef f(): return inspect.currentframe().f_back.f_globals.get('K', 0)")
r = extract_function("import sys\nimport inspect\ndef f():\n    print('', file=sys.stderr)\n    return 1",
                     "python3", "f", test_inputs=[""])
check("an ordinary use of sys, or an unused import, raises no doubt", r["passed"] is True,
      f"-> {r.get('warning')}")

# ── locals and parameters are not globals ───────────────────────────────────
r = extract_function("def f(x):\n    y = x + 1\n    return y\nx = f(1)\ny = f(2)", "python3", "f",
                     test_inputs=["1"])
check("a demo assignment to a parameter's or local's name is not run",
      "f(1)" not in r["extracted_program"] and "f(2)" not in r["extracted_program"] and out(r) == "2",
      r["extracted_program"][:80])
agrees("a global written inside the function", "N = 5\ndef f():\n    global N\n    N += 1\n    return N", True)
agrees("a global read by a nested function",
       "K = 3\nK += 1\ndef f():\n    def g(): return K\n    return g()", True)
agrees("a global read in a class body", "K = 3\nclass C:\n    K = K + 1\ndef f(): return C.K", True)

# ── walrus, sys, form feeds ─────────────────────────────────────────────────
agrees("walrus in an omitted default", "K = 1\ndef g(y=(K := 5)): pass\ndef f(): return K", True)
agrees("a global named sys", "sys = 'mine'\ndef f(): return sys", True)
r = extract_function("def f(x): return x", "python3", "f", call="f(sys.maxsize > 0)", test_inputs=[""])
check("call may still use sys", out(r) == "True", f"-> {out(r)} {r.get('warning')}")
r = extract_function("def f(): return 1\n\x0c\ndef setup(): pass\nsetup()", "python3", "f", test_inputs=[""])
check("a form feed does not shift the warning's line text", "line 4: setup()" in r.get("warning", ""),
      f"-> {r.get('warning')}")


# ── common harmless lines still get a verdict ───────────────────────────────
def verdict(name, code, call="f()"):
    """The line is harmless: it passes, with the original's answer."""
    agrees(name, code, True, call)


def doubted(name, code):
    """A lookalike of a harmless line: no verdict."""
    r = extract_function(code, "python3", "f", call="f()", test_inputs=[""])
    check(f"{name}: no verdict", r.get("passed") is None and bool(r.get("warning")),
          f"-> passed={r.get('passed')} {r.get('warning', '')[-120:]}")


F = "\ndef f(): return 1"

verdict("arithmetic on literals", "DAY = 60 * 60 * 24\nMASK = (1 << 32) - 1\nNEG = -5 + +2" + F)
verdict("arithmetic on constants", "A = 8\nB = A * A\nC: int = B << 2" + F)
doubted("a rebound constant", "A = 2\nA = 3\nB = A * 2" + F)
doubted("a constant a function rebinds", "A = 2\ndef g():\n    global A\n    A = 'x'\nB = A * 2" + F)
doubted("a constant used before it is bound", "B = A * 2\nA = 2" + F)
doubted("a constant bound conditionally", "if not 1: A = 2\nB = A * 2" + F)
doubted("a huge shift", "B = 1 << 10**9" + F)
doubted("a huge shift of a constant", "N = 1000000000\nB = 1 << N" + F)
doubted("repeated squaring", "A = 1 << 4000\nB = A * A * A" + F)
doubted("a float overflow that raises", "A = 1 << 4000\nB = A * 1.5" + F)
doubted("division", "B = 1 / 0" + F)
doubted("a string repeated", "B = 'x' * 1000" + F)

verdict("TYPE_CHECKING", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import os" + F)
verdict("typing.TYPE_CHECKING", "import typing\nif typing.TYPE_CHECKING:\n    import os" + F)
doubted("a TYPE_CHECKING of one's own", "TYPE_CHECKING = True\nif TYPE_CHECKING:\n    print('x')" + F)
doubted("a rebound TYPE_CHECKING",
        "from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n    print('x')" + F)
doubted("a patched typing.TYPE_CHECKING",
        "import typing\ntyping.TYPE_CHECKING = True\nif typing.TYPE_CHECKING:\n    print('x')" + F)
doubted("TYPE_CHECKING with an else",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n    print('x')" + F)

verdict("dataclass", "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int\n    y: int = 0" + F)
verdict("frozen dataclass", "import dataclasses\n@dataclasses.dataclass(frozen=True)\nclass P:\n    x: int = 1" + F)
doubted("a rebound dataclass",
        "from dataclasses import dataclass\ndef dataclass(c):\n    print(c)\n    return c\n@dataclass\nclass P: pass" + F)
doubted("someone else's dataclass", "from mylib.dataclasses import dataclass\n@dataclass\nclass P: pass" + F)
doubted("a mutable dataclass default", "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: list = []" + F)
doubted("a default before a required field",
        "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int = 1\n    y: int" + F)

verdict("property, staticmethod, classmethod",
        "class P:\n    @property\n    def a(self): return 1\n    @staticmethod\n    def b(): pass\n"
        "    @classmethod\n    def c(cls): pass" + F)
doubted("a rebound property", "def property(g):\n    print(g)\nclass P:\n    @property\n    def a(self): return 1" + F)
doubted("a star import that may rebind", "from os.path import *\nclass P:\n    @staticmethod\n    def a(): pass" + F)

verdict("Enum", "from enum import Enum\nclass C(Enum):\n    RED = 1\n    BLUE = 2\n    def show(self): return 1" + F)
verdict("enum.Enum", "import enum\nclass C(enum.Enum):\n    RED = 1" + F)
verdict("NamedTuple", "from typing import NamedTuple\nclass P(NamedTuple):\n    x: int\n    y: int = 0" + F)
doubted("another module's enum", "from mylib import enum\nclass C(enum.Enum):\n    RED = 1" + F)
doubted("a module renamed to enum", "import mylib as enum\nclass C(enum.Enum):\n    RED = 1" + F)
doubted("a relative enum", "from .enum import Enum\nclass C(Enum):\n    RED = 1" + F)
doubted("a rebound Enum", "from enum import Enum\nclass Enum:\n    def __init_subclass__(c): print(c)\nclass C(Enum): pass" + F)
doubted("an Enum that runs code", "from enum import Enum\nclass C(Enum):\n    RED = 1\n    def __init__(self, v): print(v)" + F)
doubted("a repeated Enum name", "from enum import Enum\nclass C(Enum):\n    RED = 1\n    RED = 2" + F)
doubted("a NamedTuple default before a required field",
        "from typing import NamedTuple\nclass P(NamedTuple):\n    x: int = 1\n    y: int" + F)

DEEP = "def g(n): return 0 if n == 0 else g(n - 1) + 1\ndef f(): return g(5000)"
verdict("setrecursionlimit", "import sys\nsys.setrecursionlimit(20000)\n" + DEEP)
verdict("setrecursionlimit imported by name",
        "from sys import setrecursionlimit\nsetrecursionlimit(20000)\n" + DEEP)
r = extract_function("import sys\nsys.setrecursionlimit(20000)\n" + DEEP, "python3", "f", test_inputs=[""])
check("setrecursionlimit is kept, not left out", "sys.setrecursionlimit(20000)" in r["extracted_program"])
doubted("a computed recursion limit", "import sys\nsys.setrecursionlimit(len('ab') * 1000)" + F)
doubted("a recursion limit out of range", "import sys\nsys.setrecursionlimit(1)" + F)
doubted("someone else's sys", "import mylib as sys\nsys.setrecursionlimit(5000)" + F)


# ── it never raises on code it cannot analyse ───────────────────────────────
def attempt(code, call="f()"):
    try:
        return extract_function(code, "python3", "f", call=call, test_inputs=[""])
    except Exception as exc:  # the thing under test
        return {"raised": type(exc).__name__}


for label, head in (("a long string sum", "S = " + " + ".join(["'a'"] * 500)),
                    ("a longer number sum", "S = " + " + ".join(["1"] * 3000)),
                    ("a long sum in a block", "if True:\n    S = " + " + ".join(["'a'"] * 3000))):
    r = attempt(head + F)
    check(f"{label} that nothing needs: a result, with no verdict",
          # how deep a sum can be analysed depends on the Python version
          (r.get("ok") is True and r.get("passed") is None and out(r) == "1")
          or (r.get("ok") is False and "nested too deeply" in r.get("error", "")),
          f"-> {r.get('raised') or r.get('passed')}")
r = attempt("S = " + " + ".join(["'a'"] * 3000) + "\ndef f(): return S")
check("a long sum the function needs is an error, not a crash",
      r.get("ok") is False and "error" in r, f"-> {r.get('raised') or r.get('ok')}")

for label, code in (("top-level nonlocal", "nonlocal x" + F),
                    ("import * in a function", "def g():\n    from os import *" + F),
                    ("use before global", "def g():\n    print(x)\n    global x" + F),
                    ("return outside a function", "return 1" + F)):
    r = attempt(code)
    check(f"{label} is a parse error",
          r.get("ok") is False and str(r.get("error", "")).startswith("parse error: "),
          f"-> {r.get('raised') or r.get('error') or r.get('passed')}")

chain = "C0 = 1\n" + "".join(f"C{i} = C{i - 1} + 1\n" for i in range(1, 600))
began = time.perf_counter()
ex = _py_extract(chain + "def f(): return C599", "f")
took = time.perf_counter() - began
check("a chain of 600 constants is followed quickly",
      "C0 = 1\n" in ex["program"] and took < 3, f"-> {took:.2f}s")

agrees("a class body adds to a global", "N = 5\nclass C:\n    N += 1\ndef f(): return C.N", True)

for label, code in (
        ("pydoc", "import pydoc\nK = 2\ndef f(): return getattr(pydoc.locate('__main__'), 'K', 0)"),
        ("pkgutil", "import pkgutil\nK = 2\ndef f(): return getattr(pkgutil.resolve_name('__main__'), 'K', 0)"),
        ("gc", ("import gc\ndef handle(): return 1\nclass K: x = 2\ndef f():\n"
                "    return len([o for o in gc.get_objects() if getattr(o, '__name__', '') == 'handle'])")),
        ("runpy", "import runpy\nK = 2\ndef f(): return runpy.run_path(__file__, run_name='x').get('K', 0)"),
        ("__doc__", "'''2'''\ndef f(): return __doc__"),
        ("__subclasses__", "class B: pass\nclass C(B): pass\ndef f(): return len(B.__subclasses__())")):
    r = attempt(code)
    check(f"{label}: no verdict", r.get("passed", 0) is None and "looked up at run time" in r.get("warning", ""),
          f"-> {r.get('raised') or r.get('passed')} {r.get('warning', '')[:120]}")


print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else
      "\n=== ALL EXTRACT-FUNCTION TESTS PASS ===")
sys.exit(1 if FAILS else 0)
