//! Exact rationals, and the three ways out of them: text, a 50-digit decimal
//! and a correctly rounded double.

use std::cmp::Ordering;

use num_bigint::{BigInt, BigUint, Sign};
use num_integer::Integer;
use num_traits::{One, Signed, ToPrimitive, Zero};

use crate::errors::Refusal;
use crate::pyfmt::{self, DigitLimit};

/// A bound on arithmetic, counted in 64-bit limb operations instead of seconds,
/// so that the same input is refused on every machine and in the browser.
///
/// The Python server runs `calc_exact` in a child process and kills it after
/// ten seconds of CPU. A library has no child to kill, so it has to know when
/// to stop by itself.
#[derive(Debug)]
pub(crate) struct Budget(u64);

/// What [`Budget::LIMIT`] is multiplied by. For `tests/differential.py`, which
/// runs a refused input again to see whether the answer it was refused is right.
#[cfg(all(feature = "test-budget", not(target_arch = "wasm32")))]
pub(crate) static TIMES: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);

impl Budget {
    /// About a second of native work at worst. Measured in `examples/worst.rs`.
    pub const LIMIT: u64 = 1_500_000_000;

    pub fn new() -> Self {
        #[cfg(all(feature = "test-budget", not(target_arch = "wasm32")))]
        return Budget(
            Self::LIMIT.saturating_mul(TIMES.load(std::sync::atomic::Ordering::Relaxed)),
        );
        #[cfg(not(all(feature = "test-budget", not(target_arch = "wasm32"))))]
        Budget(Self::LIMIT)
    }

    pub fn charge(&mut self, cost: u64) -> Result<(), Refusal> {
        match self.0.checked_sub(cost) {
            Some(left) => {
                self.0 = left;
                Ok(())
            }
            None => Err(Refusal::ceiling(
                "the calculation exceeded the work limit; reduce the size of the operands",
            )),
        }
    }

    /// One multiplication of numbers of these sizes. num-bigint switches from
    /// the schoolbook method to Karatsuba's past 32 limbs.
    pub fn charge_product(&mut self, a_bits: u64, b_bits: u64) -> Result<(), Refusal> {
        let (a, b) = (a_bits / 64 + 1, b_bits / 64 + 1);
        let (mut short, long) = (a.min(b), a.max(b));
        let blocks = long.div_ceil(short);
        let mut scale = 1u64;
        while short > 32 {
            short = short.div_ceil(2);
            scale = scale.saturating_mul(3);
        }
        // Measured: a limb product costs about six times a step of a division.
        let block = scale.saturating_mul(6 * short * short);
        self.charge(blocks.saturating_mul(block).saturating_add(a + b))
    }

    /// One division of these sizes, which is always the schoolbook method.
    pub fn charge_division(&mut self, num_bits: u64, den_bits: u64) -> Result<(), Refusal> {
        let (num, den) = (num_bits / 64 + 1, den_bits / 64 + 1);
        let quotient = num.saturating_sub(den) + 1;
        self.charge(quotient.saturating_mul(den).saturating_add(num + den))
    }

    /// One integer square root: a few divisions by a number half the size.
    pub fn charge_root(&mut self, bits: u64) -> Result<(), Refusal> {
        let limbs = bits / 64 + 1;
        self.charge(limbs.saturating_mul(limbs).saturating_mul(10))
    }

    /// One reduction to lowest terms.
    pub fn charge_reduce(&mut self, a_bits: u64, b_bits: u64) -> Result<(), Refusal> {
        let (a, b) = (a_bits / 64 + 1, b_bits / 64 + 1);
        // Each Lehmer step removes about half a limb and passes over both.
        self.charge(a.min(b).saturating_mul(a + b).saturating_mul(8))
    }
}

/// A rational in lowest terms with a positive denominator.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Ratio {
    num: BigInt,
    den: BigUint,
}

impl Ratio {
    pub fn int(n: impl Into<BigInt>) -> Self {
        Ratio {
            num: n.into(),
            den: BigUint::one(),
        }
    }

    /// `num / den`, reduced. `den` must not be zero.
    pub fn new(num: BigInt, den: BigUint) -> Self {
        debug_assert!(!den.is_zero());
        if den.is_one() {
            return Ratio { num, den };
        }
        let g = gcd(num.magnitude().clone(), den.clone());
        if g.is_one() {
            return Ratio { num, den };
        }
        let sign = num.sign();
        Ratio {
            num: BigInt::from_biguint(sign, num.magnitude() / &g),
            den: den / g,
        }
    }

    fn reduced(num: BigInt, den: BigUint, budget: &mut Budget) -> Result<Self, Refusal> {
        if !den.is_one() {
            budget.charge_reduce(num.bits(), den.bits())?;
        }
        Ok(Self::new(num, den))
    }

    pub fn num(&self) -> &BigInt {
        &self.num
    }

    pub fn den(&self) -> &BigUint {
        &self.den
    }

    pub fn is_zero(&self) -> bool {
        self.num.is_zero()
    }

    pub fn is_negative(&self) -> bool {
        self.num.is_negative()
    }

    /// The value, if it is an integer.
    pub fn as_int(&self) -> Option<&BigInt> {
        self.den.is_one().then_some(&self.num)
    }

    fn den_int(&self) -> BigInt {
        BigInt::from(self.den.clone())
    }

    pub fn neg(self) -> Self {
        Ratio {
            num: -self.num,
            den: self.den,
        }
    }

    pub fn abs(&self) -> Self {
        Ratio {
            num: self.num.abs(),
            den: self.den.clone(),
        }
    }

    /// `1 / self`, or `None` for zero.
    pub fn recip(self) -> Option<Self> {
        let (sign, mag) = self.num.into_parts();
        (sign != Sign::NoSign).then(|| Ratio {
            num: BigInt::from_biguint(sign, self.den),
            den: mag,
        })
    }

    fn charge_cross(&self, other: &Self, budget: &mut Budget) -> Result<(), Refusal> {
        budget.charge_product(self.num.bits(), other.den.bits())?;
        budget.charge_product(other.num.bits(), self.den.bits())?;
        budget.charge_product(self.den.bits(), other.den.bits())
    }

    pub fn add(&self, other: &Self, budget: &mut Budget) -> Result<Self, Refusal> {
        if self.den.is_one() && other.den.is_one() {
            budget.charge(self.num.bits().max(other.num.bits()) / 64 + 1)?;
            return Ok(Self::int(&self.num + &other.num));
        }
        self.charge_cross(other, budget)?;
        let num = &self.num * other.den_int() + &other.num * self.den_int();
        Self::reduced(num, &self.den * &other.den, budget)
    }

    pub fn sub(&self, other: &Self, budget: &mut Budget) -> Result<Self, Refusal> {
        self.add(&other.clone().neg(), budget)
    }

    pub fn mul(&self, other: &Self, budget: &mut Budget) -> Result<Self, Refusal> {
        budget.charge_product(self.num.bits(), other.num.bits())?;
        budget.charge_product(self.den.bits(), other.den.bits())?;
        Self::reduced(&self.num * &other.num, &self.den * &other.den, budget)
    }

    /// `self / other`, or `Ok(None)` when `other` is zero.
    pub fn div(&self, other: &Self, budget: &mut Budget) -> Result<Option<Self>, Refusal> {
        match other.clone().recip() {
            Some(r) => self.mul(&r, budget).map(Some),
            None => Ok(None),
        }
    }

    /// `self // other`, or `Ok(None)` when `other` is zero.
    pub fn floor_div(&self, other: &Self, budget: &mut Budget) -> Result<Option<BigInt>, Refusal> {
        if other.is_zero() {
            return Ok(None);
        }
        self.charge_cross(other, budget)?;
        let a = &self.num * other.den_int();
        let b = &other.num * self.den_int();
        budget.charge_division(a.bits(), b.bits())?;
        Ok(Some(a.div_floor(&b)))
    }

    /// `self % other` with the sign of `other`, or `Ok(None)` for zero.
    pub fn modulo(&self, other: &Self, budget: &mut Budget) -> Result<Option<Self>, Refusal> {
        let Some(q) = self.floor_div(other, budget)? else {
            return Ok(None);
        };
        let whole = other.mul(&Self::int(q), budget)?;
        self.sub(&whole, budget).map(Some)
    }

    /// `self ** exp`, with `0 ** negative` as `None`. The caller bounds the size.
    pub fn powi(&self, exp: i32) -> Option<Self> {
        let e = exp.unsigned_abs();
        // Powers of coprime numbers stay coprime, so nothing needs reducing.
        let p = Ratio {
            num: self.num.pow(e),
            den: self.den.pow(e),
        };
        if exp < 0 { p.recip() } else { Some(p) }
    }

    pub fn floor(&self) -> BigInt {
        self.num.div_floor(&self.den_int())
    }

    pub fn ceil(&self) -> BigInt {
        self.num.div_ceil(&self.den_int())
    }

    pub fn trunc(&self) -> BigInt {
        if self.is_negative() {
            self.ceil()
        } else {
            self.floor()
        }
    }

    /// The nearest integer, ties to even: `round(Fraction)`.
    pub fn round(&self) -> BigInt {
        let (floor, rem) = self.num.div_mod_floor(&self.den_int());
        match (rem.magnitude() << 1u32).cmp(&self.den) {
            Ordering::Less => floor,
            Ordering::Greater => floor + 1,
            Ordering::Equal if floor.is_even() => floor,
            Ordering::Equal => floor + 1,
        }
    }

    /// The exact square root when there is one.
    pub fn exact_sqrt(&self, budget: &mut Budget) -> Result<Option<Self>, Refusal> {
        if self.is_negative() {
            return Ok(None);
        }
        for bits in [self.num.bits(), self.den.bits()] {
            budget.charge_root(bits)?;
        }
        let n = self.num.magnitude().sqrt();
        let d = self.den.sqrt();
        let exact = &n * &n == *self.num.magnitude() && &d * &d == self.den;
        Ok(exact.then(|| Ratio {
            num: n.into(),
            den: d,
        }))
    }

    /// `str(Fraction)`: `"3"` or `"3/4"`.
    pub fn text(&self) -> Result<String, DigitLimit> {
        if self.den.is_one() {
            pyfmt::int_str(&self.num)
        } else {
            self.fraction_text()
        }
    }

    /// Always `"n/d"`, even over one.
    pub fn fraction_text(&self) -> Result<String, DigitLimit> {
        let num = pyfmt::int_str(&self.num)?;
        Ok(format!("{num}/{}", pyfmt::int_str(&self.den_int())?))
    }

    /// `float(Fraction)`: the nearest double, or `None` past the largest one.
    pub fn to_f64(&self) -> Option<f64> {
        if self.num.is_zero() {
            return Some(0.0);
        }
        let num = self.num.magnitude();
        // Enough quotient bits that rounding needs only them and "was anything left".
        let shift = 66 - (num.bits() as i64 - self.den.bits() as i64);
        let (q, r) = if shift >= 0 {
            (num << shift as u64).div_rem(&self.den)
        } else {
            num.div_rem(&(&self.den << shift.unsigned_abs()))
        };
        let x = round_to_f64(&q, !r.is_zero(), -shift)?;
        Some(if self.is_negative() { -x } else { x })
    }

    /// The exact value of a finite double.
    pub fn from_f64(x: f64) -> Self {
        let (mant, exp) = decompose(x);
        let num = BigInt::from(mant);
        if exp >= 0 {
            Self::int(num << exp as u32)
        } else {
            Self::new(num, BigUint::one() << exp.unsigned_abs())
        }
    }

    /// The decimal a finite double prints as: `Fraction(str(x))`.
    pub fn from_f64_text(x: f64) -> Self {
        if x == 0.0 {
            return Self::int(0);
        }
        let (digits, exp) = pyfmt::shortest_digits(x);
        let scale = exp - (digits.len() as i32 - 1);
        let mut num: BigInt = digits.parse().unwrap_or_default();
        if x < 0.0 {
            num = -num;
        }
        Self::scaled(num, scale)
    }

    /// `num * 10**exp`.
    pub fn scaled(num: BigInt, exp: i32) -> Self {
        let p = BigUint::from(10u8).pow(exp.unsigned_abs());
        if exp >= 0 {
            Self::int(num * BigInt::from(p))
        } else {
            Self::new(num, p)
        }
    }

    /// `Fraction(str)` as Python 3.12 and later read it, for ASCII digits.
    /// `None` covers a malformed number and a zero denominator alike, as every
    /// caller does. The outer `Err` is an exponent too large to build.
    pub fn parse(s: &str) -> Result<Option<Self>, Refusal> {
        Ok(match Self::parse_parts(s) {
            None => None,
            Some(Parsed::Over(num, den)) => (!den.is_zero()).then(|| Self::new(num, den)),
            // Zero is zero whatever power of ten it is times.
            Some(Parsed::Scaled(num, _)) if num.is_zero() => Some(Self::int(num)),
            Some(Parsed::Scaled(num, exp)) => {
                if exp.unsigned_abs() > Self::MAX_PARSE_EXPONENT {
                    // No number quoted: a longer exponent is not even read.
                    return Err(Refusal::ceiling(format!(
                        "an exponent over the limit of {} is too large to write out",
                        Self::MAX_PARSE_EXPONENT
                    )));
                }
                Some(Self::scaled(num, exp as i32))
            }
        })
    }

    /// Past any exponent whose result could still be printed.
    const MAX_PARSE_EXPONENT: u64 = 10_000;

    fn parse_parts(s: &str) -> Option<Parsed> {
        let s = pyfmt::strip(s);
        let (neg, body) = match s.strip_prefix('-') {
            Some(rest) => (true, rest),
            None => (false, s.strip_prefix('+').unwrap_or(s)),
        };
        let signed = |n: BigUint| {
            let n = BigInt::from(n);
            if neg { -n } else { n }
        };
        if let Some((num, den)) = body.split_once('/') {
            let num = pyfmt::parse_digits(num.trim_end_matches(pyfmt::is_space))?;
            let den = pyfmt::parse_digits(den.trim_start_matches(pyfmt::is_space))?;
            return Some(Parsed::Over(signed(num), den));
        }
        let (mantissa, exp) = match body.split_once(['e', 'E']) {
            Some((m, e)) => {
                let (eneg, digits) = match e.strip_prefix('-') {
                    Some(rest) => (true, rest),
                    None => (false, e.strip_prefix('+').unwrap_or(e)),
                };
                let e = pyfmt::parse_digits(digits)?
                    .to_i64()
                    .unwrap_or(i64::MAX / 2);
                (m, if eneg { -e } else { e })
            }
            None => (body, 0),
        };
        let (whole, frac) = mantissa.split_once('.').unwrap_or((mantissa, ""));
        if whole.is_empty() && frac.is_empty() {
            return None;
        }
        let digits = |t: &str| {
            if t.is_empty() {
                Some(BigUint::zero())
            } else {
                pyfmt::parse_digits(t)
            }
        };
        let places = frac.bytes().filter(u8::is_ascii_digit).count();
        let (whole, frac) = (digits(whole)?, digits(frac)?);
        let num = whole * BigUint::from(10u8).pow(places as u32) + frac;
        Some(Parsed::Scaled(signed(num), exp - places as i64))
    }

    /// `Decimal(num) / Decimal(den)` at 50 significant digits, half to even.
    pub fn to_decimal(&self) -> Decimal50 {
        let num = self.num.magnitude();
        let negative = self.is_negative();
        if num.is_zero() {
            return Decimal50 {
                negative,
                coeff: BigUint::zero(),
                exp: 0,
            };
        }
        // Bits give the digit count to within one, so one retry is enough.
        let bits = num.bits() as f64 - self.den.bits() as f64;
        let mut scale = 50 - (bits * std::f64::consts::LOG10_2).floor() as i32;
        let limit = BigUint::from(10u8).pow(50);
        loop {
            let p = BigUint::from(10u8).pow(scale.unsigned_abs());
            let (q, r) = if scale >= 0 {
                (num * p).div_rem(&self.den)
            } else {
                num.div_rem(&(&self.den * p))
            };
            if q >= limit {
                scale -= 1;
                continue;
            }
            // Too few digits would lose precision; the estimate above errs high.
            debug_assert!(&q * 10u8 >= limit);
            let divisor = if scale >= 0 {
                self.den.clone()
            } else {
                &self.den * BigUint::from(10u8).pow(scale.unsigned_abs())
            };
            let up = match (r << 1u32).cmp(&divisor) {
                Ordering::Less => false,
                Ordering::Greater => true,
                Ordering::Equal => q.is_odd(),
            };
            return Decimal50 {
                negative,
                coeff: if up { q + 1u8 } else { q },
                exp: -scale,
            };
        }
    }
}

impl PartialOrd for Ratio {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Ratio {
    fn cmp(&self, other: &Self) -> Ordering {
        if self.den == other.den {
            return self.num.cmp(&other.num);
        }
        (&self.num * other.den_int()).cmp(&(&other.num * self.den_int()))
    }
}

enum Parsed {
    Over(BigInt, BigUint),
    Scaled(BigInt, i64),
}

/// `coeff * 10**exp` with at most 50 significant digits.
pub(crate) struct Decimal50 {
    negative: bool,
    coeff: BigUint,
    exp: i32,
}

impl Decimal50 {
    /// `f"{d:.{places}f}".rstrip("0").rstrip(".")`. Keeps Python's `-0` for a
    /// negative number that rounds to nothing.
    pub fn fixed(&self, places: i32) -> String {
        let shift = self.exp + places;
        let p = BigUint::from(10u8).pow(shift.unsigned_abs());
        let scaled = if shift >= 0 {
            &self.coeff * p
        } else {
            let (q, r) = self.coeff.div_rem(&p);
            match (r << 1u32).cmp(&p) {
                Ordering::Greater => q + 1u8,
                Ordering::Equal if q.is_odd() => q + 1u8,
                _ => q,
            }
        };
        let digits = scaled.to_string();
        let places = places as usize;
        let digits = format!("{digits:0>width$}", width = places + 1);
        let (whole, frac) = digits.split_at(digits.len() - places);
        let sign = if self.negative { "-" } else { "" };
        let text = format!("{sign}{whole}.{frac}");
        pyfmt::strip_zeros(&text).to_owned()
    }

    /// The exact value of the 50 digits.
    pub fn to_ratio(&self) -> Ratio {
        let sign = if self.negative {
            Sign::Minus
        } else {
            Sign::Plus
        };
        Ratio::scaled(BigInt::from_biguint(sign, self.coeff.clone()), self.exp)
    }

    /// `float(Decimal)`. Past the largest double this is infinity, not an error.
    pub fn to_f64(&self) -> f64 {
        let sign = if self.negative { "-" } else { "" };
        format!("{sign}{}e{}", self.coeff, self.exp)
            .parse()
            .unwrap_or(f64::NAN)
    }
}

/// A finite double as `mantissa * 2**exp`.
pub(crate) fn decompose(x: f64) -> (i64, i32) {
    let bits = x.to_bits();
    let exp = ((bits >> 52) & 0x7ff) as i32;
    let frac = (bits & ((1 << 52) - 1)) as i64;
    let (mant, exp) = if exp == 0 {
        (frac, -1074)
    } else {
        (frac | (1 << 52), exp - 1075)
    };
    (if x.is_sign_negative() { -mant } else { mant }, exp)
}

/// The double nearest `q * 2**exp`, ties to even, or `None` on overflow.
/// `sticky` says the true value is a little above `q`; `q` then needs at least
/// 55 bits.
pub(crate) fn round_to_f64(q: &BigUint, sticky: bool, exp: i64) -> Option<f64> {
    if q.is_zero() {
        return Some(0.0);
    }
    let top = q.bits() as i64 + exp - 1;
    if top > 1023 {
        return None;
    }
    if top < -1075 {
        return Some(0.0);
    }
    let lsb = (top - 52).max(-1074);
    let drop = lsb - exp;
    let mant = if drop <= 0 {
        (q << drop.unsigned_abs()).to_u64()?
    } else {
        let drop = drop as u64;
        let mant = (q >> drop).to_u64()?;
        let half = q.bit(drop - 1);
        let rest = sticky || q.trailing_zeros().is_some_and(|z| z < drop - 1);
        mant + u64::from(half && (rest || mant & 1 == 1))
    };
    // `mant` is at most 2^53, so both factors and the product are exact.
    let scale = if lsb >= -1022 {
        f64::from_bits(((lsb + 1023) as u64) << 52)
    } else {
        f64::from_bits(1 << (lsb + 1074))
    };
    let x = mant as f64 * scale;
    x.is_finite().then_some(x)
}

/// The double nearest the square root of `num / den`, or `None` on overflow.
pub(crate) fn sqrt_ratio(num: &BigUint, den: &BigUint) -> Option<f64> {
    if num.is_zero() {
        return Some(0.0);
    }
    // A quotient of 128 bits or more has a root of 64 or more. The shift is
    // even, so the root of the power of two is one too.
    let mut shift = 130 - (num.bits() as i64 - den.bits() as i64);
    shift += shift.rem_euclid(2);
    let (q, r) = if shift >= 0 {
        (num << shift as u64).div_rem(den)
    } else {
        num.div_rem(&(den << shift.unsigned_abs()))
    };
    let root = q.sqrt();
    let sticky = !r.is_zero() || &root * &root != q;
    round_to_f64(&root, sticky, -shift / 2)
}

/// Whether every prime factor of `den` is one of `base`'s, so that a fraction
/// over `den` ends when written in that base. `den` must not be zero.
pub(crate) fn ends_in_base(
    mut den: BigUint,
    base: u32,
    budget: &mut Budget,
) -> Result<bool, Refusal> {
    let mut rest = base;
    for prime in 2..=base {
        if rest.is_multiple_of(prime) {
            while rest.is_multiple_of(prime) {
                rest /= prime;
            }
            den = without_factor(den, prime, budget)?;
        }
    }
    Ok(den.is_one())
}

/// `n` with every factor of `prime` divided out. Dividing by `prime` once per
/// factor would pass over the whole number each time, so this divides by the
/// powers `prime^1, ^2, ^4, ...` while they go, and then by the same powers
/// downwards for what is left.
fn without_factor(mut n: BigUint, prime: u32, budget: &mut Budget) -> Result<BigUint, Refusal> {
    if prime == 2 {
        let zeros = n.trailing_zeros().unwrap_or(0);
        return Ok(n >> zeros);
    }
    let divide = |n: &mut BigUint, by: &BigUint, budget: &mut Budget| {
        budget.charge_division(n.bits(), by.bits())?;
        let (quotient, remainder) = n.div_rem(by);
        let divides = remainder.is_zero();
        if divides {
            *n = quotient;
        }
        Ok::<_, Refusal>(divides)
    };
    let mut powers = Vec::new();
    let mut power = BigUint::from(prime);
    while power.bits() <= n.bits() && divide(&mut n, &power, budget)? {
        // A square has at least twice the bits less one; a longer one than
        // `n` cannot divide it, so it is not built.
        if 2 * power.bits() - 1 > n.bits() {
            powers.push(power);
            break;
        }
        budget.charge_product(power.bits(), power.bits())?;
        let next = &power * &power;
        powers.push(power);
        power = next;
    }
    for power in powers.iter().rev() {
        if power.bits() <= n.bits() {
            divide(&mut n, power, budget)?;
        }
    }
    Ok(n)
}

/// The greatest common divisor by Lehmer's method. num-bigint's own removes
/// one bit per pass, which takes seconds at the sizes [`Budget`] allows.
pub(crate) fn gcd(mut a: BigUint, mut b: BigUint) -> BigUint {
    if a < b {
        std::mem::swap(&mut a, &mut b);
    }
    while b.bits() > 64 {
        let shift = a.bits() - 64;
        let mut x = i128::from((&a >> shift).to_u64().unwrap_or(0));
        let mut y = i128::from((&b >> shift).to_u64().unwrap_or(0));
        // Run Euclid on the leading 64 bits for as long as the quotient is
        // certain whatever the hidden bits are (Knuth 4.5.2, algorithm L).
        let (mut p, mut q, mut r, mut s) = (1i128, 0i128, 0i128, 1i128);
        while y + r != 0 && y + s != 0 {
            let t = (x + p) / (y + r);
            if t != (x + q) / (y + s) {
                break;
            }
            (p, r) = (r, p - t * r);
            (q, s) = (s, q - t * s);
            (x, y) = (y, x - t * y);
        }
        if q == 0 {
            let rem = &a % &b;
            a = std::mem::replace(&mut b, rem);
        } else {
            let (na, nb) = (combine(&a, p, &b, q), combine(&a, r, &b, s));
            (a, b) = (na, nb);
        }
    }
    let Some(mut y) = b.to_u64().filter(|y| *y != 0) else {
        return a;
    };
    let mut x = (&a % y).to_u64().unwrap_or(0);
    while x != 0 {
        (x, y) = (y % x, x);
    }
    y.into()
}

/// `a * p + b * q`, where one of `p` and `q` is negative and the sum is not.
fn combine(a: &BigUint, p: i128, b: &BigUint, q: i128) -> BigUint {
    let (x, y) = (a * p.unsigned_abs(), b * q.unsigned_abs());
    if q < 0 { x - y } else { y - x }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Rng(u64);

    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }

        fn big(&mut self, max_bits: u64) -> BigUint {
            let bits = self.next() % max_bits + 1;
            let mut n = BigUint::zero();
            while n.bits() < bits {
                n = (n << 64u32) + self.next();
            }
            n >> (self.next() % 64)
        }
    }

    fn r(s: &str) -> Ratio {
        Ratio::parse(s).unwrap().unwrap()
    }

    #[test]
    fn lehmer_gcd_agrees_with_num_integer() {
        let mut rng = Rng(0x9e37_79b9_7f4a_7c15);
        for _ in 0..4_000 {
            let (a, b, c) = (rng.big(900), rng.big(900), rng.big(500));
            let (x, y) = (&a * &c, &b * &c);
            assert_eq!(gcd(x.clone(), y.clone()), x.gcd(&y), "{x} {y}");
        }
        // Consecutive Fibonacci numbers are Euclid's worst case.
        let (mut a, mut b) = (BigUint::one(), BigUint::one());
        for _ in 0..3_000 {
            let next = &a + &b;
            a = std::mem::replace(&mut b, next);
        }
        assert!(gcd(b, a).is_one());
    }

    #[test]
    fn ends_in_base_agrees_with_dividing_one_factor_at_a_time() {
        let slow = |mut den: BigUint, base: u32| {
            while !den.is_one() {
                let common = gcd(den.clone(), base.into());
                if common.is_one() {
                    return false;
                }
                den /= common;
            }
            true
        };
        let mut rng = Rng(11);
        for _ in 0..3_000 {
            let base = (rng.next() % 35 + 2) as u32;
            let mut den = BigUint::one();
            for prime in [2u32, 3, 5, 7, 11, 31] {
                if rng.next().is_multiple_of(3) {
                    den *= BigUint::from(prime).pow((rng.next() % 40) as u32);
                }
            }
            let ends = ends_in_base(den.clone(), base, &mut Budget::new()).unwrap();
            assert_eq!(ends, slow(den.clone(), base), "{den} in base {base}");
        }
    }

    #[test]
    fn to_f64_rounds_like_the_parser() {
        for text in [
            "0.1",
            "1e22",
            "1e23",
            "9007199254740993",
            "5e-324",
            "2.4703282292062327e-324",
            "2.4703282292062328e-324",
            "2.2250738585072011e-308",
            "1.7976931348623157e308",
            "123456789012345678901234567890e-40",
            "-0.3",
        ] {
            assert_eq!(r(text).to_f64(), Some(text.parse().unwrap()), "{text}");
        }
        assert_eq!(r("1.7976931348623159e308").to_f64(), None);
    }

    #[test]
    fn f64_round_trips_through_ratio() {
        let mut rng = Rng(42);
        for _ in 0..20_000 {
            let x = f64::from_bits(rng.next());
            if x.is_finite() {
                assert_eq!(Ratio::from_f64(x).to_f64(), Some(x));
                assert_eq!(Ratio::from_f64_text(x).to_f64(), Some(x));
            }
        }
    }

    #[test]
    fn sqrt_ratio_matches_the_hardware_on_doubles() {
        let mut rng = Rng(7);
        for _ in 0..20_000 {
            let x = f64::from_bits(rng.next() & (u64::MAX >> 1));
            if x.is_finite() {
                let q = Ratio::from_f64(x);
                assert_eq!(sqrt_ratio(q.num().magnitude(), q.den()), Some(x.sqrt()));
            }
        }
    }

    #[test]
    fn decimal_text() {
        assert_eq!(r("1/3").to_decimal().fixed(12), "0.333333333333");
        assert_eq!(r("2/3").to_decimal().fixed(12), "0.666666666667");
        assert_eq!(r("-1e-20").to_decimal().fixed(12), "-0");
        assert_eq!(r("5e-13").to_decimal().fixed(12), "0");
        assert_eq!(r("15e-13").to_decimal().fixed(12), "0.000000000002");
        assert_eq!(
            r("1e60").to_decimal().fixed(12),
            format!("1{}", "0".repeat(60))
        );
        assert_eq!(r("1e400").to_decimal().to_f64(), f64::INFINITY);
    }

    #[test]
    fn parse_follows_fraction_grammar() {
        for (text, want) in [
            (" 3/4 ", "3/4"),
            ("3 / 4", "3/4"),
            ("-6/4", "-3/2"),
            ("1_000.5", "2001/2"),
            (".5", "1/2"),
            ("5.", "5"),
            ("1e3", "1000"),
            ("1E-2", "1/100"),
            ("0/5", "0"),
        ] {
            assert_eq!(r(text).text().unwrap(), want, "{text:?}");
        }
        for bad in [
            "", ".", "1/0", "1.5/2", "1//2", "- 1", "1e", "e5", "1__0", "nan", "1/-2", "1e1.5",
            "1._5",
        ] {
            assert_eq!(Ratio::parse(bad).unwrap(), None, "{bad:?}");
        }
        assert!(Ratio::parse("1e999999999999999999999").is_err());
    }

    #[test]
    fn round_is_half_to_even() {
        for (text, want) in [
            ("5/2", 2),
            ("7/2", 4),
            ("-5/2", -2),
            ("-7/2", -4),
            ("8/3", 3),
        ] {
            assert_eq!(r(text).round(), want.into(), "{text}");
        }
    }
}
