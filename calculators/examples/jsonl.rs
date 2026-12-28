//! Reads one `{"tool": ..., "args": {...}}` per line and writes one result per
//! line. `tests/differential.py` drives the crate through this. With `--tables`
//! it writes the tables copied from Python instead.

use std::io::{self, BufRead, BufWriter, Write};

fn main() -> io::Result<()> {
    let mut out = BufWriter::new(io::stdout().lock());
    if std::env::args().any(|a| a == "--tables") {
        writeln!(out, "{}", codecalc_calculators::tables::dump().to_json())?;
        return out.flush();
    }
    // Built with `--features test-budget`, it runs with a higher work limit.
    #[cfg(feature = "test-budget")]
    if let Some(times) = std::env::var("CODECALC_WORK_TIMES")
        .ok()
        .and_then(|t| t.parse().ok())
    {
        codecalc_calculators::set_work_limit_times(times);
    }
    for line in io::stdin().lock().lines() {
        writeln!(out, "{}", codecalc_calculators::call_json(&line?).to_json())?;
    }
    // Dropping the writer would lose a failed last write without a word.
    out.flush()
}
