"""extract_function reports a pass only when the extraction matched the original.

Two ways it used to claim more than it had shown. A non-python function with a
`call` was "run" as the bare definition, without the call, and reported as
passed. A python function lost the constants and classes it needs.

A python3 pass now rests on running the original and the extraction side by
side; nothing is concluded from reading the source alone.
"""

from __future__ import annotations

import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from codecalc import executor, optimization
from codecalc.optimization import _py_extract, extract_function

# Some checks print an emoji, which a Windows console's code page lacks: that
# must not end the run.
sys.stdout.reconfigure(errors="backslashreplace")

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
check("an unused assignment is left out, and an original that fails on it gives no verdict",
      "UNUSED" not in r["extracted_program"] and r["passed"] is None and "original" in r.get("warning", ""),
      f"-> {r.get('passed')} {r.get('warning')}")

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
check("  ...and the reason names the input",
      r.get("passed") is False and "input 1" in r.get("reason", ""), f"-> {r.get('reason')}")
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
check("a name the original lacks too gives no verdict",
      r["passed"] is None and "original" in r.get("warning", ""), f"-> {r.get('passed')} {r.get('warning')}")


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
    check(f"  ...{_name} is reported as different",
          r.get("passed") is False and bool(r.get("reason")), f"-> {r.get('passed')}")
agrees("a literal read through sys.modules",
       "import sys\nK = 2\ndef f(): return getattr(sys.modules[__name__], 'K', 0)")
agrees("inspect lookup",
       "import inspect\nK = 2\ndef f(): return inspect.currentframe().f_back.f_globals.get('K', 0)")
r = extract_function("import sys\nimport inspect\ndef f():\n    print('', file=sys.stderr)\n    return 1",
                     "python3", "f", test_inputs=[""])
check("an ordinary use of sys, or an unused import, passes", r["passed"] is True,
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

# ── walrus, sys ─────────────────────────────────────────────────────────────
agrees("walrus in an omitted default", "K = 1\ndef g(y=(K := 5)): pass\ndef f(): return K", True)
agrees("a global named sys", "sys = 'mine'\ndef f(): return sys", True)
r = extract_function("def f(x): return x", "python3", "f", call="f(sys.maxsize > 0)", test_inputs=[""])
check("call may still use sys", out(r) == "True", f"-> {out(r)} {r.get('warning')}")


# ── common harmless lines still get a verdict ───────────────────────────────
def verdict(name, code, call="f()"):
    """The line is harmless: it passes, with the original's answer."""
    agrees(name, code, True, call)


F = "\ndef f(): return 1"

verdict("arithmetic on literals", "DAY = 60 * 60 * 24\nMASK = (1 << 32) - 1\nNEG = -5 + +2" + F)
verdict("TYPE_CHECKING", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import os" + F)
verdict("dataclass", "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int\n    y: int = 0" + F)
verdict("property, staticmethod, classmethod",
        "class P:\n    @property\n    def a(self): return 1\n    @staticmethod\n    def b(): pass\n"
        "    @classmethod\n    def c(cls): pass" + F)
verdict("Enum", "from enum import Enum\nclass C(Enum):\n    RED = 1\n    def show(self): return 1" + F)
verdict("NamedTuple", "from typing import NamedTuple\nclass P(NamedTuple):\n    x: int\n    y: int = 0" + F)
DEEP = "def g(n): return 0 if n == 0 else g(n - 1) + 1\ndef f(): return g(5000)"
verdict("setrecursionlimit", "import sys\nsys.setrecursionlimit(20000)\n" + DEEP)
verdict("a computed setrecursionlimit", "import sys\nN = 20000\nsys.setrecursionlimit(N)\n" + DEEP)


# ── a verdict rests on running both ─────────────────────────────────────────
def judged(name, code, want, say="", call=None, inputs=("",), printed=None):
    """`passed` is `want`; a false or null verdict says why, containing `say`."""
    r = extract_function(code, "python3", "f", call=call, test_inputs=list(inputs))
    why = r.get("reason" if want is False else "warning", "")
    ok = r.get("passed", 0) is want and (want is True or say in why)
    if printed is not None:
        ok = ok and out(r) == printed
    check(name, ok, f"-> passed={r.get('passed')} {out(r)!r} {why or r.get('error', '')}")
    return r


judged("a default that consumes an iterator",
       "values = iter([1, 2])\ndef unused(x=1 in values): pass\ndef f(): return next(values)",
       False, "different result")
judged("a default that raises", "def unused(x=1/0): pass\ndef f(): return 1", None, "original")
judged("an unpacking that raises", "a, b = (1,)" + F, None, "original")
judged("a bool base", "class U(bool): pass" + F, None, "original")
judged("duplicate bases", "class U(int, int): pass" + F, None, "original")
judged("TYPE_CHECKING before its import",
       "if TYPE_CHECKING: pass\nfrom typing import TYPE_CHECKING" + F, None, "original")
judged("an exit before the call", "def f(): return 1\nif f: raise SystemExit(0)", None, "original")
judged("an os._exit before the call", "import os\ndef f(): return 1\nif f: os._exit(0)", None, "original")
judged("a call that never calls", "def f(): return 1", None, "did not run", call="42")
judged("a result computed at import", "def f(): return 1\nR = f()", None, "did not run", call="R")
judged("a coroutine nobody awaits", "async def f(): return 1", None, "did not run")
judged("a generator nobody advances", "def f(): yield 1", None, "did not run")
judged("an awaited coroutine", "import asyncio\nasync def f(): return 1", True, call="asyncio.run(f())",
       printed="1")
judged("an advanced generator", "def f(): yield 1", True, call="list(f())", printed="[1]")
judged("a decorated function",
       "from functools import lru_cache\n@lru_cache\ndef f(): return 1", True, printed="1")
judged("a function run on another thread",
       "import threading\ndef f(): return 1\ndef g():\n    t = threading.Thread(target=f)\n"
       "    t.start()\n    t.join()", True, call="g()")

judged("a class body sets a global", "K = 1\nclass Setup:\n    global K\n    K = 2\ndef f(): return K",
       True, printed="2")
judged("a class body changes a global", "L = []\nclass Setup:\n    L.append(2)\ndef f(): return L",
       True, printed="[2]")
judged("a match capture", "match 3:\n    case K: pass\ndef f(): return K", True, printed="3")
judged("a match mapping capture", "match {1: 2}:\n    case {**K}: pass\ndef f(): return K",
       True, printed="{1: 2}")
judged("a default in a class body",
       "K = 3\nclass C:\n    def g(self, x=K): return x\n    K = 1\ndef f(): return C().g()",
       True, printed="3")
judged("a rebound __name__ turns the guard on",
       "__name__ = '__main__'\nK = 1\nif __name__ == '__main__': K = 2\ndef f(): return K",
       False, "input 1")
# From 3.14 a module has no such name of its own without the future import.
judged("the module's annotations", "from __future__ import annotations\nK: int = 2\nJ: int = 3\ndef f(): return J, 'K' in __annotations__",
       True, printed="(3, True)")
r = extract_function("x: MissingType = 1" + F, "python3", "f", test_inputs=[""])
whole = executor.execute("python3", "x: MissingType = 1")  # deferred from 3.14
check("an annotation that fails where annotations are eager",
      r["passed"] is (True if whole["ok"] else None), f"-> {r['passed']}")

judged("the harness does not take the name __cc_sys", "__cc_sys = 7\ndef f(): return __cc_sys",
       True, printed="7")
r = judged("a global named int", "int = 10\ndef f(x): return x + int", True, inputs=["2"], printed="12")
whole = executor.execute("python3", r["extracted_program"], stdin="2")
check("  ...and the extracted program runs on its own", whole.get("stdout", "").strip() == "12",
      f"-> {whole.get('stderr', '')[-200:]}")
judged("a global named print",
       "def print(*a): pass\ndef f(): return 1\nprint()", True, printed="1")
judged("a parameter named vars", "def f(vars=1): return vars + 1", True, printed="2")
judged("spaces around call", "def f(): return 1", True, call="  f()  ", printed="1")
r = judged("call may read stdin itself", "def f(x): return x", True,
           call="f(int(sys.stdin.readline()))", inputs=["7"], printed="7")
whole = executor.execute("python3", r["extracted_program"], stdin="7")
check("  ...in the extracted program too", whole.get("stdout", "").strip() == "7",
      f"-> {whole.get('stderr', '')[-200:]}")

judged("fails only on the second input",
       "def setup():\n    global K\n    K = 5\nsetup()\ndef f(x): return K if x else 0",
       False, "input 2 ('1')", inputs=["0", "1"])
judged("prints differently during the call",
       "def setup():\n    global K\n    K = 2\nK = 1\nsetup()\ndef f(): print(K)", False, "input 1")
judged("output at import is not part of the result",
       "def f(): return 1\ndef demo(): print('hello')\ndemo()", True, printed="1")
judged("the program cannot fake the result",
       "def setup():\n    global K\n    K = 2\nK = 1\nsetup()\n"
       "def f():\n    print('<<end>>[true, \"2\", \"2\"]<<done>>')\n    return K", False)

judged("a clock", "import time\ndef f(): return time.time_ns()", None, "does not repeat")
judged("a set of strings keeps one order", "def f(): return {'a', 'b', 'c', 'd', 'e'}", True)
judged("an object's address", "class C: pass\ndef f(): return C()", None, "address")
judged("an address and a real difference",
       "def setup():\n    global K\n    K = 2\nK = 1\nsetup()\n"
       "class C: pass\ndef f(): return C(), K", False)
judged("output past the cap", "def f(): print('x' * 100000)", None, "cut")
judged("both fail", "def f(): raise ValueError('no')", None, "original")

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
    # Python 3.11 cannot compile the longest ones, so there is no original to match.
    expected = True if executor.execute("python3", head).get("ok") else None
    check(f"{label} that nothing needs: a result",
          # how deep a sum can be analysed depends on the Python version
          (r.get("ok") is True and r.get("passed") is expected and out(r) == "1")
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
        ("gc", ("import gc\ndef handle(): return 1\ndef f():\n"
                "    return len([o for o in gc.get_objects() if getattr(o, '__name__', '') == 'handle'])")),
        ("runpy", "import runpy\nK = 2\ndef f(): return runpy.run_path(__file__, run_name='x').get('K', 0)"),
        ("__doc__", "'2'\ndef f(): return __doc__"),
        ("__subclasses__", "class B: pass\nclass C(B): pass\ndef f(): return len(B.__subclasses__())")):
    judged(f"{label} finds what was left out", code, False, "different result")


# ── default inputs the original itself cannot take are set aside ────────────
def defaults(name, code, want, say="", call=None, fn="f"):
    r = extract_function(code, "python3", fn, call=call)
    why = r.get("reason" if want is False else "warning", "")
    check(name, r.get("passed", 0) is want and say in why and (bool(say) or not why),
          f"-> passed={r.get('passed')} {why or r.get('error', '')}")
    return r


DFLT = ("K=3\ndef h(x): return x*K\ndef f(n):\n    return h(n)+1\n"
        "def g(n):\n    if n<0: raise ValueError('neg')\n    return n**0.5\n")
defaults("a function of one argument gets a verdict", DFLT, True, "of 7 default inputs were set aside")
defaults("  ...and so does one that raises on some", DFLT, True, "set aside", fn="g")
defaults("nothing set aside, nothing said", DFLT, True, call="f(2)")
defaults("no input the original completes: no verdict", "def f(a, b, c, d): return 1", None,
         "no input could be compared")
defaults("the extraction completes an input the original does not",
         "def f(x=0): return x\ndef check():\n    global f\n    real = f\n    def f(x=0):\n"
         "        if x == 1: raise ValueError\n        return real(x)\ncheck()", None,
         "completes a call the original does not")
defaults("a difference on a compared input still counts",
         "def setup():\n    global K\n    K = 2\nK = 1\nsetup()\ndef f(x): return x * K", False,
         "different result")
# '' is set aside, so the repeat check has to fall on a later input
defaults("a result that never repeats is still noticed with default inputs",
         "import time\ndef f(x): return time.time_ns()", None, "does not repeat")
_calls = []
_real = optimization._run_source
optimization._run_source = lambda source, name, ex, stdin, timeout: (
    _calls.append(stdin) or _real(source, name, ex, stdin, timeout))
try:
    extract_function("def f(x): return x", "python3", "f")
finally:
    optimization._run_source = _real
check("  ...run three times there and twice elsewhere",
      _calls.count("0") == 3 and _calls.count("") == 2 and _calls.count("1") == 2, f"-> {_calls}")
r = extract_function(DFLT, "python3", "g", test_inputs=["4", "-1"])
check("inputs the caller chose stay strict",
      r.get("passed", 0) is None and "input 2 ('-1')" in r.get("warning", ""), f"-> {r.get('warning')}")


# ── review of the run-both method ───────────────────────────────────────────
judged("random is seeded the same in every run", "import random\ndef f(): return random.randint(0, 1)", True)
judged("  ...so an unseeded float repeats", "import random\ndef f(): return random.random()", True)
judged("  ...whatever was drawn at import",
       "import random\nX = random.random()\ndef f(): return random.random()", True)
r = judged("  ...and a seed of the program's own is kept",
           "from random import seed, random\nseed(42)\ndef f(): return random()", True)
check("  ...in the extracted program", "seed(42)" in r["extracted_program"])
judged("a source of chance that cannot be seeded", "import secrets\ndef f(): return secrets.token_hex()",
       None, "does not repeat")

_calls = []
_real = optimization._run_source
optimization._run_source = lambda source, name, ex, stdin, timeout: (
    _calls.append(source) or _real(source, name, ex, stdin, timeout))
try:
    r = extract_function("def setup():\n    global K\n    K = 2\nK = 1\nsetup()\ndef f(): return K",
                         "python3", "f", test_inputs=[""])
finally:
    optimization._run_source = _real
check("a difference takes four more runs of the original",
      r["passed"] is False and len(_calls) == 6 and _calls.count(_calls[0]) == 5, f"-> {len(_calls)}")


_seen = []


def flaky(source, name, ex, stdin, timeout):
    run = _real(source, name, ex, stdin, timeout)
    if source != ex["closure"]:
        _seen.append(1)
        if len(_seen) == 5:  # only the fourth repeat disagrees
            run = {**run, "value": ("", "9", "9")}
    return run


optimization._run_source = flaky
try:
    r = extract_function("def setup():\n    global K\n    K = 2\nK = 1\nsetup()\ndef f(): return K",
                         "python3", "f", test_inputs=[""])
finally:
    optimization._run_source = _real
check("  ...and all must repeat it", r["passed"] is None and "repeat" in r.get("warning", ""),
      f"-> {r.get('passed')}")

# a seed the extraction left out shows, however the program set it
for _label, _setup in (
        ("through a helper", "def set_seed(s=42): random.seed(s)\nset_seed()"),
        ("...with the value the harness might use", "def set_seed(s=0): random.seed(s)\nset_seed()"),
        ("through setstate", "def restore(): random.setstate(random.Random(5).getstate())\nrestore()"),
        ("by a from-import", "from random import seed\ndef set_seed(): seed(7)\nset_seed()")):
    judged(f"a seed set {_label}", f"import random\n{_setup}\ndef f(): return random.random()",
           False, "different")

r = judged("only random's own seed is kept",
           "class DB:\n    def seed(self): pass\ndb = DB()\ndb.seed()\ndef f(): return 1", True)
check("  ...not another object's", "db.seed()" not in r["extracted_program"])
for _setup, _kept in (("import random as r\nr.seed(1)\ndef f(): return r.random()", "r.seed(1)"),
                      ("from random import seed as s, random\ns(1)\ndef f(): return random()", "s(1)")):
    r = judged(f"a seed spelled {_kept}", _setup, True)
    check("  ...is in the extracted program", _kept in r["extracted_program"])

# a host without exec: the harness pins the hash seed through a child process
_harness = optimization._HARNESS
optimization._HARNESS = _harness.replace('os.name == "posix"', "False")
check("the child-process path is the one simulated", _harness != optimization._HARNESS)
try:
    for _ in range(5):
        judged("set order without exec", "def f(): return {'a', 'b', 'c', 'd', 'e', 'f', 'g'}", True)
    judged("  ...stdin reaches the child", "def f(x): return x + 1", True, inputs=["2"], printed="3")
    judged("  ...and so does its exit code", "def f(): raise SystemExit(3)", None, "original")
    judged("  ...and the output cap", "def f(): print('x' * 100000)", None, "cut")
    r = extract_function("def f():\n    while True: pass", "python3", "f", test_inputs=[""], timeout=2)
    check("  ...and the timeout", r["passed"] is None and r["runs"][0]["ok"] is False,
          f"-> {r['passed']} {r['runs'][0]}")
finally:
    optimization._HARNESS = _harness

BAD = ("S = {}\ndef init(): S['msg'] = 'bad'\ninit()\ndef f(x=0):\n"
       "    if x < 0: raise ValueError(S['msg'])\n    return x")
defaults("both fail, but differently", BAD, False, "differently")
judged("  ...also on an input the caller gave", BAD, False, "KeyError", inputs=["-1"])
judged("the same failure, on the caller's input", "def f(): raise ValueError('no')", None, "original")
defaults("the same failure is set aside, addresses and all",
         "class C: pass\ndef f(x=0):\n    if x < 0: raise ValueError(C())\n    return x", True, "set aside")
judged("the same type with another message differs",
       "def setup():\n    global M\n    M = 'b'\nM = 'a'\nsetup()\ndef f(): raise ValueError(M)",
       False, "differently")
judged("a failure that varies is no verdict",
       "import time\ndef f(): raise ValueError(time.time_ns())", None, "does not repeat")

judged("an ordinary string with a hex number is not an address", "def f(): return 'fault at 0xff'",
       True, printed="fault at 0xff")
judged("  ...so a difference in one counts",
       "def setup():\n    global K\n    K = 'at 0x1'\nK = 'at 0x2'\nsetup()\ndef f(): return K", False)
judged("a function inside a function has an address", "def f():\n    def g(): pass\n    return g",
       None, "address")
judged("stdout replaced through detach",
       "import io, sys\nsys.stdout = io.TextIOWrapper(sys.stdout.detach())\ndef f(): return 1", True)


# ── second automated review of pull request #428 ────────────────────────────
r = judged("a call that names __cc_args", "def f(x): return x", True, call="f(*__cc_args)",
           inputs=["2"], printed="2")
_p = executor.execute("python3", r["extracted_program"], stdin="2")
check("  ...and the extracted program defines it", _p["stdout"].strip() == "2", f"-> {_p['stderr'][-80:]}")
r = judged("a module's own __cc_args", "__cc_args = 7\ndef f(): return __cc_args", True,
           inputs=[" "], printed="7")
r = judged("  ...which a call reads as the module set it", "__cc_args = [7]\ndef f(x): return x",
           True, call="f(*__cc_args)", inputs=["2"], printed="7")
_p = executor.execute("python3", r["extracted_program"], stdin="2")
check("  ...in the extracted program too", _p["stdout"].strip() == "7", f"-> {_p['stderr'][-80:]}")

SAID = ("S = {}\ndef setup(): S['k'] = 2\nsetup()\ndef f(x=0):\n    if x < 0:\n"
        "        print(S.get('k')); raise ValueError('bad')\n    return x")
defaults("the same failure after different printing", SAID, False, "differently")
judged("  ...also on the caller's input", SAID, False, "differently", inputs=["-1"])
defaults("the same printing and the same failure are set aside",
         "def f(x=0):\n    if x < 0:\n        print('no'); raise ValueError('bad')\n    return x",
         True, "set aside")

judged("a long text result", "def f(): return 'x' * 40000", True)
judged("  ...of characters outside ASCII", "def f(): return '\\u20ac' * 15000", True)
judged("a text and an object that only looks like it",
       "class S:\n    def __repr__(self): return \"'a'\"\n    def __str__(self): return 'a'\n"
       "def setup():\n    global K\n    K = S()\nK = 'a'\nsetup()\ndef f(): return K",
       False, "different")

# ── leftovers of the run-both review (THE-2187) ─────────────────────────────
judged("a failing run that prints its own path repeats itself",
       "def f():\n    print(__file__)\n    raise ValueError", None, "original does not complete")
judged("  ...and a difference beside the path still counts",
       "def setup():\n    global K\n    K = 2\nK = 1\nsetup()\n"
       "def f():\n    print(__file__)\n    raise ValueError(K)", False, "differently")
judged("a printed traceback, whose line numbers extracting changes, is no verdict",
       "import traceback\ndef f():\n    try: 1 / 0\n    except ZeroDivisionError:\n"
       "        print(__file__); traceback.print_exc(file=__import__('sys').stdout)\n        raise",
       None, "program's own file")
_SETUP = "def setup():\n    global K\n    K = False\nK = True\nsetup()\n"
judged("the text <dir> is not a path, so a difference beside it counts",
       _SETUP + "def f():\n    print(K, '<dir>')\n    raise ValueError", False, "differently")
judged("  ...nor is it equal to one",
       _SETUP + "def f():\n    print(__import__('os').path.dirname(__file__) if K else '<dir>')\n"
       "    raise ValueError", False, "differently")
r = judged("a __cc_args that is never assigned is not the module's",
           "if False: __cc_args = [7]\ndef f(x): return x", True, call="f(*__cc_args)",
           inputs=["2"], printed="2")
_alone = executor.execute("python3", r["extracted_program"], stdin="2")
check("  ...in the extracted program run alone too", _alone["stdout"].strip() == "2",
      f"-> {_alone['stdout']!r} {_alone['stderr'][-200:]}")
r = extract_function("import sys\n__cc_args = [7]\ndef f(x, y): return x, y", "python3", "f",
                     call="f(*__cc_args, sys.stdin.read())", test_inputs=["2"])
_alone = executor.execute("python3", r["extracted_program"], stdin="2")
check("  ...and the module's own leaves stdin to the call",
      r["passed"] is True and _alone["stdout"].strip() == "(7, '2')", f"-> {r['passed']} {_alone['stdout']!r}")
_LATE = "def setup():\n    global T\n    T = {}\nT = {}\nsetup()\n"
_PAIR, _ONE, _TEXT = r"'\ud83d\ude00'", r"'\U0001f600'", r"'\\ud83d\\ude00'"
for _a, _b in ((_PAIR, _ONE), (_PAIR, _TEXT), (_ONE, _PAIR)):
    judged(f"{_a} is not {_b}", _LATE.format(_a, _b) + "def f(): return T", False, "different result")
    judged("  ...nor in an exception's message",
           _LATE.format(_a, _b) + "def f(): raise ValueError(T)", False, "differently")
judged("a lone surrogate equals itself", r"def f(): return 'a\ud83d'", True)
_AT = (_LATE.format("'state at 0x1>'", "'state at 0x2>'")
       + "def f(x=0):\n    if x < 0:\n        print(T)\n        raise ValueError\n    return x")
judged("printed text shaped like an address, before a failure", _AT, None, "address", inputs=["-1"])
defaults("  ...is not set aside as the same failure", _AT, None, "address")


# ── what a failing call prints beside its own path (review of #453) ─────────
_apart = lambda first, second: optimization._judge(*(  # noqa: E731
    {"cut": False, "done": False, "ran": True, "value": None, "stdout": "", "stderr": "",
     "raised": (text.replace("@", optimization._HOME + "/main.py"), "builtins.ValueError", "no", "")} for text in (first, second)))
_FRAME = 'Traceback (most recent call last):\n  File "@", line {}, in f\n    {}\n    {}\nZeroDivisionError: {}\n'
for _name, _x, _y, _want in (
        ("a value printed beside the path", "@ 1\n", "@ 2\n", False),
        ("a value printed after a traceback", _FRAME.format(3, "1/0", "~^~", "x") + "1\n", _FRAME.format(9, "1 / 0", "~~^~~", "x") + "2\n", False),
        ("the message in a traceback", _FRAME.format(3, "1/0", "~^~", "x"), _FRAME.format(9, "1 / 0", "~~^~~", "y"), False),
        ("the function in a traceback", _FRAME.format(3, "1/0", "~^~", "x"), _FRAME.format(3, "1/0", "~^~", "x").replace("in f", "in g"), False),
        ("only the place in a traceback", _FRAME.format(3, "1/0", "~^~", "x"), _FRAME.format(9, "1 / 0", "~~^~~", "x"), None),
        ("a path with its line", "@:3: note\n", "@:9: note\n", None),
        ("a stack summary", "<FrameSummary file @, line 3 in f>\n", "<FrameSummary file @, line 9 in f>\n", None)):
    _got = _apart(_x, _y)
    check(f"both raise the same after printing {_name}: {_want}", _got[0] is _want, f"-> {_got}")
judged("a value printed beside __file__, before a failure",
       _LATE.format("1", "2") + "def f():\n    print(__file__, T)\n    raise ValueError('no')", False, "differently")
judged("the caller's own traceback, and a value after it",
       _LATE.format("1", "2") + "import sys, traceback\ndef f():\n    try: 1/0\n    except Exception: traceback.print_exc(file=sys.stdout)\n"
       "    print(T)\n    raise ValueError('no')", False, "differently")
for _quoted, _plain in ((r"'a\ud83d\ude00'", r'''"'a\\ud83d\\ude00'"'''),):
    judged("an escaped message and one that spells the escape are not equal",
           _LATE.format(_quoted, _plain) + "def f(): raise ValueError(T)", False, "differently")


print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else
      "\n=== ALL EXTRACT-FUNCTION TESTS PASS ===")
sys.exit(1 if FAILS else 0)
