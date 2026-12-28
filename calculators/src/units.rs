//! `data_sizes`, `human_duration` and `epoch_time`.

use num_bigint::{BigInt, BigUint};
use num_traits::Signed;

use crate::errors::{self, Code};
use crate::percent::rounding;
use crate::pyfmt;
use crate::ratio::Ratio;
use crate::value::Object;

/// A byte count in KiB to TiB and in KB to TB.
#[must_use]
pub fn data_sizes(n: &BigInt) -> Object {
    if n.is_negative() {
        return errors::uncoded(format!("n = {n} is negative; byte counts are >= 0"));
    }
    let scale = |base: u32, names: [&'static str; 4]| {
        let mut out = Object::new();
        for (power, name) in (1..).zip(names) {
            let unit = BigUint::from(base).pow(power);
            out.set(name, Ratio::new(n.clone(), unit).to_f64()?);
        }
        Some(out)
    };
    let binary = scale(1024, ["KiB", "MiB", "GiB", "TiB"]);
    let decimal = scale(1000, ["KB", "MB", "GB", "TB"]);
    let (Some(binary), Some(decimal)) = (binary, decimal) else {
        // Python raises OverflowError here.
        return errors::coded(
            Code::ResourceExhausted,
            "n is too large: its size in KB is past the largest double",
        );
    };
    let mut out = Object::new();
    out.set("ok", true);
    out.set("bytes", n);
    out.set("binary", binary);
    out.set("decimal", decimal);
    out
}

/// A span of seconds as `2d 3h 4m 5s`, with per-day and per-30-day rates.
#[must_use]
pub fn human_duration(seconds: f64) -> Object {
    if !seconds.is_finite() {
        return errors::uncoded(format!(
            "seconds = {} is not finite",
            pyfmt::float_repr(seconds)
        ));
    }
    if seconds < 0.0 {
        return errors::uncoded("negative duration");
    }
    let human = if seconds >= 2f64.powi(53) {
        format!(
            "~{}s (too large for an exact day/hour breakdown: a float64 carries ~15-17 \
             significant digits and this value needs more; per_day/per_30d below carry the \
             same limit)",
            pyfmt::sci6(seconds)
        )
    } else {
        breakdown(seconds)
    };
    let rate = |per: f64| {
        if seconds == 0.0 {
            0.0
        } else {
            pyfmt::round6(seconds / per)
        }
    };
    let mut out = Object::new();
    out.set("ok", true);
    out.set("seconds", seconds);
    out.set("human", human);
    out.set("per_day", rate(86_400.0));
    out.set("per_30d", rate(2_592_000.0));
    out.set("rounding", rounding(&["per_day", "per_30d"]));
    out
}

/// `seconds` must be below 2^53.
fn breakdown(seconds: f64) -> String {
    let mut left = seconds as u64;
    let mut parts = Vec::new();
    for (name, size) in [("d", 86_400), ("h", 3_600), ("m", 60), ("s", 1)] {
        // PARITY: a zero minute between hours and seconds is left out.
        if left >= size || name == "s" {
            parts.push(format!("{}{name}", left / size));
            left %= size;
        }
    }
    let micros = (seconds.fract() * 1_000_000.0).round_ties_even();
    let small = if micros >= 1000.0 {
        // PARITY: 0.9999999 s rounds up to "1000ms" and not to "1s".
        let millis = format!("{:.3}", micros / 1000.0);
        format!("{}ms", pyfmt::strip_zeros(&millis))
    } else if micros > 0.0 {
        format!("{micros}us")
    } else {
        return parts.join(" ");
    };
    if parts == ["0s"] {
        parts.clear();
    }
    parts.push(small);
    parts.join(" ")
}

/// The dates an epoch timestamp can mean in seconds, milliseconds,
/// microseconds and nanoseconds, as ISO 8601 in UTC. A reading outside about
/// 1973 to 2286 is left out.
#[must_use]
pub fn epoch_time(n: &str) -> Object {
    let Some(v) = pyfmt::parse_int(n) else {
        return errors::uncoded("epoch must be an integer");
    };
    if v.is_negative() {
        return errors::uncoded("negative epoch");
    }
    if v > BigInt::from(10u8).pow(21) {
        return errors::uncoded("implausibly large epoch");
    }
    let mut readings = Object::new();
    for (name, unit) in [
        ("seconds", 1u32),
        ("millis", 1_000),
        ("micros", 1_000_000),
        ("nanos", 1_000_000_000),
    ] {
        // Through a double, as in Python, so a nanosecond count keeps about a
        // microsecond.
        let secs = Ratio::new(v.clone(), unit.into()).to_f64().unwrap_or(0.0);
        if (1e8..=1e10).contains(&secs) {
            readings.set(name, iso_utc(secs));
        }
    }
    if readings.iter().next().is_none() {
        return errors::uncoded("no plausible unit found");
    }
    let mut out = Object::new();
    out.set("ok", true);
    out.set("input", v);
    out.set("interpretations", readings);
    out
}

/// `datetime.fromtimestamp(secs, tz=UTC).isoformat()` for the years
/// `epoch_time` lets through.
fn iso_utc(secs: f64) -> String {
    let mut whole = secs.trunc() as i64;
    let mut micros = (secs.fract() * 1e6).round_ties_even() as i64;
    if micros >= 1_000_000 {
        micros -= 1_000_000;
        whole += 1;
    }
    let (days, time) = (whole.div_euclid(86_400), whole.rem_euclid(86_400));
    // Days to a civil date, counting from 1 March 0000 so that a leap day ends
    // its year (Howard Hinnant's algorithm).
    let z = days + 719_468;
    let (era, doe) = (z.div_euclid(146_097), z.rem_euclid(146_097));
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    let fraction = if micros == 0 {
        String::new()
    } else {
        format!(".{micros:06}")
    };
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}{fraction}+00:00",
        time / 3_600,
        time / 60 % 60,
        time % 60
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dates_around_leap_days() {
        for (secs, want) in [
            (0.0, "1970-01-01T00:00:00+00:00"),
            (951_782_399.0, "2000-02-28T23:59:59+00:00"),
            (951_782_400.0, "2000-02-29T00:00:00+00:00"),
            (4_107_542_400.0, "2100-03-01T00:00:00+00:00"),
            (1_735_689_599.999_999_9, "2025-01-01T00:00:00+00:00"),
            (1_700_000_000.25, "2023-11-14T22:13:20.250000+00:00"),
        ] {
            assert_eq!(iso_utc(secs), want);
        }
    }
}
