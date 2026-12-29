#![no_main]

use codecalc_exec::args::{Args, Limits, parse_args};
use libfuzzer_sys::fuzz_target;

const FLAGS: [&str; 9] = [
    "--lang",
    "--timeout",
    "--max-cpu",
    "--max-memory-mb",
    "--max-output-kb",
    "--stdin",
    "--stdin-file",
    "--workdir",
    "--no-net",
];

// Input layout: four limits (8 bytes each, little-endian u64), one byte whose low
// bit is no_net, then NUL-separated strings.
//
// The strings are used twice. As a command line of their own, where a one-byte
// string picks a flag so that the fuzzer reaches the flags without spelling them:
// that must never panic. And as the values of a well-formed command line, which
// must come back exactly as it went in.
fuzz_target!(|data: &[u8]| {
    if data.len() < 33 {
        return;
    }
    let (head, body) = data.split_at(33);
    let number = |i: usize| u64::from_le_bytes(head[i * 8..i * 8 + 8].try_into().unwrap());
    let strings: Vec<String> = body
        .split(|b| *b == 0)
        .map(|s| String::from_utf8_lossy(s).into_owned())
        .collect();

    let argv: Vec<String> = strings
        .iter()
        .map(|s| match s.as_bytes() {
            [b] => FLAGS[*b as usize % FLAGS.len()].to_string(),
            _ => s.clone(),
        })
        .collect();
    let any = parse_args(&argv);
    assert!(
        !any.limits.no_net || argv.iter().any(|a| a == "--no-net"),
        "no_net was turned on by nothing"
    );

    let mut value = strings.into_iter();
    let sent = Args {
        lang: value.next().unwrap_or_default(),
        stdin_data: value.next().unwrap_or_default(),
        stdin_file: value.next(),
        workdir: value.next(),
        limits: Limits {
            timeout: number(0),
            max_cpu: number(1),
            max_memory_mb: number(2),
            max_output_kb: number(3),
            no_net: head[32] & 1 == 1,
        },
    };
    let mut argv: Vec<String> = Vec::new();
    let mut push = |flag: &str, v: String| argv.extend([flag.to_string(), v]);
    push("--lang", sent.lang.clone());
    push("--timeout", sent.limits.timeout.to_string());
    push("--max-cpu", sent.limits.max_cpu.to_string());
    push("--max-memory-mb", sent.limits.max_memory_mb.to_string());
    push("--max-output-kb", sent.limits.max_output_kb.to_string());
    push("--stdin", sent.stdin_data.clone());
    if let Some(path) = &sent.stdin_file {
        push("--stdin-file", path.clone());
    }
    if let Some(dir) = &sent.workdir {
        push("--workdir", dir.clone());
    }
    if sent.limits.no_net {
        argv.push("--no-net".to_string());
    }
    assert_eq!(parse_args(&argv), sent);
});
