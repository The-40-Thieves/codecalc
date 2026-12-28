//! The functions `calc_exact` can call: Python's `math` module, `abs`, `min`,
//! `max`, `round`, `int` and `float`.
//!
//! A function that is exact on rationals stays exact. The rest go through a
//! double, and [`Machine::floats`] records that so the result can say so.

use num_bigint::{BigInt, BigUint};
use num_traits::{One, Signed, ToPrimitive, Zero};

use super::eval::{Machine, zero_division};
use crate::errors::Refusal;
use crate::ratio::{self, Budget, Ratio, gcd};

/// Every callable name, sorted: Python 3.13's `math` plus six builtins.
pub(crate) const NAMES: &[&str] = &[
    "abs",
    "acos",
    "acosh",
    "asin",
    "asinh",
    "atan",
    "atan2",
    "atanh",
    "cbrt",
    "ceil",
    "comb",
    "copysign",
    "cos",
    "cosh",
    "degrees",
    "dist",
    "erf",
    "erfc",
    "exp",
    "exp2",
    "expm1",
    "fabs",
    "factorial",
    "float",
    "floor",
    "fma",
    "fmod",
    "frexp",
    "fsum",
    "gamma",
    "gcd",
    "hypot",
    "int",
    "isclose",
    "isfinite",
    "isinf",
    "isnan",
    "isqrt",
    "lcm",
    "ldexp",
    "lgamma",
    "log",
    "log10",
    "log1p",
    "log2",
    "max",
    "min",
    "modf",
    "nextafter",
    "perm",
    "pow",
    "prod",
    "radians",
    "remainder",
    "round",
    "sin",
    "sinh",
    "sqrt",
    "sumprod",
    "tan",
    "tanh",
    "trunc",
    "ulp",
];

/// The static name of a callable, if `name` is one.
pub(crate) fn find(name: &str) -> Option<&'static str> {
    NAMES.binary_search(&name).ok().map(|i| NAMES[i])
}

type Answer = Result<Ratio, Refusal>;

fn fail<T>(message: impl Into<String>) -> Result<T, Refusal> {
    Err(Refusal::validation(message))
}

fn domain<T>() -> Result<T, Refusal> {
    fail("math domain error")
}

fn finite(x: f64) -> Result<f64, Refusal> {
    if x.is_finite() {
        Ok(x)
    } else {
        fail("math range error")
    }
}

/// `float(Fraction)` past the largest double.
pub(crate) fn fraction_overflow() -> Refusal {
    Refusal::validation("integer division result too large for a float")
}

/// `math.pow`, for the function and for a fractional `**`.
pub(crate) fn pow(x: f64, y: f64) -> Result<f64, Refusal> {
    let r = pxfm::f_pow(x, y);
    if r.is_nan() || (r.is_infinite() && x == 0.0) {
        return domain();
    }
    finite(r)
}

/// Calls `name`, which must come from [`find`].
pub(crate) fn call(m: &mut Machine, name: &'static str, args: Vec<Ratio>) -> Answer {
    arity(name, args.len())?;
    if let Some(answer) = exact(m, name, &args) {
        return answer;
    }
    m.floats.insert(name);
    through_doubles(name, &args)
}

/// Python's argument count errors.
fn arity(name: &str, n: usize) -> Result<(), Refusal> {
    let expected = |what: &str| fail(format!("{name} expected {what}, got {n}"));
    match name {
        "gcd" | "lcm" | "hypot" => Ok(()),
        "min" | "max" if n == 0 => expected("at least 1 argument"),
        "min" | "max" if n == 1 => fail("'Fraction' object is not iterable"),
        "min" | "max" => Ok(()),
        "float" if n > 1 => expected("at most 1 argument"),
        "int" if n > 2 => expected("at most 2 arguments"),
        "int" if n == 2 => not_integer(),
        "float" | "int" => Ok(()),
        "round" if n == 0 => fail("round() missing required argument 'number' (pos 1)"),
        "round" if n > 2 => fail(format!("round() takes at most 2 arguments ({n} given)")),
        "log" | "perm" if n == 0 => expected("at least 1 argument"),
        "log" | "perm" if n > 2 => expected("at most 2 arguments"),
        "round" | "log" | "perm" => Ok(()),
        "isclose" if n < 2 => fail(format!(
            "isclose() missing required argument '{}' (pos {})",
            ["a", "b"][n],
            n + 1
        )),
        "isclose" if n > 2 => fail(format!(
            "isclose() takes exactly 2 positional arguments ({n} given)"
        )),
        "nextafter" if n > 3 => fail(format!("nextafter() takes at most 3 arguments ({n} given)")),
        "nextafter" if n != 2 => fail(format!(
            "nextafter() takes exactly 2 positional arguments ({n} given)"
        )),
        "prod" if n > 2 => fail(format!("prod() takes at most 2 arguments ({n} given)")),
        "prod" if n != 1 => fail(format!(
            "prod() takes exactly 1 positional argument ({n} given)"
        )),
        "isclose" | "nextafter" | "prod" => Ok(()),
        "atan2" | "comb" | "copysign" | "dist" | "fmod" | "ldexp" | "pow" | "remainder"
        | "sumprod" => {
            if n == 2 {
                Ok(())
            } else {
                expected("2 arguments")
            }
        }
        "fma" if n != 3 => expected("3 arguments"),
        "fma" => Ok(()),
        _ if n == 1 => Ok(()),
        "abs" => fail(format!("abs() takes exactly one argument ({n} given)")),
        _ => fail(format!(
            "math.{name}() takes exactly one argument ({n} given)"
        )),
    }
}

fn not_integer<T>() -> Result<T, Refusal> {
    fail("'Fraction' object cannot be interpreted as an integer")
}

/// The functions that never need a double, or `None` to go through one.
fn exact(m: &mut Machine, name: &str, args: &[Ratio]) -> Option<Answer> {
    let budget = &mut m.budget;
    let int = |n: BigInt| Some(Ok(Ratio::int(n)));
    match (name, args) {
        ("int", []) => return int(BigInt::zero()),
        ("abs", [x]) => return Some(Ok(x.abs())),
        ("int" | "trunc" | "floor" | "ceil" | "round", [x]) => {
            if let Err(refusal) = budget.charge_division(x.num().bits(), x.den().bits()) {
                return Some(Err(refusal));
            }
            return int(match name {
                "floor" => x.floor(),
                "ceil" => x.ceil(),
                "round" => x.round(),
                _ => x.trunc(),
            });
        }
        ("round", [x, places]) => return Some(round_to(x, places, budget)),
        ("min" | "max", [first, rest @ ..]) => return Some(extreme(name, first, rest, budget)),
        ("sqrt", [x]) => {
            return x.exact_sqrt(budget).transpose();
        }
        ("factorial" | "comb" | "perm" | "gcd" | "lcm" | "isqrt", _) => {}
        _ => return None,
    }
    let ints: Option<Vec<&BigInt>> = args.iter().map(Ratio::as_int).collect();
    let Some(ints) = ints else {
        return Some(not_integer());
    };
    Some(integers(name, &ints, budget).map(Ratio::int))
}

/// `min` and `max`. Python keeps the first of equal values. Equal rationals are
/// identical here, so which one is returned cannot be seen.
fn extreme(name: &str, first: &Ratio, rest: &[Ratio], budget: &mut Budget) -> Answer {
    let mut best = first;
    for x in rest {
        // Comparing fractions cross-multiplies them.
        budget.charge_product(x.num().bits(), best.den().bits())?;
        budget.charge_product(best.num().bits(), x.den().bits())?;
        if (name == "min" && x < best) || (name == "max" && x > best) {
            best = x;
        }
    }
    Ok(best.clone())
}

/// `round(x, places)`, half to even on the exact value.
fn round_to(x: &Ratio, places: &Ratio, budget: &mut Budget) -> Answer {
    let Some(places) = places.as_int() else {
        return fail("round() ndigits must be an integer");
    };
    // Neither rounding to more places than the value has nor rounding to more
    // than its size needs the power of ten that Python builds.
    let den = x.den();
    if x.as_int().is_some() && !places.is_negative()
        || *places > den.bits().into() && ratio::ends_in_base(den.clone(), 10, budget)?
    {
        return Ok(x.clone());
    }
    if *places < -BigInt::from(x.num().bits()) {
        return Ok(Ratio::int(0));
    }
    let Some(places) = places.to_i32().filter(|p| *p <= 1 << 20) else {
        return Err(Refusal::ceiling(
            "round() exceeded the number of digits this calculator writes out",
        ));
    };
    let power_bits = u64::from(places.unsigned_abs()) * 10 / 3 + 1;
    budget.charge_product(power_bits, power_bits)?;
    let scale = Ratio::scaled(BigInt::one(), places);
    let scaled = x.mul(&scale, budget)?;
    budget.charge_division(scaled.num().bits(), scaled.den().bits())?;
    let rounded = Ratio::int(scaled.round());
    Ok(rounded.div(&scale, budget)?.unwrap_or(rounded))
}

const LONG_MAX: &str = "9223372036854775807";

fn integers(name: &str, args: &[&BigInt], budget: &mut Budget) -> Result<BigInt, Refusal> {
    match (name, args) {
        ("gcd", _) => {
            let mut g = BigUint::zero();
            for n in args {
                budget.charge_reduce(g.bits(), n.bits())?;
                g = gcd(g, n.magnitude().clone());
            }
            Ok(g.into())
        }
        ("lcm", _) => {
            let mut l = BigUint::one();
            for n in args {
                if n.is_zero() {
                    l = BigUint::zero();
                }
                if l.is_zero() {
                    continue;
                }
                budget.charge_reduce(l.bits(), n.bits())?;
                l = n.magnitude() / gcd(l.clone(), n.magnitude().clone()) * l;
            }
            Ok(l.into())
        }
        ("isqrt", [n]) if n.is_negative() => fail("isqrt() argument must be nonnegative"),
        ("isqrt", [n]) => {
            budget.charge_root(n.bits())?;
            Ok(n.sqrt())
        }
        ("factorial" | "perm", [n]) => {
            if n.is_negative() {
                return fail("factorial() not defined for negative values");
            }
            match n.to_i64() {
                Some(n) => falling(&BigInt::from(n), n as u64, budget),
                None => fail(format!("factorial() argument should not exceed {LONG_MAX}")),
            }
        }
        (_, [n, k]) => {
            for (label, v) in [("n", n), ("k", k)] {
                if v.is_negative() {
                    return fail(format!("{label} must be a non-negative integer"));
                }
            }
            if k > n {
                return Ok(BigInt::zero());
            }
            if name == "perm" {
                return match k.to_i64() {
                    Some(k) => falling(n, k as u64, budget),
                    None => fail(format!("k must not exceed {LONG_MAX}")),
                };
            }
            let rest = *n - *k;
            let k = (*k).min(&rest);
            let Some(k) = k.to_i64() else {
                return fail(format!("min(n - k, k) must not exceed {LONG_MAX}"));
            };
            binomial(n, k as u64, budget)
        }
        _ => not_integer(),
    }
}

/// `n * (n-1) * ...`, `count` factors, `count` at most `n`.
fn falling(n: &BigInt, count: u64, budget: &mut Budget) -> Result<BigInt, Refusal> {
    // Multiplying neighbors first keeps the two sides of every product the same
    // size, which is what makes a large factorial quick.
    if count <= 16 {
        let mut product = BigInt::one();
        for i in 0..count {
            budget.charge_product(product.bits(), n.bits())?;
            product *= n - i;
        }
        return Ok(product);
    }
    // Refuse before the recursion starts, not after half of the work.
    let half = count / 2;
    let bits = half.saturating_mul(n.bits() - 1);
    budget.charge_product(bits, bits)?;
    Ok(falling(n, half, budget)? * falling(&(n - half), count - half, budget)?)
}

fn binomial(n: &BigInt, k: u64, budget: &mut Budget) -> Result<BigInt, Refusal> {
    // The division costs the most, so it is paid for before the products.
    let quotient = n.bits().saturating_sub(BigInt::from(k).bits()) + 2;
    let bottom_bits = k.saturating_mul(BigInt::from(k).bits());
    let top_bits = bottom_bits.saturating_add(k.saturating_mul(quotient));
    budget.charge_division(top_bits, bottom_bits)?;
    Ok(falling(n, k, budget)? / falling(&k.into(), k, budget)?)
}

/// The double path. Python first tries every argument as a double and, when
/// that fails, once more with the integers left as integers. The second try
/// matters only to logarithms of integers past the largest double and to
/// `ldexp`, which wants an integer.
fn through_doubles(name: &'static str, args: &[Ratio]) -> Answer {
    match (name, args) {
        ("fsum" | "prod" | "dist" | "sumprod", [x, ..]) => {
            let kind = if x.as_int().is_some() {
                "int"
            } else {
                "Fraction"
            };
            return fail(format!("'{kind}' object is not iterable"));
        }
        ("log" | "log2" | "log10", _) => {
            return log(name, args).map(Ratio::from_f64_text);
        }
        ("ldexp", [x, exp]) => {
            let x = double(x)?;
            let Some(exp) = exp.as_int() else {
                return fail("Expected an int as second argument to ldexp.");
            };
            return ldexp(x, exp).map(Ratio::from_f64_text);
        }
        ("float", []) => return Ok(Ratio::int(0)),
        _ => {}
    }
    let xs = args.iter().map(double).collect::<Result<Vec<_>, _>>()?;
    if matches!(name, "modf" | "frexp") {
        return fail("argument should be a string or a Rational instance");
    }
    let x = of_doubles(name, &xs)?;
    if !x.is_finite() {
        return fail(format!("{name} produced non-finite result"));
    }
    Ok(Ratio::from_f64_text(x))
}

fn double(x: &Ratio) -> Result<f64, Refusal> {
    x.to_f64().ok_or_else(|| {
        if x.as_int().is_some() {
            Refusal::validation("int too large to convert to float")
        } else {
            fraction_overflow()
        }
    })
}

fn of_doubles(name: &str, xs: &[f64]) -> Result<f64, Refusal> {
    let truth = |b: bool| Ok(f64::from(u8::from(b)));
    let &[x, ref rest @ ..] = xs else {
        return Ok(0.0); // hypot()
    };
    let y = rest.first().copied().unwrap_or(0.0);
    let within = |inside: bool, f: fn(f64) -> f64| if inside { Ok(f(x)) } else { domain() };
    match name {
        "float" => Ok(x),
        "sqrt" => within(x >= 0.0, f64::sqrt),
        "cbrt" => Ok(pxfm::f_cbrt(x)),
        "sin" => Ok(pxfm::f_sin(x)),
        "cos" => Ok(pxfm::f_cos(x)),
        "tan" => Ok(pxfm::f_tan(x)),
        "asin" => within(x.abs() <= 1.0, pxfm::f_asin),
        "acos" => within(x.abs() <= 1.0, pxfm::f_acos),
        "atan" => Ok(pxfm::f_atan(x)),
        "atan2" => Ok(pxfm::f_atan2(x, y)),
        "sinh" => finite(pxfm::f_sinh(x)),
        "cosh" => finite(pxfm::f_cosh(x)),
        "tanh" => Ok(pxfm::f_tanh(x)),
        "asinh" => Ok(pxfm::f_asinh(x)),
        "acosh" => within(x >= 1.0, pxfm::f_acosh),
        "atanh" => within(x.abs() < 1.0, pxfm::f_atanh),
        "exp" => finite(pxfm::f_exp(x)),
        "exp2" => finite(pxfm::f_exp2(x)),
        "expm1" => finite(pxfm::f_expm1(x)),
        "log1p" => within(x > -1.0, pxfm::f_log1p),
        "erf" => Ok(pxfm::f_erf(x)),
        "erfc" => Ok(pxfm::f_erfc(x)),
        "gamma" | "lgamma" if x <= 0.0 && x.fract() == 0.0 => domain(),
        "gamma" => finite(pxfm::f_tgamma(x)),
        "lgamma" => finite(pxfm::f_lgamma(x)),
        "pow" => pow(x, y),
        "fabs" => Ok(x.abs()),
        "copysign" => Ok(x.copysign(y)),
        "degrees" => Ok(x * (180.0 / std::f64::consts::PI)),
        "radians" => Ok(x * (std::f64::consts::PI / 180.0)),
        "fmod" if y == 0.0 => domain(),
        "fmod" => Ok(x % y),
        "remainder" if y == 0.0 => domain(),
        "remainder" => remainder(x, y),
        "fma" => fma(x, y, rest.get(1).copied().unwrap_or(0.0)),
        "hypot" => Ok(hypot(xs)),
        "nextafter" => Ok(next_after(x, y)),
        "ulp" => Ok(ulp(x)),
        "isfinite" => truth(true), // a value past the largest double was refused above
        "isinf" | "isnan" => truth(false),
        "isclose" => {
            let gap = (x - y).abs();
            truth(x == y || gap <= (1e-9 * y).abs() || gap <= (1e-9 * x).abs())
        }
        _ => fail(format!("{name}() is not available")),
    }
}

/// `math.log(x[, base])`, `log2` and `log10`.
fn log(name: &str, args: &[Ratio]) -> Result<f64, Refusal> {
    let f: fn(f64) -> f64 = match name {
        "log2" => pxfm::f_log2,
        "log10" => pxfm::f_log10,
        _ => pxfm::f_log,
    };
    let one = |v: &Ratio| {
        // Python converts a fraction to a double before it looks at the sign.
        let unconvertible = v.to_f64().is_none() && v.as_int().is_none();
        if v.is_zero() || v.is_negative() && !unconvertible {
            return domain();
        }
        match (v.to_f64(), v.as_int()) {
            // A fraction too small for a double has no logarithm in Python.
            (Some(0.0), _) => domain(),
            (Some(x), _) => Ok(f(x)),
            (None, Some(n)) => {
                // Too large for a double, but its logarithm is not. `n / 2^bits`
                // is rounded from the top bits of `n`: reducing that fraction
                // first would cost the square of its length.
                let (bits, n) = (n.bits(), n.magnitude());
                let below = bits - 65;
                let sticky = n.trailing_zeros().is_some_and(|z| z < below);
                let lead = ratio::round_to_f64(&(n >> below), sticky, -65).unwrap_or(1.0);
                Ok(f(lead) + f(2.0) * bits as f64)
            }
            (None, None) => Err(fraction_overflow()),
        }
    };
    let Some((x, base)) = args.split_first() else {
        return domain();
    };
    let top = one(x)?;
    match base.first() {
        None => Ok(top),
        Some(base) => {
            let bottom = one(base)?;
            if bottom == 0.0 {
                return Err(zero_division());
            }
            Ok(top / bottom)
        }
    }
}

/// `math.ldexp(x, exp)`, rounded once.
fn ldexp(x: f64, exp: &BigInt) -> Result<f64, Refusal> {
    let exp = exp.to_i64().unwrap_or(if exp.is_negative() {
        i64::MIN
    } else {
        i64::MAX
    });
    let (mant, scale) = ratio::decompose(x);
    let q = BigUint::from(mant.unsigned_abs());
    // The clamp is past every double either way and keeps the sum in range.
    let exp = exp.clamp(-5_000, 5_000) + i64::from(scale);
    match ratio::round_to_f64(&q, false, exp) {
        Some(r) => Ok(if mant < 0 { -r } else { r }),
        None => fail("math range error"),
    }
}

/// `math.fma`: `x * y + z` rounded once.
fn fma(x: f64, y: f64, z: f64) -> Result<f64, Refusal> {
    let mut b = Budget::new();
    let product = Ratio::from_f64(x).mul(&Ratio::from_f64(y), &mut b)?;
    match product.add(&Ratio::from_f64(z), &mut b)?.to_f64() {
        Some(r) => Ok(r),
        None => fail("overflow in fma"),
    }
}

/// `math.remainder`: `x` minus the nearest multiple of `y`, ties to even.
fn remainder(x: f64, y: f64) -> Result<f64, Refusal> {
    let mut b = Budget::new();
    let (x, y) = (Ratio::from_f64(x), Ratio::from_f64(y));
    let Some(quotient) = x.div(&y, &mut b)? else {
        return domain();
    };
    let whole = y.mul(&Ratio::int(quotient.round()), &mut b)?;
    x.sub(&whole, &mut b)?
        .to_f64()
        .ok_or_else(fraction_overflow)
}

/// `math.hypot` for any number of arguments, rounded once. Infinity when the
/// result is past the largest double, as in Python.
fn hypot(xs: &[f64]) -> f64 {
    let parts: Vec<(i64, i32)> = xs.iter().map(|x| ratio::decompose(*x)).collect();
    let Some(low) = parts.iter().map(|(_, e)| *e).min() else {
        return 0.0;
    };
    let sum: BigUint = parts
        .iter()
        .map(|(m, e)| {
            let m = BigUint::from(m.unsigned_abs()) << (e - low) as u32;
            &m * &m
        })
        .sum();
    let one = BigUint::one();
    let square = 2 * low.unsigned_abs();
    let r = if low >= 0 {
        ratio::sqrt_ratio(&(sum << square), &one)
    } else {
        ratio::sqrt_ratio(&sum, &(one << square))
    };
    r.unwrap_or(f64::INFINITY)
}

fn next_after(x: f64, y: f64) -> f64 {
    if x == y {
        y
    } else if x < y {
        x.next_up()
    } else {
        x.next_down()
    }
}

fn ulp(x: f64) -> f64 {
    let x = x.abs();
    let up = x.next_up();
    if up.is_infinite() {
        x - x.next_down()
    } else {
        up - x
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_are_sorted_for_binary_search() {
        assert!(NAMES.is_sorted());
        assert_eq!(find("ulp"), Some("ulp"));
        assert_eq!(find("eval"), None);
    }

    #[test]
    fn hypot_is_correct_at_the_extremes() {
        assert_eq!(hypot(&[3.0, 4.0]), 5.0);
        assert_eq!(hypot(&[1e308, 1e308]), 1.414_213_562_373_095_1e308);
        assert_eq!(hypot(&[5e-324]), 5e-324);
        assert_eq!(hypot(&[1.7e308, 1.7e308]), f64::INFINITY);
    }

    #[test]
    fn remainder_ties_to_even() {
        assert_eq!(remainder(5.0, 2.0).unwrap(), 1.0);
        assert_eq!(remainder(7.0, 2.0).unwrap(), -1.0);
        assert!(remainder(1e308, 3e-300).unwrap().abs() <= 1.5e-300);
    }
}
