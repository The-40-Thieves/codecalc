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
