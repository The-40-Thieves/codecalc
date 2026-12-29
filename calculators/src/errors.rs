//! The failing half of codecalc's result contract, ported from `codecalc/errors.py`.

use crate::value::{Object, Value};

/// A failure code. The wire names are the ones `codecalc/errors.py` defines.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Code {
    /// The arguments are wrong.
    Validation,
    /// A language runtime is missing. Only reachable through [`infer_code`].
    RuntimeUnavailable,
    /// The work took too long. Only reachable through [`infer_code`].
    Timeout,
    /// A size or work ceiling was hit.
    ResourceExhausted,
    /// The input asks for something this calculator never does.
    PermissionDenied,
    /// An optional package is missing. Only reachable through [`infer_code`].
    DependencyMissing,
    /// A session worker died. Only reachable through [`infer_code`].
    WorkerFailure,
    /// A defect in codecalc.
    Internal,
}

impl Code {
    /// The wire name.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Code::Validation => "validation",
            Code::RuntimeUnavailable => "runtime_unavailable",
            Code::Timeout => "timeout",
            Code::ResourceExhausted => "resource_exhausted",
            Code::PermissionDenied => "permission_denied",
            Code::DependencyMissing => "dependency_missing",
            Code::WorkerFailure => "worker_failure",
            Code::Internal => "internal",
        }
    }

    /// The generic next step for this code, word for word from `REMEDIES`.
    #[must_use]
    pub fn remedy(self) -> &'static str {
        match self {
            Code::Validation => "fix the arguments and retry; the message names the field",
            Code::RuntimeUnavailable => {
                "install the runtime, or call list_languages to see what this host has"
            }
            Code::Timeout => {
                "raise `timeout`, or reduce the work; a partial result is not returned"
            }
            Code::ResourceExhausted => {
                "raise the relevant ceiling (max_memory_mb, max_output_kb) or reduce the work"
            }
            Code::PermissionDenied => {
                "the path or operation is outside what this server permits; it will not succeed on retry"
            }
            Code::DependencyMissing => {
                "install the named extra; the message gives the exact pip command"
            }
            Code::WorkerFailure => {
                "the session is unusable — call session_stop and start a new one"
            }
            Code::Internal => "a defect in codecalc; the message is worth reporting verbatim",
        }
    }
}

/// `errors._MESSAGE_HINTS`: first match wins, compared in lowercase. The order
/// is part of the behavior, so `tests/differential.py` compares this list with
/// Python's through [`crate::tables`].
pub(crate) const MESSAGE_HINTS: &[(&str, Code)] = &[
    ("timed out", Code::Timeout),
    ("timeout", Code::Timeout),
    ("memory ceiling", Code::ResourceExhausted),
    ("memory", Code::ResourceExhausted),
    ("too long", Code::ResourceExhausted),
    ("too deeply nested", Code::ResourceExhausted),
    ("too many", Code::ResourceExhausted),
    ("resource limit", Code::ResourceExhausted),
    ("exceeded", Code::ResourceExhausted),
    ("stack overflow", Code::ResourceExhausted),
    ("not installed", Code::DependencyMissing),
    ("ships in the", Code::DependencyMissing),
    ("permission", Code::PermissionDenied),
    ("escapes", Code::PermissionDenied),
    ("outside", Code::PermissionDenied),
    ("refus", Code::PermissionDenied),
    ("worker", Code::WorkerFailure),
    ("session is", Code::WorkerFailure),
    ("desync", Code::WorkerFailure),
    ("runtime unavailable", Code::RuntimeUnavailable),
    ("not found in path", Code::RuntimeUnavailable),
    ("unknown language", Code::Validation),
    ("unknown session", Code::Validation),
    ("no such file", Code::Validation),
    ("no such directory", Code::Validation),
    ("parse error", Code::Validation),
    ("could not parse", Code::Validation),
    ("could not be tokenised", Code::Validation),
    ("sympify", Code::Validation),
    ("unexpected character", Code::Validation),
    ("invalid", Code::Validation),
    ("must be", Code::Validation),
    ("empty", Code::Validation),
    ("at least", Code::Validation),
    ("is zero", Code::Validation),
    ("negative", Code::Validation),
    (">=", Code::Validation),
    ("unknown", Code::Validation),
    ("when the argument is not real", Code::Validation),
    ("no algorithms are implemented", Code::Validation),
];

/// The code a message suggests, for a failure whose code was not chosen where
/// it was raised. `Internal` when nothing matches, as in Python.
#[must_use]
pub fn infer_code(message: &str) -> Code {
    let low = message.to_lowercase();
    MESSAGE_HINTS
        .iter()
        .find(|(needle, _)| low.contains(needle))
        .map_or(Code::Internal, |(_, code)| *code)
}

/// `errors.error_result`: a failure whose code was chosen where it was raised.
pub(crate) fn coded(code: Code, message: impl Into<String>) -> Object {
    coded_with(code, message, code.remedy())
}

/// [`coded`] with a remedy of its own.
pub(crate) fn coded_with(code: Code, message: impl Into<String>, remedy: &str) -> Object {
    let mut out = Object::new();
    out.set("ok", false);
    out.set("code", code.as_str());
    out.set("error", message.into());
    out.set("remedy", remedy);
    out
}

/// A failure with only a message, completed the way `errors.ensure_code`
/// completes one at the server boundary: the code is inferred, and says so.
pub(crate) fn uncoded(message: impl Into<String>) -> Object {
    let message = message.into();
    let code = infer_code(&message);
    let mut out = Object::new();
    out.set("ok", false);
    out.set("error", message);
    out.set("code", code.as_str());
    out.set("remedy", code.remedy());
    out.set("code_inferred", true);
    out
}

/// A refusal on its way out of a computation.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Refusal {
    pub code: Code,
    pub message: String,
}

impl Refusal {
    pub fn new(code: Code, message: impl Into<String>) -> Self {
        Refusal {
            code,
            message: message.into(),
        }
    }

    pub fn validation(message: impl Into<String>) -> Self {
        Self::new(Code::Validation, message)
    }

    pub fn ceiling(message: impl Into<String>) -> Self {
        Self::new(Code::ResourceExhausted, message)
    }

    pub fn into_object(self) -> Object {
        coded(self.code, self.message)
    }
}

impl From<Refusal> for Value {
    fn from(r: Refusal) -> Self {
        Value::Object(r.into_object())
    }
}
