//! How the built binary reads its command line, seen from outside.

use std::ffi::OsString;
use std::io::{BufRead, BufReader};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::Duration;

/// Exit code and standard output of a call with an empty program.
fn call(args: &[OsString]) -> (Option<i32>, serde_json::Value) {
    // Read when the test runs: not every cargo from 1.97 on sets it for `env!`.
    let exe = std::env::var_os("CARGO_BIN_EXE_codecalc-exec").expect("cargo names the binary");
    let out = Command::new(exe)
        .args(args)
        .stdin(Stdio::null())
        .output()
        .expect("the binary starts");
    let said = String::from_utf8_lossy(&out.stdout);
    let value = serde_json::from_str(&said).unwrap_or_else(|e| {
        panic!(
            "{args:?}: {e}: stdout {said:?}, stderr {:?}",
            String::from_utf8_lossy(&out.stderr)
        )
    });
    (out.status.code(), value)
}

fn words(line: &[&str]) -> Vec<OsString> {
    line.iter().map(OsString::from).collect()
}

/// What every unusable command line gets, `--lang` with an unknown name too.
fn is_the_usual_error(got: &(Option<i32>, serde_json::Value)) -> bool {
    got.0 == Some(0) && got.1["ok"] == false && got.1["error"].is_string()
}

#[test]
fn a_query_that_is_another_flags_value_is_only_a_value() {
    for query in ["--probe", "--languages", "--capabilities"] {
        for flag in ["--stdin", "--stdin-file", "--workdir", "--timeout"] {
            let got = call(&words(&["--lang", "no-such", flag, query]));
            assert!(is_the_usual_error(&got), "{flag} {query}: {got:?}");
        }
        let got = call(&words(&["--lang", query]));
        assert!(is_the_usual_error(&got), "--lang {query}: {got:?}");
    }
}

#[test]
fn a_query_of_its_own_is_answered_wherever_it_stands() {
    for line in [
        &["--languages"][..],
        &["--timeout", "5", "--languages"],
        &["--no-net", "--languages", "--lang", "python3"],
    ] {
        assert!(call(&words(line)).1.is_array(), "{line:?}");
    }
    let (_, facts) = call(&words(&["--capabilities"]));
    assert!(facts["no_net_kernel_enforcement"].is_boolean(), "{facts}");
    assert!(call(&words(&["--probe"])).1["python3"].is_boolean());
}

/// An argument that the system allows and that is not valid Unicode. macOS
/// passes such bytes on as well: only its file names have to be UTF-8.
fn not_unicode() -> OsString {
    #[cfg(unix)]
    return std::os::unix::ffi::OsStringExt::from_vec(vec![b'a', 0xff]);
    #[cfg(windows)]
    return std::os::windows::ffi::OsStringExt::from_wide(&[0x61, 0xd800]);
}

#[test]
fn an_argument_that_is_not_unicode_gets_the_usual_error() {
    for before in [&["--lang"][..], &["--workdir"], &[], &["--probe"]] {
        let mut args = words(before);
        args.push(not_unicode());
        let got = call(&args);
        assert!(is_the_usual_error(&got), "{args:?}: {got:?}");
        let error = got.1["error"].as_str().unwrap();
        assert!(error.contains("not valid Unicode"), "{error}");
    }
}

#[test]
fn the_error_comes_while_stdin_is_still_open() {
    let exe = std::env::var_os("CARGO_BIN_EXE_codecalc-exec").expect("cargo names the binary");
    let mut child = Command::new(exe)
        .arg("--probe")
        .arg(not_unicode())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("the binary starts");
    let stdin = child.stdin.take();
    let mut out = BufReader::new(child.stdout.take().expect("a pipe"));
    let (send, receive) = mpsc::channel();
    std::thread::spawn(move || {
        let mut line = String::new();
        let _ = out.read_line(&mut line);
        let _ = send.send(line);
    });
    let line = receive.recv_timeout(Duration::from_secs(20));
    drop(stdin);
    let _ = child.wait();
    assert!(
        line.expect("an answer in time")
            .contains("not valid Unicode")
    );
}

#[test]
fn the_error_repeats_only_the_start_of_a_long_argument() {
    let mut long = OsString::from("x".repeat(20_000));
    long.push(not_unicode());
    let got = call(&[OsString::from("--stdin"), long]);
    assert!(is_the_usual_error(&got), "{got:?}");
    let error = got.1["error"].as_str().unwrap();
    assert!(error.len() < 300, "{} characters", error.len());
}
