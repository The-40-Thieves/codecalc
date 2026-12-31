//! Answers that hold without Python to compare with: the examples in the tool
//! descriptions, and the inputs that broke something while this was written.

use codecalc_calculators::{Object, Value, calc_exact, call, call_json, compare_threshold};

fn text(result: &Object, key: &str) -> String {
    match result.get(key) {
        Some(Value::Str(s)) => s.clone(),
        other => format!("{other:?}"),
    }
}

#[test]
fn arithmetic_is_exact() {
    for (expr, value) in [
        ("2**64 - 1", "18446744073709551615"),
        ("comb(52,5)", "2598960"),
        ("0xff & 0x0f", "15"),
        ("0.1 + 0.2", "3/10"),
        ("sqrt(1/4)", "1/2"),
        ("4**0.5 + 8**(1/3)", "4"),
        ("7//2 + 1", "4"),
        ("-7//2", "-4"),
    ] {
        let out = calc_exact(expr);
        assert_eq!(text(&out, "value"), value, "{expr}");
    }
    assert_eq!(
        calc_exact("0.1 + 0.2 == 0.3").get("value"),
        Some(&true.into())
    );
}

#[test]
fn an_approximation_says_so() {
    let out = calc_exact("sin(1) + pi");
    assert_eq!(out.get("exact"), Some(&false.into()));
    let names = Value::List(vec!["sin".into(), "pi".into()]);
    assert_eq!(out.get("approximated"), Some(&names));
}

#[test]
fn a_threshold_reports_the_shortfall() {
    let out = compare_threshold("1/25", ">", "0.05");
    assert_eq!(out.get("holds"), Some(&false.into()));
    assert_eq!(text(&out, "shortfall"), "1/100");
    assert_eq!(out.get("exact"), None);
}

#[test]
fn a_threshold_on_an_approximated_side_is_not_exact() {
    let out = compare_threshold("pi", ">", "sin(3)");
    assert_eq!(out.get("exact"), Some(&false.into()));
    let names = Value::List(vec!["sin".into(), "pi".into()]);
    assert_eq!(out.get("approximated"), Some(&names));
    let note = text(&out, "note");
    assert_eq!(
        note,
        "sin has no exact rational form, and pi is irrational; the values used are binary64 \
         approximations, so this result is NOT exact"
    );
}

#[test]
fn work_is_bounded_before_it_starts() {
    for expr in [
        "9**9**9",
        "factorial(10**9)",
        "comb(10**12, 10**11)",
        "factorial(10**7) % 7",
        "round(1/3, 10**9)",
        "1 << 10**9",
        "1e999999999",
    ] {
        let out = calc_exact(expr);
        assert_eq!(text(&out, "code"), "resource_exhausted", "{expr}");
    }
}

#[test]
fn nothing_but_arithmetic_gets_through() {
    for expr in [
        "__import__('os')",
        "x.y",
        "lambda: 1",
        "[1]",
        "'a'",
        "a := 1",
    ] {
        let out = calc_exact(expr);
        assert_eq!(text(&out, "code"), "permission_denied", "{expr}");
    }
}

#[test]
fn a_number_json_cannot_write_is_null() {
    let out = call("float_repr", r#"{"x": 1.7976931348623157e308}"#);
    assert_eq!(out.get("next"), Some(&f64::INFINITY.into()));
    assert!(out.to_json().contains(r#""next":null"#));
}

#[test]
fn deep_nesting_is_refused_or_answered() {
    let nested = |n: usize| format!("{}1{}", "(".repeat(n), ")".repeat(n));
    assert!(calc_exact(&nested(199)).is_ok());
    assert!(!calc_exact(&nested(500)).is_ok());
    assert!(calc_exact(&format!("{}1", "-".repeat(1_999))).is_ok());
    assert!(!call_json(&"[".repeat(100_000)).is_ok());
}

/// How long `calc_exact` takes, and what it says.
fn timed(expr: &str) -> (std::time::Duration, Object) {
    let start = std::time::Instant::now();
    let out = calc_exact(expr);
    (start.elapsed(), out)
}

/// Compared with the work the expression cannot avoid, so that the bound holds
/// on a slow machine and in a debug build.
fn assert_little_more_than(expr: &str, base: &str) -> Object {
    let (floor, _) = timed(base);
    let (took, out) = timed(expr);
    let limit = floor * 4 + std::time::Duration::from_secs(1);
    assert!(took < limit, "{took:?} against {floor:?} for {expr:.60}");
    out
}

#[test]
fn the_logarithm_of_a_huge_integer_costs_no_reduction() {
    for (name, value) in [
        ("log", "3483468550799189/1000000000"),
        ("log2", "2512791401665327/500000000"),
    ] {
        let out = assert_little_more_than(
            &format!("{name}(factorial(3*10**5))"),
            "factorial(3*10**5)%7",
        );
        assert_eq!(text(&out, "value"), value, "{name}");
    }
}

#[test]
fn rounding_strips_factors_in_bulk() {
    let product = [".5**9999"; 100].join("*");
    let out = assert_little_more_than(&format!("round({product},9999999)"), &product);
    assert_eq!(text(&out, "code"), "resource_exhausted");
}

/// Digits from a fixed seed.
fn digits(count: usize, base: u32) -> String {
    let mut state = 0x2545_f491_4f6c_dd1du64;
    (0..count)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            char::from_digit((state % u64::from(base)) as u32, base).unwrap()
        })
        .collect()
}

#[test]
fn a_long_fraction_is_refused_before_it_is_reduced() {
    let value = format!("0.{}", digits(200_000, 36));
    let start = std::time::Instant::now();
    let out = codecalc_calculators::radix_convert(&value, 36, 2);
    assert_eq!(text(&out, "code"), "resource_exhausted");
    assert!(start.elapsed().as_secs() < 30, "{:?}", start.elapsed());
    // A long one whose reduction is cheap still answers.
    let out = codecalc_calculators::radix_convert(&format!("0.{}", digits(2_000, 36)), 36, 2);
    assert!(out.is_ok());
}

#[test]
fn a_truth_table_too_large_to_write_is_refused() {
    let table = |name: &dyn Fn(usize) -> String| {
        let names: Vec<String> = (0..16).map(name).collect();
        codecalc_calculators::truth_table(&names.join(" or "))
    };
    let long = |i: usize| "\u{20000}".repeat(110) + &"\u{20100}".repeat(i + 1);
    assert_eq!(text(&table(&long), "code"), "resource_exhausted");
    let short = table(&|i| format!("variable{i}"));
    assert_eq!(short.get("row_count"), Some(&65_536u64.into()));
}

#[test]
fn a_list_has_a_limit() {
    let most = vec![1.0; 1_000_000];
    let over = vec![1.0; 1_000_001];
    for tool in [
        codecalc_calculators::calc_stats,
        codecalc_calculators::percentiles,
    ] {
        assert!(tool(&most).is_ok());
        assert_eq!(text(&tool(&over), "code"), "resource_exhausted");
    }
}

#[test]
fn a_request_over_16_mib_is_refused_before_it_is_read() {
    const LIMIT: usize = 16 * 1024 * 1024;
    // Not JSON: a request that was parsed would be a validation error.
    let long = "[".repeat(LIMIT + 1);
    for out in [call_json(&long), call("calc_stats", &long)] {
        assert_eq!(
            text(&out, "code"),
            "resource_exhausted",
            "{}",
            out.to_json()
        );
    }
    // The limit itself is allowed.
    let mut request = r#"{"tool": "data_sizes", "args": {"n": 1}}"#.to_owned();
    request.push_str(&" ".repeat(LIMIT - request.len()));
    assert!(call_json(&request).is_ok());
    let mut args = r#"{"n": 1}"#.to_owned();
    args.push_str(&" ".repeat(LIMIT - args.len()));
    assert!(call("data_sizes", &args).is_ok());
}

#[test]
fn a_chance_far_past_what_python_can_finish_is_zero() {
    let out = call_json(
        r#"{"tool": "collision_probability", "args": {"items": 2, "bits": "1000000000000000000000000000000"}}"#,
    );
    assert_eq!(
        out.get("probability"),
        Some(&0.0.into()),
        "{}",
        out.to_json()
    );
    assert_eq!(out.get("percent"), Some(&0.0.into()), "{}", out.to_json());
}

#[test]
fn a_combining_mark_is_not_a_letter() {
    for expression in ["\u{5b0}", "a\u{5b0} and b", "x\u{2160}"] {
        let out = codecalc_calculators::truth_table(expression);
        if expression == "x\u{2160}" {
            assert!(out.is_ok(), "a numeral may follow a letter");
        } else {
            assert_eq!(text(&out, "code"), "validation", "{}", out.to_json());
        }
    }
}

#[test]
fn zero_times_any_power_of_ten_is_zero() {
    for zero in [
        "0e10001",
        "-0e10001",
        "0e-10001",
        "0.0e99999999999999999999",
    ] {
        let out = codecalc_calculators::percentage(zero, "1");
        assert_eq!(text(&out, "share"), "0/1", "{}", out.to_json());
    }
}

#[test]
fn a_refused_exponent_is_not_made_up() {
    for part in [
        "1e99999999999999999999",
        "1e-99999999999999999999",
        "1e10001",
    ] {
        let out = codecalc_calculators::percentage(part, "1");
        assert_eq!(
            text(&out, "error"),
            "an exponent over the limit of 10000 is too large to write out"
        );
    }
}

#[test]
fn the_log_of_a_huge_negative_fraction_fails_as_python_does() {
    let out = codecalc_calculators::calc_exact("log(-(10**400+1)/3)");
    assert_eq!(
        text(&out, "error"),
        "integer division result too large for a float"
    );
}

#[test]
fn a_table_that_fits_is_not_refused() {
    // 16 names of 354 bytes: 31.7 MiB of rows, since half the values are true.
    let mut names: Vec<String> = (0..15).map(|i| format!("v{i:020}")).collect();
    names.push("w".repeat(39));
    let out = codecalc_calculators::truth_table(&names.join(" and "));
    assert!(out.is_ok(), "{}", text(&out, "error"));
    assert!(out.to_json().len() <= 32 * 1024 * 1024);
}

#[test]
fn the_text_around_a_table_counts_toward_its_limit() {
    // The rows alone just fit in 32 MiB. The rest of the answer does not.
    let mut names: Vec<String> = (0..15).map(|i| format!("v{i:020}")).collect();
    names.push("w".repeat(44));
    let out = codecalc_calculators::truth_table(&names.join(" and "));
    assert_eq!(text(&out, "code"), "resource_exhausted");
}

#[test]
fn a_variable_called_result_is_counted_once() {
    let mut names: Vec<String> = (0..14).map(|i| format!("v{i:020}")).collect();
    names.extend(["w".repeat(72), "result".into()]);
    let out = codecalc_calculators::truth_table(&names.join(" and "));
    assert!(out.is_ok(), "{}", text(&out, "error"));
    let length = out.to_json().len();
    assert!((31 << 20..=32 << 20).contains(&length), "{length}");
}

#[test]
fn an_accent_on_its_own_is_shown_as_python_shows_it() {
    for (mark, shown) in [
        ("\u{301}", "'\u{301}'"),
        ("\u{20dd}", "'\u{20dd}'"),
        ("\u{200b}", "'\\u200b'"),
    ] {
        let out = codecalc_calculators::truth_table(mark);
        let want = format!("parse error: unexpected character {shown} at position 0");
        assert_eq!(text(&out, "error"), want);
    }
}

#[test]
fn a_cap_is_not_slipped_past_with_a_line_break() {
    // Python's screen misses a call whose `(` is on the next line. Kept strict.
    for expr in ["(factorial\n(1464))", "(factorial # one\n(1464))"] {
        let out = codecalc_calculators::calc_exact(expr);
        assert_eq!(
            text(&out, "code"),
            "resource_exhausted",
            "{}",
            out.to_json()
        );
    }
}
