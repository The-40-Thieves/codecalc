//! codecalc's plain calculators in pure Rust.
//!
//! Fourteen of codecalc's MCP tools need nothing but arithmetic: exact
//! rationals, percentages, statistics, bases, bits, dates and truth tables.
//! This crate is those fourteen, with the results the Python server gives.
//! It compiles for a server and for a browser from the same source.
//!
//! Every function returns an [`Object`] with an `ok` field and never panics on
//! input it was given. A failure also carries `code`, `error` and `remedy`.
//!
//! ```
//! let sum = codecalc_calculators::calc_exact("0.1 + 0.2 == 0.3");
//! assert_eq!(sum.to_json(), r#"{"ok":true,"value":true,"type":"bool"}"#);
//! ```
//!
//! Two marks in the source matter to anyone changing it. `PARITY` is an answer
//! that looks odd and is kept because Python gives it. `DIFFERS` is one place
//! where this crate answers and Python does not, or the other way round.
//! `tests/differential.py` checks both kinds against the Python source.

mod api;
mod bits;
mod errors;
mod expr;
mod logic;
mod percent;
mod pyfmt;
mod radix;
mod ratio;
mod stats;
#[doc(hidden)]
pub mod tables;
mod unicode;
mod units;
mod value;
#[cfg(target_arch = "wasm32")]
mod wasm;

pub use num_bigint::BigInt;

pub use api::{TOOLS, call, call_json};
pub use bits::{BitsArgs, bits};
pub use errors::{Code, infer_code};
pub use expr::{calc_exact, compare_threshold};
pub use logic::truth_table;
pub use percent::{percent_change, percentage};
pub use radix::{float_repr, radix_convert};
pub use stats::{calc_stats, collision_probability, percentiles};
pub use units::{data_sizes, epoch_time, human_duration};
pub use value::{Object, Value};

/// Multiplies the work limit, for the whole process. Only for
/// `tests/differential.py`: the feature is off by default and the browser
/// build never has it.
#[cfg(all(feature = "test-budget", not(target_arch = "wasm32")))]
#[doc(hidden)]
pub fn set_work_limit_times(times: u64) {
    ratio::TIMES.store(times, std::sync::atomic::Ordering::Relaxed);
}
