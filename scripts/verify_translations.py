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
import re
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


def reference(fixture, version):
    """Select the requested compiler from a recorded two-build replay, never from the observed run."""
    saved = json.loads((ROOT / "evidence" / fixture).read_bytes())
    if version == "0.0.25":
        return saved
    if version != "0.0.26":
        raise SystemExit(f"unverified compiler version: {version}")
    replay = json.loads((ROOT / "evidence/compilers-0.0.26.json").read_bytes())
    old, new = replay["runs"]
    if not (replay["status"] == old["status"] == new["status"] == "sampled"
            and saved["compiler"] == old["compiler"] and old["recording"] == new["recording"]
            and old["trace"] == new["trace"] and new["compiler"] == new["build"]["compiler"]
            and new["compiler"]["version"].startswith(f"blood {version} ")):
        raise SystemExit("missing a matching reference compiler replay")
    return {**saved, "compiler": new["compiler"]}


def compiler_option(parser):
    parser.add_argument("--blood-version", choices=["0.0.25", "0.0.26"], default="0.0.26",
                        help="expected Blood release (default 0.0.26, historical replay 0.0.25)")


def compare(saved, current, path="replay"):
    """Require matching typed values and identify the first differing field."""
    if isinstance(saved, dict) and isinstance(current, dict):
        if saved.keys() != current.keys():
            raise SystemExit(f"{path} missing {sorted(saved.keys() - current.keys())}, "
                             f"unexpected {sorted(current.keys() - saved.keys())}")
        for key in sorted(saved):
            compare(saved[key], current[key], f"{path}/{key}")
        return
    if path == "replay/compiler/sha256":
        # Compiler images differ by host. Both runs still need a binary fingerprint.
        if all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in (saved, current)):
            return
        raise SystemExit(f"{path} invalid binary fingerprint")
    if path == "replay/compiler/version" and isinstance(current, str) and isinstance(saved, str):
        # Blood can also put the image hash inside --version. Keep the store vintage.
        saved, current = (re.sub(r"\(#[0-9a-f]{8}, store vintage ", "(store vintage ", v)
                          for v in (saved, current))
    if type(saved) is not type(current) or saved != current:
        raise SystemExit(f"{path} expected {saved!r}, got {current!r}")


def checked_file(path, reported):
    actual = sha256(path.read_bytes()).hexdigest()
    if actual != reported:
        raise SystemExit(f"{path.name} differs from translation.json, inspect the generated project")
    return actual


def go_inputs():
    channels = (0, 1, 2, 127, 128, 255, 256, 32767, 32768, 65534, 65535)
    lines = [[]] + [[n] for n in range(256)] + [[13, 10], [10, 0], [255, 13, 10], [0, 10, 0]]
    return {
        "lengthNL": [[line] for line in lines],
        "sqDiff": [[x, y] for x in channels for y in channels],
        **{name: [[n] for n in range(257)] for name in ("EncodedLen", "DecodedLen", "MaxEncodedLen")},
    }


def go_sources(destination, files):
    """Use the installed, pinned Go sources. Do not fetch or switch toolchains."""
    home = subprocess.check_output(["go", "env", "GOROOT"], text=True,
        env={**os.environ, "GOTOOLCHAIN": "local", "GOWORK": "off"}).strip()
    root = Path(home) / "src"
    for name in ("encoding/csv/reader.go", "encoding/hex/hex.go", "encoding/ascii85/ascii85.go",
                 "image/color/color.go"):
        source = root / name
        checked_file(source, files[name]["original"])
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.read_bytes())
        checked_file(path, files[name]["original"])


def run(folder, source, batches=None):
    batches = inputs() if batches is None else batches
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
        if (report["status"] != "sampled" or report["partial"] or report["targets"] != ["native", "wasm"]
                or report["exports"] != len(batches) or report["verified_exports"] != len(batches)):
            raise SystemExit("incomplete replay, inspect translated/translation.json")
        for record in report["files"]:
            plan = generated / record["plan"]
            data = json.loads(subprocess.check_output([cli, "audit", "--plan", plan, "--json"], env=env))
            src, port = record["path"], record["output"]
            if (src in result["files"] or data["targets"] != report["targets"]
                    or data["build"]["compiler"] != report["compiler"]
                    or data["build"]["sources"] != report["sources"]):
                raise SystemExit(f"{src} has duplicate or inconsistent build evidence")
            result["files"][src] = {
                "original": checked_file(source / src, record["sha256"]),
                "generated": checked_file(generated / "port" / port, report["sources"][port])}
            for row in data["observations"]:
                expected = row["expected"]["stdout"]
                name = row["input"]["function"]
                if (name not in batches or name in result["results"] or not isinstance(expected, list)
                        or len(expected) != len(batches[name])
                        or checksum(row["input"]["inputs"]) != checksum(batches[name])):
                    raise SystemExit(f"{src}/{name} wrong input batch or result count")
                for target, obs in row["results"].items():
                    if obs["digest"] != checksum(row["expected"]):
                        raise SystemExit(f"{src}/{name} different {target} output")
                checks = {target: obs["metrics"]["bridge"]["calls"]
                          for target, obs in row["results"].items()}
                if checks != {"native": len(expected), "wasm": len(expected)}:
                    raise SystemExit(f"{src}/{name} expected {len(expected)} calls per target, got {checks}")
                result["results"][name] = dict(source=record["path"], count=len(expected),
                    inputs_sha256=checksum(batches[name]), outputs_sha256=checksum(expected), calls=checks)
                print(name, len(expected), "native + wasm", flush=True)
    if set(result["results"]) != set(batches) or result["inputs"] != sum(map(len, batches.values())):
        raise SystemExit("missing results")
    (folder / "results.json").write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--go-stdlib", action="store_true", help="use Go 1.26.12 standard library sources")
    parser.add_argument("--out", type=Path, required=True, help="new directory for this run")
    parser.add_argument("--cache", type=Path, help="reuse verified upstream sources between runs")
    compiler_option(parser)
    args = parser.parse_args()
    if args.cache and args.go_stdlib:
        parser.error("--go-stdlib uses the installed Go toolchain instead of a cache")
    folder = args.out.resolve()
    folder.mkdir(parents=True)
    fixture = "go-stdlib.json" if args.go_stdlib else "translated.json"
    saved = reference(fixture, args.blood_version)
    if args.go_stdlib:
        go_sources(folder / "inputs", saved["files"])
        current = run(folder, folder / "inputs", go_inputs())
    else:
        from upstream_functions import prepare
        source = folder / "inputs"
        if args.cache:
            # A user's cache may have unrelated files. Run only checked, named copies.
            inputs_cache = args.cache.resolve()
            prepare(inputs_cache)
            source.mkdir()
            for name, row in saved["files"].items():
                if Path(name).name != name or name in ("", ".", ".."):
                    raise SystemExit("invalid source name")
                data = (inputs_cache / name).read_bytes()
                if sha256(data).hexdigest() != row["original"]:
                    raise SystemExit(f"cached source changed: {name}")
                with (source / name).open("xb") as f:
                    f.write(data)
        else:
            prepare(source)
        current = run(folder, source)
    compare(saved, current)
    print(f"Matched {len(current['files'])} source pairs and {current['inputs']} inputs per target")
