//! One entry point that takes a tool's name and its arguments as JSON, for
//! callers that are not Rust.

use num_bigint::BigInt;
use num_traits::ToPrimitive;
use serde_json::{Map, Value as Json};

use crate::bits::{BitsArgs, bits};
use crate::errors::{self, Code, Refusal};
use crate::pyfmt;
use crate::ratio::Ratio;
use crate::stats;
use crate::value::Object;

/// Every tool [`call`] answers, with its arguments. A `?` marks an optional one.
pub const TOOLS: &[(&str, &[&str])] = &[
    (
        "bits",
        &["mode", "n?", "align?", "a?", "op?", "b?", "width?"],
    ),
    ("calc_exact", &["expr"]),
    ("calc_stats", &["nums"]),
    ("collision_probability", &["items", "bits"]),
    ("compare_threshold", &["a", "op", "b"]),
    ("data_sizes", &["n"]),
    ("epoch_time", &["n"]),
    ("float_repr", &["x"]),
    ("human_duration", &["seconds"]),
    ("percent_change", &["from_value", "to_value"]),
    ("percentage", &["part", "total"]),
    ("percentiles", &["nums"]),
    ("radix_convert", &["value", "from_base?", "to_base?"]),
    ("truth_table", &["expression"]),
];

/// Requests, or the arguments given to [`call`], longer than this are refused
/// unread. Parsing takes many times the text's length in memory.
pub(crate) const MAX_REQUEST: usize = 16 * 1024 * 1024;

fn too_long(request: &str) -> Option<Object> {
    (request.len() > MAX_REQUEST).then(|| {
        Refusal::ceiling(format!(
            "the request is over the limit of {MAX_REQUEST} bytes"
        ))
        .into_object()
    })
}

struct Args<'a> {
    tool: &'a str,
    map: &'a Map<String, Json>,
}

impl Args<'_> {
    fn bad<T>(&self, name: &str, want: &str) -> Result<T, Refusal> {
        Err(Refusal::validation(format!(
            "{}: {name} must be {want}",
            self.tool
        )))
    }

    /// `None` when absent or null.
    fn get(&self, name: &str) -> Option<&Json> {
        self.map.get(name).filter(|v| !v.is_null())
    }

    fn need<T>(&self, name: &str, value: Option<T>) -> Result<T, Refusal> {
        value.ok_or_else(|| {
            Refusal::validation(format!("{}: missing required argument {name}", self.tool))
        })
    }

    fn optional_text(&self, name: &str) -> Result<Option<&str>, Refusal> {
        match self.get(name) {
            None => Ok(None),
            Some(Json::String(s)) => Ok(Some(s)),
            Some(_) => self.bad(name, "a string"),
        }
    }

    fn text(&self, name: &str) -> Result<&str, Refusal> {
        self.need(name, self.optional_text(name)?)
    }

    /// An integer as a JSON number, as a whole float, or as a string of
    /// digits, which is how a JavaScript caller passes one past 2^53.
    fn optional_int(&self, name: &str) -> Result<Option<BigInt>, Refusal> {
        const WANT: &str = "an integer";
        let text = match self.get(name) {
            None => return Ok(None),
            Some(Json::Number(n)) => n.to_string(),
            Some(Json::String(s)) => s.clone(),
            Some(_) => return self.bad(name, WANT),
        };
        if let Some(n) = pyfmt::parse_int(&text) {
            return Ok(Some(n));
        }
        let digits = pyfmt::strip(&text).trim_start_matches(['+', '-']);
        if digits.len() > 4_300 && digits.bytes().all(|b| b.is_ascii_digit()) {
            return Err(Refusal::ceiling(format!(
                "{}: {name} has more than 4300 digits",
                self.tool
            )));
        }
        match text.parse::<f64>() {
            Ok(x) if x.is_finite() && x.fract() == 0.0 => {
                Ok(Some(Ratio::from_f64(x).num().clone()))
            }
            _ => self.bad(name, WANT),
        }
    }

    fn int(&self, name: &str) -> Result<BigInt, Refusal> {
        self.need(name, self.optional_int(name)?)
    }

    fn base(&self, name: &str) -> Result<i64, Refusal> {
        let n = self.optional_int(name)?;
        // Anything outside i64 is out of range as a base too.
        Ok(n.map_or(10, |n| n.to_i64().unwrap_or(0)))
    }

    /// A number, or a string for the ones JSON has no spelling for:
    /// `"nan"`, `"inf"` and `"-inf"`.
    fn number(&self, name: &str, value: &Json) -> Result<f64, Refusal> {
        let text = match value {
            Json::Number(n) => n.to_string(),
            Json::String(s) => s.clone(),
            _ => return self.bad(name, "a number"),
        };
        match pyfmt::strip(&text).parse() {
            Ok(x) => Ok(x),
            Err(_) => self.bad(name, "a number"),
        }
    }

    fn float(&self, name: &str) -> Result<f64, Refusal> {
        self.number(name, self.need(name, self.get(name))?)
    }

    fn floats(&self, name: &str) -> Result<Vec<f64>, Refusal> {
        match self.need(name, self.get(name))? {
            // Refused here too, so that a long list is not converted first.
            Json::Array(items) => match stats::too_many(items.len()) {
                Some(refusal) => Err(refusal),
                None => items.iter().map(|v| self.number(name, v)).collect(),
            },
            _ => self.bad(name, "a list of numbers"),
        }
    }
}

/// Runs `tool` with `args`, a JSON object. Every outcome is an object with
/// `ok`, an unknown tool and malformed JSON included.
#[must_use]
pub fn call(tool: &str, args: &str) -> Object {
    if let Some(refusal) = too_long(args) {
        return refusal;
    }
    match serde_json::from_str(args) {
        Ok(Json::Object(map)) => dispatch(tool, &map).unwrap_or_else(Refusal::into_object),
        _ => errors::coded(Code::Validation, "the arguments must be a JSON object"),
    }
}

/// [`call`] for one JSON object `{"tool": ..., "args": {...}}`.
#[must_use]
pub fn call_json(request: &str) -> Object {
    if let Some(refusal) = too_long(request) {
        return refusal;
    }
    let Ok(Json::Object(request)) = serde_json::from_str(request) else {
        return errors::coded(Code::Validation, "the request must be a JSON object");
    };
    let empty = Map::new();
    match (request.get("tool"), request.get("args")) {
        (Some(Json::String(tool)), Some(Json::Object(args))) => dispatch(tool, args),
        (Some(Json::String(tool)), None) => dispatch(tool, &empty),
        _ => Err(Refusal::validation(
            "the request needs a tool name in `tool` and an object in `args`",
        )),
    }
    .unwrap_or_else(Refusal::into_object)
}

fn dispatch(tool: &str, map: &Map<String, Json>) -> Result<Object, Refusal> {
    let Some((_, known)) = TOOLS.iter().find(|(name, _)| *name == tool) else {
        return Err(Refusal::validation(format!(
            "unknown tool {}",
            pyfmt::str_repr(tool)
        )));
    };
    let is_known = |name: &&String| known.iter().any(|k| k.trim_end_matches('?') == *name);
    if let Some(extra) = map.keys().find(|name| !is_known(name)) {
        return Err(Refusal::validation(format!(
            "{tool}: unknown argument {}",
            pyfmt::str_repr(extra)
        )));
    }
    let args = Args { tool, map };
    Ok(match tool {
        "bits" => {
            let given = BitsArgs {
                n: args.optional_int("n")?,
                align: args.optional_int("align")?,
                a: args.optional_int("a")?,
                op: args.optional_text("op")?.map(str::to_owned),
                b: args.optional_int("b")?,
                width: args.optional_int("width")?,
            };
            bits(args.text("mode")?, &given)
        }
        "calc_exact" => crate::calc_exact(args.text("expr")?),
        "calc_stats" => crate::calc_stats(&args.floats("nums")?),
        "collision_probability" => {
            crate::collision_probability(&args.int("items")?, &args.int("bits")?)
        }
        "compare_threshold" => {
            crate::compare_threshold(args.text("a")?, args.text("op")?, args.text("b")?)
        }
        "data_sizes" => crate::data_sizes(&args.int("n")?),
        "epoch_time" => crate::epoch_time(args.text("n")?),
        "float_repr" => crate::float_repr(args.float("x")?),
        "human_duration" => crate::human_duration(args.float("seconds")?),
        "percent_change" => crate::percent_change(args.text("from_value")?, args.text("to_value")?),
        "percentage" => crate::percentage(args.text("part")?, args.text("total")?),
        "percentiles" => crate::percentiles(&args.floats("nums")?),
        "radix_convert" => crate::radix_convert(
            args.text("value")?,
            args.base("from_base")?,
            args.base("to_base")?,
        ),
        _ => crate::truth_table(args.text("expression")?),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn integers_past_2_53_arrive_whole() {
        for n in ["9007199254740993", "\"9007199254740993\""] {
            let out = call("data_sizes", &format!("{{\"n\": {n}}}"));
            assert!(out.to_json().contains("\"bytes\":9007199254740993"), "{n}");
        }
    }

    #[test]
    fn bad_requests_are_validation_errors() {
        for (tool, args) in [
            ("nope", "{}"),
            ("data_sizes", "{}"),
            ("data_sizes", "[1]"),
            ("data_sizes", "{\"n\": 1.5}"),
            ("data_sizes", "{\"n\": 1, \"m\": 2}"),
            ("calc_exact", "{\"expr\": 5}"),
            ("calc_stats", "{\"nums\": [1, true]}"),
        ] {
            let out = call(tool, args);
            assert_eq!(out.get("code"), Some(&"validation".into()), "{tool} {args}");
        }
    }

    #[test]
    fn every_listed_tool_is_dispatched() {
        for (tool, _) in TOOLS {
            let out = call(tool, "{}").to_json();
            assert!(out.contains(&format!("{tool}: missing")), "{out}");
        }
    }
}
