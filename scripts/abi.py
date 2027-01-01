#!/usr/bin/env python3
"""Compile and run foreign callers, including a valid zero and a real trap."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TESTS = {
    "c": ("app.c", r'''#include "checked.h"
int main(void) {
    uint8_t a[] = {0, 3, 255}, out[3] = {0};
    int32_t n = -1;
    if (ba_value(17, &n) || n != 17) return 9;
    if (ba_points(a, 3, out, 3, &n) || n != 2 || out[1] != 252) return 1;
    if (!ba_points(a, 3, out, 0, &n)) return 2;
    uint32_t u; int64_t i; uint64_t wide; double x; bool b;
    if (ba_echo_u32(UINT32_MAX,&u) || u != UINT32_MAX) return 3;
    if (ba_echo_i64(INT64_MIN,&i) || i != INT64_MIN) return 4;
    if (ba_echo_u64(UINT64_MAX,&wide) || wide != UINT64_MAX) return 5;
    if (ba_echo_f64(-1.25,&x) || x != -1.25) return 6;
    if (ba_negate(true,&b) || b) return 7;
    return ba_tally(1, -1, &n) || n;
}
''', ["cc", "-std=c11", "app.c", "-L.", "-lport", "-o", "app-c"]),
    "cpp": ("app.cpp", r'''#include "bridge.hpp"
int main() {
    uint8_t a[] = {0, 3, 255}, out[3] = {0};
    if (blood_port::call_value(17) != 17) return 9;
    if (blood_port::call_points(a, out) != 2 || out[1] != 252) return 1;
    try { blood_port::call_points(a, {}); return 2; }
    catch (const std::runtime_error&) {}
    if (blood_port::call_echo_u32(UINT32_MAX) != UINT32_MAX) return 3;
    if (blood_port::call_echo_i64(INT64_MIN) != INT64_MIN) return 4;
    if (blood_port::call_echo_u64(UINT64_MAX) != UINT64_MAX) return 5;
    if (blood_port::call_echo_f64(-1.25) != -1.25) return 6;
    if (blood_port::call_negate(true)) return 7;
    return blood_port::call_tally(1, -1);
}
''', ["c++", "-std=c++20", "app.cpp", "-L.", "-lport", "-o", "app-cpp"]),
    "rust": ("app.rs", r'''mod bridge;
fn main() {
    let mut output = [0u8;3];
    assert_eq!(bridge::call_value(17), Ok(17));
    assert_eq!(bridge::call_points(&[0, 3, 255], &mut output), Ok(2));
    assert_eq!(output[1], 252);
    assert!(bridge::call_points(&[0], &mut []).is_err());
    assert_eq!(bridge::call_tally(1, -1), Ok(0));
    assert_eq!(bridge::call_echo_u32(u32::MAX), Ok(u32::MAX));
    assert_eq!(bridge::call_echo_i64(i64::MIN), Ok(i64::MIN));
    assert_eq!(bridge::call_echo_u64(u64::MAX), Ok(u64::MAX));
    assert_eq!(bridge::call_echo_f64(-1.25), Ok(-1.25));
    assert_eq!(bridge::call_negate(true), Ok(false));
}
''', ["rustc", "--edition=2021", "app.rs", "-L", "native=.", "-o", "app-rust"]),
    "go": ("main.go", r'''package main
import port "example.org/caller/go"
func main() {
    dst := make([]byte, 3)
    if v,e := port.Call_value(17); e != nil || v != 17 { panic("value") }
    src := []byte{0, 3, 255}
    n, err := port.Call_points(src, dst)
    if n != 2 || err != nil || dst[1] != 252 { panic("buffer") }
    if _, err = port.Call_points(src, nil); err == nil { panic("trap") }
    if v,e := port.Call_echo_u32(^uint32(0)); e != nil || v != ^uint32(0) { panic("u32") }
    if v,e := port.Call_echo_i64(-1<<63); e != nil || v != -1<<63 { panic("i64") }
    if v,e := port.Call_echo_u64(^uint64(0)); e != nil || v != ^uint64(0) { panic("u64") }
    if v,e := port.Call_echo_f64(-1.25); e != nil || v != -1.25 { panic("f64") }
    if v,e := port.Call_negate(true); e != nil || v { panic("bool") }
    if n, err = port.Call_tally(1, -1); n != 0 || err != nil { panic("zero") }
}
''', ["go", "build", "-o", "app-go", "main.go"])
}

NODE_TEST = r'''import assert from "node:assert/strict";
import api, {route} from "./bridge.mjs";
const a = new Uint8Array([0,3,255]);
const b = new Uint8Array(3);
assert.equal(api.value(17), 17);
assert.equal(api.points(a,b), 2);
assert.deepEqual([...b],[255,252,0]);
const small = new Uint8Array([13]);
assert.throws(() => api.points(a,small));
assert.equal(small[0],13);
assert.equal(api.tally(1,-1),0);
assert.equal(api.echo_u32(4294967295),4294967295);
assert.equal(api.echo_i64(-(2n**63n)),-(2n**63n));
assert.equal(api.echo_u64(2n**64n-1n),2n**64n-1n);
assert.equal(api.echo_f64(-1.25),-1.25);
assert.equal(api.negate(true),false);
assert.throws(() => api.echo_u64(-1n));
assert.throws(() => api.tally(2**31,1));
assert.throws(() => api.tally(-0,1), RangeError);
assert.throws(() => api.echo_u32(-0), RangeError);
assert.ok(Object.is(api.echo_f64(-0), -0));
assert.throws(() => api.points(a,a));
const events = [];
const original = (a,b) => { b[0]=1; return 2; };
const shadow = route(original, api.points, "shadow", x=>events.push(x));
assert.equal(shadow(a,b),2);
assert.equal(b[0],1);
assert.equal(events.length,1);
assert.deepEqual(events[0].mutations,[1]);
assert.equal(route(original, api.points), original);
const clamped = new Uint8ClampedArray([2]);
const record = [];
route(a => a[0] = 0, a => {a[0] = 256; return 0;}, "shadow", e => record.push(e))(clamped);
assert.equal(clamped[0], 0);
assert.deepEqual(record[0].mutations, [0]);
const get = buf => buf.readUInt16BE();
assert.equal(route(get, get, "shadow", e => record.push(e))(Buffer.of(1, 2)), 258);
assert.equal(record.length, 1);
'''

PY_TEST = r'''from native import exports, route
a = bytes([0,3,255])
b = bytearray(3)
assert exports["value"](17) == 17
assert exports["points"](a,b) == 2 and list(b) == [255,252,0]
small = bytearray([13])
try:
    exports["points"](a,small)
    raise AssertionError("no trap")
except RuntimeError:
    assert small == bytearray([13])
assert exports["tally"](1,-1) == 0
assert exports["echo_u32"](2**32-1) == 2**32-1
assert exports["echo_i64"](-2**63) == -2**63
assert exports["echo_u64"](2**64-1) == 2**64-1
assert exports["echo_f64"](-1.25) == -1.25
assert exports["negate"](True) is False
events = []
def original(a,b):
    b[0]=1
    return 2
assert route(original,exports["points"],"shadow",events.append)(a,b) == 2
assert b[0] == 1 and events[0]["mutations"] == [1]
assert route(original,exports["points"]) is original
import math
events.clear()
answer = route(lambda: -0.0, lambda: 0.0, "shadow", events.append)()
assert math.copysign(1, answer) == -1 and len(events) == 1
'''


def test(out, languages):
    env = {**os.environ, "LD_LIBRARY_PATH": str(out), "DYLD_LIBRARY_PATH": str(out),
           "GOTOOLCHAIN": "local", "CGO_ENABLED": "1"}
    def run(cmd, **extra):
        subprocess.run(cmd, cwd=out, env={**env, **extra}, check=True, timeout=600)

    for lang in languages:
        if lang == "python":
            (out / "caller.py").write_text(PY_TEST)
            run(["python3", "caller.py"])
        elif lang in ("node", "ts"):
            name = "caller." + ("mts" if lang == "ts" else "mjs")
            code = NODE_TEST if lang == "node" else NODE_TEST.replace("const b =", "const b: Uint8Array =")
            (out / name).write_text(code)
            for target in ("native", "wasm"):
                run(["node", name], BA_TARGET=target)
        else:
            if lang == "go":
                (out / "go.mod").write_text("module example.org/caller\n\ngo 1.22\n")
            file, source, command = TESTS[lang]
            (out / file).write_text(source)
            run(command)
            run([f"./app-{lang}"])
        print(f"PASS {lang}", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bundle", type=Path, help="existing probe build (copied before tests)")
    p.add_argument("languages", nargs="*", default=["c", "cpp", "python", "node", "ts", "go", "rust"])
    args = p.parse_args()
    with tempfile.TemporaryDirectory(prefix="ba-abi-") as parent:
        out = Path(parent) / "artifacts"
        if args.bundle:
            shutil.copytree(args.bundle, out, ignore=shutil.ignore_patterns(".b2-*"))
        else:
            subprocess.run([str(ROOT / "bin" / "blood-anything"), "build", "tests/probe",
                            "--entry", "trial", "--node", "--target", "both", "--out", str(out)],
                           cwd=ROOT, check=True)
        test(out, args.languages)
