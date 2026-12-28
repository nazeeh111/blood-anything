"""Run Node against generated plans. Use a tiny Wasm fixture without a compiler."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "src/blood_anything/runtime"
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.build import blood_sources
from blood_anything.core import file_hash, save
from blood_anything.session import Session
from blood_anything.translate import _manifest, lower


@unittest.skipUnless(shutil.which("node"), "requires Node")
class NodePort(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ba-node #")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.out = self.root / "translated"

    def plan(self, source, extension=".mjs", custom=None):
        path = self.root / ("maths" + extension)
        path.write_text(source)
        base, units, summary = lower(path, self.out)
        self.assertFalse(summary["partial"], summary)
        record, _, exports = units[0]
        _manifest(base, self.out, record, exports, label="caller", target="wasm", custom=custom,
                  count=3, seed=42, low=0, high=3, node=False, records=summary["files"])
        shutil.copyfile(RUNTIME / "port.mjs", self.out / "port.mjs")
        return self.out / "blood-anything.json"

    def node(self, body):
        script = self.root / "exercise.mjs"
        script.write_text('''
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { loadPort } from "./translated/port.mjs";
const plan = new URL("./translated/blood-anything.json", import.meta.url);
const cli = process.argv[2];
''' + body)
        proc = subprocess.run(["node", script, ROOT / "bin/blood-anything"],
                              cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_original_needs_no_cli_or_build(self):
        self.plan('''export function weight(data: Uint8Array, n: number, invert: boolean): number {
  let total = 0;
  for (const b of data) total += b;
  if (invert) return 0 - total * n;
  return total * n;
}''', ".mts")
        (self.out / "caller/call.mjs").unlink()
        self.node('''
const api = await loadPort(plan, {cli: "/missing"});
assert(Object.isFrozen(api));
assert.equal(api.weight.length, 3);
const bytes = Uint8Array.of(0, 1, 255);
assert.equal(api.weight(bytes, 3, true), -768);
assert.equal(api.weight(new Uint8Array(), 1, false), 0);
for (const n of [-0, 1.1, 2 ** 31, -Infinity, 2n, "4"])
  assert.throws(() => api.weight(bytes, n, true), RangeError);
assert.throws(() => api.weight(bytes, 1, 0), RangeError);
assert.throws(() => api.weight(bytes, 1), TypeError);
assert.throws(() => api.weight([0, 1], 1, false), TypeError);
assert.throws(() => api.weight(new Uint8Array(new SharedArrayBuffer(2)), 1, false), TypeError);
await assert.rejects(loadPort(plan, {mode: "shadow"}), /reporter/);
await assert.rejects(loadPort(plan, {mode: "typo"}), /expected/);
await assert.rejects(loadPort(plan, {mode: "blood", cli}), /native target/);
''')

    def test_commonjs_and_incomplete_evidence(self):
        self.plan('module.exports = function price(x) { return x * 7; };', ".cjs")
        self.node('''
const api = await loadPort(plan);
assert.deepEqual(Object.keys(api), ["price"]);
assert.equal(api.price(6), 42);
await assert.rejects(loadPort(plan, {mode: "blood", target: "wasm", cli}), /audit failed/);
writeFileSync("maths.cjs", 'throw Error("stale code ran")');
await assert.rejects(loadPort(plan), /maths.cjs changed/);
''')

    def test_dependency_drift_prevents_import(self):
        (self.root / "init.mjs").write_text("// initialization\n")
        self.plan('import "./init.mjs";\nexport default function twice(x) { return x * 2; }')
        self.node('''
assert.equal((await loadPort("translated/blood-anything.json")).twice(-4), -8);
writeFileSync("init.mjs", 'throw Error("stale code ran")');
await assert.rejects(loadPort(plan), /init.mjs changed/);
''')

    def verify_wasm(self, plan, exports, hex_wasm):
        build = self.out / "build"
        build.mkdir()
        wasm = build / "port.wasm"
        wasm.write_bytes(bytes.fromhex(hex_wasm))
        for name in ("web.mjs", "bridge.mjs"):
            shutil.copyfile(RUNTIME / name, build / name)
        abi = dict(compiler=dict(version="test fixture"), sources=blood_sources(self.out / "port"),
                   wasm=dict(file=wasm.name, sha256=file_hash(wasm)),
                   exports=exports,
                   artifacts={p.name: file_hash(p) for p in build.iterdir()})
        save(build / "abi.json", abi)
        with patch("blood_anything.build.build", return_value=(build, abi)):
            Session.from_path(plan).verify()

    def test_utf16_strings_use_audited_bytes_and_reject_lone_surrogates(self):
        plan = self.plan('export function units(s: string): number { return s.length; }', ".mts",
                         custom=[{"function": "units", "inputs": [[""], ["🐍"], ["a\0b"]]}])
        # One scratch allocation at offset 1. The export returns byte length >> 1.
        self.verify_wasm(plan, dict(port_units=dict(args=["bytes"], result="i32")),
                         "0061736d01000000 010c0260027f7f017f60027f7f00 030403000001 0503010001 "
                         "073204 0a706f72745f756e6974730000 0b626c6f6f645f616c6c6f630001 "
                         "0a626c6f6f645f667265650002 066d656d6f72790200 "
                         "0a1103 070020014101760b 040041010b 02000b")
        self.node(r'''
const events = [];
for (const mode of ["original", "blood", "shadow"]) {
  const api = await loadPort(plan, {mode, cli, target: "wasm", report: event => events.push(event)});
  for (const s of ["", "a\0b", "🐍", "\ufeff", "a\u0301", "\u{10ffff}"])
    assert.equal(api.units(s), s.length);
  for (const bad of ["\ud800", "x\udfff", new Uint8Array(), 31, null])
    assert.throws(() => api.units(bad), /Unicode string/);
}
assert.deepEqual(events, []);
''')

    def test_wasm_uses_cli_audit_and_real_shadow_comparisons(self):
        plan = self.plan('export function score(x) { if (x === 9) return 42; return x + 1; }',
                         custom=[{"function": "score", "inputs": [[0], [1]]}])
        # This fixture agrees at 0 and 1. It traps at -1 and disagrees at 9.
        self.verify_wasm(plan, dict(port_score=dict(args=["i32"], result="i32")),
                         "0061736d01000000 01060160017f017f 03020100 070e010a"
                         "706f72745f73636f7265 0000 0a120110 002000417f460440000b200041016a0b")
        self.node('''
const events = [];
process.env.BA_TARGET = "native";
const options = { cli, target: "wasm", mode: "blood" };
const [blood, shadow] = await Promise.all([
  loadPort(plan, options),
  loadPort(plan, {...options, mode: "shadow", report: event => events.push(event)})
]);
assert.equal(process.env.BA_TARGET, "native");
assert.equal(shadow.score.length, 1);
assert.equal(shadow.score(1), 2);
assert.deepEqual(events, []);
assert.equal(shadow.score(9), 42);
assert.deepEqual(events[0], {function: "score", expected: 42, actual: 10, mutations: []});
assert.equal(shadow.score(-1), 0);
assert.match(events[1].error, /unreachable/);
assert.equal(blood.score(9), 10);
assert.throws(() => blood.score(-1), WebAssembly.RuntimeError);
assert.equal(blood.score(0), 1);
writeFileSync("translated/build/port.wasm", "");
await assert.rejects(loadPort(plan, options), /artifact .* changed/);
assert.equal((await loadPort(plan)).score(9), 42);
''')
