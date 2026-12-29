//! The tables copied from Python, as JSON, so that `tests/differential.py`
//! can compare them with the originals. Not part of the public interface.

use crate::errors::{Code, MESSAGE_HINTS};
use crate::expr::function_names;
use crate::expr::screen::{CAPS, CapKind, DENIED_KEYWORDS, DENIED_OPS};
use crate::logic::{name_part, name_start};
use crate::unicode::is_mark;
use crate::value::{Object, Value};

fn words(list: &[&str]) -> Vec<Value> {
    list.iter().map(|w| (*w).into()).collect()
}

/// The characters `keep` accepts, as inclusive ranges of code points.
fn ranges(keep: fn(char) -> bool) -> Vec<Value> {
    let mut found: Vec<(u32, u32)> = Vec::new();
    for c in (0..=u32::from(char::MAX)).filter(|c| char::from_u32(*c).is_some_and(keep)) {
        match found.last_mut() {
            Some((_, last)) if *last + 1 == c => *last = c,
            _ => found.push((c, c)),
        }
    }
    found
        .into_iter()
        .map(|(a, b)| Value::List(vec![u64::from(a).into(), u64::from(b).into()]))
        .collect()
}

/// Everything that has to match `errors.py`, `safe_expr.py`, `exact.py` and
/// the tokenizer of `logic.py`, and the marks that Python prints as they are.
#[must_use]
pub fn dump() -> Object {
    let mut remedies = Object::new();
    for code in [
        Code::Validation,
        Code::RuntimeUnavailable,
        Code::Timeout,
        Code::ResourceExhausted,
        Code::PermissionDenied,
        Code::DependencyMissing,
        Code::WorkerFailure,
        Code::Internal,
    ] {
        remedies.set(code.as_str(), code.remedy());
    }
    let hints = MESSAGE_HINTS
        .iter()
        .map(|(needle, code)| Value::List(vec![(*needle).into(), code.as_str().into()]));
    let mut caps = Object::new();
    let mut heavy = Vec::new();
    for cap in CAPS {
        if cap.heavy {
            heavy.push(cap.name.into());
        }
        let mut positions = Object::new();
        for (position, kind, limit) in cap.positions {
            let kind = match kind {
                CapKind::Value => "value",
                CapKind::Digits => "digits",
            };
            positions.set(
                position.to_string(),
                vec![Value::from(kind), Value::from(*limit)],
            );
        }
        caps.set(cap.name, positions);
    }
    let mut out = Object::new();
    out.set("remedies", remedies);
    out.set("hints", hints.collect::<Vec<_>>());
    out.set("caps", caps);
    out.set("heavy", heavy);
    out.set("denied_keywords", words(DENIED_KEYWORDS));
    out.set("denied_ops", words(DENIED_OPS));
    out.set("functions", words(function_names()));
    out.set("name_start", ranges(name_start));
    out.set("name_part", ranges(name_part));
    out.set("marks", ranges(is_mark));
    out
}
