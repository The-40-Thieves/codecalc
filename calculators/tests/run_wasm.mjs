// Runs the browser build in Node the way examples/jsonl.rs runs the native one:
// one JSON request per line in, one JSON result per line out.
//
//   node run_wasm.mjs codecalc_calculators.wasm < requests.jsonl
import { readFileSync, writeSync } from "node:fs";
import { createInterface } from "node:readline";

const module = await WebAssembly.compile(readFileSync(process.argv[2]));
if (WebAssembly.Module.imports(module).length > 0) {
  throw new Error("the module must not import anything");
}
const { exports: wasm } = await WebAssembly.instantiate(module);
const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });

let batch = [];
const flush = () => {
  let rest = Buffer.from(batch.join(""));
  while (rest.length > 0) rest = rest.subarray(writeSync(1, rest));
  batch = [];
};
for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  const bytes = encoder.encode(line);
  const at = wasm.request(bytes.length);
  if (at === 0) throw new Error("request too long");
  new Uint8Array(wasm.memory.buffer, at, bytes.length).set(bytes);
  const length = wasm.call();
  batch.push(decoder.decode(new Uint8Array(wasm.memory.buffer, wasm.response(), length)), "\n");
  if (batch.length >= 1000) flush();
}
flush();
