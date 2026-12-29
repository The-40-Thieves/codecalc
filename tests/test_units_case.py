"""convert_units reads capitals (THE-2131).

`convert()` lowercased both names before the lookup, so 1 mW came back as
1,000,000 W, 1 Mb as 1 MB, and MHz was mHz. Separately, five listed units
(acre, ounce, oz, parsec, week) named quantities sympy does not have, so they
were advertised by list_units and converted to nothing.

The factors below are written from the unit definitions, not read back from
units.py or sympy, so a wrong factor there fails here.
"""

from __future__ import annotations

import asyncio
import math
import pathlib
import re
import sys
from types import SimpleNamespace

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from codecalc import server

FAILS = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL':4} {name} {detail}")
    if not cond:
        FAILS.append(name)


def close(got, want):
    return isinstance(got, float) and math.isclose(got, want, rel_tol=1e-12, abs_tol=0)


# ── the reported cases ──────────────────────────────────────────────────────
for src, dst, want in [
    ("mW", "W", 1e-3), ("MW", "W", 1e6),
    ("mPa", "Pa", 1e-3), ("MPa", "Pa", 1e6),
    ("mHz", "Hz", 1e-3), ("MHz", "Hz", 1e6),
    ("Mb", "bit", 1e6), ("MB", "B", 1e6), ("Mb", "MB", 0.125), ("MB", "Mb", 8.0),
    ("MHz", "mHz", 1e9),
]:
    r = server.convert_units(1, src, dst)
    check(f"1 {src} = {want} {dst}", r.get("ok") is True and close(r.get("value"), want), f"-> {r}")

# ── every listed unit, to the base unit of its dimension and back ───────────
# dimension base -> {unit: how many base units one of it is}
LB, FT, GAL = 0.45359237, 0.3048, 3.785411784
FACTORS = {
    "m": {
        "m": 1, "meter": 1, "meters": 1, "km": 1e3, "kilometer": 1e3,
        "cm": 1e-2, "centimeter": 1e-2, "mm": 1e-3, "millimeter": 1e-3,
        "um": 1e-6, "micron": 1e-6, "nm": 1e-9, "nanometer": 1e-9,
        "mi": 5280 * FT, "mile": 5280 * FT, "miles": 5280 * FT,
        "yd": 3 * FT, "yard": 3 * FT, "ft": FT, "foot": FT, "feet": FT,
        "in": FT / 12, "inch": FT / 12, "au": 149597870700,
        "ly": 299792458 * 365.25 * 86400, "lightyear": 299792458 * 365.25 * 86400,
        "parsec": 648000 / math.pi * 149597870700,
    },
    "kg": {
        "g": 1e-3, "gram": 1e-3, "grams": 1e-3, "kg": 1, "kilogram": 1,
        "mg": 1e-6, "milligram": 1e-6, "ug": 1e-9, "microgram": 1e-9,
        "lb": LB, "pound": LB, "lbs": LB, "oz": LB / 16, "ounce": LB / 16,
        "ton": 1e3, "metric_ton": 1e3,
    },
    "s": {
        "s": 1, "sec": 1, "second": 1, "seconds": 1, "ms": 1e-3, "millisecond": 1e-3,
        "min": 60, "minute": 60, "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600,
        "day": 86400, "days": 86400, "week": 7 * 86400,
        # the tropical year, which is what sympy's `year` is
        "year": 365.24219 * 86400, "yr": 365.24219 * 86400,
    },
    "m/s": {
        "m/s": 1, "km/h": 1 / 3.6, "kph": 1 / 3.6, "mph": 5280 * FT / 3600,
        "fps": FT, "knot": 1852 / 3600, "mach": 340.3, "c": 299792458,
    },
    "J": {
        "J": 1, "joule": 1, "kJ": 1e3, "kilojoule": 1e3, "cal": 4.184,
        "calorie": 4.184, "kcal": 4184, "kilocalorie": 4184, "kWh": 3.6e6,
        "kwh_": 3.6e6, "Wh": 3600, "eV": 1.602176634e-19,
        "electronvolt": 1.602176634e-19,
    },
    "W": {
        "W": 1, "watt": 1, "mW": 1e-3, "milliwatt": 1e-3, "kW": 1e3,
        "kilowatt": 1e3, "MW": 1e6, "megawatt": 1e6,
        "hp": 550 * FT * LB * 9.80665, "horsepower": 550 * FT * LB * 9.80665,
    },
    "N": {"N": 1, "newton": 1},
    "Pa": {
        "Pa": 1, "pascal": 1, "mPa": 1e-3, "millipascal": 1e-3, "kPa": 1e3,
        "kilopascal": 1e3, "MPa": 1e6, "megapascal": 1e6, "bar": 1e5,
        "atm": 101325, "torr": 101325 / 760, "psi": LB * 9.80665 / (FT / 12) ** 2,
    },
    "L": {
        "L": 1, "l": 1, "liter": 1, "liters": 1, "mL": 1e-3, "ml": 1e-3,
        "milliliter": 1e-3, "gal": GAL, "gallon": GAL, "quart": GAL / 4,
        "pint": GAL / 8, "cup": GAL / 16, "floz": GAL / 128,
    },
    "m2": {
        "ha": 1e4, "hectare": 1e4, "acre": 43560 * FT ** 2, "sqft": FT ** 2,
        "m2": 1, "km2": 1e6,
    },
    "B": {
        "B": 1, "byte": 1, "bytes": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6,
        "GB": 1e9, "TB": 1e12,
        "kilobyte": 1e3, "kilobytes": 1e3, "megabyte": 1e6, "megabytes": 1e6,
        "gigabyte": 1e9, "gigabytes": 1e9, "terabyte": 1e12, "terabytes": 1e12,
        "kibibyte": 2 ** 10, "mebibyte": 2 ** 20, "gibibyte": 2 ** 30,
        "kilobit": 1e3 / 8, "megabit": 1e6 / 8, "gigabit": 1e9 / 8, "terabit": 1e12 / 8,
        "kibibit": 2 ** 10 / 8, "mebibit": 2 ** 20 / 8, "gibibit": 2 ** 30 / 8,
        "KiB": 2 ** 10, "MiB": 2 ** 20, "GiB": 2 ** 30,
        "bit": 1 / 8, "bits": 1 / 8, "kbit": 1e3 / 8, "Kb": 1e3 / 8,
        "Mbit": 1e6 / 8, "Mb": 1e6 / 8, "Gbit": 1e9 / 8, "Gb": 1e9 / 8,
        "Tbit": 1e12 / 8, "Tb": 1e12 / 8,
        "Kib": 2 ** 10 / 8, "Mib": 2 ** 20 / 8, "Gib": 2 ** 30 / 8,
    },
    "Hz": {
        "Hz": 1, "hertz": 1, "mHz": 1e-3, "millihertz": 1e-3, "kHz": 1e3,
        "MHz": 1e6, "GHz": 1e9, "kilohertz": 1e3, "megahertz": 1e6, "gigahertz": 1e9,
    },
}
TEMPERATURES = {"K", "kelvin", "celsius", "degC", "°C", "f", "F", "fahrenheit", "degF", "°F"}

listed = server.list_units()["units"]
written = [u for table in FACTORS.values() for u in table]
check("every listed unit has a factor or is a temperature, and nothing extra",
      sorted(written + sorted(TEMPERATURES)) == sorted(listed),
      f"-> only listed {sorted(set(listed) - set(written) - TEMPERATURES)}; "
      f"only written {sorted((set(written) | TEMPERATURES) - set(listed))}")

swept = 0
for base, table in FACTORS.items():
    for unit, factor in table.items():
        swept += 1
        there = server.convert_units(1, unit, base)
        ok = there.get("ok") is True and close(there.get("value"), float(factor))
        if not ok:
            check(f"1 {unit} = {factor} {base}", False, f"-> {there}")
            continue
        back = server.convert_units(there["value"], base, unit)
        if not (back.get("ok") is True and close(back.get("value"), 1.0)):
            check(f"{unit} -> {base} -> {unit}", False, f"-> {back}")
        same = server.convert_units(1, unit, unit)
        if same.get("value") != 1.0:
            check(f"1 {unit} -> {unit} is exactly 1", False, f"-> {same}")
for unit in sorted(TEMPERATURES):
    swept += 1
    there = server.convert_units(25, unit, "K")
    back = server.convert_units(there.get("value", 0.0), "K", unit)
    if not (there.get("ok") and back.get("ok") and close(back["value"], 25.0)):
        check(f"{unit} -> K -> {unit}", False, f"-> {there} {back}")
check(f"sweep of {swept} listed units", swept == len(listed) and swept >= 142,
      f"-> {swept} of {len(listed)}")

# ── loose spellings: one meaning converts ───────────────────────────────────
for spelling, unit in [
    ("KM", "km"), ("Kg", "kg"), ("KG", "kg"), ("kM", "km"), ("PSI", "psi"),
    ("MPH", "mph"), ("Mph", "mph"), ("HZ", "Hz"), ("hz", "Hz"), ("khz", "kHz"),
    ("GHZ", "GHz"), ("KW", "kW"), ("kw", "kW"), ("kwh", "kWh"), ("KWH", "kWh"),
    ("kj", "kJ"), ("kpa", "kPa"), ("pa", "Pa"), ("n", "N"), ("j", "J"),
    ("w", "W"), ("k", "K"), ("wh", "Wh"), ("ev", "eV"), ("degc", "degC"),
    ("°c", "°C"), ("Min", "min"), ("Bar", "bar"), ("LB", "lb"),
    ("FT", "ft"), ("MILLIMETER", "millimeter"), ("Megawatt", "megawatt"),
    ("KiloByte", "kilobyte"), ("MEGABYTES", "megabytes"), ("Gigabit", "gigabit"),
    # left as they are: nobody writes these for the other symbol in a conversion
    ("cM", "cm"), ("uG", "ug"), ("pA", "Pa"), ("fT", "ft"), ("Ha", "ha"), ("Gal", "gal"),
]:
    loose = server.convert_units(1, spelling, unit)
    check(f"{spelling!r} reads as {unit}", loose.get("ok") is True and loose.get("value") == 1.0,
          f"-> {loose}")

# ── loose spellings: more than one meaning is refused, naming them ──────────
for spelling, names in [
    ("mw", ["mW", "MW"]), ("Mw", ["mW", "MW"]), ("mpa", ["mPa", "MPa"]),
    ("Mpa", ["mPa", "MPa"]), ("mhz", ["mHz", "MHz"]), ("Mhz", ["mHz", "MHz"]),
    ("mb", ["MB", "Mb"]), ("mB", ["MB", "Mb"]), ("kb", ["kB", "KB", "Kb"]),
    ("gb", ["GB", "Gb"]), ("tb", ["TB", "Tb"]), ("kib", ["KiB", "Kib"]),
    ("mib", ["MiB", "Mib"]), ("gib", ["GiB", "Gib"]), ("b", ["B", "bit"]),
    ("ML", ["mL"]), ("Ml", ["mL"]), ("MM", ["mm"]), ("Mm", ["mm"]),
    ("MG", ["mg"]), ("Mg", ["mg"]), ("MS", ["ms"]), ("Ms", ["ms"]),
    ("C", ["°C", "c"]), ("Cal", ["cal", "kcal"]), ("CAL", ["cal", "kcal"]),
    ("Nm", ["nm"]), ("NM", ["nm"]), ("nM", ["nm"]), ("mM", ["mm"]),
    ("uM", ["um"]), ("mS", ["ms"]), ("G", ["g"]), ("kG", ["kg"]),
    ("mG", ["mg"]), ("S", ["s"]), ("H", ["h"]), ("M", ["m"]),
]:
    for side, args in (("from", (spelling, "m")), ("to", ("m", spelling))):
        r = server.convert_units(1, *args)
        error = r.get("error", "")
        check(f"{spelling!r} is refused as the {side} unit",
              r.get("ok") is False and r.get("code") == "validation"
              and f"'{spelling}'" in error and all(f"'{n}'" in error for n in names),
              f"-> {r}")

# Every name a refusal gives in brackets is itself a unit.
for spelling in ("kb", "mb", "gb", "tb", "kib", "mib", "gib", "mw", "mpa", "mhz", "Mm"):
    error = server.convert_units(1, spelling, "m").get("error", "")
    words = re.findall(r"\((\w+)\)", error)
    check(f"the words offered for {spelling!r} are units",
          bool(words) and all(w in listed for w in words), f"-> {words} {error}")

# ── completing a unit name ignores case; other arguments do not ─────────────
def complete(name, value):
    arg = SimpleNamespace(name=name, value=value)
    return asyncio.run(server._complete_argument(None, arg, None)).values


for typed, offered in [("gb", {"GB", "Gb", "Gbit"}), ("mw", {"mW", "MW"}),
                       ("hz", {"Hz"}), ("degc", {"degC"}), ("MEGAW", {"megawatt"})]:
    got = complete("unit", typed)
    check(f"unit completion of {typed!r}", offered <= set(got), f"-> {got}")
check("unit completion puts the capitals as typed first",
      (complete("unit", "mW")[0], complete("unit", "MW")[0]) == ("mW", "MW"),
      f"-> {complete('unit', 'mW')}")
check("unit completion puts a whole name before a longer one",
      (complete("unit", "kw")[0], complete("unit", "n")[0]) == ("kW", "N"),
      f"-> {complete('unit', 'kw')}")
check("language completion still reads case", complete("language", "PY") == [])

r = server.convert_units(1, "furlong", "m")
check("an unknown unit is still unknown",
      r.get("ok") is False and "unknown unit 'furlong'" in r.get("error", ""), f"-> {r}")

# The constants table shares the parser: its au now matches its own description.
r = server.physical_constants("astronomical_unit")
check("astronomical_unit constant is 149597870700 m", r.get("value") == 149597870700.0, f"-> {r}")
check("parsec constant is unchanged",
      server.physical_constants("parsec").get("value") == 3.0856775814913673e16)

print(f"\n=== {len(FAILS)} FAILURES ===" if FAILS else "\n=== ALL UNIT CASE TESTS PASS ===")
sys.exit(1 if FAILS else 0)
