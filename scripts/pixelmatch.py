#!/usr/bin/env python3
"""Reproduce the count-preserving color mutation in a fresh, local copy."""
from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import file_hash, save, require
from blood_anything.session import Session, Failure


def mutant(source):
    red = "output[offset] = colors[start]"
    blue = "output[offset + 2] = colors[start + 2]"
    require(source.count(red) == source.count(blue) == 1, "review the injection point")
    return source.replace(red, "output[offset] = colors[start + 2]").replace(
        blue, "output[offset + 2] = colors[start]")


def replay(out, fresh):
    source = ROOT / "examples" / "pixelmatch"
    require(not out.exists(), "choose a new output directory")
    shutil.copytree(source, out, ignore=shutil.ignore_patterns(".blood-anything", "regressions",
                                                             "__pycache__", ".DS_Store"))
    port = out / "port" / "compare.blood"
    clean = port.read_text()
    session = Session(out)
    result = {"oracle": file_hash(out / "upstream" / "pixelmatch.mjs")}
    try:
        port.write_text(mutant(clean))
        try:
            session.verify(budget=48, fresh=0)
        except Failure as failure:
            bad = failure.report
            result["broken"] = {k: bad[k] for k in ("input", "expected", "actual", "difference",
                                                    "reduced", "regression", "target", "directory")}
            result["broken"]["build"] = bad["build"]
            reduced = bad["reduced"]
            for case in (bad, reduced):
                a, b = [case[k]["stdout"] for k in ("expected", "actual")]
                require(a["return"] == b["return"] and a["mutations"] != b["mutations"],
                        "this must be a wrong image with the correct count")
            require(reduced["expected"]["stdout"]["width"] == 1 and
                    reduced["expected"]["stdout"]["height"] == 1, "did not isolate a single pixel")
            print(f"Same count {bad['actual']['stdout']['return']}, mismatch {bad['difference']['path']}",
                  flush=True)
            print("Minimized to 1 pixel:", reduced["input"], flush=True)
            save(out / "broken.json", result["broken"])
        else:
            raise AssertionError("the mutant survived")
    finally:
        port.write_text(clean)
    fixed = Session(out).verify(fresh=fresh)
    require(any(row["source"] == "regression" for row in fixed["observations"]),
            "the repaired build was never checked against the regression")
    result["fixed"] = {k: fixed[k] for k in ("directory", "build", "seed", "fresh", "targets")}
    result["fixed"]["cases"] = len(fixed["observations"])
    save(out / "replay.json", result)
    print(f"Restored port matched {len(fixed['observations'])} inputs on {fixed['targets']}.")
    print("Evidence:", out / "replay.json")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--fresh", type=int, default=10)
    args = p.parse_args()
    # Keep both compilations in the same private store. The retained outputs
    # are the fixtures, manifests and builds in --out, never compiler caches.
    with tempfile.TemporaryDirectory(prefix="ba-pixels-") as tmp:
        os.environ["BLOOD_DB"] = str(Path(tmp) / "store")
        replay(args.out.resolve(), args.fresh)
