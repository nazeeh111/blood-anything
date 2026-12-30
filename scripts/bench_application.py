#!/usr/bin/env python3
"""From an ordinary Python driver to guarded, independently checked application timings."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

if __package__:
    from .verify_distance import SOURCE, SOURCE_SHA256
else:
    from verify_distance import SOURCE, SOURCE_SHA256

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import digest, file_hash, key, load, open_seal, require, save

# The driver knows nothing about Blood. Its Python dependency is byte-for-byte
# upstream. The strings have disjoint alphabets, so the distance is exactly n.
DRIVER = """import sys
from levenshtein_distance import levenshtein_distance

if __name__ == "__main__":
    n = int(sys.argv[1])
    comparisons = int(sys.argv[2])
    source = ("abc😀" * n)[:n]
    target = ("XYZ界" * n)[:n]
    score = 0
    for i in range(comparisons):
        score += levenshtein_distance(source, target)
    print(score)
"""
CASES = [("profile", 384, 16), ("one-short", 8, 1), ("batch", 128, 32)]


def setup(work):
    require(file_hash(SOURCE) == SOURCE_SHA256, "changed upstream source")
    shutil.copyfile(SOURCE, work / SOURCE.name)
    (work / "distance.py").write_text(DRIVER, encoding="utf-8")
    inputs = [json.dumps({"label": name, "args": [str(n), str(k)]}) for name, n, k in CASES[1:]]
    (work / "sizes.jsonl").write_text("\n".join(inputs) + "\n", encoding="utf-8")


def run(work, pairs):
    setup(work)
    env = dict(os.environ, BLOOD_DB=str(work / ".db"), PYTHONDONTWRITEBYTECODE="1")
    cmd = ["go", "--accelerate", "--timeout", "240", "--workloads", "sizes.jsonl", "--pairs", str(pairs),
           "--json", "--", "python3", "distance.py", *map(str, CASES[0][1:])]

    def invoke(*args, code=0):
        proc = subprocess.run(args, cwd=work, input=b"", capture_output=True, env=env, timeout=1800)
        require(proc.returncode == code, f"{args[0]} exited {proc.returncode}: {proc.stderr[:480]} {proc.stdout[:620]}")
        return proc.stdout

    cli = ROOT / "bin/blood-anything"
    result = json.loads(invoke(cli, *cmd))
    require(result["boundary"]["samples"] == len(CASES) and result["boundary"]["calls"] == [k for _, _, k in CASES],
            "wrong observed calls at the selected boundary")
    benchmark = result["benchmark"]
    require(result["kind"] == "library" and result["samples"] > 0, "expected a real library trial")
    require(json.loads(invoke(cli, "audit", "--acceleration", benchmark, "--json")) == result,
            "audit did not reproduce the trial")
    status = json.loads(invoke(cli, "status", "--agent"))
    require(status["status"] == result["status"] and status["prepared"] == result["prepared"]
            and status["benchmark"] == benchmark and status["next"]["runs_code"] is False
            and all("rollback" not in row and "launch" not in row for row in status["workloads"]),
            "could not resume the audited trial without exposing arguments")
    manifest = load(work / ".blood-anything/draft/translation.json")
    selected = [(rec["path"], fn["name"]) for rec in manifest["files"]
                for fn in rec["functions"] if fn.get("exported")]
    require(selected == [(SOURCE.name, "levenshtein_distance")], "selected a different boundary")
    measurements = open_seal(work / benchmark)["benchmark"]
    outputs = {}
    for task, row in zip(CASES, result["workloads"], strict=True):
        name, n, k = task
        expected = f"{n*k}\n".encode()
        require(row["label"] == name and row["calls"] == k, f"incorrect boundary count for {name}")
        require(invoke(*row["rollback"]) == expected, "independent output differs")
        if row["launcher"]:
            require(invoke(*row["launch"]) == expected, "installed launcher differs")
            invoke(*row["launch"], "unmeasured", code=125)
        outputs[name] = dict(length=n, calls=k, output=expected.decode().strip(), status=row["status"])
    require(file_hash(work / SOURCE.name) == SOURCE_SHA256 and (work / "distance.py").read_text() == DRIVER,
            "source changed during trial")
    with (work / SOURCE.name).open("a") as f:
        f.write("\n# upstream edit\n")
    invoke(cli, "audit", "--acceleration", benchmark, "--agent", code=2)
    status = json.loads(invoke(cli, "status", "--agent"))
    require(status["status"] == "stale" and "next" not in status, "stale workload promoted")
    for row in result["workloads"]:
        if row["launcher"]:
            invoke(*row["launch"], code=125)
    require(invoke(*result["workloads"][1]["rollback"]) == b"8\n", "rollback failed after source edit")
    return dict(command=["blood-anything", *cmd], source_sha256=SOURCE_SHA256, driver_sha256=digest(DRIVER.encode()),
                outputs=outputs, samples=result["samples"], timings=measurements, compiler=manifest["compiler"]["version"],
                observed=result["boundary"]["samples"],
                verified_sources=manifest["verified_sources"], python=platform.python_version(),
                system=platform.system(), machine=platform.machine(), stale_check=True, rollback=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=11)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    require(not args.out.exists(), "choose a new result file")
    before = {p: file_hash(p) for p in [Path(__file__), *sorted((ROOT / "src/blood_anything").rglob("*.py"))]}
    with tempfile.TemporaryDirectory(prefix="ba-distance-trial-") as folder:
        data = run(Path(folder).resolve(), args.pairs)
    require(all(file_hash(p) == sha for p, sha in before.items()), "engine changed during trial")
    data["sources_sha256"] = key({str(p.relative_to(ROOT)): sha for p, sha in before.items()})
    save(args.out, data, new=True)
    print(json.dumps(data["outputs"], indent=2))


if __name__ == "__main__":
    main()
