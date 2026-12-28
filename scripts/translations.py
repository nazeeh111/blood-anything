#!/usr/bin/env python3
"""Translate seven source modules together. Run every exported function on two targets."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]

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
""",
    "count.c": """int odd_count(int n) {
    int count = 0;
    for (int i = 0; i < n; i++) {
        if (i % 2 == 1) count += 1;
    }
    return count;
}
""",
    "range.cpp": """static int square(int x) { return x * x; }
int distance(int a, int b) { int delta = a - b; return square(delta); }
""",
    "lib.rs": """pub fn energy(x: i32, y: i32) -> i32 {
    let sum = x * x + y * y;
    if sum > 100 { 100 } else { sum }
}
pub fn scale(x: f64) -> f64 { x * 1.5 + 2.0 }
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
        if result.returncode or report["emitted"] != 12 or report["exports"] != 10:
            raise SystemExit(f"unexpected translation counts {report['emitted']}, {report['exports']}")
        if static:
            return
        if report["status"] != "sampled" or report["verified_samples"] != 320:
            raise SystemExit("did not verify 32 samples for each export")
        bundles = set()
        for rec in report["files"]:
            plan = out / rec["plan"]
            data = json.loads(subprocess.check_output([cli, "audit", "--plan", plan, "--json"], env=env))
            if data["targets"] != ["native", "wasm"]:
                raise SystemExit("missing target")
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
