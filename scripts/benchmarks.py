#!/usr/bin/env python3
"""Produce isolated, auditable whole-process comparisons on the two distance callers."""
from pathlib import Path
import argparse
import json
import os
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def benchmark(out, cli, pairs, fixed=False):
    out.mkdir(parents=True, exist_ok=False)
    records = {}
    runs = [("python", "blood-anything.json"), ("leven", "leven.json")]
    if fixed:
        runs = [("sweep", "sweep.json")]
    with tempfile.TemporaryDirectory(prefix="ba-benchmark-") as tmp:
        folder = Path(tmp) / "caller"
        # Temporary checkout identities must not leave compiler stores behind.
        env = {**os.environ, "BLOOD_DB": str(Path(tmp) / "store")}
        shutil.copytree(ROOT / "examples/distance", folder, ignore=shutil.ignore_patterns(
            ".blood-anything", "__pycache__", ".DS_Store"))
        for experiment, plan in runs:
            if fixed:
                spec = json.loads((folder / "blood-anything.json").read_text())
                spec["benchmark"] = [
                    dict(label=f"{n} × 16", input=dict(left=("abcZ"*n)[:n],right=("aZcd"*n)[:n],repeat=16))
                    for n in (0, 8, 32, 64, 128, 256, 384)
                ]
                spec["cases"] = spec["cases"][:3]
                spec["workload"] = spec["benchmark"][-1]["input"]
                spec["timeout"] = 360
                (folder / plan).write_text(json.dumps(spec,ensure_ascii=False))
                (out / "plan.json").write_text(json.dumps(spec,ensure_ascii=False,indent=2)+"\n")
            print("Measuring", experiment, "load", os.getloadavg(), flush=True)
            command = [cli, "bench", "--json", "--pairs", str(pairs), "--plan", plan]
            result = subprocess.run(command, capture_output=True, cwd=folder, env=env)
            if result.returncode:
                raise SystemExit((result.stderr + result.stdout).decode(errors="replace")[:1500])
            data = json.loads(result.stdout)
            audit = subprocess.check_output([cli, "audit", "--json", "--plan", plan], cwd=folder, env=env)
            if json.loads(audit) != data:
                raise SystemExit("audit drifted")
            (out / f"{experiment}.json").write_bytes(result.stdout)
            for target, result in data["benchmark"]["results"].items():
                rows = records[f"{experiment}/{target}"] = []
                for item in result["buckets"]:
                    row = {k: item[k] for k in ("label", "pairs", "speedup", "interval", "decision")}
                    rows.append(row)
                    print(experiment, target, row, flush=True)
    (out / "summary.json").write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True, help="new output directory")
    p.add_argument("--cli", type=Path, default=ROOT / "bin" / "blood-anything")
    p.add_argument("--pairs", type=int, default=11)
    p.add_argument("--fixed", action="store_true", help="hold Python calls at 16 and vary only the length")
    args = p.parse_args()
    benchmark(args.out.resolve(), str(args.cli.resolve()), args.pairs, args.fixed)
