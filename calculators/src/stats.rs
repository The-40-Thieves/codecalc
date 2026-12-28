//! `calc_stats`, `percentiles` and `collision_probability`.

use num_bigint::{BigInt, BigUint, Sign};
use num_traits::{Signed, ToPrimitive, Zero};

use crate::errors::{self, Code, Refusal};
use crate::percent::rounding;
use crate::pyfmt;
use crate::ratio;
use crate::value::Object;

/// The longest list `calc_stats` and `percentiles` take.
pub(crate) const MAX_NUMBERS: usize = 1_000_000;

/// The refusal for a list of more than [`MAX_NUMBERS`].
pub(crate) fn too_many(count: usize) -> Option<Refusal> {
    (count > MAX_NUMBERS).then(|| {
        Refusal::ceiling(format!(
            "{count} numbers are over the limit of {MAX_NUMBERS} for one call"
        ))
    })
}

/// The refusal for the first number that is not finite, if there is one.
fn not_finite(nums: &[f64], tool: &str) -> Option<Object> {
    let (i, x) = nums.iter().enumerate().find(|(_, x)| !x.is_finite())?;
    Some(errors::uncoded(format!(
        "nums[{i}] = {} is not finite; {tool} needs finite numbers",
        pyfmt::float_repr(*x)
    )))
}

fn sorted(nums: &[f64]) -> Vec<f64> {
    let mut out = nums.to_vec();
    out.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    out
}

/// The exact sum of `nums` rounded once, and their sample standard deviation
/// rounded once. `None` where a result is past the largest double.
fn sum_and_stdev(nums: &[f64]) -> (Option<f64>, Option<f64>) {
    // Every double is an integer times a power of two. Over the smallest of
    // those powers the whole sample is integers, and the sums are exact.
    let parts: Vec<(i64, i32)> = nums.iter().map(|x| ratio::decompose(*x)).collect();
    let low = parts.iter().map(|(_, e)| *e).min().unwrap_or(0);
    let (mut sum, mut squares) = (BigInt::zero(), BigUint::zero());
    for (mant, exp) in parts {
        let x = BigInt::from(mant) << (exp - low) as u32;
        squares += x.magnitude() * x.magnitude();
        sum += x;
    }
    let total = ratio::round_to_f64(sum.magnitude(), false, low.into());
    let total = total.map(|t| if sum.sign() == Sign::Minus { -t } else { t });
    // variance = (n * sum(x^2) - sum(x)^2) / (n * (n - 1))
    let n = nums.len();
    let mut num = squares * n - sum.magnitude() * sum.magnitude();
    let mut den = BigUint::from(n) * (n - 1);
    let square = 2 * low.unsigned_abs();
    if low >= 0 {
        num <<= square;
    } else {
        den <<= square;
    }
    (total, ratio::sqrt_ratio(&num, &den))
}

/// Mean, median, sample standard deviation and coefficient of variation.
#[must_use]
pub fn calc_stats(nums: &[f64]) -> Object {
    if nums.len() < 2 {
        return errors::uncoded("need at least 2 numbers");
    }
    if let Some(refusal) = too_many(nums.len()) {
        return refusal.into_object();
    }
    if let Some(refusal) = not_finite(nums, "stats") {
        return refusal;
    }
    let (Some(sum), Some(stdev)) = sum_and_stdev(nums) else {
        // Python raises OverflowError here.
        return errors::coded(
            Code::ResourceExhausted,
            "the numbers are too large: their sum or spread is past the largest double",
        );
    };
    let mean = sum / nums.len() as f64;
    let vals = sorted(nums);
    let mid = vals.len() / 2;
    let median = if vals.len() % 2 == 1 {
        vals[mid]
    } else {
        (vals[mid - 1] + vals[mid]) / 2.0
    };
    let cv = (mean != 0.0).then(|| stdev / mean);
    let mut out = Object::new();
    out.set("ok", true);
    out.set("n", nums.len());
    out.set("mean", mean);
    out.set("median", median);
    out.set("stdev", stdev);
    out.set("cv", cv);
    out.set(
        "cv_note",
        match cv {
            None => "CV undefined: the mean is 0, so relative variation has no meaning",
            // PARITY: a negative mean gives a negative CV, which never passes
            // this test, so noisy data around a negative mean reads as quiet.
            Some(cv) if cv > 0.2 => "run-to-run noise swamps the effect (CV > 0.2)",
            Some(_) => "within noise budget",
        },
    );
    out
}

/// p50, p90, p95 and p99 by nearest rank and by linear interpolation.
#[must_use]
pub fn percentiles(nums: &[f64]) -> Object {
    if nums.is_empty() {
        return errors::uncoded("need at least 1 number");
    }
    if let Some(refusal) = too_many(nums.len()) {
        return refusal.into_object();
    }
    if let Some(refusal) = not_finite(nums, "percentiles") {
        return refusal;
    }
    let vals = sorted(nums);
    let n = vals.len();
    let mut table = Object::new();
    for p in [50u8, 90, 95, 99] {
        let q = f64::from(p) / 100.0;
        let rank = ((q * n as f64).ceil() as usize).max(1);
        let at = q * (n - 1) as f64;
        let (lo, hi) = (at.floor(), at.ceil());
        let (low, high) = (vals[lo as usize], vals[hi as usize]);
        let mut row = Object::new();
        row.set("nearest_rank", vals[rank - 1]);
        row.set(
            "interpolated",
            pyfmt::round6(low + (high - low) * (at - lo)),
        );
        row.set("rounding", rounding(&["interpolated"]));
        table.set(format!("p{p}"), row);
    }
    let mut out = Object::new();
    out.set("ok", true);
    out.set("n", n);
    out.set("percentiles", table);
    out.set(
        "warning",
        (n < 100).then_some("n < 100: p99 is just the maximum wearing a label"),
    );
    out
}

/// The chance that `items` random hashes of `bits` bits are not all different,
/// by the birthday bound `1 - exp(-n^2 / (2 * 2^bits))`.
#[must_use]
pub fn collision_probability(items: &BigInt, bits: &BigInt) -> Object {
    if !bits.is_positive() || items.is_negative() {
        return errors::uncoded("items >= 0 and bits >= 1");
    }
    let mut out = Object::new();
    out.set("ok", true);
    if *items < BigInt::from(2) {
        out.set("probability", 0.0);
        out.set("items", items);
        out.set("bits", bits);
        return out;
    }
    let square = items.magnitude() * items.magnitude();
    // Past 2^40 bits the answer is zero for any item count that can be passed.
    let exponent = bits.to_i64().unwrap_or(i64::MAX).min(1 << 40) + 1;
    let x = ratio::round_to_f64(&square, false, -exponent).unwrap_or(f64::INFINITY);
    let p = -pxfm::f_expm1(-x);
    out.set("items", items);
    out.set("bits", bits);
    out.set("probability", p);
    out.set("percent", pyfmt::round6(p * 100.0));
    out.set("rounding", rounding(&["percent"]));
    out
}
