#!/usr/bin/env python3
"""Translate unchanged functions from five upstream projects and replay both targets."""
from __future__ import annotations

import argparse
from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
from random import Random
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def inputs():
    rng = Random(711)
    def varied(limit, edges):
        values = dict.fromkeys(edges)
        while len(values) < 128:
            values[rng.randint(0, limit)] = None
        return [[n] for n in values]

    def pairs(low, high, edges):
        values = dict.fromkeys(edges)
        while len(values) < 128:
            values[rng.randint(low, high), rng.randint(low, high)] = None
        return [list(p) for p in values]

    tests = {
        "isleap": [[year] for year in range(1601, 2001)],
        "leapdays": pairs(-2000, 3000, [(-401, 1), (-4, 0), (0, 1), (1, 1), (2000, 2400)]),
        "paethPredictor": [list(p) for p in product((0, 1, 2, 127, 128, 254, 255), repeat=3)],
        "dynamic_lucas_number": [[i] for i in range(46)],
        "square_pyramidal_number": varied(300079, [0, 1, 2, 3, 300079]),
        "number_of_haar_features": pairs(0, 258, [(0, 0), (1, 1), (12, 19), (258, 258)]),
        "signum": [[v] for v in [0.0, -0.0, -1.0, 1.0, -0.125, 0.125] +
                   [rng.uniform(-5000, 5000) for _ in range(122)]],
    }
    for n in (5, 10, 100):
        tests[f"div{n}"] = varied(2**53 - 1, [0, 1, n - 1, n, n + 1, 2**53 - 1])
    return tests


def checksum(obj):
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def run(folder, source):
    batches = inputs()
    path = folder / "cases.jsonl"
    with path.open("x") as stream:
        for name, rows in batches.items():
            print(json.dumps(dict(function=name, inputs=rows)), file=stream)
    generated = folder / "translated"
    cli = ROOT / "bin/blood-anything"
    with tempfile.TemporaryDirectory(prefix="ba-oss-") as tmp:
        env = {**os.environ, "BLOOD_DB": str(Path(tmp) / "store")}
        cmd = [cli, "translate", source, generated, "--strict", "--verify",
               "--cases", path, "--target", "both"]
        for name in batches:
            cmd.extend(["--function", name])
        subprocess.run(cmd, env=env, check=True)
        report = json.loads((generated / "translation.json").read_bytes())
        result = dict(compiler=report["compiler"], targets=report["targets"],
                      emitted=report["emitted"], exports=report["exports"],
                      inputs=report["verified_samples"], files={}, results={})
        if report["targets"] != ["native", "wasm"] or report["exports"] != len(batches):
            raise SystemExit("missing target or public function")
        for record in report["files"]:
            plan = generated / record["plan"]
            data = json.loads(subprocess.check_output([cli, "audit", "--plan", plan, "--json"], env=env))
            result["files"][record["path"]] = {
                "original": record["sha256"], "generated": report["sources"][record["output"]]}
            for row in data["observations"]:
                expected = row["expected"]["stdout"]
                name = row["input"]["function"]
                if (name in result["results"] or checksum(row["input"]["inputs"]) != checksum(batches[name])
                        or len(expected) != len(batches[name])):
                    raise SystemExit("wrong input batch or result count")
                checks = {target: obs["metrics"]["bridge"]["calls"]
                          for target, obs in row["results"].items()}
                if checks != {"native": len(expected), "wasm": len(expected)}:
                    raise SystemExit("missing native or Wasm invocations")
                result["results"][name] = dict(source=record["path"], count=len(expected),
                    inputs_sha256=checksum(batches[name]), outputs_sha256=checksum(expected), calls=checks)
                print(name, len(expected), "native + wasm", flush=True)
    if set(result["results"]) != set(batches) or result["inputs"] != sum(map(len, batches.values())):
        raise SystemExit("missing results")
    (folder / "results.json").write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new directory for this run")
    args = parser.parse_args()
    folder = args.out.resolve()
    folder.mkdir(parents=True)
    from upstream_functions import prepare
    prepare(folder / "inputs")
    current = run(folder, folder / "inputs")
    saved = json.loads((ROOT / "evidence/translated.json").read_text())
    for field in ("targets", "emitted", "exports", "inputs", "results"):
        if current[field] != saved[field]:
            raise SystemExit(f"Different verification evidence for {field}, inspect both runs")
