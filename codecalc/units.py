"""Unit conversion and physical constants.

SymPy's physics.units powers dimensional conversion (convert_to), with a
curated alias layer for common names (mph, km, GB, °C...) and a physical
constants table. Temperature (°C/°F/K) is handled explicitly since sympy
treats Celsius as an offset scale.
"""

from __future__ import annotations

import math
import re
from fractions import Fraction

from .optional import require

#: sympy is imported ON FIRST USE, not at module load.
#:
#: The README credited "lazy sympy/z3 imports" for a fast server start while
#: this module imported sympy at the top — and server.py imports units, so every
#: start paid for it. Measured: `import codecalc.server` took 1.9s, of which
#: units was 437ms and sympy 318ms of that. z3 really was lazy; sympy was not.
#:
#: _UNITS below is plain strings, and the tables are what most callers touch, so
#: the import is genuinely deferrable rather than merely moved.
_SYMPY = None
_U = None


def _sympy():
    """(sympy, sympy.physics.units), imported once and cached."""
    global _SYMPY, _U
    if _SYMPY is None:
        _s = require("sympy")
        from sympy.physics import units as _u

        _SYMPY, _U = _s, _u
    return _SYMPY, _U

#: alias -> (sympy unit expression as string, is_temperature)
#:
#: Aliases are written with their real capitals, because case is part of a unit
#: symbol: mW and MW are nine orders of magnitude apart, Mb and MB a factor of
#: eight. _resolve() matches them exactly first.
_UNITS: dict[str, tuple[str, bool]] = {
    # length
    "m": ("meter", False), "meter": ("meter", False), "meters": ("meter", False),
    "km": ("kilometer", False), "kilometer": ("kilometer", False),
    "cm": ("centimeter", False), "centimeter": ("centimeter", False),
    "mm": ("millimeter", False), "millimeter": ("millimeter", False),
    "um": ("micrometer", False), "micron": ("micrometer", False),
    "nm": ("nanometer", False), "nanometer": ("nanometer", False),
    "mi": ("mile", False), "mile": ("mile", False), "miles": ("mile", False),
    "yd": ("yard", False), "yard": ("yard", False),
    "ft": ("foot", False), "foot": ("foot", False), "feet": ("foot", False),
    "in": ("inch", False), "inch": ("inch", False),
    "au": ("astronomical_unit", False), "ly": ("lightyear", False),
    "lightyear": ("lightyear", False), "parsec": ("parsec_iau", False),
    # mass
    "g": ("gram", False), "gram": ("gram", False), "grams": ("gram", False),
    "kg": ("kilogram", False), "kilogram": ("kilogram", False),
    "mg": ("milligram", False), "milligram": ("milligram", False),
    "ug": ("microgram", False), "microgram": ("microgram", False),
    "lb": ("pound", False), "pound": ("pound", False), "lbs": ("pound", False),
    "oz": ("ounce", False), "ounce": ("ounce", False),
    "ton": ("metric_ton", False), "metric_ton": ("metric_ton", False),
    # time
    "s": ("second", False), "sec": ("second", False), "second": ("second", False),
    "seconds": ("second", False),
    "ms": ("millisecond", False), "millisecond": ("millisecond", False),
    "min": ("minute", False), "minute": ("minute", False),
    "h": ("hour", False), "hr": ("hour", False), "hour": ("hour", False),
    "hours": ("hour", False),
    "day": ("day", False), "days": ("day", False),
    "week": ("week", False), "year": ("year", False), "yr": ("year", False),
    # speed
    "m/s": ("meter/second", False), "km/h": ("kilometer/hour", False),
    "kph": ("kilometer/hour", False), "mph": ("mile/hour", False),
    "fps": ("foot/second", False), "knot": ("knot", False),
    "mach": ("mach", False), "c": ("speed_of_light", False),
    # energy / power
    "J": ("joule", False), "joule": ("joule", False),
    "kJ": ("kilojoule", False), "kilojoule": ("kilojoule", False),
    "cal": ("calorie", False), "calorie": ("calorie", False),
    "kcal": ("kilocalorie", False), "kilocalorie": ("kilocalorie", False),
    "kWh": ("kilowatt_hour", False), "kwh_": ("kilowatt_hour", False),
    "Wh": ("watt_hour", False), "eV": ("eV", False), "electronvolt": ("eV", False),
    "W": ("watt", False), "watt": ("watt", False),
    "mW": ("milliwatt", False), "milliwatt": ("milliwatt", False),
    "kW": ("kilowatt", False), "kilowatt": ("kilowatt", False),
    "MW": ("megawatt", False), "megawatt": ("megawatt", False),
    "hp": ("horsepower", False), "horsepower": ("horsepower", False),
    # force / pressure
    "N": ("newton", False), "newton": ("newton", False),
    "Pa": ("pascal", False), "pascal": ("pascal", False),
    "mPa": ("millipascal", False), "millipascal": ("millipascal", False),
    "kPa": ("kilopascal", False), "kilopascal": ("kilopascal", False),
    "MPa": ("megapascal", False), "megapascal": ("megapascal", False),
    "bar": ("bar", False), "atm": ("atm", False), "torr": ("torr", False),
    "psi": ("pound_force/inch**2", False),
    # temperature
    "K": ("kelvin", True), "kelvin": ("kelvin", True),
    "celsius": ("celsius", True), "degC": ("celsius", True),
    "°C": ("celsius", True), "f": ("fahrenheit", True),
    "F": ("fahrenheit", True),
    "fahrenheit": ("fahrenheit", True), "degF": ("fahrenheit", True),
    "°F": ("fahrenheit", True),
    # volume
    "L": ("liter", False), "l": ("liter", False),
    "liter": ("liter", False), "liters": ("liter", False),
    "mL": ("milliliter", False), "ml": ("milliliter", False), "milliliter": ("milliliter", False),
    "gal": ("gallon", False), "gallon": ("gallon", False),
    "quart": ("quart", False), "pint": ("pint", False),
    "cup": ("cup", False), "floz": ("fluid_ounce", False),
    # area
    "ha": ("hectare", False), "hectare": ("hectare", False),
    "acre": ("acre", False), "sqft": ("foot**2", False),
    "m2": ("meter**2", False), "km2": ("kilometer**2", False),
    # data: B is a byte, a lowercase b after a prefix is a bit
    "B": ("byte", False), "byte": ("byte", False), "bytes": ("byte", False),
    "kB": ("kilobyte", False), "KB": ("kilobyte", False),
    "MB": ("megabyte", False), "GB": ("gigabyte", False),
    "TB": ("terabyte", False), "KiB": ("kibibyte", False),
    "MiB": ("mebibyte", False), "GiB": ("gibibyte", False),
    "bit": ("bit", False), "bits": ("bit", False),
    "kbit": ("kilobit", False), "Kb": ("kilobit", False),
    "Mbit": ("megabit", False), "Mb": ("megabit", False),
    "Gbit": ("gigabit", False), "Gb": ("gigabit", False),
    "Tbit": ("terabit", False), "Tb": ("terabit", False),
    "Kib": ("kibibit", False), "Mib": ("mebibit", False),
    "Gib": ("gibibit", False),
    # the words a refusal gives for the symbols above
    "kilobyte": ("kilobyte", False), "kilobytes": ("kilobyte", False),
    "megabyte": ("megabyte", False), "megabytes": ("megabyte", False),
    "gigabyte": ("gigabyte", False), "gigabytes": ("gigabyte", False),
    "terabyte": ("terabyte", False), "terabytes": ("terabyte", False),
    "kibibyte": ("kibibyte", False), "mebibyte": ("mebibyte", False),
    "gibibyte": ("gibibyte", False),
    "kilobit": ("kilobit", False), "megabit": ("megabit", False),
    "gigabit": ("gigabit", False), "terabit": ("terabit", False),
    "kibibit": ("kibibit", False), "mebibit": ("mebibit", False),
    "gibibit": ("gibibit", False),
    # frequency
    "Hz": ("hertz", False), "hertz": ("hertz", False),
    "mHz": ("millihertz", False), "millihertz": ("millihertz", False),
    "kHz": ("kilohertz", False), "MHz": ("megahertz", False),
    "GHz": ("gigahertz", False),
    "kilohertz": ("kilohertz", False), "megahertz": ("megahertz", False),
    "gigahertz": ("gigahertz", False),
}

#: Spellings that are no alias here but do mean something, so folding their case
#: onto an alias would answer a different question: spelling -> (what it could
#: mean, the aliases to offer).
_OTHER_MEANINGS: dict[str, tuple[str, tuple[str, ...]]] = {
    "b": ("b is the symbol for a bit, B for a byte", ("bit", "B")),
    "C": ("C could be Celsius, the speed of light or the coulomb", ("°C", "c")),
    "M": ("M is molar, or the prefix mega", ("m",)),
    "G": ("G is the gauss or the prefix giga", ("g",)),
    "kG": ("kG is the kilogauss", ("kg",)),
    "mG": ("mG is the milligauss", ("mg",)),
    "S": ("S is the siemens", ("s",)),
    "mS": ("mS is the millisiemens", ("ms",)),
    "H": ("H is the henry", ("h",)),
    "Cal": ("a food Calorie is 1000 calories", ("cal", "kcal")),
    "CAL": ("a food Calorie is 1000 calories", ("cal", "kcal")),
    "Nm": ("Nm is the newton metre", ("nm",)),
    "NM": ("NM is the nautical mile", ("nm",)),
    "nM": ("nM is nanomolar", ("nm",)),
    "uM": ("uM is micromolar", ("um",)),
    "mM": ("mM is millimolar", ("mm",)),
}


def _resolve(name: str) -> tuple[tuple[str, bool] | None, str | None]:
    """(unit, None) for `name`, or (None, why not).

    The exact alias wins. Otherwise case is ignored only if every alias that
    then matches names the same unit, and the spelling is not a symbol for
    something else.
    """
    if name in _UNITS:
        return _UNITS[name], None
    if name in _OTHER_MEANINGS:
        meaning, offer = _OTHER_MEANINGS[name]
        return None, (f"unknown unit '{name}': {meaning}. Did you mean "
                      f"{' or '.join(repr(k) for k in offer)}?")
    low = name.lower()
    matches = [k for k in _UNITS if k.lower() == low]
    if not matches:
        known = ", ".join(sorted(k for k in _UNITS if len(k) < 6))
        return None, f"unknown unit '{name}'. Known: {known}"
    offer = " or ".join(f"'{k}' ({_UNITS[k][0]})" for k in matches)
    if len({_UNITS[k] for k in matches}) > 1:
        return None, (f"unknown unit '{name}': it has more than one meaning. "
                      f"Write {offer}, with those capitals.")
    # "Mm", "Mg", "ML": a capital M is mega, so these are not milli-anything.
    if name[0] == "M" and len(name) <= 3 and _UNITS[matches[0]][0].startswith("milli"):
        return None, (f"unknown unit '{name}': a capital M means mega, and that unit "
                      f"is not supported. Did you mean {offer}?")
    return _UNITS[matches[0]], None


#: aliases for units sympy lacks — built as composites of sympy quantities
_COMPOSITES: dict[str, str] = {
    "horsepower": "745.6998715822702*watt",
    "mach": "340.3*meter/second",
    "knot": "0.5144444444444445*meter/second",
    "gallon": "3.785411784*liter",
    "quart": "0.946352946*liter",
    "pint": "0.473176473*liter",
    "cup": "0.2365882365*liter",
    "fluid_ounce": "0.0295735295625*liter",
    "calorie": "4.184*joule",
    "kilocalorie": "4184*joule",
    "kilowatt_hour": "3.6*megajoule",
    "watt_hour": "3600*joule",
    "rydberg": "10973731.568160/meter",
    "wien_displacement_constant": "2.897771955e-3*meter*kelvin",
    "pound_force": "4.4482216152605*newton",
    "acre": "4046.8564224*meter**2",
    "ounce": "0.028349523125*kilogram",
    "week": "7*day",
    # IAU 2015: 648000/pi au. The grammar has no pi, so the metres are written out.
    "parsec_iau": "3.085677581491367e16*meter",
    # sympy's own are 9 m short of the IAU au, and its torr is the mmHg.
    "astronomical_unit": "149597870700*meter",
    "torr": "101325*pascal/760",
    "kilobit": "kilo*bit",
    "megabit": "mega*bit",
    "gigabit": "giga*bit",
    "terabit": "tera*bit",
    "kibibit": "1024*bit",
    "mebibit": "1048576*bit",
    "gibibit": "1073741824*bit",
    "milliwatt": "milli*watt",
    "millipascal": "milli*pascal",
    "millihertz": "milli*hertz",
    "kilobyte": "kilo*byte",
    "megabyte": "mega*byte",
    "gigabyte": "giga*byte",
    "terabyte": "tera*byte",
    "metric_ton": "1000*kilogram",
    "kilopascal": "kilo*pascal",
    "megapascal": "mega*pascal",
    "kilojoule": "kilo*joule",
    "megajoule": "mega*joule",
    "kilowatt": "kilo*watt",
    "megawatt": "mega*watt",
    "kilohertz": "kilo*hertz",
    "megahertz": "mega*hertz",
    "gigahertz": "giga*hertz",
    "milligram": "milli*gram",
    "microgram": "micro*gram",
    "millisecond": "milli*second",
    "millimeter": "milli*meter",
    "centimeter": "centi*meter",
    "micrometer": "micro*meter",
    "nanometer": "nano*meter",
    "milliliter": "milli*liter",
}

#: physical constants: name -> (sympy expr, description, numeric target unit,
#:    fallback value when sympy cannot resolve the number)
_CONSTANTS: dict[str, tuple[str, str, str, float | None]] = {
    "speed_of_light": ("speed_of_light", "c = 299792458 m/s", "meter/second", None),
    "planck": ("planck", "h = 6.62607015e-34 J·s", "joule*second", None),
    "hbar": ("hbar", "ℏ = h/2π", "joule*second", 1.054571817e-34),
    "avogadro": ("avogadro_constant", "N_A = 6.02214076e23 /mol", "1/mole", None),
    "boltzmann": ("boltzmann_constant", "k_B = 1.380649e-23 J/K", "joule/kelvin", None),
    "elementary_charge": ("elementary_charge", "e = 1.602176634e-19 C", "coulomb", None),
    "electron_mass": ("electron_rest_mass", "m_e = 9.1093837015e-31 kg", "kilogram", None),
    "proton_mass": ("proton_mass", "m_p = 1.67262192369e-27 kg", "kilogram", 1.67262192369e-27),
    "neutron_mass": ("neutron_mass", "m_n = 1.67492749804e-27 kg", "kilogram", 1.67492749804e-27),
    "gravitational_constant": ("gravitational_constant", "G = 6.67430e-11 m³/(kg·s²)", "meter**3/(kilogram*second**2)", 6.67430e-11),
    "gravity": ("acceleration_due_to_gravity", "g = 9.80665 m/s² (standard)", "meter/second**2", None),
    "gas_constant": ("molar_gas_constant", "R = 8.314462618 J/(mol·K)", "joule/(mole*kelvin)", 8.314462618),
    "stefan_boltzmann": ("stefan_boltzmann_constant", "σ = 5.670374419e-8 W/(m²·K⁴)", "watt/(meter**2*kelvin**4)", 5.670374419e-8),
    "faraday": ("faraday_constant", "F = 96485.33212 C/mol", "coulomb/mole", None),
    "atomic_mass": ("atomic_mass_constant", "1 u = 1.66053906660e-27 kg", "kilogram", None),
    "rydberg": ("rydberg", "R∞ = 10973731.568160 /m", "1/meter", 10973731.568160),
    "bohr_radius": ("bohr_radius", "a₀ = 5.29177210903e-11 m", "meter", 5.29177210903e-11),
    "electron_volt": ("eV", "1 eV = 1.602176634e-19 J", "joule", None),
    "astronomical_unit": ("astronomical_unit", "1 au = 149597870700 m", "meter", None),
    "lightyear": ("lightyear", "1 ly = 9.4607304725808e15 m", "meter", None),
    "parsec": ("parsec", "1 pc ≈ 3.0857e16 m", "meter", 3.0856775814913673e16),
    "wien": ("wien_displacement_constant", "b = 2.897771955e-3 m·K", "meter*kelvin", 2.897771955e-3),
}

def _exact(value: float) -> Fraction:
    """The decimal the caller wrote (the float's shortest repr), as an exact
    rational. Never the binary float's full expansion."""
    return Fraction(str(value))


#: temperature conversions (sympy treats Celsius as an offset — handle manually).
#: Exact Fractions throughout; the caller converts to float once, at the end.
def _temp_convert(value: Fraction, src: str, dst: str) -> Fraction:
    if src == dst:
        return value
    k = Fraction("273.15")
    if src == "kelvin" and dst == "celsius":
        return value - k
    if src == "celsius" and dst == "kelvin":
        return value + k
    if src == "kelvin" and dst == "fahrenheit":
        return (value - k) * Fraction(9, 5) + 32
    if src == "fahrenheit" and dst == "kelvin":
        return (value - 32) * Fraction(5, 9) + k
    if src == "celsius" and dst == "fahrenheit":
        return value * Fraction(9, 5) + 32
    if src == "fahrenheit" and dst == "celsius":
        return (value - 32) * Fraction(5, 9)
    raise ValueError("incompatible temperature scales")


def _to_float(ratio) -> float:
    """Correctly rounded float of a sympy ratio. An exact rational is converted
    from its fraction; an irrational factor (a unit defined with pi) is first
    evaluated to 30 digits, so no 10-digit cap applies anywhere."""
    if ratio.is_Rational:
        return float(Fraction(int(ratio.p), int(ratio.q)))
    return float(ratio.evalf(30))


def convert(value: float, from_unit: str, to_unit: str) -> dict:
    """Convert `value` from one unit to another (dimensional analysis)."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"value must be numeric, got {value!r}"}
    if not math.isfinite(value):
        return {"ok": False, "error": f"value must be finite, got {value!r}"}

    fsrc, why_from = _resolve(from_unit.strip().replace(" ", ""))
    tsrc, why_to = _resolve(to_unit.strip().replace(" ", ""))
    if fsrc is None or tsrc is None:
        return {"ok": False, "error": why_from or why_to}

    # temperature special case
    if fsrc[1] or tsrc[1]:
        if not (fsrc[1] and tsrc[1]):
            return {"ok": False, "error": "cannot mix temperature and non-temperature units"}
        try:
            result = _temp_convert(_exact(value), fsrc[0], tsrc[0])
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "value": float(result), "unit": to_unit.strip(),
                "from": f"{value} {from_unit.strip()}"}

    # sympy dimensional conversion, exact until the final float()
    try:
        s, u = _sympy()
        exact = _exact(value)
        from_expr = s.Rational(exact.numerator, exact.denominator) * _parse_unit(fsrc[0])
        to_expr = _parse_unit(tsrc[0])
        ratio = s.simplify(u.convert_to(from_expr, to_expr) / to_expr)
        numeric = _to_float(ratio)
    except Exception as exc:
        return {"ok": False, "error": f"conversion failed: {exc}"}
    return {"ok": True, "value": numeric, "unit": to_unit.strip(),
            "from": f"{value} {from_unit.strip()}"}


# ── safe unit-expression parser (no eval; grammar: number|name with * / **) ─

def _is_number(tok: str) -> bool:
    """Does this token parse as a number?

    Was `tok.replace(".", "", 1).isdigit()`, which rejects the scientific
    notation the tokenizer explicitly matches — `1e3*meter` tokenised to
    ['1e3','*','meter'] and then failed with "unknown unit name '1e3'".
    """
    try:
        float(tok)
    except (TypeError, ValueError):
        return False
    return True


def _is_unit(obj) -> bool:
    """Is this a sympy quantity/expression usable as a unit?"""
    if obj is None or isinstance(obj, type) or callable(obj):
        return False
    sympy, u = _sympy()
    return isinstance(obj, (u.Quantity, sympy.Expr))


_TOKEN_RE = re.compile(r"\s*(\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|[A-Za-z_]\w*|\*\*|[/\*])")


def _parse_unit(expr: str):
    """Parse a unit expression string into a sympy quantity. Restricted
    grammar only: numbers, names, `*`, `/`, `**`. Names resolve against the
    sympy units module or the composites table — never user code."""
    # Bound in the ENCLOSING scope so the nested `atom` closure sees it; ruff's
    # F821 caught the first attempt, which bound it only in the outer body.
    s, u = _sympy()
    toks, pos = _TOKEN_RE.findall(expr), 0

    def peek() -> str | None:
        return toks[pos] if pos < len(toks) else None

    def atom():
        nonlocal pos
        t = peek()
        if t is None:
            raise ValueError("unexpected end of unit expression")
        if t == "**":
            raise ValueError("unexpected '**'")
        if _is_number(t):
            pos += 1
            # Exact, like the caller's value: with floats here, 1 kWh -> kWh
            # came out as 0.9999999999999999.
            exact = Fraction(t)
            return s.Rational(exact.numerator, exact.denominator)
        if t in _COMPOSITES:
            pos += 1
            return _parse_unit(_COMPOSITES[t])
        # `hasattr(u, t)` accepted ANY attribute of sympy.physics.units, so
        # `convert_to` resolved to a function and `Quantity` to a class. Neither
        # is exploitable — nothing is called, and the arithmetic then raises —
        # but the docstring says names resolve to units, so check that they do.
        cand = getattr(u, t, None)
        if _is_unit(cand):
            pos += 1
            return cand
        if cand is not None:
            raise ValueError(f"'{t}' is not a unit (it is a "
                             f"{type(cand).__name__} in sympy.physics.units)")
        raise ValueError(f"unknown unit name '{t}'")

    def power():
        nonlocal pos
        base = atom()
        if peek() == "**":
            pos += 1
            exp_t = peek()
            if exp_t is None or not _is_number(exp_t):
                raise ValueError("bad exponent")
            pos += 1
            exact = Fraction(exp_t)
            return base ** s.Rational(exact.numerator, exact.denominator)
        return base

    def product():
        nonlocal pos
        val = power()
        while peek() in ("*", "/"):
            op = toks[pos]
            pos += 1
            rhs = power()
            val = val * rhs if op == "*" else val / rhs
        return val

    result = product()
    if pos != len(toks):
        raise ValueError(f"trailing tokens in unit expression: {toks[pos:]}")
    return result


#: Symbols whose meaning depends on CASE, matched before folding. G and g are
#: different constants — 6.674e-11 m^3/kg/s^2 versus 9.81 m/s^2 — and the README
#: lists both, so folding case first would have silently answered one for the
#: other. Same for K (kelvin-ish) vs k_B if that is ever added.
_CASE_SENSITIVE_ALIASES: dict[str, str] = {
    "G": "gravitational_constant",
    "g": "gravity",
}

#: Standard symbols -> the full key they name. The README advertises
#: `physical_constants` as taking "c, h, N_A, k_B, G, g, m_e, R" and NOT ONE of
#: those resolved: the table is keyed on full names like `speed_of_light`, so
#: every symbol in the documentation returned "unknown constant".
_CONSTANT_ALIASES: dict[str, str] = {
    "c": "speed_of_light", "h": "planck", "hbar": "hbar",
    "n_a": "avogadro", "na": "avogadro", "l": "avogadro",
    "k_b": "boltzmann", "kb": "boltzmann", "k": "boltzmann",
    "grav": "gravitational_constant",
    "m_e": "electron_mass", "me": "electron_mass",
    "m_p": "proton_mass", "mp": "proton_mass",
    "m_n": "neutron_mass", "mn": "neutron_mass",
    "r": "gas_constant",
    "e": "elementary_charge", "q_e": "elementary_charge",
    "ev": "electron_volt", "f": "faraday",
    "sigma": "stefan_boltzmann", "a_0": "bohr_radius", "a0": "bohr_radius",
    "au": "astronomical_unit", "ly": "lightyear", "pc": "parsec",
}


def constants(name: str | None = None) -> dict:
    """Look up physical constants by name (or list all)."""
    if not name:
        return {"ok": True, "constants": [
            {"name": k, "value": v[1]} for k, v in sorted(_CONSTANTS.items())]}
    raw = name.strip()
    # Case-sensitive first: G and g name different constants.
    key = _CASE_SENSITIVE_ALIASES.get(raw)
    if key is None:
        key = _CONSTANT_ALIASES.get(raw.lower(), raw.lower())
    entry = _CONSTANTS.get(key)
    if entry is None:
        close = [k for k in _CONSTANTS if key in k]
        return {"ok": False, "error": f"unknown constant '{name}'",
                "suggestions": close[:5]}
    sym, desc, target, fallback = entry
    # AUDIT.md says "sympy values where resolvable, with explicit hardcoded
    # fallbacks where sympy lacks conversion factors". The code did the
    # opposite: the fallback won whenever one existed, so sympy was consulted
    # only for constants that had none. Try sympy first, and say which was used.
    try:
        expr = _parse_unit(sym)
        tgt = _parse_unit(target)
        _, u = _sympy()
        val = float(u.convert_to(expr, tgt).evalf(12) / tgt.evalf(12))
        # A name defined in this file is this file's number, not sympy's.
        source = ("sympy" if sym not in _COMPOSITES else
                  "hardcoded (IAU)" if sym == "astronomical_unit" else "hardcoded (CODATA)")
    except Exception:
        val, source = None, None
    if val is None:
        val, source = fallback, "hardcoded (CODATA)" if fallback is not None else None
    out = {"ok": True, "name": key, "description": desc,
           "value": val, "symbol": sym, "source": source}
    if key != raw.lower():
        out["resolved_from"] = raw
    return out


def list_units() -> dict:
    """List every supported unit alias grouped by dimension."""
    return {"ok": True,
            "count": len(_UNITS),
            "units": sorted({k: v[0] for k, v in _UNITS.items()}.keys())}
