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
        (
            "comparison",
            format!("{} < 1", repeat("(3**9999/7**9999)", 110, "*")),
        ),
    ] {
        let start = Instant::now();
        let out = codecalc_calculators::calc_exact(&expr);
        let seconds = start.elapsed().as_secs_f64();
        slowest = slowest.max(seconds);
        let error = out.get("error").map_or("answered".into(), |e| e.to_json());
        println!(
            "{seconds:7.3} s  {label:<22} {}",
            error.get(..70).unwrap_or(&error)
        );
    }
    println!("{slowest:7.3} s  slowest");
}
