//! Runs a parsed program on a stack of exact values.

use std::collections::BTreeSet;

use num_bigint::BigInt;
use num_traits::{Signed, ToPrimitive, Zero};

use super::funcs;
use super::parse::{Bin, Cmp, Op};
use crate::errors::{Code, Refusal};
use crate::pyfmt::DigitLimit;
use crate::ratio::{Budget, Ratio};

/// `_MAX_POW_EXPONENT`.
const MAX_POW_EXPONENT: i64 = 10_000;
/// `_MAX_POW_RESULT_BITS`.
const MAX_POW_RESULT_BITS: u64 = 50_000;

/// A value on the stack.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum Val {
    Num(Ratio),
    Bool(bool),
}

impl Val {
    /// A comparison's result counts as 0 or 1 in arithmetic, as in Python.
    fn num(self) -> Ratio {
        match self {
            Val::Num(r) => r,
            Val::Bool(b) => Ratio::int(u8::from(b)),
        }
    }
}

/// A finished evaluation and what made it approximate.
#[derive(Debug)]
pub(crate) struct Outcome {
    pub value: Val,
    /// Functions whose result came from a double, with `**` for a power.
    pub floats: BTreeSet<&'static str>,
    /// Irrational constants used.
    pub consts: BTreeSet<&'static str>,
}

pub(crate) struct Machine {
    pub budget: Budget,
    pub floats: BTreeSet<&'static str>,
}

pub(crate) fn zero_division() -> Refusal {
    Refusal::validation("division by zero")
}

impl From<DigitLimit> for Refusal {
    /// A refusal that tried to quote a number too long to print. Python reports
    /// the printing failure in place of the refusal.
    fn from(_: DigitLimit) -> Self {
        Refusal::ceiling(DigitLimit::MESSAGE)
    }
}

/// Runs a program to its single value.
pub(crate) fn run(program: Vec<Op>) -> Result<Outcome, Refusal> {
    let mut m = Machine {
        budget: Budget::new(),
        floats: BTreeSet::new(),
    };
    let mut consts = BTreeSet::new();
    let mut stack: Vec<Val> = Vec::new();
    // The parser emits every operator after its operands, so a missing one is a
    // defect here and never the caller's mistake.
    let missing = || Refusal::new(Code::Internal, "the expression evaluator lost an operand");
    for op in program {
        let value = match op {
            Op::Num(r) => Val::Num(r),
            Op::Const(name, x) => {
                consts.insert(name);
                Val::Num(Ratio::from_f64(x))
            }
            Op::Plus => Val::Num(stack.pop().ok_or_else(missing)?.num()),
            Op::Neg => Val::Num(stack.pop().ok_or_else(missing)?.num().neg()),
            Op::Invert => {
                let v = stack.pop().ok_or_else(missing)?.num();
                let n = integer(&v, "~", "operand")?;
                Val::Num(Ratio::int(-(n + BigInt::from(1))))
            }
            Op::Bin(bin) => {
                let b = stack.pop().ok_or_else(missing)?.num();
                let a = stack.pop().ok_or_else(missing)?.num();
                Val::Num(m.binary(bin, &a, &b)?)
            }
            Op::Cmp(cmp) => {
                let b = stack.pop().ok_or_else(missing)?.num();
                let a = stack.pop().ok_or_else(missing)?.num();
                m.budget.charge_product(a.num().bits(), b.den().bits())?;
                m.budget.charge_product(b.num().bits(), a.den().bits())?;
                Val::Bool(match cmp {
                    Cmp::Gt => a > b,
                    Cmp::Ge => a >= b,
                    Cmp::Lt => a < b,
                    Cmp::Le => a <= b,
                    Cmp::Eq => a == b,
                    Cmp::Ne => a != b,
                })
            }
            Op::Call(name, count) => {
                let at = stack.len().checked_sub(count).ok_or_else(missing)?;
                let args = stack.split_off(at).into_iter().map(Val::num).collect();
                Val::Num(funcs::call(&mut m, name, args)?)
            }
            Op::Fail(refusal) => return Err(refusal),
        };
        stack.push(value);
    }
    Ok(Outcome {
        value: stack.pop().ok_or_else(missing)?,
        floats: m.floats,
        consts,
    })
}

/// `_as_int`: refuse a fraction, never truncate it.
fn integer<'a>(v: &'a Ratio, op: &str, place: &str) -> Result<&'a BigInt, Refusal> {
    match v.as_int() {
        Some(n) => Ok(n),
        None => Err(Refusal::validation(format!(
            "bitwise {op} needs integers; {place} is {}",
            v.text()?
        ))),
    }
}

impl Machine {
    fn binary(&mut self, op: Bin, a: &Ratio, b: &Ratio) -> Result<Ratio, Refusal> {
        let budget = &mut self.budget;
        match op {
            Bin::Add => a.add(b, budget),
            Bin::Sub => a.sub(b, budget),
            Bin::Mul => a.mul(b, budget),
            Bin::Div => a.div(b, budget)?.ok_or_else(zero_division),
            // DIFFERS from Python on main at 6e98f90, where `//` leaves a bare
            // int that the next operator refuses: `7//2 + 1` fails there with
            // "internal: expected an exact rational, got int".
            Bin::FloorDiv => a
                .floor_div(b, budget)?
                .map(Ratio::int)
                .ok_or_else(zero_division),
            Bin::Mod => a.modulo(b, budget)?.ok_or_else(zero_division),
            Bin::Pow => self.pow(a, b),
            Bin::And | Bin::Or | Bin::Xor | Bin::Shl | Bin::Shr => bitwise(op, a, b),
        }
    }

    /// `_pow_exact`: bounded before the power is taken, not after.
    fn pow(&mut self, a: &Ratio, b: &Ratio) -> Result<Ratio, Refusal> {
        if b.abs() > Ratio::int(MAX_POW_EXPONENT) {
            return Err(Refusal::ceiling(format!(
                "exponent {} exceeds the limit ({MAX_POW_EXPONENT}) for exact exponentiation",
                b.text()?
            )));
        }
        if let Some(e) = b.as_int().and_then(BigInt::to_i32) {
            let bits = a.num().bits().max(a.den().bits()) * u64::from(e.unsigned_abs());
            if !a.is_zero() && bits > MAX_POW_RESULT_BITS {
                return Err(Refusal::ceiling(format!(
                    "{}**{e} would need ~{bits} bits to represent, exceeding the limit \
                     ({MAX_POW_RESULT_BITS}) for exact exponentiation",
                    a.text()?
                )));
            }
            self.budget.charge_product(bits, bits)?;
            return a.powi(e).ok_or_else(zero_division);
        }
        if *b.den() == 2u8.into()
            && let Some(root) = a.exact_sqrt(&mut self.budget)?
        {
            return self.pow(&root, &Ratio::int(b.num().clone()));
        }
        self.floats.insert("**");
        let (Some(x), Some(y)) = (a.to_f64(), b.to_f64()) else {
            return Err(funcs::fraction_overflow());
        };
        Ok(Ratio::from_f64_text(funcs::pow(x, y)?))
    }
}

/// `_int_op`.
fn bitwise(op: Bin, a: &Ratio, b: &Ratio) -> Result<Ratio, Refusal> {
    let symbol = match op {
        Bin::And => "&",
        Bin::Or => "|",
        Bin::Xor => "^",
        Bin::Shl => "<<",
        _ => ">>",
    };
    let x = integer(a, symbol, "left operand")?;
    let y = integer(b, symbol, "right operand")?;
    Ok(Ratio::int(match op {
        Bin::And => x & y,
        Bin::Or => x | y,
        Bin::Xor => x ^ y,
        _ => {
            if y.is_negative() {
                return Err(Refusal::validation(format!(
                    "negative shift count {}",
                    b.text()?
                )));
            }
            if op == Bin::Shr {
                // Past the last bit only the sign is left.
                x >> y.to_u64().unwrap_or(u64::MAX).min(x.bits() + 1)
            } else if x.is_zero() {
                BigInt::zero()
            } else {
                let bits = BigInt::from(x.bits()) + y;
                match y.to_u64() {
                    Some(shift) if bits <= BigInt::from(MAX_POW_RESULT_BITS) => x << shift,
                    _ => {
                        return Err(Refusal::ceiling(format!(
                            "{} << {} would need ~{} bits to represent, exceeding the limit \
                             ({MAX_POW_RESULT_BITS}) for exact arithmetic",
                            a.text()?,
                            b.text()?,
                            Ratio::int(bits).text()?
                        )));
                    }
                }
            }
        }
    }))
}
