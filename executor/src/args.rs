//! The argv parser for a run: flags in, plain values out.
//!
//! In the library target (not main.rs) for the same reason as `bounds`: the
//! cargo-fuzz target `executor/fuzz/fuzz_targets/parse_args.rs` can reach it here.
//! It reads no file, environment or clock.

use std::ffi::OsString;

/// Per-call resource limits (defaults applied by the caller).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Limits {
    pub timeout: u64,       // wall-clock seconds
    pub max_cpu: u64,       // RLIMIT_CPU seconds (0 = timeout + grace)
    pub max_memory_mb: u64, // RLIMIT_AS, 0 = 2 TiB default
    pub max_output_kb: u64, // stdout/stderr cap + FSIZE, 0 = 64 KiB
    pub no_net: bool,       // block network egress: seccomp filter, or LD_PRELOAD shim fallback
}

impl Default for Limits {
    fn default() -> Self {
        Limits {
            timeout: 10,
            max_cpu: 0,
            max_memory_mb: 0,
            max_output_kb: 0,
            no_net: false,
        }
    }
}

/// What a run was asked for. `stdin_file` is only the path: reading it is the
/// caller's job, and when present it replaces `stdin_data`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Args {
    pub lang: String,
    pub stdin_data: String,
    pub stdin_file: Option<String>,
    pub workdir: Option<String>,
    pub limits: Limits,
}

/// The arguments as text, or the error to answer with if one is not valid Unicode.
pub fn unicode_args(args: impl Iterator<Item = OsString>) -> Result<Vec<String>, String> {
    args.map(OsString::into_string)
        .collect::<Result<_, _>>()
        .map_err(|bad| {
            // Only its start: the argument can be a program's whole input.
            let start: String = bad.to_string_lossy().chars().take(100).collect();
            format!("an argument is not valid Unicode; it starts with {start:?}")
        })
}

/// Parse the arguments after the program name.
///
/// There is no error case, on purpose. An unknown argument is skipped, a flag
/// with no value after it is ignored, a number that does not parse becomes the
/// flag's default, and the last of a repeated flag wins. A caller that sent no
/// usable `--lang` is told so by `execute`.
///
/// The process limit is NOT measured here. Sizing RLIMIT_NPROC means walking
/// /proc for every process on the machine, and doing it during argument parsing
/// charged that cost to invocations that never spawn anything: `--lang
/// notalanguage` performed 6379 syscalls to produce a one-line error, ~11ms of
/// it system time on a box with 590 processes. It is measured lazily instead, at
/// the point a step is actually about to run, and cached for the rest of the
/// invocation. It stays on the parent side: pre_exec must be async-signal-safe
/// and cannot walk /proc.
pub fn parse_args(args: &[String]) -> Args {
    parse_with_others(args).0
}

/// `parse_args`, and with it the arguments that are neither a flag for a run nor
/// the value of one. `--probe` and its like are asked for only there: the same
/// text after `--stdin` is that program's input.
pub fn parse_with_others(args: &[String]) -> (Args, Vec<&str>) {
    let mut out = Args::default();
    let mut others = Vec::new();
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--lang" => {
                i += 1;
                if i < args.len() {
                    out.lang = args[i].clone();
                }
            }
            "--timeout" => {
                i += 1;
                if i < args.len() {
                    out.limits.timeout = args[i].parse().unwrap_or(10);
                }
            }
            "--max-cpu" => {
                i += 1;
                if i < args.len() {
                    out.limits.max_cpu = args[i].parse().unwrap_or(0);
                }
            }
            "--max-memory-mb" => {
                i += 1;
                if i < args.len() {
                    out.limits.max_memory_mb = args[i].parse().unwrap_or(0);
                }
            }
            "--max-output-kb" => {
                i += 1;
                if i < args.len() {
                    out.limits.max_output_kb = args[i].parse().unwrap_or(0);
                }
            }
            "--stdin" => {
                i += 1;
                if i < args.len() {
                    out.stdin_data = args[i].clone();
                }
            }
            "--stdin-file" => {
                // stdin too large for argv (E2BIG) — read from a file instead
                i += 1;
                if i < args.len() {
                    out.stdin_file = Some(args[i].clone());
                }
            }
            "--workdir" => {
                i += 1;
                if i < args.len() {
                    out.workdir = Some(args[i].clone());
                }
            }
            "--no-net" => {
                out.limits.no_net = true;
            }
            other => others.push(other),
        }
        i += 1;
    }
    (out, others)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(line: &[&str]) -> Args {
        parse_args(&line.iter().map(|s| s.to_string()).collect::<Vec<_>>())
    }

    /// The fuzz target sends well-formed numbers and checks they come back, so
    /// it cannot see what a bad one turns into. A timeout of 0 kills at once.
    #[test]
    fn a_number_that_does_not_parse_becomes_the_flags_default() {
        for bad in ["", "abc", "-1", "1.5", "18446744073709551616"] {
            let got = parse(&[
                "--timeout",
                bad,
                "--max-cpu",
                bad,
                "--max-memory-mb",
                bad,
                "--max-output-kb",
                bad,
            ]);
            let want = Limits {
                timeout: 10,
                max_cpu: 0,
                max_memory_mb: 0,
                max_output_kb: 0,
                no_net: false,
            };
            assert_eq!(got.limits, want, "{bad:?}");
        }
    }

    #[test]
    fn nothing_said_and_a_flag_with_no_value_both_leave_the_defaults() {
        let none = parse(&[]);
        assert_eq!(none.limits.timeout, 10);
        assert_eq!(
            (none.stdin_file.as_deref(), none.workdir.as_deref()),
            (None, None)
        );
        for flag in ["--timeout", "--workdir", "--stdin-file", "--lang", "--nope"] {
            assert_eq!(parse(&[flag]), none, "{flag}");
        }
    }

    #[test]
    fn a_flags_value_is_not_among_the_others() {
        let line = ["--stdin", "--probe", "--no-net", "--languages", "--lang"].map(String::from);
        let (args, others) = parse_with_others(&line);
        assert_eq!(args.stdin_data, "--probe");
        assert_eq!(others, ["--languages"]);
    }

    #[test]
    fn the_last_of_a_repeated_flag_wins() {
        let got = parse(&[
            "--timeout",
            "5",
            "--timeout",
            "7",
            "--lang",
            "a",
            "--lang",
            "b",
        ]);
        assert_eq!((got.limits.timeout, got.lang.as_str()), (7, "b"));
    }
}
