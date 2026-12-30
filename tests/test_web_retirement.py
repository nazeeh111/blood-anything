"""Exercise the Node/browser bridge's instance lifetime without a compiler."""
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = r"""
import assert from "node:assert/strict";
import {bind} from "./src/blood_anything/runtime/web.mjs";

const cleanup = new WebAssembly.RuntimeError("free trapped");
const ctor = new WebAssembly.RuntimeError("constructor trapped");
const original = new WebAssembly.RuntimeError("export trapped");
const receipt = {calls: 0, traps: 0};
let created = 0;
const frees = [];
WebAssembly.Instance = class {
  constructor() {
    const id = ++created;
    const memory = new WebAssembly.Memory({initial: 1});
    let next = 16;
    this.exports = {
      memory,
      __wasm_call_ctors() { if (id === 2) throw ctor; },
      blood_alloc() { return next += 16; },
      blood_free(ptr, size) {
        frees.push([id, ptr]);
        // A valid cleanup can invalidate the output before the final free.
        new Uint8Array(memory.buffer, ptr, size).fill(0);
        if (id === 1 && ptr === 48) throw cleanup;
      },
      paint(a, n, b, m) {
        memory.grow(1);
        new Uint8Array(memory.buffer, a, n).fill(7);
        new Uint8Array(memory.buffer, b, m).fill(8);
        if (id === 3) throw original;
        return 42;
      },
      generation() { return id; },
    };
  }
};
const api = bind({exports: {paint: {args: ["mut_bytes", "mut_bytes"], result: "i32"},
                            generation: {args: [], result: "i32"}}}, null, receipt);
const a = Uint8Array.of(1), b = Uint8ClampedArray.of(2);
const unchanged = () => assert.deepEqual([...a, ...b], [1, 2]);
assert.throws(() => api.paint(a, b), e => e === cleanup);
unchanged();
assert.equal(created, 1);
assert.deepEqual(frees, [[1, 48]]);
assert.deepEqual(receipt, {calls: 0, traps: 1});
assert.throws(() => api.generation(), e => e === ctor);
assert.equal(created, 2);
assert.throws(() => api.paint(a, b), e => e === original);
unchanged();
assert.equal(created, 3);
assert.deepEqual(frees, [[1, 48]]);
assert.deepEqual(receipt, {calls: 0, traps: 3});
assert.equal(api.paint(a, b), 42);
assert.deepEqual([...a, ...b], [7, 8]);
assert.deepEqual(frees, [[1, 48], [4, 48], [4, 32]]);
assert.equal(api.generation(), 4);
assert.deepEqual(receipt, {calls: 2, traps: 3});
"""


@unittest.skipUnless(shutil.which("node"), "requires Node")
class WebRetirement(unittest.TestCase):
    def test_cleanup_failure_does_not_publish_bytes_or_hide_the_trap(self):
        run = subprocess.run(["node", "--input-type=module"], cwd=ROOT, input=PROGRAM,
                             text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
