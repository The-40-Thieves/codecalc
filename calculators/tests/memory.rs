//! How much memory one request can use, counted at the allocator so that the
//! number is the same on every machine. On its own in this file because the
//! counter sees the whole process.

// Counting allocations means being the allocator, which is an unsafe trait.
#![allow(unsafe_code)]

use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

use codecalc_calculators::{Object, call, call_json};

struct Counting;

static LIVE: AtomicUsize = AtomicUsize::new(0);
static PEAK: AtomicUsize = AtomicUsize::new(0);

// SAFETY: every call goes to `System` unchanged. `realloc` keeps its default,
// which allocates, copies and frees, so both blocks are counted while they live.
unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let live = LIVE.fetch_add(layout.size(), Relaxed) + layout.size();
        PEAK.fetch_max(live, Relaxed);
        unsafe { System.alloc(layout) }
    }

    unsafe fn dealloc(&self, at: *mut u8, layout: Layout) {
        LIVE.fetch_sub(layout.size(), Relaxed);
        unsafe { System.dealloc(at, layout) }
    }
}

#[global_allocator]
static ALLOCATOR: Counting = Counting;

const MIB: usize = 1024 * 1024;
const REQUEST: usize = 16 * MIB;
/// The most any request may use on top of its own text, the answer included.
/// README.md states it. What comes near it is an answer that quotes a text of
/// 16 MiB back.
const LIMIT: usize = 384 * MIB;
/// The most for a request made of many short items: a list or a lot of names.
const LIST_LIMIT: usize = 32 * MIB;

/// `head`, then `item` as often as fits a request of the largest size, then
/// `tail`.
fn filled(head: &str, item: &str, tail: &str) -> String {
    let count = (REQUEST - head.len() - tail.len()) / item.len();
    format!("{head}{}{tail}", item.repeat(count))
}

/// [`filled`] with a million members, each with a name of its own.
fn members(head: &str, tail: &str) -> String {
    let names: String = (0..1_000_000).map(|i| format!(r#","{i}":1"#)).collect();
    format!("{head}{names}{tail}")
}

/// The most memory in use at once during `run`, on top of what was in use.
fn peak(run: impl FnOnce()) -> usize {
    let before = LIVE.load(Relaxed);
    PEAK.store(before, Relaxed);
    run();
    PEAK.load(Relaxed) - before
}

#[test]
fn the_largest_request_stays_under_the_memory_limit() {
    let list = |item: &str| {
        let head = r#"{"tool":"calc_stats","args":{"nums":[0"#;
        filled(head, item, "]}}")
    };
    let text = |tool: &str, name: &str, item: &str| {
        let head = format!(r#"{{"tool":"{tool}","args":{{"{name}":""#);
        filled(&head, item, "\"}}")
    };
    // DEL is one byte, and five in an answer that quotes it.
    let quoted = "\u{7f}";
    let mut names: Vec<String> = (0..15).map(|i| format!("v{i:020}")).collect();
    names.push("w".repeat(39));
    let lists = [
        ("numbers", list(",1")),
        ("objects", list(r#",{"a":1}"#)),
        ("empty lists", list(",[]")),
        ("strings", list(r#","1""#)),
        (
            "nested lists",
            format!(
                r#"{{"tool":"calc_stats","args":{{"nums":{}{}}}}}"#,
                "[".repeat(8_000_000),
                "]".repeat(8_000_000)
            ),
        ),
        (
            "1,000,000 numbers",
            format!(
                r#"{{"tool":"calc_stats","args":{{"nums":[0{}]}}}}"#,
                ",1.2345678e-300".repeat(999_999)
            ),
        ),
        (
            "argument names",
            members(r#"{"tool":"calc_stats","args":{"nums":[1]"#, "}}"),
        ),
        (
            "names beside the tool",
            members(r#"{"tool":"calc_stats","args":{"nums":[1]}"#, "}"),
        ),
    ];
    let texts = [
        (
            "one long number",
            filled(r#"{"tool":"calc_stats","args":{"nums":[1,1"#, "9", "]}}"),
        ),
        // An escape makes the parser copy the name.
        (
            "one long name beside the tool",
            filled(
                r#"{"tool":"data_sizes","args":{"n":1},"a\n"#,
                "a",
                r#"":1}"#,
            ),
        ),
        (
            "one long argument name with an escape",
            filled(
                r#"{"tool":"data_sizes","args":{"n":1,"a\n"#,
                "a",
                r#"":1}}"#,
            ),
        ),
        (
            "one long argument name",
            filled(r#"{"tool":"calc_stats","args":{""#, quoted, "\":1}}"),
        ),
        ("one long tool name", filled(r#"{"tool":""#, quoted, "\"}")),
        ("mode", text("bits", "mode", quoted)),
        (
            "operation",
            filled(
                r#"{"tool":"bits","args":{"mode":"op","a":1,"b":1,"op":""#,
                quoted,
                "\"}}",
            ),
        ),
        (
            "operator",
            filled(
                r#"{"tool":"compare_threshold","args":{"a":"1","b":"1","op":""#,
                quoted,
                "\"}}",
            ),
        ),
        ("expression", text("calc_exact", "expr", "1")),
        ("escapes", text("calc_exact", "expr", "\\n")),
        ("digits to convert", text("radix_convert", "value", "9")),
        ("integer", text("data_sizes", "n", "9")),
        ("epoch", text("epoch_time", "n", "9")),
        (
            "part",
            filled(
                r#"{"tool":"percentage","args":{"total":"1","part":"0."#,
                "9",
                "\"}}",
            ),
        ),
        ("variables", text("truth_table", "expression", "a or ")),
        // Short, and the largest answer there is.
        (
            "truth table",
            format!(
                r#"{{"tool":"truth_table","args":{{"expression":"{}"}}}}"#,
                names.join(" and ")
            ),
        ),
    ];
    let mut over = Vec::new();
    let mut check = |name: &str, limit: usize, request: &str, run: &dyn Fn(&str) -> Object| {
        assert!(request.len() <= REQUEST, "{name}");
        let used = peak(|| println!("{name}: {:.70}", run(request).to_json()));
        println!("    {} MiB", used / MIB);
        if used > limit {
            over.push(format!("{name}: {} of {} MiB", used / MIB, limit / MIB));
        }
    };
    for (name, request) in &lists {
        check(name, LIST_LIMIT, request, &call_json);
    }
    for (name, request) in &texts {
        check(name, LIMIT, request, &call_json);
    }
    // `call` takes the arguments alone.
    let request = filled(r#"{"nums":[0"#, r#",{"a":1}"#, "]}");
    check("objects through call", LIST_LIMIT, &request, &|args| {
        call("percentiles", args)
    });
    assert!(over.is_empty(), "over the limit: {over:?}");
}
