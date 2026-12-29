//! One entry point that takes a tool's name and its arguments as JSON, for
//! callers that are not Rust.

use std::collections::BTreeMap;
use std::fmt;

use num_bigint::BigInt;
use num_traits::ToPrimitive;
use serde_core::de::{Deserializer as _, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde_json::Value as Json;
use serde_json::value::RawValue;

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
/// unread.
pub(crate) const MAX_REQUEST: usize = 16 * 1024 * 1024;

fn too_long(request: &str) -> Option<Object> {
    (request.len() > MAX_REQUEST).then(|| {
        Refusal::ceiling(format!(
            "the request is over the limit of {MAX_REQUEST} bytes"
        ))
        .into_object()
    })
}

/// The members of one JSON object. The values stay the text they were in the
/// request, because a tree of them takes up to 80 times the request's memory.
struct Members<'a> {
    /// The ones asked for. Of two with the same name the last counts.
    kept: BTreeMap<String, &'a str>,
    /// The first other name in order. The rest are not stored.
    other: Option<String>,
}

struct MembersNamed<F>(F);

impl<'de, F: Fn(&str) -> bool> Visitor<'de> for MembersNamed<F> {
    type Value = Members<'de>;

    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a JSON object")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Members<'de>, A::Error> {
        let mut found = Members {
            kept: BTreeMap::new(),
            other: None,
        };
        while let Some(name) = map.next_key::<String>()? {
            if (self.0)(&name) {
                found
                    .kept
                    .insert(name, map.next_value::<&RawValue>()?.get());
                continue;
            }
            map.next_value::<IgnoredAny>()?;
            if found.other.as_ref().is_none_or(|first| name < *first) {
                found.other = Some(name);
            }
        }
        Ok(found)
    }
}

/// `None` when `text` is not one JSON object.
fn members(text: &str, keep: impl Fn(&str) -> bool) -> Option<Members<'_>> {
    let mut json = serde_json::Deserializer::from_str(text);
    let found = json.deserialize_map(MembersNamed(keep)).ok()?;
    json.end().ok()?;
    Some(found)
}

/// A JSON value that is not a list or an object.
fn scalar(raw: &str) -> Option<Json> {
    if raw.starts_with(['[', '{']) {
        return None;
    }
    serde_json::from_str(raw).ok()
}

/// A number, or a string for the ones JSON has no spelling for:
/// `"nan"`, `"inf"` and `"-inf"`.
fn number(raw: &str) -> Option<f64> {
    let text = match scalar(raw)? {
        Json::Number(n) => n.to_string(),
        Json::String(s) => s,
        _ => return None,
    };
    pyfmt::strip(&text).parse().ok()
}

/// Reads a list of numbers and gives its length too. Past the limit, or once
/// one is not a number (then `None`), the rest is only counted.
struct Numbers;

impl<'de> Visitor<'de> for Numbers {
    type Value = (usize, Option<Vec<f64>>);

    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a list")
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut list: A) -> Result<Self::Value, A::Error> {
        let (mut count, mut nums) = (0, Some(Vec::new()));
        while let Some(raw) = list.next_element::<&RawValue>()? {
            count += 1;
            if count > stats::MAX_NUMBERS {
                continue;
            }
            nums = nums.and_then(|mut nums| {
                nums.push(number(raw.get())?);
                Some(nums)
            });
        }
        Ok((count, nums))
    }
}

struct Args<'a> {
    tool: &'a str,
    map: BTreeMap<String, &'a str>,
}

impl Args<'_> {
    fn bad<T>(&self, name: &str, want: &str) -> Result<T, Refusal> {
        Err(Refusal::validation(format!(
            "{}: {name} must be {want}",
            self.tool
        )))
    }

    /// `None` when absent or null.
    fn get(&self, name: &str) -> Option<&str> {
        self.map.get(name).copied().filter(|raw| *raw != "null")
    }

    fn need<T>(&self, name: &str, value: Option<T>) -> Result<T, Refusal> {
        value.ok_or_else(|| {
            Refusal::validation(format!("{}: missing required argument {name}", self.tool))
        })
    }

    fn optional_text(&self, name: &str) -> Result<Option<String>, Refusal> {
        match self.get(name).map(scalar) {
            None => Ok(None),
            Some(Some(Json::String(s))) => Ok(Some(s)),
            Some(_) => self.bad(name, "a string"),
        }
    }

    fn text(&self, name: &str) -> Result<String, Refusal> {
        self.need(name, self.optional_text(name)?)
    }

    /// An integer as a JSON number, as a whole float, or as a string of
    /// digits, which is how a JavaScript caller passes one past 2^53.
    fn optional_int(&self, name: &str) -> Result<Option<BigInt>, Refusal> {
        const WANT: &str = "an integer";
        let text = match self.get(name).map(scalar) {
            None => return Ok(None),
            Some(Some(Json::Number(n))) => n.to_string(),
            Some(Some(Json::String(s))) => s,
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

    fn float(&self, name: &str) -> Result<f64, Refusal> {
        match number(self.need(name, self.get(name))?) {
            Some(x) => Ok(x),
            None => self.bad(name, "a number"),
        }
    }

    fn floats(&self, name: &str) -> Result<Vec<f64>, Refusal> {
        let raw = self.need(name, self.get(name))?;
        let Ok((count, nums)) = serde_json::Deserializer::from_str(raw).deserialize_seq(Numbers)
        else {
            return self.bad(name, "a list of numbers");
        };
        match (stats::too_many(count), nums) {
            (Some(refusal), _) => Err(refusal),
            (None, Some(nums)) => Ok(nums),
            (None, None) => self.bad(name, "a number"),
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
    dispatch(tool, args).unwrap_or_else(Refusal::into_object)
}

/// [`call`] for one JSON object `{"tool": ..., "args": {...}}`.
#[must_use]
pub fn call_json(request: &str) -> Object {
    if let Some(refusal) = too_long(request) {
        return refusal;
    }
    let Some(Members { kept, .. }) = members(request, |name| matches!(name, "tool" | "args"))
    else {
        return errors::coded(Code::Validation, "the request must be a JSON object");
    };
    let args = kept.get("args").copied().unwrap_or("{}");
    match kept.get("tool").map(|raw| scalar(raw)) {
        Some(Some(Json::String(tool))) if args.starts_with('{') => dispatch(&tool, args),
        _ => Err(Refusal::validation(
            "the request needs a tool name in `tool` and an object in `args`",
        )),
    }
    .unwrap_or_else(Refusal::into_object)
}

fn dispatch(tool: &str, args: &str) -> Result<Object, Refusal> {
    let known = TOOLS.iter().find(|(name, _)| *name == tool);
    let is_known = |name: &str| {
        known.is_some_and(|(_, args)| args.iter().any(|k| k.trim_end_matches('?') == name))
    };
    let Some(found) = members(args, is_known) else {
        return Err(Refusal::validation("the arguments must be a JSON object"));
    };
    if known.is_none() {
        return Err(Refusal::validation(format!(
            "unknown tool {}",
            pyfmt::str_repr(tool)
        )));
    }
    if let Some(extra) = found.other {
        return Err(Refusal::validation(format!(
            "{tool}: unknown argument {}",
            pyfmt::str_repr(&extra)
        )));
    }
    let args = Args {
        tool,
        map: found.kept,
    };
    Ok(match tool {
        "bits" => {
            let given = BitsArgs {
                n: args.optional_int("n")?,
                align: args.optional_int("align")?,
                a: args.optional_int("a")?,
                op: args.optional_text("op")?,
                b: args.optional_int("b")?,
                width: args.optional_int("width")?,
            };
            bits(&args.text("mode")?, &given)
        }
        "calc_exact" => crate::calc_exact(&args.text("expr")?),
        "calc_stats" => crate::calc_stats(&args.floats("nums")?),
        "collision_probability" => {
            crate::collision_probability(&args.int("items")?, &args.int("bits")?)
        }
        "compare_threshold" => {
            crate::compare_threshold(&args.text("a")?, &args.text("op")?, &args.text("b")?)
        }
        "data_sizes" => crate::data_sizes(&args.int("n")?),
        "epoch_time" => crate::epoch_time(&args.text("n")?),
        "float_repr" => crate::float_repr(args.float("x")?),
        "human_duration" => crate::human_duration(args.float("seconds")?),
        "percent_change" => {
            crate::percent_change(&args.text("from_value")?, &args.text("to_value")?)
        }
        "percentage" => crate::percentage(&args.text("part")?, &args.text("total")?),
        "percentiles" => crate::percentiles(&args.floats("nums")?),
        "radix_convert" => crate::radix_convert(
            &args.text("value")?,
            args.base("from_base")?,
            args.base("to_base")?,
        ),
        _ => crate::truth_table(&args.text("expression")?),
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
    fn a_request_is_read_as_json_reads_it() {
        for (tool, args, want) in [
            // The last of two members with one name counts.
            ("data_sizes", r#"{"n": 1, "n": 2}"#, r#""bytes":2,"#),
            ("data_sizes", r#"{"\u006e": 3}"#, r#""bytes":3,"#),
            (
                "data_sizes",
                r#"{"n": null}"#,
                "missing required argument n",
            ),
            (
                "data_sizes",
                r#"{"n": 1, "z": 1, "y": 1}"#,
                "unknown argument 'y'",
            ),
            ("data_sizes", r#"{"n": 1} 2"#, "must be a JSON object"),
            ("data_sizes", r#"{"n": 1, "z": [}"#, "must be a JSON object"),
            ("calc_stats", r#"{"nums": [1, "3"]}"#, r#""mean":2.0"#),
            (
                "calc_stats",
                r#"{"nums": [1, [3]]}"#,
                "nums must be a number",
            ),
            (
                "calc_stats",
                r#"{"nums": {"a": 1}}"#,
                "must be a list of numbers",
            ),
            (
                "calc_exact",
                r#"{"expr": "\ud800"}"#,
                "expr must be a string",
            ),
        ] {
            let out = call(tool, args).to_json();
            assert!(out.contains(want), "{args}: {out}");
        }
        for (request, want) in [
            (
                r#"{"args": {"n": 1}, "tool": "data_sizes"}"#,
                r#""bytes":1,"#,
            ),
            (r#"{"tool": "data_sizes"}"#, "missing required argument n"),
            (
                r#"{"tool": "data_sizes", "args": null}"#,
                "an object in `args`",
            ),
            (r#"{"tool": 5, "args": {}}"#, "an object in `args`"),
            ("[]", "the request must be a JSON object"),
        ] {
            let out = call_json(request).to_json();
            assert!(out.contains(want), "{request}: {out}");
        }
    }

    #[test]
    fn a_list_over_the_limit_is_counted_whatever_is_in_it() {
        let args = format!(r#"{{"nums": [{{}}{}]}}"#, ",1".repeat(1_000_004));
        let out = call("calc_stats", &args).to_json();
        assert!(out.contains("1000005 numbers are over the limit"), "{out}");
    }

    #[test]
    fn every_listed_tool_is_dispatched() {
        for (tool, _) in TOOLS {
            let out = call(tool, "{}").to_json();
            assert!(out.contains(&format!("{tool}: missing")), "{out}");
        }
    }
}
