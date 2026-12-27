#!/usr/bin/env python3
"""Compare the same call graph with one crossing per item and one per workload."""
from pathlib import Path
import argparse
import json
import os
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(out, pairs):
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="ba-boundary-") as tmp:
        project = Path(tmp) / "boundary"
        shutil.copytree(ROOT / "examples/boundary",project,ignore=shutil.ignore_patterns(
            ".blood-anything","__pycache__"))
        # Both callers share the same source checkout and compatible store.
        env = {**os.environ, "BLOOD_DB": str(Path(tmp) / "store")}
        def cli(*args):
            p = subprocess.run([ROOT / "bin/blood-anything", *args],cwd=project, env=env,
                               capture_output=True, text=True)
            if p.returncode:
                raise SystemExit((p.stderr + p.stdout)[:1400])
            return json.loads(p.stdout)
        profile = cli("profile","--json","--","python3","tasks.py")
        (out/"profile.json").write_text(json.dumps(profile,indent=2)+"\n")
        for label,manifest,calls in (("group","blood-anything.json",1), ("split","split.json",150000)):
            print("Measuring",label,flush=True)
            data = cli("bench","--pairs",str(pairs),"--json","--plan",manifest)
            if cli("audit","--json","--plan",manifest) != data:
                raise SystemExit("audit changed")
            bucket = data["benchmark"]["results"]["native"]["buckets"][0]
            if not all(row["candidate"]["bridge"]["calls"] == calls for row in bucket["raw"]):
                raise SystemExit("unexpected crossing count")
            print(label, calls, bucket["speedup"], bucket["interval"], bucket["decision"],flush=True)
            (out/(label+".json")).write_text(json.dumps(data,indent=2)+"\n")


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--pairs",type=int,default=11)
    args=p.parse_args()
    run(args.out.resolve(),args.pairs)
