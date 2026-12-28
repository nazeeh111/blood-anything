"""Test compound results on native and Wasm, including direct Node integrations."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile

from check_programs import CLI, run_json


RUST = r'''fn positive(x: i32) -> Option<i32> {
    if x < 1 { return None; }
    Some(x)
}
pub fn prior(x: i32) -> Option<i32> {
    let n = positive(x)?;
    Some(n - 1)
}
pub fn price(x: i32, member: bool) -> Result<i32, &'static str> {
    let n = positive(x).ok_or("choose $1 or more")?;
    if n > 900 && !member { return Err("limit 🐦\n"); }
    Ok(n)
}
pub fn quote(x: i32, member: bool) -> Result<i32, &'static str> {
    let n = price(x, member)?;
    Ok(n - 1)
}
pub fn valid(x: i32) -> bool { price(x, false).is_ok() }
pub fn bounds(x: i32) -> Result<i32, &'static str> {
    if x == 0 { return Err(""); }
    Ok(x)
}
'''

JS = """export function clean(words) {
  const out = [];
  for (const word of words) {
    if (word.length < 2) continue;
    out.push(word);
  }
  return out;
}
"""

TS = """export const visible = (labels: string[]): string[] =>
  labels.filter(label => label !== "" && !label.startsWith("#"))
"""


def exercise(root):
    source = root / "sources"
    source.mkdir()
    env = {**os.environ, "BLOOD_DB": str(root / "db")}
    for name, body in (("steps.rs", RUST), ("clean.mjs", JS), ("labels.mts", TS)):
        (source / name).write_text(body)
    nums = [-2**31, -1, 0, 1, 900, 901, 2**31 - 1]
    arrays = [[], [""], ["😀", "", "a", "😀", "#", "#👩‍💻"], ["\ufeff", "\0", "e\u0301", "#", "\n\n"],
              ["a" * 512, "", " "], ["", "z"] * 2000]
    calls = {"prior": [[n] for n in nums], "bounds": [[n] for n in nums], "valid": [[n] for n in nums],
             "quote": [[n, flag] for n in nums for flag in (False, True)],
             "clean": [[row] for row in arrays], "visible": [[row] for row in arrays]}
    names = [s for name in calls for s in ("-f", name)]

    def write(path, requests):
        path.write_text("".join(json.dumps(dict(function=k, inputs=rows)) + "\n" for k, rows in requests.items()))
        return path

    out = root / "draft"
    seed = write(root / "seed", {"clean": [[["a"]]]})
    run_json(root, env, "translate", source, out, "--cases", seed, "--strict", *names)
    doc = run_json(root, env, "verify", out, "--cases", write(root / "rows", calls), "--target", "both")
    if doc["verified_samples"] != sum(map(len, calls.values())) or doc["targets"] != ["native", "wasm"]:
        raise ValueError("incomplete compound replay")
    results = {}
    for record in doc["files"]:
        plan = out / record["plan"]
        evidence = run_json(root, env, "audit", "--plan", plan)
        for row in evidence["observations"]:
            results[row["input"]["function"]] = row["expected"]["stdout"]
        if record["path"] == "labels.mts":
            subprocess.run(["node", "--input-type=module", "-e", """
                import assert from "node:assert/strict"
                import { loadPort } from "./port.mjs"
                const [plan, cli] = process.argv.slice(1)
                const events = []
                for (const target of ["native", "wasm"]) {
                    for (const mode of ["original", "blood", "shadow"]) {
                        const port = await loadPort(plan, {target, mode, cli, report: e => events.push(e)})
                        assert.deepEqual(port.visible(["", "#a", "🙂", "🙂"]), ["🙂","🙂"])
                        assert.throws(() => port.visible(["a", 3]), TypeError)
                        assert.deepEqual(events, [])
                    }
                }
            """, plan, CLI], cwd=out, env=env, check=True, timeout=600)
    expected = {
        "prior": [{"some": x - 1} if x > 0 else {"none": True} for x in nums],
        "bounds": [{"ok": x} if x else {"err": ""} for x in nums],
        "valid": [1 <= x <= 900 for x in nums],
        "quote": [{"err": "choose $1 or more"} if x < 1 else
                  {"err": "limit 🐦\n"} if x > 900 and not member else {"ok": x - 1}
                  for x, member in calls["quote"]],
        "visible": [[s for s in row if s and not s.startswith("#")] for row in arrays],
        "clean": [[s for s in row if len(s.encode("utf-16-le")) >= 4] for row in arrays],
    }
    if json.dumps(expected, sort_keys=True) != json.dumps(results, sort_keys=True):
        raise ValueError("compound results disagree with independent expectations")
    print("PASS Rust tagged values and JS/TS filters", doc["verified_samples"], doc["targets"])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="ba-compound-") as tmp:
        exercise(Path(tmp))
