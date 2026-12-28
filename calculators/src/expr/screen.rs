//! The refusals that happen before an expression is parsed, ported from
//! `classify_unsafe` in `codecalc/safe_expr.py`.
//!
//! `evaluate_expression` shares that screen, so it names many SymPy functions
//! this evaluator does not have. They stay here because the refusal a caller
//! sees depends on them: `fibonacci(99999)` is a ceiling, `fibonacci(5)` is an
//! unknown function. `tests/differential.py` compares these tables with
//! Python's, so a cap changed on one side only fails there.

use num_bigint::BigUint;
use num_traits::{Num, ToPrimitive};

use super::token::{Kind as Tok, Token};
use crate::errors::{Code, Refusal};

/// `MAX_NUMERIC_DIGITS`.
pub(crate) const MAX_NUMERIC_DIGITS: u64 = 4_000;

pub(crate) const DENIED_KEYWORDS: &[&str] = &[
    "as", "assert", "async", "await", "break", "class", "continue", "def", "del", "elif", "else",
    "except", "finally", "for", "from", "global", "if", "import", "in", "is", "lambda", "nonlocal",
    "pass", "raise", "return", "try", "while", "with", "yield",
];

pub(crate) const DENIED_OPS: &[&str] = &[
    "->", ".", "...", ":", ":=", ";", "=", "@", "[", "]", "{", "}",
];

/// What a cap measures: the argument itself, or how many digits it has.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CapKind {
    Value,
    Digits,
}
use CapKind::{Digits, Value};

/// The bounded argument positions of one function.
pub(crate) struct Cap {
    pub name: &'static str,
    /// Member of `_HEAVY_FUNCTIONS`, whose literals are also checked one by one.
    pub heavy: bool,
    pub positions: &'static [(usize, CapKind, u64)],
}

const fn cap(name: &'static str, heavy: bool, positions: &'static [(usize, CapKind, u64)]) -> Cap {
    Cap {
        name,
        heavy,
        positions,
    }
}

/// `_FUNCTION_ARG_CAPS` and `_EXTRA_BOUNDED_POSITIONS`, sorted by name.
#[rustfmt::skip]
pub(crate) const CAPS: &[Cap] = &[
    cap("FallingFactorial", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("N", false, &[(1, Value, 4000)]),
    cap("RisingFactorial", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("andre", true, &[(0, Value, 1463)]),
    cap("assoc_laguerre", false, &[(0, Value, 140), (1, Value, 1463), (2, Value, 1463)]),
    cap("assoc_legendre", false, &[(0, Value, 300), (1, Value, 1463), (2, Value, 1463)]),
    cap("bell", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("bernoulli", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("binomial", true, &[(0, Value, 1463)]),
    cap("catalan", true, &[(0, Value, 1463)]),
    cap("cbrt", false, &[(0, Digits, 1200)]),
    cap("chebyshevt", false, &[(0, Value, 800), (1, Value, 1463)]),
    cap("chebyshevu", false, &[(0, Value, 900), (1, Value, 1463)]),
    cap("digamma", true, &[(0, Value, 1463)]),
    cap("divisor_sigma", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("divisors", false, &[(0, Digits, 25)]),
    cap("euler", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("factorial", true, &[(0, Value, 1463)]),
    cap("factorial2", true, &[(0, Value, 1463)]),
    cap("factorint", false, &[(0, Digits, 25)]),
    cap("ff", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("fibonacci", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("fps", false, &[(5, Value, 100)]),
    cap("gamma", true, &[(0, Value, 1463)]),
    cap("gegenbauer", false, &[(0, Value, 850), (1, Value, 1463), (2, Value, 1463)]),
    cap("genocchi", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("harmonic", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("hermite", false, &[(0, Value, 700), (1, Value, 1463)]),
    cap("hermite_prob", false, &[(0, Value, 750), (1, Value, 1463)]),
    cap("isprime", false, &[(0, Digits, 25)]),
    cap("jacobi", false, &[(0, Value, 300), (1, Value, 1463), (2, Value, 1463), (3, Value, 1463)]),
    cap("jacobi_normalized", false, &[(0, Value, 300), (1, Value, 1463), (2, Value, 1463), (3, Value, 1463)]),
    cap("laguerre", false, &[(0, Value, 140), (1, Value, 1463)]),
    cap("legendre", false, &[(0, Value, 300), (1, Value, 1463)]),
    cap("loggamma", true, &[(0, Value, 1463)]),
    cap("lucas", true, &[(0, Value, 1463)]),
    cap("mobius", false, &[(0, Digits, 25)]),
    cap("motzkin", true, &[(0, Value, 1463)]),
    cap("nextprime", false, &[(0, Digits, 25), (1, Value, 1000)]),
    cap("npartitions", true, &[(0, Value, 1463)]),
    cap("partition", true, &[(0, Value, 1463)]),
    cap("polygamma", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("prime", true, &[(0, Value, 1463)]),
    cap("primefactors", false, &[(0, Digits, 25)]),
    cap("primepi", true, &[(0, Value, 1463)]),
    cap("primorial", true, &[(0, Value, 1463)]),
    cap("rf", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("root", false, &[(0, Digits, 1200)]),
    cap("series", false, &[(3, Value, 100)]),
    cap("sqrt", false, &[(0, Digits, 1200)]),
    cap("subfactorial", true, &[(0, Value, 1463)]),
    cap("totient", true, &[(0, Value, 1463)]),
    cap("tribonacci", true, &[(0, Value, 1463), (1, Value, 1463)]),
    cap("zeta", true, &[(0, Value, 1463), (1, Value, 1463)]),
];

impl Cap {
    fn find(name: &str) -> Option<&'static Cap> {
        CAPS.binary_search_by(|c| c.name.cmp(name))
            .ok()
            .map(|i| &CAPS[i])
    }

    fn at(&self, position: usize) -> Option<(CapKind, u64)> {
        self.positions
            .iter()
            .find(|(p, _, _)| *p == position)
            .map(|(_, kind, cap)| (*kind, *cap))
    }
}

/// The first reason to refuse these tokens, in Python's order: what an
/// expression may contain first, what it may cost second.
pub(crate) fn screen(tokens: &[Token]) -> Result<(), Refusal> {
    let denied = |message: String| Err(Refusal::new(Code::PermissionDenied, message));
    for tok in tokens {
        match &tok.kind {
            Tok::Name(name) if name.starts_with('_') => {
                return denied(format!(
                    "identifier {} is not permitted: leading underscores reach Python internals",
                    crate::pyfmt::str_repr(name)
                ));
            }
            Tok::Name(name) if DENIED_KEYWORDS.contains(&name.as_str()) => {
                return denied(format!(
                    "keyword '{name}' is not permitted in an expression"
                ));
            }
            Tok::Str => {
                return denied("string literals are not permitted in an expression".into());
            }
            Tok::Op(".") => {
                return denied("attribute access is not permitted in an expression".into());
            }
            Tok::Op("[" | "]") => {
                return denied(
                    "matrices can't be written in evaluate_expression (the [ ] used for a \
                     subscript escape are refused here for the same reason a list literal is); \
                     use the matrix tool instead (det/inverse/eigenvalues/transpose/rank/trace)"
                        .into(),
                );
            }
            Tok::Op(op) if DENIED_OPS.contains(op) => {
                return denied(format!("'{op}' is not permitted in an expression"));
            }
            _ => {}
        }
    }
    heavy_literals(tokens)?;
    combined_literals(tokens)?;
    exponents(tokens)
}

/// `int(text, 0)`: an integer literal in any base, or `None`.
pub(crate) fn literal_int(text: &str) -> Option<BigUint> {
    let clean = text.replace('_', "");
    let radix = match clean.get(..2) {
        Some("0x" | "0X") => 16,
        Some("0o" | "0O") => 8,
        Some("0b" | "0B") => 2,
        _ => {
            // Python reads "00" as zero and refuses "07".
            if clean.len() > 1 && clean.starts_with('0') && clean.bytes().any(|c| c != b'0') {
                return None;
            }
            return BigUint::from_str_radix(&clean, 10).ok();
        }
    };
    BigUint::from_str_radix(&clean[2..], radix).ok()
}

/// How many decimal digits an integer literal stands for: exact for a decimal
/// one, and Python's own logarithmic estimate for the other bases.
fn literal_digits(text: &str, value: &BigUint) -> u64 {
    let clean = text.replace('_', "");
    if matches!(
        clean.get(..2),
        Some("0x" | "0X" | "0o" | "0O" | "0b" | "0B")
    ) {
        if value.bits() == 0 {
            return 1;
        }
        let shift = value.bits().saturating_sub(53);
        let top = (value >> shift).to_f64().unwrap_or(1.0);
        let log = pxfm::f_log10(top) + shift as f64 * std::f64::consts::LOG10_2;
        return log as u64 + 1;
    }
    (clean.trim_start_matches('0').len() as u64).max(1)
}

fn over_value(value: &BigUint, name: &str, cap: u64) -> Result<(), Refusal> {
    if *value <= BigUint::from(cap) {
        return Ok(());
    }
    Err(Refusal::ceiling(format!(
        "argument {value} to {name}() exceeds the limit of {cap}: computing it would take an \
         unbounded amount of time and memory"
    )))
}

/// Calls `each` with every integer literal inside a call to a capped function
/// and its argument position, and `end` when an argument closes.
fn walk_calls(
    tokens: &[Token],
    wanted: impl Fn(&Cap) -> bool,
    mut each: impl FnMut(&'static Cap, usize, &str, BigUint) -> Result<(), Refusal>,
    mut end: impl FnMut(&'static Cap, usize) -> Result<(), Refusal>,
) -> Result<(), Refusal> {
    for (i, tok) in tokens.iter().enumerate() {
        let Tok::Name(name) = &tok.kind else { continue };
        let Some(cap) = Cap::find(name).filter(|c| wanted(c)) else {
            continue;
        };
        if !matches!(tokens.get(i + 1).map(|t| &t.kind), Some(Tok::Op("("))) {
            continue; // a bare mention, not a call
        }
        let (mut position, mut depth) = (0, 0);
        for next in &tokens[i + 1..] {
            match &next.kind {
                Tok::Op("(") => depth += 1,
                Tok::Op(")") => {
                    depth -= 1;
                    if depth == 0 {
                        end(cap, position)?;
                        break;
                    }
                }
                Tok::Op(",") if depth == 1 => {
                    end(cap, position)?;
                    position += 1;
                }
                Tok::Number(text) => {
                    if let Some(value) = literal_int(text) {
                        each(cap, position, text, value)?;
                    }
                }
                _ => {}
            }
        }
    }
    Ok(())
}

/// `_heavy_call_violation`.
fn heavy_literals(tokens: &[Token]) -> Result<(), Refusal> {
    walk_calls(
        tokens,
        |c| c.heavy,
        |cap, position, _, value| match cap.at(position) {
            Some((_, limit)) => over_value(&value, cap.name, limit),
            None => Ok(()),
        },
        |_, _| Ok(()),
    )
}

/// `_oversized_call_arg_violation`.
fn combined_literals(tokens: &[Token]) -> Result<(), Refusal> {
    // One call at a time, as Python does: a nested call's literals belong to
    // the outer argument on the outer pass and to its own on the inner one.
    let literals = std::cell::RefCell::new(Vec::<(BigUint, u64)>::new());
    walk_calls(
        tokens,
        // `N`, `series` and `fps` are bounded only past position 0, and
        // Python's pass looks names up in the position-0 table.
        |c| c.positions.first().is_some_and(|(p, _, _)| *p == 0),
        |_, _, text, value| {
            let digits = literal_digits(text, &value);
            literals.borrow_mut().push((value, digits));
            Ok(())
        },
        |cap, position| {
            let found = std::mem::take(&mut *literals.borrow_mut());
            let Some((kind, limit)) = cap.at(position) else {
                return Ok(());
            };
            let name = cap.name;
            match (kind, found.as_slice()) {
                (_, []) => Ok(()),
                (Value, [(value, _)]) => over_value(value, name, limit),
                (Value, _) => Ok(()),
                (Digits, all) => {
                    let total: u64 = all.iter().map(|(_, d)| d).sum();
                    if total <= limit {
                        Ok(())
                    } else if all.len() == 1 {
                        Err(Refusal::ceiling(format!(
                            "an argument to {name}() has about {total} digits, over the limit of \
                             {limit}: computing it is not safely bounded"
                        )))
                    } else {
                        Err(Refusal::ceiling(format!(
                            "the sum of the literal digits combined in one argument to {name}() \
                             is about {total}, over the limit of {limit}: computing their product \
                             is not safely bounded"
                        )))
                    }
                }
            }
        },
    )
}

/// `_oversized_scientific_literal_violation`.
fn exponents(tokens: &[Token]) -> Result<(), Refusal> {
    for tok in tokens {
        let Tok::Number(text) = &tok.kind else {
            continue;
        };
        if matches!(text.get(..2), Some("0x" | "0X" | "0o" | "0O" | "0b" | "0B")) {
            continue;
        }
        let Some((_, exp)) = text.split_once(['e', 'E']) else {
            continue;
        };
        let digits: String = exp.chars().filter(char::is_ascii_digit).collect();
        let magnitude: BigUint = digits.parse().unwrap_or_default();
        if magnitude > BigUint::from(MAX_NUMERIC_DIGITS) {
            return Err(Refusal::ceiling(format!(
                "the exponent of '{text}' has a magnitude of {magnitude}, over the limit of \
                 {MAX_NUMERIC_DIGITS}: constructing it is not safely bounded"
            )));
        }
    }
    Ok(())
}
