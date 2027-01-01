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
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.blood_releases import BLOOD, DEFAULT, version_key
from blood_anything.core import Problem, parse, require

_BASE = "0.0.25"  # The original upstream observations were recorded on this release.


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


def _versions():
    return sorted((v for v in BLOOD if version_key(v) >= version_key(_BASE)), key=version_key)


def _link(path, compiler, version, anchor):
    link = parse(path.read_bytes(), path.name)
    if "hosted" in link:
        meta = link["hosted"]
        release = meta["release"]
        require(re.fullmatch("[0-9a-f]{40}", meta["revision"]) and release["version"] == version
                and (version not in BLOOD or release["sha256"] == BLOOD[version]), "incorrect hosted release")
        mac = dict(status=link["status"], runs=link["runs"])
        linux = meta["linux"]
        for system, machine, pair in (("darwin", "arm64", mac), ("linux", "x86_64", linux)):
            job = meta["jobs"][system]
            require(all(type(job[k]) is int and job[k] > 0 for k in ("job", "run", "attempt"))
                    and job["sha256"] == checksum(pair) and all(
                        (row["build"]["os"], row["build"]["machine"]) == (system, machine) for row in pair["runs"]),
                    "incorrect compiler job or host")
        _pair(linux, linux["runs"][0]["compiler"], version, anchor)
        for a, b in zip(mac["runs"], linux["runs"], strict=True):
            require(_vintage(a["compiler"]["version"]) == _vintage(b["compiler"]["version"])
                    and a["compiler"]["sha256"] != b["compiler"]["sha256"],
                    "expected distinct compiler images of the same release across hosts")
    return _pair(link, compiler, version, anchor)


def _vintage(version):
    return re.sub(r"\(#[0-9a-f]{8}, store vintage ", "(store vintage ", version)


def _pair(link, compiler, version, anchor):
    old, new = link["runs"]
    require(link["status"] == old["status"] == new["status"] == "sampled"
            and old["compiler"] == compiler and old["recording"] == new["recording"]
            and re.fullmatch("[0-9a-f]{64}", old["recording"])
            and new["compiler"]["version"].startswith(f"blood {version} ")
            and old["compiler"]["sha256"] != new["compiler"]["sha256"], "wrong reference compiler pair")
    for row in (old, new):
        build = row["build"]
        require(row["compiler"] == build["compiler"] and re.fullmatch("[0-9a-f]{64}", row["compiler"]["sha256"])
                and row["targets"] == ["native", "wasm"] and type(row["cases"]) is int
                and row["cases"] == anchor["cases"] and row["trace"] == anchor["trace"]
                and build["sources"] == anchor["build"]["sources"], "compiler replay changed")
        artifacts = build["artifacts"]
        require(set(artifacts) == {"app", "app.wasm", "wasi.mjs"}
                and len(set(artifacts.values())) == 3
                and all(re.fullmatch("[0-9a-f]{64}", v) for v in artifacts.values()),
                "wrong compiler artifact inventory")
        for target, name in (("native", "app"), ("wasm", "app.wasm")):
            item = build[target]
            require(item["file"] == name and item["sha256"] == artifacts[name], "compiler artifact changed")
    return new["compiler"]


def reference(fixture, version):
    """Carry the original observations forward only through consecutive, pinned replays."""
    versions = _versions()
    if version not in versions or _BASE not in versions:
        raise SystemExit(f"unverified compiler version: {version}")
    path = ROOT / "evidence" / fixture
    try:
        saved = parse(path.read_bytes(), fixture)
        compiler = saved["compiler"]
        require(compiler["version"].startswith(f"blood {_BASE} "), "unexpected baseline compiler")
        if version == _BASE:
            return saved
        path = ROOT / "evidence/compilers.json"
        anchor = parse(path.read_bytes(), path.name)["runs"][-1]
        require(anchor["compiler"] == compiler and anchor["status"] == "sampled"
                and anchor["cases"] > 0 and re.fullmatch("[0-9a-f]{64}", anchor["trace"]),
                "unexpected compiler baseline")
        for step in versions[1:versions.index(version) + 1]:
            path = ROOT / "evidence" / f"compilers-{step}.json"
            compiler = _link(path, compiler, step, anchor)
        return {**saved, "compiler": compiler}
    except (OSError, Problem, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise SystemExit(f"invalid reference compiler replay in {path.name}: {exc}") from exc


def compiler_option(parser):
    parser.add_argument("--blood-version", choices=_versions(), default=DEFAULT,
                        help=f"expected Blood release (default {DEFAULT}, historical replay {_BASE})")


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
        saved, current = _vintage(saved), _vintage(current)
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


def captured_digits(folder, source, store):
    """Run real Rust tests, then check each distinct argument in production mode."""
    from blood_anything.core import open_seal
    from blood_anything.session import Session
    names = ("sum_digits_iterative", "sum_digits_recursive")
    roots = [0, 1, 1234, 42161, 500010, -1, -246, -11, -42161, -500010, 1000000000, 300]
    nested = [int(str(abs(n))[:k]) for n in roots for k in range(1, len(str(abs(n))))]
    expected = {names[0]: set(roots), names[1]: set(roots + nested)}
    calls, distinct = 2 * len(roots) + len(nested), sum(map(len, expected.values()))
    draft = folder / "observed"
    env = dict(os.environ, BLOOD_DB=str(store))

    def agent(*args, code=0):
        check = subprocess.run([ROOT / "bin/blood-anything", *args, "--agent"], cwd=folder,
                               env=env, capture_output=True, timeout=1500)
        require(check.returncode == code, (check.stdout + check.stderr)[:800].decode(errors="replace"))
        return json.loads(check.stdout)

    selection = [arg for name in names for arg in ("-f", name)]
    # The generated control is always zero. Every nonzero call must come from the tests.
    report = agent("translate", source, draft, *selection, "--strict", "--verify", "--rust-tests",
                   "--target", "both", "--min", "0", "--max", "0", "--count", "1")
    require(report["status"] == "sampled" and report["verified_samples"] == distinct
            and report["rust_tests"] == dict(passed=8, ignored=0, calls=calls, distinct=distinct,
                                             mode="native", native_calls=24, runs=2),
            "unexpected Rust test inventory or call count")
    verified = Session.from_path(draft / "blood-anything.json", read_only=True).audit()
    receipt = verified["rust_suite"]
    require(agent("status", draft)["rust_tests"] == report["rust_tests"]
            and len(receipt["order"]) == 24 and len(receipt["runs"]) == 2, "lost native bridge evidence")
    bundle = folder / "rust-library"
    exported = agent("export", draft, bundle)
    require(exported["status"] == "exported" and sha256((bundle / "bridge.rs").read_bytes()).hexdigest()
            == receipt["bridge_sha256"], "detached Rust bridge differs from the tested file")
    seen = {name: set() for name in names}
    for row in verified["observations"]:
        name = row["input"]["function"]
        inputs = [x for x, in row["input"]["inputs"]]
        seen[name].update(inputs)
        require(row["expected"]["stdout"] == [sum(map(int, str(abs(n)))) for n in inputs]
                and {t: r["metrics"]["bridge"]["calls"] for t, r in row["results"].items()}
                == {"native": len(inputs), "wasm": len(inputs)}, "missing call or wrong captured digit sum")
    require(seen == expected, "captured inputs differ from the upstream cases and their recursive calls")

    # A doubled sum still returns 0 for the generated input. Test-derived
    # values must expose the fault and survive repair as a regression.
    port = draft / "port/port.blood"
    before = port.read_bytes()
    require(before.count(b"return v_result\n") == 1, "expected one iterative return")
    try:
        port.write_bytes(before.replace(b"return v_result\n", b"return (v_result * 2u32)\n"))
        failed = agent("verify", draft, code=1)
        fixture = Path(failed["regression"])
        require(failed["status"] == "mismatch" and fixture.is_relative_to(draft) and fixture.is_file(),
                "the captured nonzero input did not expose the mutation")
        case = open_seal(fixture)["input"]
        require(case["function"] == names[0] and len(case["inputs"]) == 1
                and case["inputs"][0][0] in expected[names[0]] - {0}, "expected one real failing test input")
    finally:
        port.write_bytes(before)
    repaired = agent("verify", draft)
    require(repaired["status"] == "sampled" and repaired["verified_samples"] > distinct
            and repaired["targets"] == ["native", "wasm"] and fixture.is_file(), "repair lost the regression")
    require(repaired["rust_tests"] == report["rust_tests"], "missing native suite after repair")
    print("Ran 8 original Rust tests through 24 native bridge calls on each of two runs.")
    print(f"Matched {distinct} distinct inputs from {calls} calls in 8 Rust tests on both targets. "
          "Caught the doubled result and verified the repair.")


def rust_digits(folder, version):
    """Use one intact Rust source file and two independent width probes."""
    from upstream_functions import MANIFEST, _fetch
    project = parse(MANIFEST.read_bytes(), MANIFEST.name)["algorithms.rs"]
    pin = {"path": "src/math/sum_of_digits.rs",
           "sha256": "cf5ade64c800b1d4725c10177e1475c4a58da618d0d64cc2d66c42505e20a711"}
    data = _fetch(project, pin)
    source = folder / "inputs"
    source.mkdir(parents=True)
    (source / "sum_of_digits.rs").write_bytes(data)
    # Keep numbers crossing the JSON boundary exact. Exercise the 64-bit
    # minimum inside Rust and Blood and compare the unsigned magnitude there.
    (source / "bounds.rs").write_text("""pub fn magnitude(n: i32) -> u32 { n.unsigned_abs() }

pub fn beyond_max(offset: i64) -> bool {
    let value = i64::MIN + offset;
    value.unsigned_abs() > i64::MAX.unsigned_abs()
}
""")
    rng = Random(711)
    values = [-2**31, -2**31 + 1, -1000000000, -500010, -42161, -246, -11, -1, 0, 1, 9, 10,
              11, 99, 100, 300, 1234, 42161, 500010, 1000000000, 2**31 - 1]
    while len(values) < 256:
        n = rng.randrange(-2**31, 2**31)
        if n not in values:
            values.append(n)
    digits = [sum(map(int, str(n).lstrip("-"))) for n in values]
    offsets = [0, 1, 2, 2**32, 2**53 - 1]
    expected = {"sum_digits_iterative": digits, "sum_digits_recursive": digits,
                "magnitude": list(map(abs, values)), "beyond_max": [x == 0 for x in offsets]}
    cases = {name: [[n] for n in (offsets if name == "beyond_max" else values)] for name in expected}
    result = run(folder, source, cases)
    require(result["compiler"]["version"].startswith(f"blood {version} ")
            and result["files"]["sum_of_digits.rs"]["original"] == pin["sha256"], "wrong source or compiler")
    for name, answers in expected.items():
        require(result["results"][name]["outputs_sha256"] == checksum(answers),
                f"independent check failed for {name}")
    print(f"Matched {2 * len(values)} upstream digit sums and {len(values) + len(offsets)} width checks per target")
    with tempfile.TemporaryDirectory(prefix="ba-digit-test-") as tmp:
        captured_digits(folder, source / "sum_of_digits.rs", Path(tmp) / "store")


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
    extra = parser.add_mutually_exclusive_group()
    extra.add_argument("--go-stdlib", action="store_true", help="use Go 1.26.12 standard library sources")
    extra.add_argument("--rust-digits", action="store_true", help="check Rust unsigned magnitudes and digit sums")
    parser.add_argument("--out", type=Path, required=True, help="new directory for this run")
    parser.add_argument("--cache", type=Path, help="reuse verified upstream sources between runs")
    compiler_option(parser)
    args = parser.parse_args()
    if args.cache and args.go_stdlib:
        parser.error("--go-stdlib uses the installed Go toolchain instead of a cache")
    folder = args.out.resolve()
    if args.rust_digits:
        if args.cache:
            parser.error("--rust-digits requires a fresh copy of the pinned file")
        rust_digits(folder, args.blood_version)
        raise SystemExit(0)
    fixture = "go-stdlib.json" if args.go_stdlib else "translated.json"
    saved = reference(fixture, args.blood_version)
    folder.mkdir(parents=True)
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
