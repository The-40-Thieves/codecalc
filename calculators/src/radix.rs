//! `radix_convert` and `float_repr`.

use num_bigint::BigUint;
use num_integer::Integer;
use num_traits::{ToPrimitive, Zero};

use crate::errors::{self, Code, Refusal};
use crate::pyfmt;
use crate::ratio::{Budget, Ratio, ends_in_base, gcd};
use crate::value::Object;

const DIGITS: &[u8; 36] = b"0123456789abcdefghijklmnopqrstuvwxyz";
/// Fraction digits written when the expansion ends.
const TERMINATING_DIGITS: usize = 100;
/// Fraction digits written when it does not.
const REPEATING_DIGITS: usize = 64;
/// The longest value, `_MAX_RADIX_LEN` in Python.
const MAX_LENGTH: usize = 10_000;

/// Converts a number between bases 2 to 36, fraction included. A fraction
/// that never ends in the new base is cut short, ends in `…` and is flagged.
#[must_use]
pub fn radix_convert(value: &str, from_base: i64, to_base: i64) -> Object {
    let base = |b: i64| u32::try_from(b).ok().filter(|b| (2..=36).contains(b));
    let (Some(from), Some(to)) = (base(from_base), base(to_base)) else {
        return errors::uncoded("bases must be 2..36");
    };
    convert(value, from, to).unwrap_or_else(Refusal::into_object)
}

fn convert(value: &str, from: u32, to: u32) -> Result<Object, Refusal> {
    if value.chars().count() > MAX_LENGTH {
        return Err(Refusal::ceiling(format!(
            "value is too long (max {MAX_LENGTH} chars)"
        )));
    }
    let text = pyfmt::strip(value).to_lowercase();
    let (negative, text) = match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, text.as_str()),
    };
    let (whole, fraction) = text.split_once('.').unwrap_or((text, ""));
    let read = |part: &str| {
        let digits = part.chars().map(|c| {
            c.is_ascii()
                .then(|| c.to_digit(from))
                .flatten()
                .map(|d| d as u8)
                .ok_or_else(|| {
                    let shown = pyfmt::str_repr(c.encode_utf8(&mut [0; 4]));
                    Refusal::validation(format!("invalid digit {shown} for base {from}"))
                })
        });
        digits.collect::<Result<Vec<u8>, _>>()
    };
    let (whole, fraction) = (read(whole)?, read(fraction)?);
    // Reading and writing digits both cost the square of the length.
    let budget = &mut Budget::new();
    let bits = 6 * (whole.len() + fraction.len()) as u64;
    budget.charge_product(4 * bits, 4 * bits)?;
    let number = |digits: &[u8]| BigUint::from_radix_be(digits, from).unwrap_or_default();
    let mut out = format!(
        "{}{}",
        if negative { "-" } else { "" },
        number(&whole).to_str_radix(to)
    );

    let den = BigUint::from(from).pow(fraction.len() as u32);
    let num = number(&fraction);
    budget.charge_reduce(num.bits(), den.bits())?;
    let common = gcd(num.clone(), den.clone());
    let (mut rest, den) = (num / &common, den / common);
    let terminates = ends_in_base(den.clone(), to, budget)?;
    if !rest.is_zero() {
        out.push('.');
    }
    let limit = if terminates {
        // PARITY: a fraction that ends after more digits than this is cut off
        // without a mark.
        TERMINATING_DIGITS
    } else {
        REPEATING_DIGITS
    };
    let mut seen = Vec::new();
    for _ in 0..limit {
        if rest.is_zero() || seen.contains(&rest) {
            break;
        }
        let (digit, next) = (&rest * to).div_rem(&den);
        out.push(char::from(DIGITS[digit.to_usize().unwrap_or(0)]));
        if !terminates {
            seen.push(rest);
        }
        rest = next;
    }
    if !terminates {
        out.push('…');
    }
    let mut result = Object::new();
    result.set("ok", true);
    result.set("value", out);
    result.set("non_terminating", !terminates);
    Ok(result)
}

/// What a double stores for `x`: its exact value, its bits, the gap to the
/// next double, and both neighbours.
#[must_use]
pub fn float_repr(x: f64) -> Object {
    let literal = pyfmt::float_repr(x);
    let mut out = Object::new();
    out.set("ok", true);
    if !x.is_finite() {
        out.set("stored", literal.as_str());
        out.set("bits", literal.as_str());
        out.set("literal", literal);
        out.set("exact", true);
        out.set("note", "non-finite value");
        return out;
    }
    let bits = x.to_bits();
    let value = Ratio::from_f64(x);
    let shown = Ratio::from_f64_text(x);
    // PARITY: `stored` keeps 50 significant digits and 40 decimals, so a value
    // under 5e-41 reads "0", and `exact` compares at those 50 digits.
    let decimal = value.to_decimal();
    out.set("stored", decimal.fixed(40));
    out.set("bits_hex", format!("0x{bits:016x}"));
    out.set("sign", bits >> 63);
    out.set("exponent", (bits >> 52) & 0x7ff);
    out.set("fraction_hex", format!("0x{:013x}", bits & ((1 << 52) - 1)));
    out.set("exact", decimal.to_ratio() == shown);
    let error = match value.sub(&shown, &mut Budget::new()) {
        Ok(error) => error,
        Err(refusal) => return refusal.into_object(),
    };
    let Ok(text) = error.text() else {
        return errors::coded(
            Code::Internal,
            "a double's rounding error is too long to print",
        );
    };
    out.set("error", text);
    out.set(
        "relative_error",
        if x == 0.0 {
            0.0
        } else {
            (error.to_f64().unwrap_or(0.0) / x).abs()
        },
    );
    out.set("literal", literal);
    // Past the largest double these are infinite, and written as null.
    let (prev, next) = (x.next_down(), x.next_up());
    out.set("ulp", (next - x).abs());
    out.set("prev", prev);
    out.set("next", next);
    out.set(
        "note",
        (x.abs() > 2f64.powi(53))
            .then_some(">2^53: consecutive integers no longer distinguishable"),
    );
    out
}
