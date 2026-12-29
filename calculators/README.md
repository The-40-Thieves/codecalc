# codecalc calculators

Fourteen of codecalc's tools need nothing but arithmetic. This crate is those
fourteen in pure Rust, with the answers the Python server gives, so that a
server and a web page can run the same code.

`calc_exact` `compare_threshold` `percentage` `percent_change` `calc_stats`
`percentiles` `collision_probability` `data_sizes` `human_duration` `epoch_time`
`radix_convert` `float_repr` `bits` `truth_table`

Nothing uses it yet. The Python server still runs `codecalc/exact.py` and
`codecalc/logic.py`, and those stay the reference. `physical_constants`,
`convert_units` and `list_units` are not here, because their values come from
SymPy.

## Why it is a crate of its own

`executor/` runs other people's code. Its short dependency list, its lockfile
and its `cargo deny` policy are part of how that is kept safe, and a calculator
has no business adding to them. The two share no code, so there is no workspace
either: each has its own `Cargo.lock` and its own release profile.

## Use from Rust

```rust
let out = codecalc_calculators::calc_exact("comb(52, 5) / 2**20");
assert!(out.is_ok());
println!("{}", out.to_json());
```

`call(tool, args_json)` takes any tool by name. Every result is the object the
Python tool returns: `ok`, the values, and the fields that disclose what is not
exact (`exact`, `approximated`, `note`, `rounding`). A failure has `code`,
`error` and `remedy`. The contract version that the server stamps on a result is
the server's, and is not here.

## Use in a browser

```sh
rustup target add wasm32-unknown-unknown
cargo build --release --lib --target wasm32-unknown-unknown
```

The module has three functions and its memory, and imports nothing.

```js
const { instance } = await WebAssembly.instantiateStreaming(fetch("codecalc_calculators.wasm"));
const { memory, request, call, response } = instance.exports;

function calculate(tool, args) {
  const bytes = new TextEncoder().encode(JSON.stringify({ tool, args }));
  const at = request(bytes.length); // may move memory.buffer, so it comes first
  if (at === 0) throw new RangeError("the request is over 16 MiB");
  new Uint8Array(memory.buffer, at, bytes.length).set(bytes);
  const length = call();
  return JSON.parse(new TextDecoder().decode(new Uint8Array(memory.buffer, response(), length)));
}

calculate("calc_exact", { expr: "0.1 + 0.2 == 0.3" }).value; // true
```

- **Large integers.** `JSON.parse` rounds an integer past 2^53. Pass such an
  argument as a string of digits. To read one back, use a `JSON.parse` reviver
  and its `context.source`. `calc_exact` returns its value as text already.
- **-0, NaN and infinities.** `JSON.stringify` writes them as `0` and `null`.
  Pass them as the strings `"-0.0"`, `"nan"`, `"inf"` and `"-inf"`.
- **Long calculations.** The heaviest expression takes about two seconds in
  Node, so use a worker if the page has to stay responsive.
- **After a trap.** Nothing is known to cause one. If `call` ever throws, make a
  new instance before calling again.

## Checking it against Python

```sh
cargo test
python3 tests/differential.py          # about a minute, needs Python 3.13
python3 tests/differential.py --self-test   # forged results must be rejected
python3 tests/differential.py --wasm target/wasm32-unknown-unknown/release/codecalc_calculators.wasm
```

`differential.py` sends the same edge cases and random inputs to both sides and
compares whole results, disclosure fields included. It needs no package that
codecalc needs. A change to a calculator in Python has to be made here too, and
this is what notices when it was not.

It allows three kinds of difference and counts each:

- **CPython's own wording** in syntax errors, which changes between versions.
- **Last digits** of functions with no exact answer. Python takes `sin`, `exp`
  and the rest from the platform's C library. This crate takes them from
  [pxfm](https://crates.io/crates/pxfm) everywhere, so the server and the browser
  cannot disagree. Such a result is marked `exact: false` on both sides.
- **The `KNOWN` list** in that file. Each entry has inputs that pin what both
  sides do, so an entry fails once its Python bug is fixed.

No verdict depends on time. Python has one second for a call (`--alarm`), and an
input it does not finish is listed as not compared, except a collision chance,
which is checked without Python. In the default run Rust's answer to each such
input is pinned in `tests/unfinished.json`: a changed answer fails, and so does
an unfinished input that is not pinned. Add a pin only after checking the answer
some other way. An input this crate refuses for work is run again with a higher
limit, through the `test-budget` feature that only this script turns on, and
that answer is the one compared. Which inputs the default run refuses is pinned
in `WORK_REFUSALS`.

In the source, `PARITY` marks an answer that looks wrong and is kept because
Python gives it. `DIFFERS` marks a place where the two part on purpose.

## Limits

Python runs `calc_exact` in a child process and kills it after ten seconds. A
library cannot do that, so this one counts the work before doing it and refuses
past a fixed amount, about a second on a server. `compare_threshold` gives each
of its two sides that amount, so it can take twice as long. The count depends only on the
input, so every machine refuses the same expressions. `cargo run --release
--example worst` times the expensive ones.

`radix_convert` counts the same way. It refuses a fraction of much more than
100,000 digits, which Python converts however long it takes.

Sizes are limited too:

- `calc_stats` and `percentiles` take at most 1,000,000 numbers.
- `truth_table` refuses a table of more than 32 MiB of JSON. Only long variable
  names reach that. The size is worked out before the table is built, so a mostly
  true table close to the limit can be refused although it would just fit.
- A request is at most 16 MiB. `call` and `call_json` refuse a longer one before
  reading it, and in the browser build `request` returns 0.
- One request uses at most 384 MiB of memory on top of its own text, the answer
  included. Only an answer that quotes a very long text back comes near that. A
  list takes far less, about 25 MiB, because numbers past the limit are counted
  and not stored, unless one number in it is itself megabytes long.
  `tests/memory.rs` measures all of these. Give a server that answers several
  requests at once that much for each.
