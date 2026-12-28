#!/usr/bin/env python3
"""Translate Unicode examples once and replay unpublished rows on both backends."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/blood-anything"
EXAMPLES = {
    "codepoints.py": "def points(s): return len(s)\n",
    "pricing.mjs": """export function units(s) { return s.length; }
export function qualifies(s) { return s.startsWith('VIP') || s.length >= 8; }
export function valid(s) { return s === 'ok' || (s.endsWith('🎈') && s.includes('A')); }
export function cost(n, member) { return member || n >= 120 ? 0 : 15; }
""",
    "band.rb": """def band(n, enabled)
  enabled || n.odd? ? n / 3 : n % 7
end
""",
    "units.mts": """export function first(s: string): number {
    return s.length ? s.charCodeAt(0) : -1
}
""",
    "bytes.rs": """pub fn excess(s: &str) -> usize { s.len() - s.chars().count() }
pub fn sum(s: &str) -> u32 { s.bytes().map(u32::from).sum() }
""",
    "runes.go": """package sample
import "unicode/utf8"
func Extra(s string) int { return len(s) - len([]rune(s)) }
func Count(s string) int { return utf8.RuneCountInString(s) }
func Sum(s string) int {
    n := 0
    for i := 0; i < len(s); i++ { n += int(s[i]) }
    return n
}
""",
}


def exercise(root):
    env = {**os.environ, "BLOOD_DB": str(root / "db")}
    src = root / "source"
    src.mkdir()
    for path, data in EXAMPLES.items():
        (src / path).write_text(data)

    def calls(name, words, numbers):
        path = root / name
        with path.open("w") as f:
            for fn in ("points", "units", "qualifies", "valid", "first", "excess", "sum", "Extra", "Count", "Sum"):
                print(json.dumps(dict(function=fn, inputs=[[w] for w in words])), file=f)
            for fn in ("cost", "band"):
                print(json.dumps(dict(function=fn, inputs=numbers)), file=f)
        return path

    seed = calls("seed.jsonl", ["hi"], [[52, False]])
    out = root / "draft"
    subprocess.run([CLI, "translate", src, out, "--strict", "--cases", seed], env=env, check=True)
    words = ["", "é", "a\0😀", "😀", "e\u0301", "\U0010ffff", "中", "\n", "a" * 65,
             "VIP", "ok", "aA🎈", "a䄀\0🎈", "😀😀😀😀", "VIP123"]
    numbers = [[-10, True], [-9, False], [-8, False], [0, True], [119, False], [120, False], [121, True]]
    cases = calls("probes.jsonl", words, numbers)
    subprocess.run([CLI, "verify", out, "--target", "both", "--cases", cases],
                   env=env, check=True, timeout=900)
    report = json.loads((out / "translation.json").read_bytes())
    if (report["status"] != "sampled" or report["verified_samples"] != 10 * len(words) + 2 * len(numbers)
            or report["targets"] != ["native", "wasm"] or report["sources"] != report["verified_sources"]):
        raise ValueError("incomplete text verification")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="ba-text-") as tmp:
        exercise(Path(tmp))
