#!/usr/bin/env python3
"""Run the same measured Python call graph through already-installed, named CLIs."""
from pathlib import Path
import argparse
import hashlib
import json
import platform
import re
import subprocess
import tempfile
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "examples/boundary/tasks.py").read_text()

def compare(args):
    commands = {
        "blood-anything": [str(args.cli.resolve()), "profile", "--json", "--", "python3", "tasks.py"],
        "rust-anything": [str(args.rust.resolve()), "profile", ".", "--json", "--", "python3", "tasks.py"],
        "agnogad": [str(args.agnogad.resolve()), "profile", ".", "--cmd", "python3 tasks.py", "--json"],
        "vincentkoc": ["node", str(args.vincentkoc.resolve()), "worth-it", ".", "tasks.py", "--json"],
    }
    result = {"workload": SOURCE, "python": platform.python_version(), "runs": {}}
    for tool, cmd in commands.items():
        with tempfile.TemporaryDirectory(prefix="ba-profile-test-") as name:
            root = Path(name)
            (root / "tasks.py").write_text(SOURCE)
            index = 1 if cmd[0] == "node" else 0
            version = subprocess.run([*cmd[:index + 1], "--version"], cwd=root, timeout=120,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            start = perf_counter_ns()
            proc = subprocess.run(cmd, capture_output=True, cwd=root, timeout=300, text=True)
            elapsed = perf_counter_ns() - start
            def scrub(text):
                text = text.replace(name, "<workload>").replace(str(ROOT), "<checkout>")
                return re.sub(r'/Users/[^/\s]+', '~', text)
            row = dict(version=version.stdout.strip()[:100], status=proc.returncode,
                       arguments=cmd[index + 1:], wall_ns=elapsed,
                       entry_sha256=hashlib.sha256(Path(cmd[index]).read_bytes()).hexdigest(),
                       stdout=scrub(proc.stdout), stderr=scrub(proc.stderr))
            result["runs"][tool] = row
            print(tool, row["version"], row["status"], (row["stderr"] or row["stdout"])[:220], flush=True)
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for tool in ("rust", "agnogad", "vincentkoc", "out"):
        p.add_argument("--" + tool, required=True, type=Path)
    p.add_argument("--cli", default=ROOT / "bin/blood-anything", type=Path)
    compare(p.parse_args())
