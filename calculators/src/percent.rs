//! `percentage` and `percent_change`.

use num_bigint::BigUint;

use crate::errors::{self, Code, Refusal};
use crate::expr::screen::MAX_NUMERIC_DIGITS;
use crate::pyfmt::{self, DigitLimit};
use crate::ratio::{Budget, Ratio};
use crate::value::Object;

/// `ROUND_DIGITS`: the places every rounded field keeps.
const ROUND_DIGITS: i64 = 6;

/// `{field: 6}`: which fields were rounded, and to what.
pub(crate) fn rounding(fields: &[&str]) -> Object {
    let mut out = Object::new();
    for field in fields {
        out.set(*field, ROUND_DIGITS);
    }
    out
}

/// The longest `part` or `total`, `_MAX_NUMBER_LEN` in Python.
const MAX_NUMBER_LEN: usize = 10_000;

/// The exact share and the percentage of `part / total`. Both are numbers as
/// text: `"3"`, `"0.25"`, `"1/3"` or `"1e6"`.
#[must_use]
pub fn percentage(part: &str, total: &str) -> Object {
    let read = |text: &str| {
        if text.chars().count() > MAX_NUMBER_LEN {
            return Err(Refusal::ceiling(format!(
                "a number is too long (max {MAX_NUMBER_LEN} chars)"
            )));
        }
        Ratio::parse(text)
    };
    let (part, total) = match (read(part), read(total)) {
        (Ok(None), _) | (_, Ok(None)) => {
            return errors::uncoded("part and total must be numbers");
        }
        (Err(r), _) | (_, Err(r)) => return r.into_object(),
        (Ok(Some(p)), Ok(Some(t))) => (p, t),
    };
    share(&part, &total).unwrap_or_else(Refusal::into_object)
}

fn share(part: &Ratio, total: &Ratio) -> Result<Object, Refusal> {
    let Some(share) = part.div(total, &mut Budget::new())? else {
        return Ok(errors::uncoded("total is zero"));
    };
    let mut out = Object::new();
    out.set("ok", true);
    out.set("part", part.text()?);
    out.set("total", total.text()?);
    out.set("share", share.fraction_text()?);
    let percent = pyfmt::round6(share.to_decimal().to_f64() * 100.0);
    out.set("percent", percent);
    out.set("rounding", rounding(&["percent"]));
    if !percent.is_finite() {
        out.set(
            "note",
            "percent has no finite float representation and is reported as null; share still \
             carries the exact value",
        );
    }
    Ok(out)
}

/// `_oversized_numeric_literal`: refuse a number that would be too long to
/// print before building it.
fn oversized(s: &str) -> Option<String> {
    const MAX_LEN: u64 = MAX_NUMERIC_DIGITS + 32;
    if s.contains('_') {
        return Some(
            "must not contain '_' as a digit separator (write '1000000', not '1_000_000')".into(),
        );
    }
    if s.chars().count() as u64 > MAX_LEN {
        return Some(format!("too long (max {MAX_LEN} chars)"));
    }
    let exponent = s.rfind(['e', 'E']).and_then(|at| {
        let text = s[at + 1..].trim_end_matches(pyfmt::is_space);
        let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
        pyfmt::parse_digits(digits).map(|n| (at, n))
    });
    let (mantissa, exponent) = match exponent {
        Some((at, n)) => (&s[..at], n),
        None => (s, BigUint::default()),
    };
    let digits = exponent + mantissa.bytes().filter(u8::is_ascii_digit).count();
    (digits > MAX_NUMERIC_DIGITS.into()).then(|| {
        format!("would need about {digits} digits, over the limit of {MAX_NUMERIC_DIGITS}")
    })
}

/// The exact change from `from_value` to `to_value`, relative to the size of
/// `from_value`: `(to - from) / |from| * 100`.
#[must_use]
pub fn percent_change(from_value: &str, to_value: &str) -> Object {
    for (label, s) in [("from_value", from_value), ("to_value", to_value)] {
        if let Some(problem) = oversized(s) {
            return errors::coded_with(
                Code::ResourceExhausted,
                format!("{label} {problem}"),
                "use fewer digits or a more moderate exponent",
            );
        }
    }
    let (Ok(Some(from)), Ok(Some(to))) = (Ratio::parse(from_value), Ratio::parse(to_value)) else {
        return errors::uncoded("from_value and to_value must be numbers");
    };
    if from.is_zero() {
        return errors::coded_with(
            Code::Validation,
            "from_value is zero; percent change is undefined",
            "report the absolute change instead",
        );
    }
    change(&from, &to).unwrap_or_else(|r| {
        let message = if r.message == DigitLimit::MESSAGE {
            format!(
                "the computed result is too large to represent: {}",
                r.message
            )
        } else {
            r.message
        };
        errors::coded_with(
            Code::ResourceExhausted,
            message,
            "use inputs with fewer digits or closer in magnitude",
        )
    })
}

fn change(from: &Ratio, to: &Ratio) -> Result<Object, Refusal> {
    let budget = &mut Budget::new();
    let zero = || Refusal::validation("division by zero"); // the caller checked
    let change = to.sub(from, budget)?;
    let percent = change
        .div(&from.abs(), budget)?
        .ok_or_else(zero)?
        .mul(&Ratio::int(100), budget)?;
    let multiplier = to.div(from, budget)?.ok_or_else(zero)?;
    let decimal = pyfmt::round6(percent.to_decimal().to_f64());

    let mut out = Object::new();
    out.set("ok", true);
    out.set("from_value", from.text()?);
    out.set("to_value", to.text()?);
    out.set("absolute_change", change.text()?);
    out.set("percent_exact", percent.text()?);
    out.set("percent_decimal", decimal);
    out.set(
        "direction",
        if change.is_zero() {
            "unchanged"
        } else if change.is_negative() {
            "decrease"
        } else {
            "increase"
        },
    );
    out.set("multiplier", multiplier.text()?);
    out.set("rounding", rounding(&["percent_decimal"]));
    let mut notes = Vec::new();
    if !decimal.is_finite() {
        notes.push(
            "percent_decimal has no finite float representation (the exact value's magnitude \
             overflows binary64's range) and is reported as null; percent_exact still carries \
             the exact rational value",
        );
    }
    if from.is_negative() {
        notes.push(
            "from_value is negative: percent_exact/percent_decimal are relative to \
             abs(from_value) (the conventional (to - from) / |from| definition), and \
             `direction` follows the algebraic sign of (to_value - from_value), not the change \
             in |value| — e.g. -100 -> -50 reports direction=\"increase\" (-50 > -100) even \
             though the magnitude fell from 100 to 50",
        );
    }
    if !notes.is_empty() {
        out.set("note", notes.join(" "));
    }
    Ok(out)
}
