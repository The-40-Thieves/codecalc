"""Notice where `%`, `//`, `floor` and their kin get a decimal that lost digits.

`(10.0**30) % 7` is 5 in SymPy, because 10.0 keeps about 15 digits and the
remainder needs the thirtieth. For whole numbers it is 1, and nothing in the
answer 5 looks wrong (THE-2225). Every other operation on a rounded number gives
a number that is about right. These do not, because they jump.

`Watch` goes along with the one evaluation that `safe_expr.safe_parse` already
does: its transformer wraps the function calls in the parsed expression, so that
the operands and the result of each operation here are kept, without computing
anything twice. `note()` then works out the same operations from the digits the
caller typed, as exact fractions, and compares. A value with no fraction, such
as sqrt(2.0), is held to `_DIGITS` digits instead.

The exact side is bounded by itself, because a decimal hides its size: the size
limits let 1000.0**factorial(12) through, since a decimal that large is still 15
digits, and as a whole number it could not be written down. Such a value is
`_LOST`: never computed, and taken to have no last digit.

Not noticed: digits lost where a symbol cancels first, as in
`(10.0**30 + x - x + 1 - 10.0**30) % 7`, because a symbol has no exact value; and a difference of irrational values past
their 400th digit, as in `(sqrt(2.0) + 10**-410 - sqrt(2.0))*10**420 % 7`.
"""

from __future__ import annotations

import ast
import functools
import math
import operator
from fractions import Fraction

from . import whole_numbers

#: The operations that jump, by the name in the parsed expression.
_JUMPS = {"%": "%", "//": "//", "Mod": "Mod()", "floor": "floor()", "ceiling": "ceiling()",
          "frac": "frac()", "Integer": "Integer()", "gcd": "gcd()", "lcm": "lcm()",
          "nextprime": "nextprime()", "prevprime": "prevprime()"}
#: Those whose result is a number between 0 and the modulus. It may be off by
#: this part of itself before that is worth a note: `1234567.89 % 7` is right to
#: nine digits. Near 0 it is this part of the modulus, or of 1 if that is less:
#: `(1.1*3) % 1.1` may be 4e-16, `(2.0**64 + 5) % 2**64` may not be 0. The others
#: give a whole number, right or wrong.
_REMAINDERS = frozenset({"%", "Mod", "frac"})
_TOLERANCE = Fraction(1, 10**9)
_TOLERANCE_BITS = 30
#: How many units in its last place a decimal may be away from a whole number
#: and still be meant as one: 0.29*100 is 28.999999999999996.
_NEAR = 4

#: What makes a decimal out of numbers that have no point in them.
_MAKES_DECIMALS = frozenset({"N", "Float"})

#: A fraction with more bits than this is continued with `_DIGITS` digits.
_MAX_BITS = 20_000
#: Leaves about a hundred digits after the point for the largest value below.
_DIGITS = 450
_ROUGH_DIGITS = 400
#: How much larger the error may be than the distance between the two shows.
_NOISE_MARGIN = 2**20
_MAX_MAGNITUDE_BITS = 1_000

#: A value too large to compare digit by digit. None is one this module cannot
#: work out: a symbol, a complex number, a function it does not know.
_LOST = object()


def needs_watch(names_and_operators: set[str], has_decimal: bool) -> bool:
    """Whether an expression with these tokens can have the problem at all."""
    return ((has_decimal or not _MAKES_DECIMALS.isdisjoint(names_and_operators))
            and not names_and_operators.isdisjoint({*_JUMPS, "ceil"}))


@functools.cache
def _ctx(digits: int = _DIGITS):
    """A context of our own, so that SymPy's precision stays as it is."""
    from mpmath import mp

    ctx = mp.clone()
    ctx.dps = digits
    return ctx


class _Approx:
    """A number with no fraction, worked out twice. The one with fewer digits is
    there to show how many of them can be relied on: how far the two are apart
    says what rounding did on the way, at any size. No fixed distance can:
    sqrt(2)*10**-100 is above 0, and 10**-350 may be all that is left of
    sqrt(3)**2 - 3."""

    __slots__ = ("rough", "value")

    def __init__(self, value, rough):
        self.value, self.rough = value, rough

    def __neg__(self):
        return _Approx(-self.value, -self.rough)

    def __abs__(self):
        return -self if self.value < 0 else self

    def noise(self):
        apart = abs(self.value - _ctx().make_mpf(self.rough._mpf_))
        return max(apart, abs(self.value) * _ctx().mpf(2) ** -_ctx(_ROUGH_DIGITS).prec) * _NOISE_MARGIN


def _twice(function, *args) -> _Approx:
    """`function(ctx, *args)` with all the digits, and again with fewer."""
    value, rough = (
        function(ctx, *(getattr(a, side) if isinstance(a, _Approx)
                        else ctx.mpf(a.numerator) / a.denominator if isinstance(a, Fraction) else a
                        for a in args))
        for ctx, side in ((_ctx(), "value"), (_ctx(_ROUGH_DIGITS), "rough")))
    return _Approx(value, rough)


def _bounded(value):
    """`value` in the form it is carried in: a Fraction, an `_Approx`, or `_LOST`.
    One that is a whole number as far as its digits can tell is that number:
    sqrt(3.0)**2 is 3."""
    if isinstance(value, int):
        value = Fraction(value)
    if isinstance(value, Fraction):
        if max(value.numerator.bit_length(), value.denominator.bit_length()) <= _MAX_BITS:
            return value
        value = _twice(lambda ctx, a: a, value)
    if value is None:
        return None
    for ctx, side in ((_ctx(), value.value), (_ctx(_ROUGH_DIGITS), value.rough)):
        if not isinstance(side, ctx.mpf) or not ctx.isfinite(side):
            return None
    if value.value and _ctx().mag(value.value) > _MAX_MAGNITUDE_BITS:
        return _LOST
    nearest = _ctx().nint(value.value)
    return Fraction(int(nearest)) if abs(value.value - nearest) <= value.noise() else value


def _real(value):
    """An mpf with all the digits there are, to compare with."""
    if isinstance(value, _Approx):
        return value.value
    return _ctx().mpf(value.numerator) / value.denominator if isinstance(value, Fraction) else value


def _floor(value) -> int:
    return math.floor(value) if isinstance(value, Fraction) else int(_ctx().floor(value.value))


def _divide(a, b):
    if b == 0:
        return None
    if isinstance(a, Fraction) and isinstance(b, Fraction):
        return _bounded(a / b)
    return _bounded(_twice(lambda _, x, y: x / y, a, b))


def _power(a, b):
    if isinstance(a, Fraction) and isinstance(b, Fraction) and b.denominator == 1:
        if a == 0 and b < 0:
            return None
        bits = max(a.numerator.bit_length(), a.denominator.bit_length())
        if bits * abs(b) <= _MAX_BITS:
            return _bounded(a ** int(b))
    return _bounded(_twice(lambda _, x, y: x**y, a, b))


def _plain(op):
    def apply(a, b):
        if isinstance(a, Fraction) and isinstance(b, Fraction):
            return _bounded(op(a, b))
        return _bounded(_twice(lambda _, x, y: op(x, y), a, b))
    return apply


_OPERATORS = {ast.Add: _plain(operator.add), ast.Sub: _plain(operator.sub),
              ast.Mult: _plain(operator.mul), ast.Div: _divide, ast.Pow: _power}


def _remainder(a, b):
    quotient = _divide(a, b)
    if quotient is None or quotient is _LOST:
        return quotient
    if isinstance(a, Fraction) and isinstance(b, Fraction):
        return _bounded(a % b)
    taken = _OPERATORS[ast.Mult](b, Fraction(_floor(quotient)))
    return _OPERATORS[ast.Sub](a, taken)


def _whole_quotient(a, b):
    quotient = _divide(a, b)
    return quotient if quotient is None or quotient is _LOST else _bounded(_floor(quotient))


def _gcd(a, b):
    if not (isinstance(a, Fraction) and isinstance(b, Fraction)):
        return None
    return _bounded(Fraction(math.gcd(a.numerator, b.numerator), math.lcm(a.denominator, b.denominator)))


def _lcm(a, b):
    if not (isinstance(a, Fraction) and isinstance(b, Fraction)):
        return None
    return _bounded(Fraction(math.lcm(a.numerator, b.numerator), math.gcd(a.denominator, b.denominator)))


def _on_whole_numbers(function):
    def apply(*args):
        if not all(isinstance(a, Fraction) and a.denominator == 1 for a in args):
            return None
        return _bounded(function(*map(int, args)))
    return apply


def _factorial(n):
    # The size limits allow a factorial up to 1463.
    return math.factorial(n) if 0 <= n <= 1463 else None


def _through(name):
    return lambda *args: _bounded(_twice(lambda ctx, *a: getattr(ctx, name)(*a), *args))


#: Functions whose exact value this module can work out.
_KNOWN = {
    "%": _remainder, "Mod": _remainder, "//": _whole_quotient,
    "floor": lambda a: _bounded(_floor(a)),
    "ceiling": lambda a: _bounded(-_floor(-a)),
    "frac": lambda a: _OPERATORS[ast.Sub](a, Fraction(_floor(a))),
    "Integer": lambda a: _bounded(_floor(a) if _real(a) >= 0 else -_floor(-a)),
    "gcd": _gcd, "lcm": _lcm,
    "factorial": _on_whole_numbers(_factorial),
    "gamma": _on_whole_numbers(lambda n: _factorial(n - 1)),
    "sign": lambda a: Fraction((_real(a) > 0) - (_real(a) < 0)), "re": lambda a: a,
    "root": lambda a, n: _power(a, _divide(Fraction(1), n)),
    "Abs": abs, "Min": lambda *a: min(a, key=_real), "Max": lambda *a: max(a, key=_real),
    # The digits asked for do not change which number was meant.
    "N": lambda a, digits=None: a, "Float": lambda a, digits=None: a,
    "ln": _through("log"),
    **{name: _through(name) for name in (
        "sqrt", "cbrt", "exp", "log", "sin", "cos", "tan", "asin", "acos", "atan",
        "sinh", "cosh", "tanh", "asinh", "acosh", "atanh")},
}


def _apply(function, args: list):
    if any(a is None for a in args):
        return None
    if any(a is _LOST for a in args):
        # Something over a number too large to write down is no longer large.
        small = args[0] is not _LOST and function in (_divide, _power, _remainder, _whole_quotient)
        return None if small else _LOST
    try:
        return function(*args)
    except (ArithmeticError, TypeError, ValueError):
        return None


def _literal(text: str):
    """The number that was typed. An exponent can make a short text enormous."""
    text = text.replace("_", "").lower()
    exponent = text.partition("e")[2]
    if exponent and abs(int(exponent)) > _MAX_BITS // 4:
        return _bounded(_twice(lambda ctx: ctx.mpf(text)))
    return _bounded(Fraction(text))


def _number(value) -> Fraction | None:
    """What SymPy computed, as the exact number that it holds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value) if math.isfinite(value) else None
    if getattr(value, "is_Rational", False):
        return Fraction(int(value.p), int(value.q))
    if getattr(value, "is_Float", False) and value.is_finite:
        sign, mantissa, exponent, _ = value._mpf_
        if abs(exponent) > _MAX_BITS:
            return None
        return (-1) ** sign * int(mantissa) * Fraction(2) ** int(exponent)
    return None


def _worked_out(value) -> Fraction | None:
    """The same for a number that SymPy left as a formula, `1.0e+20 - 3*pi`."""
    number = _number(value)
    if number is None and getattr(value, "is_number", False):
        number = _number(value.evalf(30))
    return number


def _size_bits(value) -> int | None:
    """About log2 of a SymPy number, without writing it out."""
    if getattr(value, "is_Float", False) and value.is_finite:
        _, _, exponent, bits = value._mpf_
        return int(exponent + bits)
    if getattr(value, "is_Rational", False):
        return int(value.p).bit_length() - int(value.q).bit_length()
    return None


def _difference(got: Fraction, value):
    return abs(got - value) if isinstance(value, Fraction) else abs(_real(got) - _real(value))


def _sentence(found: list[str], *, sure: bool) -> str:
    one = len(found) == 1
    return (f"{', '.join(found)} {'needs' if one else 'need'} exact numbers, and a decimal is "
            f"rounded (10.0 keeps about 15 digits), so {'its result' if one else 'their results'} "
            f"{('is NOT' if one else 'are NOT') if sure else 'may NOT be'} exact; write whole "
            "numbers without a decimal point (10, not 10.0) and fractions as 3/10, not 0.3")


class Watch:
    """One evaluation: `transform` it, evaluate with `names`, ask for `note`."""

    def __init__(self, local_dict: dict | None):
        self._local = local_dict or {}
        self._tree = None
        self._seen: list = []  # per wrapped call: its arguments and its result
        self._wrong: list[str] = []
        self._unsure: list[str] = []
        self.names = {"_watch": self._watch, "_mod": operator.mod, "_floordiv": whole_numbers.quotient_of}

    def _watch(self, _index, _name, _function, /, *args, **kwargs):
        result = _function(*args, **kwargs)
        self._seen[_index] = (args, result)
        return result

    # ── before the evaluation ──────────────────────────────────────────────

    def transform(self, tree):
        """`f(x)` becomes `_watch(0, 'f', f, x)`, and `a % b` the same."""
        try:
            self._tree = _Wrap(self._seen, self._local).visit(tree)
        except RecursionError:
            return tree  # what is wrapped already works, and `note` is unsure
        return self._tree

    # ── after it ───────────────────────────────────────────────────────────

    def note(self) -> str | None:
        """What to tell the caller. Never raises: the value is there already,
        and a check that failed is no reason to withhold it."""
        try:
            if self._tree is None:
                raise RecursionError
            self._walk(self._tree)
        except Exception:
            return _sentence(["an operation here"], sure=False)
        wrong, unsure = list(dict.fromkeys(self._wrong)), list(dict.fromkeys(self._unsure))
        if not wrong:
            return _sentence(unsure, sure=False) if unsure else None
        rest = ", ".join(f"another {name}" if name in wrong else name for name in unsure)
        return _sentence(wrong, sure=True) + (f"; could not be checked: {rest}" if rest else "")

    def _walk(self, node) -> tuple:
        """`(exact value, whether a decimal went into it)`, checking every
        operation on the way."""
        if isinstance(node, ast.BinOp):
            (a, a_decimal), (b, b_decimal) = self._walk(node.left), self._walk(node.right)
            function = _OPERATORS.get(type(node.op))
            return _apply(function, [a, b]) if function else None, a_decimal or b_decimal
        if isinstance(node, ast.UnaryOp):
            value, decimal = self._walk(node.operand)
            if isinstance(node.op, ast.USub) and value is not None and value is not _LOST:
                value = -value
            return (value if isinstance(node.op, (ast.USub, ast.UAdd)) else None), decimal
        if isinstance(node, ast.Name):
            return self._name(node.id)
        if isinstance(node, ast.Call):
            return self._call(node)
        decimals = [self._walk(child)[1] for child in ast.iter_child_nodes(node)]
        return None, any(decimals)

    def _name(self, name: str) -> tuple:
        if name in self._local:
            value = self._local[name]
            if isinstance(value, float):
                return (_bounded(Fraction(repr(value))) if math.isfinite(value) else None), True
            number = _number(value)
            return (None if number is None else _bounded(number)), has_decimal(value)
        if name in ("pi", "E"):
            return _twice(lambda ctx: +getattr(ctx, name.lower())), False
        return None, False

    def _call(self, node: ast.Call) -> tuple:
        name = getattr(node.func, "id", None)
        if name != "_watch":  # a literal: Float('1.5'), Integer(7), Symbol('x')
            value = node.args[0].value
            if name == "Float":
                return _literal(value), True
            return (_bounded(value) if name == "Integer" else None), False
        index, name = node.args[0].value, node.args[1].value
        exact, decimals = [], []
        for argument in (*node.args[2:], *node.keywords):
            value, decimal = self._walk(argument)
            exact.append(value)
            decimals.append(decimal)
        exact, decimal = exact[1:], any(decimals)  # without the function itself
        args, result = self._seen[index]
        if name in _KNOWN and not node.keywords:
            value = _apply(_KNOWN[name], exact)
        elif decimal or has_decimal(result):
            value = None
        else:
            value = _number(result)
            value = None if value is None else _bounded(value)
        if name in _JUMPS and decimal:
            self._check(name, args, result, exact, value)
        return value, decimal or name in _MAKES_DECIMALS or has_decimal(result)

    def _check(self, name: str, args: tuple, result, exact: list, value) -> None:
        """Compare what SymPy made of `args` with the exact `value`."""
        if not isinstance(result, (int, float)) and not getattr(result, "is_number", False):
            return  # there are symbols in it, and the decimal still shows
        if _is_costly((*args, result)):
            self._unsure.append(_JUMPS[name])
            return
        if name in ("nextprime", "prevprime"):
            # The prime itself is not computed again. From another start it may
            # still be the same one.
            whole = _KNOWN["floor" if name == "nextprime" else "ceiling"]
            start, held = exact[0], _worked_out(args[0])
            if start is None or start is _LOST or held is None:
                sure = not self._too_large(name, args)
            else:
                sure = whole(start) == whole(held)
            if not sure:
                self._unsure.append(_JUMPS[name])
            return
        got = _worked_out(result)
        if got is not None and value is not None and value is not _LOST:
            off, allowed = _difference(got, value), 0
            if name in _REMAINDERS:
                modulus = Fraction(1) if name == "frac" else exact[1]
                scales = [value, modulus]
                if not all(isinstance(s, Fraction) for s in scales):
                    scales = [_real(s) for s in scales]
                allowed = max(abs(scales[0]), min(abs(scales[1]), 1)) / _TOLERANCE.denominator
            elif _number(result) is None:
                allowed = (abs(value) if isinstance(value, Fraction) else abs(_real(value))) / 10**20  # of 30 digits
            if not (isinstance(off, Fraction) and isinstance(allowed, (int, Fraction))):
                off, allowed = _real(off), _real(allowed)
            if off > allowed:
                self._wrong.append(_JUMPS[name])
            return
        if (name in ("gcd", "lcm") or exact[0] is _LOST or value is _LOST
                or self._too_large(name, args) or self._near_whole(name, args)):
            self._unsure.append(_JUMPS[name])

    @staticmethod
    def _near_whole(name: str, args: tuple) -> bool:
        """With no exact value: is the decimal, or for `%` and `//` the quotient,
        so near a whole number that rounding may have moved it across?"""
        from sympy import Float

        kept = [f._prec for a in args if hasattr(a, "atoms") for f in a.atoms(Float)]
        numbers = [_worked_out(a) for a in args]
        if not kept or None in numbers:
            return False
        value = numbers[0]
        if name in ("%", "//", "Mod"):
            value /= numbers[1]
        return abs(value - round(value)) <= _NEAR * abs(value) / 2 ** min(kept)

    @staticmethod
    def _too_large(name: str, args: tuple) -> bool:
        """With no exact value: is the decimal so large that its last digit is
        above what the operation needs?"""
        kept = [a._prec for a in args if getattr(a, "is_Float", False)]
        sizes = [_size_bits(a) for a in args]
        if not kept or None in sizes:
            return False
        if name in ("%", "//", "Mod"):
            size = sizes[0] - sizes[1]
        else:
            size = max(sizes)
        return size > min(kept) - (_TOLERANCE_BITS if name in _REMAINDERS else 0)


def has_decimal(value) -> bool:
    if isinstance(value, float):
        return True
    from sympy import Basic, Float

    return isinstance(value, Basic) and value.has(Float)


def _is_costly(values: tuple) -> bool:
    """Whether a number here is an integral, a sum or a product that SymPy left
    as it is. Its digits are a computation of their own, which the check would
    do again, out of the time that the answer has."""
    from sympy import Basic
    from sympy.concrete.expr_with_limits import ExprWithLimits

    return any(isinstance(v, Basic) and v.has(ExprWithLimits) for v in values)


class _Wrap(ast.NodeTransformer):
    def __init__(self, seen: list, local: dict):
        self._seen, self._local = seen, local

    def _wrapped(self, name, function, args: list, keywords: list) -> ast.Call:
        self._seen.append(((), None))
        return ast.Call(ast.Name("_watch", ast.Load()),
                        [ast.Constant(len(self._seen) - 1), ast.Constant(name), function, *args],
                        keywords)

    def visit_BinOp(self, node):
        # Not generic_visit: that is one more frame for each level, and a sum
        # that the scan gets through has to get through here.
        node.left, node.right = self.visit(node.left), self.visit(node.right)
        if isinstance(node.op, ast.Mod):
            return self._wrapped("%", ast.Name("_mod", ast.Load()), [node.left, node.right], [])
        if isinstance(node.op, ast.FloorDiv):
            return self._wrapped("//", whole_numbers.quotient_call("_floordiv", node), [node.left, node.right], [])
        return node

    def visit_Call(self, node):
        name = getattr(node.func, "id", None)
        if len(node.args) == 1 and isinstance(node.args[0], ast.Constant):
            return node
        self.generic_visit(node)
        return self._wrapped("" if name in self._local else name or "", node.func, node.args, node.keywords)
