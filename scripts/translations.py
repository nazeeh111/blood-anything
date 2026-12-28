#!/usr/bin/env python3
"""Translate seven source modules together. Run every exported function on two targets."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.api import load_port

SOURCES = {
    "maths.py": """def gcd(a: int, b: int) -> int:
    while b != 0:
        a, b = b, a % b
    return abs(a)


def weight(data: bytes) -> int:
    total = 0
    for x in data:
        total += x
    return total


def weighted(data: bytes):
    return sum(b * 3 for b in data if b > 2 if b != 255)
""",
    "score.mjs": """function clamp(x) {
    if (x < 0) return 0;
    return Math.min(12, x);
}
export function score(left, right) {
    const delta = left - right;
    return clamp(delta) + 1;
}
""",
    "pixels.mts": """export function darker(a: number, b: number): number {
    let m = a;
    if (b < m) { m = b; }
    return m;
}
const cutoff = 129
export const tally = (row: Uint8Array, seed: number) =>
    row.reduce<number>((seed, b, i) => seed + (b >= cutoff ? i + 1 : 0), seed)
export const peak = (row: Uint8Array, seed: number) =>
    row.reduce((max, b) => Math.max(max, b), seed)
""",
    "count.c": """#include <stdint.h>
#include <stddef.h>
uint64_t byte_sum(const uint8_t *data, size_t size) {
    uint64_t total = 0;
    for (size_t i = 0; i < size; ++i) {
        if (data[i] == 0) continue;
        total += data[i];
    }
    return total;
}
int odd_count(int n) {
    int count = 0;
    for (int i = 0; i < n; i++) {
        if (i % 2 == 1) count += 1;
    }
    return count;
}
""",
    "range.cpp": """#include <cstdint>
#include <cstddef>
double delta(int fallback, std::uint8_t const *const a, const std::size_t n,
             const unsigned char *b, std::size_t m) {
    for (std::size_t i = 0; i < n && i < m; ++i) {
        if (a[i] != b[i]) return (a[i] - b[i]) / 2;
    }
    return fallback;
}
static int square(int x) { return x * x; }
int distance(int a, int b) { int delta = a - b; return square(delta); }
""",
    "lib.rs": """pub fn energy(x: i32, y: i32) -> i32 {
    let sum = x * x + y * y;
    if sum > 100 { 100 } else { sum }
}
pub fn scale(x: f64) -> f64 { x * 1.5 + 2.0 }
pub fn weight(xs: &[u8]) -> u32 {
    xs.iter().map(|&n| n as u32).sum()
}
pub fn count(xs: &[u8]) -> usize {
    xs.iter().copied().filter(|n| *n > 2).count()
}
pub fn lines(xs: &[u8]) -> usize {
    xs.iter().filter(|&&n| n == b'\\n').count()
}
pub fn tally(xs: &[u8]) -> i64 {
    xs.iter().fold(0, |acc, b| acc + *b as i64)
}
""",
    "sum.go": """package sample
func Sum(data []byte) uint64 {
    var s uint64
    for _, b := range data { s += uint64(b) }
    return s
}
func Saturate(v int, high int, enabled bool) int {
    if enabled && v > high { return high }
    return v
}
""",
}


def check_python_port(plan):
    events = []
    for mode in ("shadow", "blood", "original"):
        functions = load_port(plan, mode=mode, report=events.append)
        results = (functions.gcd(b=24, a=54), functions.gcd(-21, 14),
                   functions.weight(data=b"\x00\xff\x01"), functions.weight(b""),
                   functions.weighted(bytes([0, 2, 3, 254, 255])))
        if results != (6, 7, 256, 0, 771) or events:
            raise SystemExit(f"Python {mode} returned {results}, shadow events {events}")
    print("PASS Python in-process shadow, native and rollback", flush=True)


def check_node_port(plan, cli, env):
    subprocess.run(["node", "--input-type=module", "-e", """
        import { loadPort } from "./port.mjs"
        import assert from "node:assert/strict"
        const [plan, cli] = process.argv.slice(1)
        const events = []
        for (const target of ["native", "wasm"]) {
            for (const mode of ["original", "shadow", "blood", "original"]) {
                const port = await loadPort(plan, {target, mode, cli, report: e => events.push(e)})
                const row = new Uint8Array([0, 125, 129, 255])
                assert.equal(port.darker(5, -3), -3)
                assert.equal(port.tally(row, -12), -5)
                assert.equal(port.peak(row, -12), 255)
                assert.equal(port.peak(new Uint8Array(), -12), -12)
                assert.deepEqual(events, [])
            }
        }
    """, plan, cli], env=env, cwd=plan.parent, check=True, timeout=600)
    print("PASS Node in-process shadow, native, Wasm and rollback", flush=True)


def run(root: Path, static: bool):
    source = root / "original"
    source.mkdir(parents=True)
    for name, text in SOURCES.items():
        (source / name).write_text(text)
    out = root / "generated"
    cli = ROOT / "bin/blood-anything"
    with tempfile.TemporaryDirectory(prefix="ba-translate-store-") as tmp:
        env = {**os.environ, "BLOOD_DB": str(Path(tmp) / "store")}
        flags = [] if static else ["--verify", "--target", "both"]
        cmd = [cli, "translate", source, out, "--strict", *flags]
        result = subprocess.run(cmd, env=env)
        report = json.loads((out / "translation.json").read_bytes())
        if result.returncode or report["emitted"] != 21 or report["exports"] != 19:
            raise SystemExit(f"unexpected translation counts {report['emitted']}, {report['exports']}")
        if static:
            return
        if report["status"] != "sampled" or report["verified_samples"] != 608:
            raise SystemExit("did not verify 32 samples for each export")
        bundles = set()
        for rec in report["files"]:
            plan = out / rec["plan"]
            data = json.loads(subprocess.check_output([cli, "audit", "--plan", plan, "--json"], env=env))
            if data["targets"] != ["native", "wasm"]:
                raise SystemExit("missing target")
            if rec["path"] == "maths.py":
                check_python_port(plan)
            elif rec["path"] == "pixels.mts":
                check_node_port(plan, cli, env)
            bundles.add(data["directory"])
            print("PASS", rec["language"], rec["verified_samples"], data["targets"], flush=True)
        if len(bundles) != 1:
            raise SystemExit("unexpected duplicate build")
        for filename, expected in SOURCES.items():
            if (source / filename).read_text() != expected:
                raise SystemExit("original changed")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--static", action="store_true")
    p.add_argument("--out", type=Path, help="retain sources, plans and builds in a new directory")
    options = p.parse_args()
    if options.out:
        options.out.mkdir(parents=True)
        run(options.out.resolve(), options.static)
    else:
        with tempfile.TemporaryDirectory(prefix="ba-translations-") as parent:
            run(Path(parent), options.static)
