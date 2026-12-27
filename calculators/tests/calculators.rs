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
