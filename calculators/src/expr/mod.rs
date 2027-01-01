//! `calc_exact` and `compare_threshold`: exact arithmetic on an expression
//! written in Python's syntax.
//!
//! The text is tokenized, screened, parsed into a flat program and run on a
//! stack. Nothing in it is ever executed as code.

mod eval;
mod funcs;
mod parse;
pub(crate) mod screen;
mod token;

use std::collections::BTreeSet;

use crate::errors::{self, Code, Refusal};
use crate::pyfmt;
use crate::ratio::{Budget, Ratio};
use crate::value::Object;
use eval::{Outcome, Val};

/// The longest expression accepted, in characters.
pub(crate) const MAX_EXPR_LEN: usize = 2_000;

/// Why an expression has no value.
enum Failure {
    /// The code was chosen where the failure happened.
    Coded(Refusal),
    /// Python leaves the code to be inferred from this message.
    Plain(String),
}

impl From<Refusal> for Failure {
    fn from(r: Refusal) -> Self {
        Failure::Coded(r)
    }
}

impl Failure {
    fn message(&self) -> &str {
        match self {
            Failure::Coded(r) => &r.message,
            Failure::Plain(m) => m,
        }
    }
}

fn run(expr: &str) -> Result<Outcome, Failure> {
    if expr.chars().count() > MAX_EXPR_LEN {
        return Err(Failure::Plain(format!(
            "expression too long (max {MAX_EXPR_LEN} chars)"
        )));
    }
    control_characters(expr)?;
    let tokens = token::tokenize(expr)
        .map_err(|e| Refusal::validation(format!("expression could not be tokenised: {e}")))?;
    screen::screen(&tokens.list)?;
    let program = parse::parse(&tokens).map_err(|e| Failure::Plain(format!("parse error: {e}")))?;
    Ok(eval::run(program)?)
}

/// `_control_character_violation`.
fn control_characters(expr: &str) -> Result<(), Refusal> {
    let Some(c) = expr
        .chars()
        .find(|c| c.is_ascii_control() && !matches!(c, '\t' | '\n' | '\u{c}' | '\r'))
    else {
        return Ok(());
    };
    let what = if c == '\0' {
        "source code cannot contain null bytes".to_owned()
    } else {
        format!("invalid non-printable character U+{:04X}", c as u32)
    };
    Err(Refusal::validation(format!(
        "expression could not be tokenised: {what}"
    )))
}

fn failed(f: Failure) -> Object {
    match f {
        Failure::Coded(r) => r.into_object(),
        Failure::Plain(m) => errors::uncoded(m),
    }
}

/// Evaluates an expression with exact rational arithmetic, so that
/// `0.1 + 0.2 == 0.3` is true.
///
/// Takes `+ - * / // % **`, comparisons, `& | ^ << >> ~` on integers, the
/// functions of Python's `math` module and `pi`, `e` and `tau`. The result
/// says whether it is exact, and names what made it approximate if not.
#[must_use]
pub fn calc_exact(expr: &str) -> Object {
    let outcome = match run(expr) {
        Ok(outcome) => outcome,
        Err(f) => return failed(f),
    };
    let exact = outcome.floats.is_empty() && outcome.consts.is_empty();
    let mut out = Object::new();
    match &outcome.value {
        Val::Bool(b) => {
            out.set("ok", true);
            out.set("value", *b);
            out.set("type", "bool");
        }
        Val::Num(n) => {
            let Ok(value) = n.text() else {
                return too_long(n).into_object();
            };
            let approx = n.to_decimal().fixed(12);
            out.set("ok", true);
            out.set("differs_from_decimal", value != approx);
            out.set("value", value);
            out.set("approx", approx);
            out.set("exact", exact);
            out.set("type", "rational");
        }
    }
    disclose(&outcome.floats, &outcome.consts, &mut out);
    out
}

/// `_disclosure`.
fn disclose(floats: &BTreeSet<&str>, consts: &BTreeSet<&str>, out: &mut Object) {
    if floats.is_empty() && consts.is_empty() {
        return;
    }
    out.set("exact", false);
    let names = floats.iter().chain(consts);
    out.set(
        "approximated",
        names.map(|n| (*n).into()).collect::<Vec<_>>(),
    );
    let join = |names: &BTreeSet<&str>| names.iter().copied().collect::<Vec<_>>().join(", ");
    out.set(
        "note",
        if consts.is_empty() {
            format!(
                "{} has no exact rational form; the value shown is the exact rational of a \
                 binary64 approximation, so this result is NOT exact",
                join(floats)
            )
        } else if floats.is_empty() {
            format!(
                "{} is irrational; the value used is the exact rational form of its binary64 \
                 approximation, so this result is NOT exact",
                join(consts)
            )
        } else {
            format!(
                "{} has no exact rational form, and {} is irrational; the values used are \
                 binary64 approximations, so this result is NOT exact",
                join(floats),
                join(consts)
            )
        },
    );
}

fn too_long(n: &Ratio) -> Refusal {
    let bits = n.num().bits().max(n.den().bits());
    let digits = (bits as f64 * std::f64::consts::LOG10_2) as u64 + 1;
    Refusal::ceiling(format!(
        "the result has about {digits} digits and is too large to format as a decimal string; \
         reduce the size of the operands"
    ))
}

/// Checks `a OP b` exactly and reports the shortfall when it does not hold.
///
/// `op` is one of `==`, `=`, `!=`, `>`, `>=`, `<`, `<=`.
#[must_use]
pub fn compare_threshold(a: &str, op: &str, b: &str) -> Object {
    let op = pyfmt::strip(op);
    let test: fn(&Ratio, &Ratio) -> bool = match op {
        ">" => |a, b| a > b,
        ">=" => |a, b| a >= b,
        "<" => |a, b| a < b,
        "<=" => |a, b| a <= b,
        "==" | "=" => |a, b| a == b,
        "!=" => |a, b| a != b,
        _ => {
            return errors::uncoded(format!(
                "bad operator {}; use ==, !=, >, >=, <, <=",
                pyfmt::str_repr(op)
            ));
        }
    };
    // A side whose value is too long to print has already failed in Python.
    let side = |expr: &str| match run(expr) {
        Ok(Outcome {
            value: Val::Num(n), ..
        }) if n.text().is_err() => Err(Failure::Coded(too_long(&n))),
        other => other,
    };
    let (left, right) = match (side(a), side(b)) {
        (Ok(l), Ok(r)) => (l, r),
        (l, r) => {
            let say = |x: &Result<Outcome, Failure>| match x {
                Ok(_) => "None".to_owned(),
                Err(f) => f.message().to_owned(),
            };
            return errors::uncoded(format!("left: {}; right: {}", say(&l), say(&r)));
        }
    };
    // A verdict on an approximated side is approximate too.
    let floats = left.floats.union(&right.floats).copied().collect();
    let consts = left.consts.union(&right.consts).copied().collect();
    let (Val::Num(left), Val::Num(right)) = (left.value, right.value) else {
        return errors::uncoded("operands must be numeric");
    };
    let holds = test(&left, &right);
    let mut out = Object::new();
    let mut fill = || -> Result<(), Refusal> {
        let difference = left.sub(&right, &mut Budget::new())?;
        let long = |_| too_long(&difference);
        out.set("ok", true);
        out.set("a", left.text().map_err(long)?);
        out.set("b", right.text().map_err(long)?);
        out.set("op", op);
        out.set("holds", holds);
        out.set("difference", difference.text().map_err(long)?);
        let shortfall = (!holds).then(|| difference.clone().neg().text());
        out.set("shortfall", shortfall.transpose().map_err(long)?);
        Ok(())
    };
    match fill() {
        Ok(()) => {
            disclose(&floats, &consts, &mut out);
            out
        }
        Err(r) => errors::coded(Code::ResourceExhausted, r.message),
    }
}

/// The callable names, for [`crate::tables`].
pub(crate) fn function_names() -> &'static [&'static str] {
    funcs::NAMES
}
