//! Python's text formats, so a result reads the same from either language.

use num_bigint::{BigInt, BigUint};
use num_traits::Zero;

use crate::unicode;

/// CPython refuses to turn an integer of more digits than this into text, or
/// text of more digits into an integer (`sys.set_int_max_str_digits`).
pub(crate) const MAX_STR_DIGITS: u32 = 4_300;

/// `repr(float)`.
pub(crate) fn float_repr(x: f64) -> String {
    if x.is_nan() {
        return "nan".into();
    }
    if x.is_infinite() {
        return if x > 0.0 { "inf" } else { "-inf" }.into();
    }
    let sign = if x.is_sign_negative() { "-" } else { "" };
    if x == 0.0 {
        return format!("{sign}0.0");
    }
    // Rust and Python both print the shortest digits that read back as `x`.
    // Only the layout differs.
    let (digits, exp) = shortest_digits(x);
    let n = digits.len() as i32;
    if !(-4..16).contains(&exp) {
        let (first, rest) = digits.split_at(1);
        let dot = if rest.is_empty() { "" } else { "." };
        let esign = if exp < 0 { '-' } else { '+' };
        return format!("{sign}{first}{dot}{rest}e{esign}{:02}", exp.abs());
    }
    let point = exp + 1;
    if point <= 0 {
        format!("{sign}0.{}{digits}", "0".repeat(-point as usize))
    } else if point >= n {
        format!("{sign}{digits}{}.0", "0".repeat((point - n) as usize))
    } else {
        let (whole, frac) = digits.split_at(point as usize);
        format!("{sign}{whole}.{frac}")
    }
}

/// The shortest decimal digits of a finite non-zero `x`, without the point,
/// and the power of ten of the first one.
pub(crate) fn shortest_digits(x: f64) -> (String, i32) {
    let split = |text: &str| {
        let (mantissa, exp) = text.split_once('e').unwrap_or((text, "0"));
        (mantissa.replace('.', ""), exp.parse().unwrap_or(0))
    };
    let shortest = split(&format!("{:e}", x.abs()));
    // 961672348537286.25 is as close to ...286.2 as to ...286.3. Rust's
    // shortest form takes the upper one and Python's the even one, which is
    // what formatting to a fixed number of digits gives.
    let even = format!("{:.*e}", shortest.0.len() - 1, x.abs());
    if even.parse() == Ok(x.abs()) {
        split(&even)
    } else {
        shortest
    }
}

/// `round(x, 6)`. Python rounds the exact binary value half to even in decimal
/// and reads the text back, which is what this does too.
pub(crate) fn round6(x: f64) -> f64 {
    if !x.is_finite() {
        return x;
    }
    format!("{x:.6}").parse().unwrap_or(x)
}

/// `f"{x:.6e}"` for a finite `x`.
pub(crate) fn sci6(x: f64) -> String {
    let text = format!("{x:.6e}");
    let (mantissa, exp) = text.split_once('e').unwrap_or((&text, "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let sign = if exp < 0 { '-' } else { '+' };
    format!("{mantissa}e{sign}{:02}", exp.abs())
}

/// `text.rstrip("0").rstrip(".")`.
pub(crate) fn strip_zeros(text: &str) -> &str {
    text.trim_end_matches('0').trim_end_matches('.')
}

/// `repr(str)`. A character Rust calls unprintable is escaped in Python's
/// style. The two Unicode tables can disagree on rare characters.
pub(crate) fn str_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if c.is_ascii_graphic() || c == ' ' => out.push(c),
            c if c.is_alphanumeric()
                || unicode::is_mark(c)
                || (!c.is_ascii() && c.escape_debug().len() == 1) =>
            {
                out.push(c);
            }
            c => match c as u32 {
                n @ ..0x100 => out.push_str(&format!("\\x{n:02x}")),
                n @ ..0x1_0000 => out.push_str(&format!("\\u{n:04x}")),
                n => out.push_str(&format!("\\U{n:08x}")),
            },
        }
    }
    out.push(quote);
    out
}

/// `str.isspace()` for one character. Python also counts the four ASCII
/// separators 0x1c to 0x1f, which Rust does not.
pub(crate) fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `str.strip()`.
pub(crate) fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// Marks an integer too long for Python to print.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct DigitLimit;

impl DigitLimit {
    /// CPython's own sentence.
    pub const MESSAGE: &'static str = "Exceeds the limit (4300 digits) for integer string conversion; use sys.set_int_max_str_digits() to increase the limit";
}

/// Whether `n` has more digits than Python prints.
pub(crate) fn over_digit_limit(n: &BigUint) -> bool {
    // 10^4300 has 14,285 bits, so only values near that need the comparison.
    let bits = n.bits();
    if bits < 14_284 {
        return false;
    }
    bits > 14_286 || *n >= BigUint::from(10u8).pow(MAX_STR_DIGITS)
}

/// `str(int)` with CPython's digit limit.
pub(crate) fn int_str(n: &BigInt) -> Result<String, DigitLimit> {
    if over_digit_limit(n.magnitude()) {
        return Err(DigitLimit);
    }
    Ok(n.to_string())
}

/// Digits with single underscores between them (`\d+(_\d+)*`, ASCII only), as
/// a number. `None` for anything else, or for more digits than `int()` reads.
pub(crate) fn parse_digits(s: &str) -> Option<BigUint> {
    let b = s.as_bytes();
    if b.is_empty() || b[0] == b'_' || b[b.len() - 1] == b'_' {
        return None;
    }
    let mut digits = Vec::with_capacity(b.len());
    for (i, &c) in b.iter().enumerate() {
        match c {
            b'0'..=b'9' => digits.push(c),
            b'_' if b[i - 1] != b'_' => {}
            _ => return None,
        }
    }
    if digits.len() > MAX_STR_DIGITS as usize {
        return None;
    }
    BigUint::parse_bytes(&digits, 10)
}

/// `int(str)` in base 10 for ASCII digits.
pub(crate) fn parse_int(s: &str) -> Option<BigInt> {
    let s = strip(s);
    let (neg, digits) = match s.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, s.strip_prefix('+').unwrap_or(s)),
    };
    let n = BigInt::from(parse_digits(digits)?);
    Some(if neg && !n.is_zero() { -n } else { n })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn float_repr_matches_python() {
        for (x, want) in [
            (0.0, "0.0"),
            (-0.0, "-0.0"),
            (1.0, "1.0"),
            (0.1, "0.1"),
            (1e15, "1000000000000000.0"),
            (1e16, "1e+16"),
            (1.5e16, "1.5e+16"),
            (123_456.789, "123456.789"),
            (0.0001, "0.0001"),
            (0.00001, "1e-05"),
            (-2.5e-7, "-2.5e-07"),
            (5e-324, "5e-324"),
            (f64::MAX, "1.7976931348623157e+308"),
            (961_672_348_537_286.0 + 0.25, "961672348537286.2"),
            (9_007_199_254_740_992.0, "9007199254740992.0"),
            (2f64.powi(-1022), "2.2250738585072014e-308"),
            (f64::INFINITY, "inf"),
        ] {
            assert_eq!(float_repr(x), want);
        }
    }

    #[test]
    fn round6_ties_go_to_even_on_the_binary_value() {
        assert_eq!(round6(0.000_000_5), 0.0); // just below the tie in binary
        assert_eq!(round6(2.5), 2.5);
        assert_eq!(round6(0.117_187_5), 0.117_188); // exact tie, 7 is odd
        assert_eq!(round6(0.351_562_5), 0.351_562); // exact tie, 2 is even
        assert_eq!(round6(1e300), 1e300);
    }

    #[test]
    fn digit_limit_is_exact() {
        let limit = BigUint::from(10u8).pow(4300);
        assert!(over_digit_limit(&limit));
        assert!(!over_digit_limit(&(limit - 1u8)));
    }

    #[test]
    fn parse_int_follows_python_grammar() {
        assert_eq!(parse_int(" +1_000 "), Some(1000.into()));
        assert_eq!(parse_int("-0"), Some(0.into()));
        for bad in ["", "_1", "1_", "1__0", "1.0", "0x1", "+-1"] {
            assert_eq!(parse_int(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn str_repr_picks_quotes_and_escapes() {
        assert_eq!(str_repr("a"), "'a'");
        assert_eq!(str_repr("it's"), "\"it's\"");
        assert_eq!(str_repr("'\""), "'\\'\"'");
        assert_eq!(str_repr("\u{1}\n\u{a0}π"), "'\\x01\\n\\xa0π'");
    }
}
