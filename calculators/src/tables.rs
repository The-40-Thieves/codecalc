//! The tables copied from Python, as JSON, so that `tests/differential.py`
//! can compare them with the originals. Not part of the public interface.

use crate::errors::{Code, MESSAGE_HINTS};
use crate::expr::function_names;
use crate::expr::screen::{CAPS, CapKind, DENIED_KEYWORDS, DENIED_OPS};
use crate::value::{Object, Value};

fn words(list: &[&str]) -> Vec<Value> {
    list.iter().map(|w| (*w).into()).collect()
}

/// Everything that has to match `errors.py`, `safe_expr.py` and `exact.py`.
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
    out
}
