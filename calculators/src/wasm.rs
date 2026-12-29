//! The browser build's interface: four exports and no imports.
//!
//! The caller asks for room with [`request`], writes a JSON request there as
//! UTF-8, runs it with [`call`] and reads the answer at [`response`]. The module
//! has no imports, so it can reach nothing on the page that loads it.

// Exporting an unmangled name counts as unsafe, because two crates could export
// the same one. Nothing below does anything else unsafe.
#![allow(unsafe_code)]

use std::sync::{Mutex, MutexGuard, PoisonError};

use crate::api::MAX_REQUEST;

static REQUEST: Mutex<Vec<u8>> = Mutex::new(Vec::new());
static RESPONSE: Mutex<Vec<u8>> = Mutex::new(Vec::new());

fn hold(buffer: &Mutex<Vec<u8>>) -> MutexGuard<'_, Vec<u8>> {
    buffer.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Makes room for a request of `len` bytes and returns where to write it, or
/// null when it is too long.
#[unsafe(no_mangle)]
pub extern "C" fn request(len: usize) -> *mut u8 {
    if len > MAX_REQUEST {
        return std::ptr::null_mut();
    }
    let mut buffer = hold(&REQUEST);
    buffer.clear();
    buffer.resize(len, 0);
    buffer.as_mut_ptr()
}

/// Runs the request and returns the length of the answer in bytes.
#[unsafe(no_mangle)]
pub extern "C" fn call() -> usize {
    // The last answer goes first, so that it is not held beside the next one.
    *hold(&RESPONSE) = Vec::new();
    let bytes = std::mem::take(&mut *hold(&REQUEST));
    let answer = crate::call_json(&String::from_utf8_lossy(&bytes)).to_json();
    let mut buffer = hold(&RESPONSE);
    *buffer = answer.into_bytes();
    buffer.len()
}

/// Where the last answer starts. It stays there until the next [`call`].
#[unsafe(no_mangle)]
pub extern "C" fn response() -> *const u8 {
    hold(&RESPONSE).as_ptr()
}
