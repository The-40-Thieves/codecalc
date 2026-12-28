//! Times the expressions that cost the most for their length, to keep
//! `Budget::LIMIT` near a second: `cargo run --release --example worst`.

use std::time::Instant;

fn main() {
    let repeat = |unit: &str, n: usize, join: &str| vec![unit; n].join(join);
    let mut slowest = 0.0f64;
    for (label, expr) in [
        ("fractions added", repeat("1.1**9999", 198, "+")),
        ("fractions multiplied", repeat("1.1**9999", 198, "*")),
        ("integers multiplied", repeat("3**9999", 240, "*")),
        ("differences", repeat("3**9999/7**9999", 120, "-")),
        ("remainders", repeat("7**9999", 118, "%3**9999*")),
        ("shifts", repeat("(3**9999<<9999)", 120, "*") + "%7"),
        ("factorial", "factorial(5*10**5)%7".into()),
        ("binomial", "comb(10**5, 5*10**4)%7".into()),
        ("binomial, too large", "comb(10**6, 5*10**5)%7".into()),
        ("factorial, too large", "factorial(10**7)%7".into()),
        ("factorials", repeat("factorial(4*10**4)", 90, "*") + "%7"),
        ("permutations", "perm(10**400, 4000)%7".into()),
        ("square roots", repeat("sqrt((3**9999)**2)", 105, "*")),
        (
            "gcd",
            format!("gcd({})%7", repeat("3**9999*7**9999", 120, ",")),
        ),
        (
            "lcm",
            format!(
                "lcm({})",
                (2..400)
                    .map(|i| format!("{i}**2999+1"))
                    .collect::<Vec<_>>()
                    .join(",")
                    .get(..1980)
                    .unwrap_or("")
                    .trim_end_matches(|c| c != ',')
                    .trim_end_matches(',')
            ),
        ),
        ("rounding", repeat("round(3**9999/7**9999,9999)", 70, "+")),
        ("powers of fractions", repeat("(1/3+1/7)**9999", 120, "+")),
        ("logarithm", "log(factorial(3*10**5))".into()),
        ("logarithms", repeat("log(factorial(10**5))", 5, "+")),
        ("logarithm base 2", "log2(factorial(3*10**5))".into()),
        (
            "round, many places",
            format!("round({},9999999)", repeat(".5**9999", 100, "*")),
        ),
        (
            "comparison",
            format!("{} < 1", repeat("(3**9999/7**9999)", 110, "*")),
        ),
    ] {
        slowest = slowest.max(time(label, || codecalc_calculators::calc_exact(&expr)));
    }
    let long = |base: u32, count: u32| {
        let digit = |i: u32| char::from_digit((i * 7919 + i / 7) % base, base);
        format!("0.{}", (0..count).filter_map(digit).collect::<String>())
    };
    let names: Vec<String> = (0..16)
        .map(|i| "\u{20000}".repeat(110) + &"\u{20100}".repeat(i + 1))
        .collect();
    let numbers = vec![1.5; 1_000_001];
    for (label, call) in [
        (
            "radix, long fraction",
            &(|| codecalc_calculators::radix_convert(&long(36, 200_000), 36, 2))
                as &dyn Fn() -> codecalc_calculators::Object,
        ),
        ("radix, longest reduced", &|| {
            codecalc_calculators::radix_convert(&long(10, 180_000), 10, 16)
        }),
        ("truth table, long names", &|| {
            codecalc_calculators::truth_table(&names.join(" or "))
        }),
        ("statistics, too many", &|| {
            codecalc_calculators::calc_stats(&numbers)
        }),
        ("statistics, most", &|| {
            codecalc_calculators::calc_stats(&numbers[1..])
        }),
    ] {
        slowest = slowest.max(time(label, call));
    }
    println!("{slowest:7.3} s  slowest");
}

/// Runs one case, prints it and returns how long it took.
fn time(label: &str, call: impl Fn() -> codecalc_calculators::Object) -> f64 {
    let start = Instant::now();
    let out = call();
    let seconds = start.elapsed().as_secs_f64();
    let error = out.get("error").map_or("answered".into(), |e| e.to_json());
    println!(
        "{seconds:7.3} s  {label:<24} {}",
        error.get(..70).unwrap_or(&error)
    );
    seconds
}
