#!/usr/bin/env python3
"""Run Pixelmatch's unmodified Node tests against the oracle and both compiled adapters."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {"pixelmatch": ("mapbox/pixelmatch", "40558aa7a835ce822771b564c88b644b455627df"),
           "pngjs": ("pngjs/pngjs", "c565210c602527eb459f857eeb78183997482d5b")}


def checkout(cache, name):
    repo, commit = SOURCES[name]
    where = cache / name
    if not where.exists():
        where.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=where, check=True)
        subprocess.run(["git", "fetch", "--depth", "1", "https://github.com/" + repo + ".git", commit],
                       cwd=where, check=True)
        subprocess.run(["git", "checkout", "-q", "--detach", commit], cwd=where, check=True)
    if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=where, text=True).strip() != commit:
        raise SystemExit(f"wrong upstream revision in {where}")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=where):
        raise SystemExit(f"dirty upstream checkout in {where}")
    return where


def run(cache, bundle):
    pm = checkout(cache, "pixelmatch")
    png = checkout(cache, "pngjs")
    example = ROOT / "examples" / "pixelmatch"
    if (example / "upstream" / "pixelmatch.mjs").read_bytes() != (pm / "index.js").read_bytes():
        raise SystemExit("oracle bytes differ from upstream")
    print("Test SHA256", hashlib.sha256((pm / "test/test.js").read_bytes()).hexdigest(), flush=True)
    with tempfile.TemporaryDirectory(prefix="ba-upstream-") as folder:
        work = Path(folder)
        shutil.copytree(pm / "test", work / "test")
        shutil.copyfile(pm / "package.json", work / "package.json")
        dep = work / "node_modules" / "pngjs"
        shutil.copytree(png / "lib", dep / "lib")
        shutil.copyfile(png / "package.json", dep / "package.json")
        shutil.copyfile(example / "bridge.mjs", work / "pixel.mjs")
        errors = 0
        for mode in ("original", "native", "wasm"):
            env = dict(os.environ, BA_TARGET=mode)
            for k in ("UPDATE", "BA_WITNESS", "NODE_OPTIONS"):
                env.pop(k, None)
            if mode == "original":
                shutil.copyfile(pm / "index.js", work / "index.js")
            else:
                url = (bundle / "bridge.mjs").resolve().as_uri()
                (work / "index.js").write_text(
                    f'import api from {json.dumps(url)};\nimport {{pixelmatch}} from "./pixel.mjs";\n'
                    'export default pixelmatch(api);\n')
            print(f"## {mode}", flush=True)
            status = subprocess.run(["node", "--test", "--test-reporter=tap", "test/test.js"],
                                    cwd=work, env=env).returncode
            errors += status != 0
        if errors:
            raise SystemExit(f"{errors} failing suite(s)")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--cache", type=Path, required=True, help="two pinned public Git clones, fetched on first run")
    cli.add_argument("--bundle", type=Path, required=True, help="directory containing both builds")
    args = cli.parse_args()
    run(args.cache.resolve(), args.bundle)
