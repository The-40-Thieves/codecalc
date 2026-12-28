//! `bits`: facts and operations on integers as a machine stores them.

use num_bigint::BigInt;
use num_integer::Integer;
use num_traits::{One, Signed, ToPrimitive};

use crate::errors::{self, Code};
use crate::pyfmt;
use crate::value::{Object, Value};

/// The arguments of [`bits`]. Each mode uses some of them and refuses the rest.
#[derive(Clone, Debug, Default)]
pub struct BitsArgs {
    /// The integer to inspect: `analysis`, `widths` and `repr`.
    pub n: Option<BigInt>,
    /// The alignment to pad to: `analysis`.
    pub align: Option<BigInt>,
    /// The first operand: `op`.
    pub a: Option<BigInt>,
    /// The operation: `op`.
    pub op: Option<String>,
    /// The second operand: `op`, for everything but `not`.
    pub b: Option<BigInt>,
    /// 8, 16, 32 or 64 (the default) for `op`; any width for `repr`.
    pub width: Option<BigInt>,
}

/// One of four modes: `analysis`, `op`, `widths` or `repr`.
#[must_use]
pub fn bits(mode: &str, args: &BitsArgs) -> Object {
    let given = [
        ("a", args.a.is_some()),
        ("align", args.align.is_some()),
        ("b", args.b.is_some()),
        ("n", args.n.is_some()),
        ("op", args.op.is_some()),
        ("width", args.width.is_some()),
    ];
    let (required, optional): (&[&str], &[&str]) = match mode {
        "analysis" => (&["n"], &["align"]),
        "op" => (&["a", "op"], &["b", "width"]),
        "widths" => (&["n"], &[]),
        "repr" => (&["n"], &["width"]),
        _ => {
            return errors::coded(
                Code::Validation,
                format!(
                    "bits: unknown mode {}; expected one of ('analysis', 'op', 'widths', 'repr')",
                    pyfmt::str_repr(mode)
                ),
            );
        }
    };
    let pick = |test: &dyn Fn(&str, bool) -> bool| {
        given
            .iter()
            .filter(|(name, is_given)| test(name, *is_given))
            .map(|(name, _)| *name)
            .collect::<Vec<_>>()
            .join(", ")
    };
    let missing = pick(&|name, is_given| required.contains(&name) && !is_given);
    if !missing.is_empty() {
        return errors::coded(
            Code::Validation,
            format!("bits(mode='{mode}') requires {missing}"),
        );
    }
    let extra =
        pick(&|name, is_given| is_given && !required.contains(&name) && !optional.contains(&name));
    if !extra.is_empty() {
        return errors::coded(
            Code::Validation,
            format!(
                "bits(mode='{mode}') does not accept {extra}; that parameter belongs to a \
                 different mode"
            ),
        );
    }
    let mut out = match (mode, &args.n, &args.a, &args.op) {
        ("op", _, Some(a), Some(op)) => {
            let width = args.width.clone().unwrap_or_else(|| 64.into());
            operation(a, op, args.b.as_ref(), &width)
        }
        ("analysis", Some(n), ..) => analysis(n, args.align.as_ref()),
        ("widths", Some(n), ..) => widths(n),
        (_, Some(n), ..) => representation(n, args.width.as_ref()),
        _ => errors::coded(Code::Internal, "bits lost an argument it had checked"),
    };
    out.set("mode", mode);
    out
}

fn pow2(exp: u64) -> BigInt {
    BigInt::one() << exp
}

fn analysis(n: &BigInt, align: Option<&BigInt>) -> Object {
    if n.is_negative() {
        return errors::uncoded(
            "bit_analysis requires n >= 0 (bit semantics are undefined for a negative int \
             without a fixed width); use bitop(n, ..., width=W) for two's-complement bits at a \
             specific width",
        );
    }
    let mag = n.magnitude();
    let ones = mag.count_ones();
    let mut out = Object::new();
    out.set("ok", true);
    out.set("value", n);
    out.set("popcount", ones);
    out.set("bit_length", mag.bits());
    out.set("trailing_zeros", mag.trailing_zeros());
    out.set("is_power_of_two", ones == 1);
    out.set(
        "next_power_of_two",
        n.is_positive()
            .then(|| pow2((n - BigInt::one()).magnitude().bits())),
    );
    if let Some(align) = align {
        if !align.is_positive() {
            return errors::uncoded("alignment must be positive");
        }
        let pad = (-n).mod_floor(align);
        out.set("aligned_to", align);
        out.set("aligned_value", n + &pad);
        out.set("padding_needed", pad);
    }
    out
}

const OPS: &str = "and, or, xor, nand, nor, xnor, not, shl, shr, sar, rol, ror";

/// `n` in two's complement at `w` bits, `w` at most 64.
fn masked(n: &BigInt, w: u32) -> u64 {
    n.mod_floor(&pow2(w.into())).to_u64().unwrap_or(0)
}

/// One value in every notation at `w` bits.
fn show(out: &mut Object, v: u64, w: u32) {
    let hex = (w / 4) as usize;
    let oct = w.div_ceil(3) as usize;
    let bin = w as usize;
    out.set("unsigned", v);
    out.set("signed", signed(v, w));
    out.set("hex", format!("0x{v:0hex$x}"));
    out.set("oct", format!("0o{v:0oct$o}"));
    out.set("bin", format!("{v:0bin$b}"));
}

/// `v` read as a signed number of `w` bits.
fn signed(v: u64, w: u32) -> i64 {
    let spare = 64 - w;
    ((v << spare) as i64) >> spare
}

fn operation(a: &BigInt, op: &str, b: Option<&BigInt>, width: &BigInt) -> Object {
    let op = op.to_lowercase();
    let Some(w) = width.to_u32().filter(|w| matches!(w, 8 | 16 | 32 | 64)) else {
        return errors::uncoded("width must be 8/16/32/64");
    };
    let mask = u64::MAX >> (64 - w);
    let a = masked(a, w);
    let mut out = Object::new();
    out.set("ok", true);
    out.set("op", op.as_str());
    out.set("width", u64::from(w));
    if op == "not" {
        show(&mut out, !a & mask, w);
        return out;
    }
    let Some(b) = b else {
        return errors::uncoded(format!("{op} needs two operands"));
    };
    if matches!(op.as_str(), "shl" | "shr" | "sar" | "rol" | "ror") {
        if b.is_negative() {
            return errors::uncoded(format!("negative shift/rotate count {b}"));
        }
        // The count itself is never cut to the width: a shift by 256 at width
        // 8 is a shift past the end, not a shift by 0.
        let count = b.to_u32().filter(|b| *b < w);
        match (op.as_str(), count) {
            ("shl", None) => {
                show(&mut out, 0, w);
                out.set("overflow", format!("shift {b} >= width {w}"));
            }
            ("shl", Some(count)) => {
                let full = u128::from(a) << count;
                show(&mut out, full as u64 & mask, w);
                if full > mask.into() {
                    out.set("overflow", true);
                    out.set("unbounded", full);
                }
            }
            ("shr", None) => {
                show(&mut out, 0, w);
                // PARITY: every other result pads these to the width.
                out.set("hex", "0x0");
                out.set("oct", "0o0");
            }
            ("shr", Some(count)) => show(&mut out, a >> count, w),
            ("sar", count) => {
                let r = signed(a, w) >> count.unwrap_or(63);
                show(&mut out, r as u64 & mask, w);
            }
            (direction, _) => {
                let by = b.mod_floor(&w.into()).to_u32().unwrap_or(0);
                let by = if direction == "rol" { by } else { (w - by) % w };
                let r = if by == 0 {
                    a
                } else {
                    (a << by | a >> (w - by)) & mask
                };
                show(&mut out, r, w);
            }
        }
        return out;
    }
    let b = masked(b, w);
    let r = match op.as_str() {
        "and" => a & b,
        "or" => a | b,
        "xor" => a ^ b,
        "nand" => !(a & b),
        "nor" => !(a | b),
        "xnor" => !(a ^ b),
        _ => {
            return errors::uncoded(format!("unknown op {}; use {OPS}", pyfmt::str_repr(&op)));
        }
    };
    show(&mut out, r & mask, w);
    out
}

fn widths(n: &BigInt) -> Object {
    let (mut fits, mut wraps) = (Vec::<Value>::new(), Vec::<Value>::new());
    for w in [8u32, 16, 32, 64] {
        let modulus = pow2(w.into());
        let high: BigInt = pow2(u64::from(w) - 1) - 1;
        let low = -pow2(u64::from(w) - 1);
        if low <= *n && *n <= high {
            fits.push(format!("i{w}").into());
            if !n.is_negative() {
                fits.push(format!("u{w}").into());
            }
        } else if !n.is_negative() && *n < modulus {
            fits.push(format!("u{w}").into());
            wraps.push(format!("i{w}: wraps to {}", n - modulus).into());
        } else if n.is_negative() {
            wraps.push(format!("i{w}/u{w}: too negative (below {low})").into());
        } else {
            wraps.push(format!("i{w}/u{w}: too large (above {})", modulus - 1).into());
        }
    }
    let mut out = Object::new();
    out.set("ok", true);
    out.set("value", n);
    out.set("fits", fits);
    out.set("wraps", wraps);
    out.set(
        "note",
        (*n.magnitude() > (1u64 << 53).into())
            .then_some(">2^53 cannot round-trip through a JS number or JSON float"),
    );
    out
}

/// The widest `repr`. Python has no limit and builds `2**width` whatever the
/// width is. Past about 14,280 bits it cannot print the numbers it made.
const MAX_REPR_WIDTH: u32 = 14_000;

fn representation(n: &BigInt, width: Option<&BigInt>) -> Object {
    let mut out = Object::new();
    out.set("ok", true);
    out.set("value", n);
    out.set("hex", n.to_str_radix(16));
    out.set("oct", n.to_str_radix(8));
    out.set("bin", n.to_str_radix(2));
    let Some(width) = width else {
        return out;
    };
    if !width.is_positive() {
        return errors::uncoded("width must be positive");
    }
    let Some(w) = width.to_u32().filter(|w| *w <= MAX_REPR_WIDTH) else {
        return errors::coded(
            Code::ResourceExhausted,
            format!("width is over the limit of {MAX_REPR_WIDTH} bits"),
        );
    };
    let modulus = pow2(w.into());
    let high: BigInt = pow2(u64::from(w) - 1) - 1;
    let low = -pow2(u64::from(w) - 1);
    let binary = |v: &BigInt| {
        let digits = v.to_str_radix(2);
        format!("{digits:0>width$}", width = w as usize)
    };
    if *n < low || *n >= modulus {
        out.set(
            "overflow",
            format!("does not fit in signed i{w} (range {low}..{high}) nor unsigned u{w}"),
        );
    } else if *n <= high {
        let stored = n.mod_floor(&modulus);
        out.set(format!("signed_i{w}"), n);
        out.set(format!("unsigned_u{w}"), &stored);
        out.set("two_complement_bin", binary(&stored));
    } else {
        let wrapped = n - &modulus;
        out.set(format!("signed_i{w}"), &wrapped);
        out.set(format!("unsigned_u{w}"), n);
        out.set("two_complement_bin", binary(n));
        out.set("wrapped_signed", wrapped);
        out.set(
            "signed_overflow",
            format!("does not fit in signed i{w} (range {low}..{high}); fits u{w} only"),
        );
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn signed_reads_the_top_bit() {
        assert_eq!(signed(0x80, 8), -128);
        assert_eq!(signed(0x7f, 8), 127);
        assert_eq!(signed(u64::MAX, 64), -1);
    }

    #[test]
    fn a_shift_past_the_width_is_not_a_shift_by_zero() {
        let args = BitsArgs {
            a: Some(1.into()),
            op: Some("shl".into()),
            b: Some(256.into()),
            width: Some(8.into()),
            ..BitsArgs::default()
        };
        let out = bits("op", &args);
        assert_eq!(out.get("unsigned"), Some(&0u64.into()));
        assert_eq!(out.get("overflow"), Some(&"shift 256 >= width 8".into()));
    }

    #[test]
    fn an_argument_from_another_mode_is_refused() {
        let args = BitsArgs {
            n: Some(1.into()),
            b: Some(0.into()),
            ..BitsArgs::default()
        };
        assert!(!bits("widths", &args).is_ok());
    }
}
