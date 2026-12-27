//! The result type: a small JSON value that keeps integers exact and prints
//! floats the way Python does.

use std::rc::Rc;

use num_bigint::{BigInt, BigUint};

use crate::pyfmt;

/// One JSON value.
#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    /// `null`.
    Null,
    /// `true` or `false`.
    Bool(bool),
    /// An integer of any size, written out in full. A JavaScript caller must
    /// not read one past 2^53 with a plain `JSON.parse`, which would round it.
    Int(BigInt),
    /// A double. A non-finite one is written as `null`, because JSON has no
    /// spelling for it.
    Float(f64),
    /// A string.
    Str(String),
    /// A list.
    List(Vec<Value>),
    /// An object, in insertion order.
    Object(Object),
}

/// A JSON object that keeps insertion order. Keys are reference counted
/// because a truth table repeats the same few names on up to 65,536 rows.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Object(Vec<(Rc<str>, Value)>);

impl Object {
    /// An empty object.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Sets `key`, replacing an earlier value in place.
    pub fn set(&mut self, key: impl Into<Rc<str>>, value: impl Into<Value>) {
        let key = key.into();
        let value = value.into();
        match self.0.iter_mut().find(|(k, _)| *k == key) {
            Some(slot) => slot.1 = value,
            None => self.0.push((key, value)),
        }
    }

    /// The value under `key`.
    #[must_use]
    pub fn get(&self, key: &str) -> Option<&Value> {
        self.0.iter().find(|(k, _)| &**k == key).map(|(_, v)| v)
    }

    /// The entries in insertion order.
    pub fn iter(&self) -> impl Iterator<Item = (&str, &Value)> {
        self.0.iter().map(|(k, v)| (&**k, v))
    }

    /// Whether the call succeeded.
    #[must_use]
    pub fn is_ok(&self) -> bool {
        matches!(self.get("ok"), Some(Value::Bool(true)))
    }

    /// The object as JSON text.
    #[must_use]
    pub fn to_json(&self) -> String {
        let mut out = String::new();
        write_object(self, &mut out);
        out
    }
}

impl Value {
    /// The value as JSON text.
    #[must_use]
    pub fn to_json(&self) -> String {
        let mut out = String::new();
        write(self, &mut out);
        out
    }
}

fn write(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Int(i) => out.push_str(&i.to_string()),
        Value::Float(f) if f.is_finite() => out.push_str(&pyfmt::float_repr(*f)),
        Value::Float(_) => out.push_str("null"),
        Value::Str(s) => write_str(s, out),
        Value::List(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write(item, out);
            }
            out.push(']');
        }
        Value::Object(o) => write_object(o, out),
    }
}

fn write_object(o: &Object, out: &mut String) {
    out.push('{');
    for (i, (k, v)) in o.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        write_str(k, out);
        out.push(':');
        write(v, out);
    }
    out.push('}');
}

fn write_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

macro_rules! from {
    ($($t:ty => |$v:ident| $e:expr),+ $(,)?) => {
        $(impl From<$t> for Value { fn from($v: $t) -> Self { $e } })+
    };
}

from! {
    bool => |v| Value::Bool(v),
    f64 => |v| Value::Float(v),
    i64 => |v| Value::Int(v.into()),
    u64 => |v| Value::Int(v.into()),
    u128 => |v| Value::Int(v.into()),
    i128 => |v| Value::Int(v.into()),
    usize => |v| Value::Int(v.into()),
    BigInt => |v| Value::Int(v),
    &BigInt => |v| Value::Int(v.clone()),
    BigUint => |v| Value::Int(v.into()),
    String => |v| Value::Str(v),
    &str => |v| Value::Str(v.to_owned()),
    Vec<Value> => |v| Value::List(v),
    Object => |v| Value::Object(v),
}

impl<T: Into<Value>> From<Option<T>> for Value {
    fn from(v: Option<T>) -> Self {
        v.map_or(Value::Null, Into::into)
    }
}
