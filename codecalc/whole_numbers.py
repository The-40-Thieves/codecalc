"""`//`, `floor` and their kin for plain numbers, worked out exactly (THE-2231).

SymPy gets three things wrong here, all with `ok: true`:

* `Rational // Integer` cuts the left side down to a whole number first, so
  `(-1/2) // 2` was 0, not -1. Python tries `Integer.__rfloordiv__` before
  `Rational.__floordiv__`, because Integer is the subclass.
* `Integer // Rational` takes 1 off every negative quotient, also off one that
  is a whole number already.
* `frac(32/6)` is 0 when the division was left undone, as it is in the parse
  that `safe_expr.safe_parse` scans. `ceiling` of an undone product goes to
  SymPy's numeric search, which gives up or not depending on the hash seed.

So `//` is the floor of the quotient here, and the functions get their argument
as one number. Nothing in SymPy is changed, only what a parsed expression calls.
"""

from __future__ import annotations

import ast
import functools

#: What `floor_division` makes `a // b` call. The screen refuses a name that
#: starts with an underscore, so a caller cannot write it.
QUOTIENT = "_quotient"

#: Bits in a number that `_plain_value` will make: about 4,000 digits, which is
#: `safe_expr.MAX_NUMERIC_DIGITS`.
_MAX_BITS = 13_300

#: A computed decimal with this many bits left over has no rounding in it.
_SPARE_BITS = 8

_ROUNDING = ("floor", "ceiling", "frac", "Mod", "Integer")


def quotient(a, b):
    """`a // b`."""
    from sympy import Float, Integer, Number

    if (isinstance(a, int) and isinstance(b, int)) or isinstance(a, bool) or isinstance(b, bool):
        return a // b  # a truth value over a decimal is refused, as it always was
    left, right = (Integer(v) if isinstance(v, int) else Float(v) if isinstance(v, float) else v
                   for v in (a, b))
    if (isinstance(left, Number) and isinstance(right, Number)
            and left.is_finite and right.is_finite and right != 0):
        if left.is_Rational and right.is_Rational:
            return Integer((left.p * right.q) // (left.q * right.p))
        return _decimal_quotient(left, right)
    return a // b


def _decimal_quotient(left, right):
    """The floor where at least one side is a decimal. A decimal that was typed
    stands for its digits: 0.01 is 1/100, though it is held as a little more. One
    that was computed has only the digits that are left, and there SymPy's own
    division is right more often than the floor of what is held."""
    from sympy import Integer

    exact = [_typed(v) for v in (left, right)]
    if None in exact:
        return left // right
    quotient = exact[0] / exact[1]
    return Integer(quotient.p // quotient.q)


def _typed(value):
    """The fraction that a number stands for; None for a decimal that was
    computed, which its own digits do not give back."""
    from sympy import Float, Rational

    if value.is_Rational:
        return value
    _, _, exponent, bits = value._mpf_
    if abs(exponent) > _MAX_BITS:
        return None
    # The digits come first: 83.0e28 has bits to spare and is held as a little more.
    digits = str(value)
    if Float(digits, precision=value._prec) == value:
        return Rational(digits)
    if bits <= value._prec - _SPARE_BITS or 0 <= exponent <= value._prec - bits:
        return Rational(value)  # computed, and held exactly: 2.0**70
    return None


class _FloorDivision(ast.NodeTransformer):
    def visit_BinOp(self, node):
        # Not generic_visit, which is one more frame for each level of a sum.
        node.left, node.right = self.visit(node.left), self.visit(node.right)
        if isinstance(node.op, ast.FloorDiv):
            return ast.Call(ast.Name(QUOTIENT, ast.Load()), [node.left, node.right], [])
        return node


def floor_division(tree):
    """The parsed expression with `quotient` in place of every `//`."""
    return _FloorDivision().visit(tree)


def _plain_value(node):
    """The number that undone arithmetic stands for, or None if it is anything
    else, or larger than any answer may be."""
    from sympy import Add, Float, Integer, Mul, Pow, Rational

    if isinstance(node, (Rational, Float)):
        return node
    if not isinstance(node, (Add, Mul, Pow)):
        return None
    values = [_plain_value(arg) for arg in node.args]
    if any(v is None for v in values):
        return None
    if isinstance(node, Pow):
        base, exponent = values
        if not isinstance(exponent, Integer) or (base == 0 and exponent < 0):
            return None
        if isinstance(base, Rational) and _bits(base) * abs(int(exponent)) > _MAX_BITS:
            return None
        return base**exponent
    total = values[0]
    for value in values[1:]:
        total = total + value if isinstance(node, Add) else total * value
        if isinstance(total, Rational) and _bits(total) > _MAX_BITS:
            return None
    return total


def _bits(value) -> int:
    return max(int(value.p).bit_length(), int(value.q).bit_length())


class _Corrected:
    """A function with its arguments seen to first. In an error it reads as the
    function itself."""

    def __init__(self, function, arguments):
        functools.update_wrapper(self, function, updated=())
        self._function, self._arguments = function, arguments

    def __call__(self, *args):
        return self._function(*self._arguments(args))

    def __repr__(self):
        return repr(self._function)


def _settled(args) -> list:
    values = [_plain_value(arg) for arg in args]
    return [arg if value is None else value for arg, value in zip(args, values, strict=True)]


def _without_decimals(args):
    from sympy import Basic, Float

    if any(isinstance(a, float) or (isinstance(a, Basic) and a.has(Float)) for a in args):
        # SymPy would divide: 1/3.0.
        raise ValueError("mod_inverse() needs exact numbers: write them without a decimal "
                         "point (3, not 3.0)")
    return args


def corrected(names: dict, *, undone: bool = False) -> dict:
    """`names` for one evaluation, with the corrections in it. `undone` is for
    the parse that leaves arithmetic undone."""
    names[QUOTIENT] = quotient
    names["mod_inverse"] = _Corrected(names["mod_inverse"], _without_decimals)
    if undone:
        for name in _ROUNDING:
            names[name] = _Corrected(names[name], _settled)
    return names
