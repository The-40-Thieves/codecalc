//! Reads one `{"tool": ..., "args": {...}}` per line and writes one result per
//! line. `tests/differential.py` drives the crate through this. With `--tables`
//! it writes the tables copied from Python instead.

use std::io::{self, BufRead, BufWriter, Write};

fn main() -> io::Result<()> {
    let mut out = BufWriter::new(io::stdout().lock());
    if std::env::args().any(|a| a == "--tables") {
        return writeln!(out, "{}", codecalc_calculators::tables::dump().to_json());
    }
    for line in io::stdin().lock().lines() {
        writeln!(out, "{}", codecalc_calculators::call_json(&line?).to_json())?;
    }
    Ok(())
}
