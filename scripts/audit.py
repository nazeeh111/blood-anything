#!/usr/bin/env python3
"""Check published observations using only Python's standard library, without the CLI."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import sys
import base64
import hashlib
import json
from math import comb
from pathlib import Path
import re
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def document(file):
    return json.loads(file.read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def identity(data):
    return sha(json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False,
                          separators=(",", ":")).encode())


def interval(numbers):
    # Central interval for the population median. Select the tightest order
    # statistics whose binomial coverage is at least 95%, allowing ties.
    n = len(numbers)
    ordered = sorted(numbers)
    for left in range((n-1)//2, -1, -1):
        mass = sum(comb(n, k) for k in range(left+1, n-left))
        if mass * 100 >= 95 * 2**n:
            return [ordered[left], ordered[n-1-left]]
    raise ValueError("insufficient sample count for a bounded interval")


def hashes(root, files):
    for path, expected in files.items():
        source = (root / path).resolve()
        check(source.is_relative_to(root.resolve()) and source.is_file() and
              not source.name.startswith(".env"), f"missing or invalid source {path}")
        check(sha(source.read_bytes()) == expected, f"source drift {path}")


def samples(name, bucket, data):
    # Emit only the paired costs. No user inputs, paths, programs or streams.
    pairs = [[pair[side]["wall_ns"] for side in ("original", "candidate")]
             for pair in bucket["raw"]]
    return dict(experiment=name, label=bucket["label"], wall_ns=pairs,
                load=data["load_average"][0], cpus=data["logical_cpus"],
                speedup=bucket["speedup"], interval=bucket["interval"], decision=bucket["decision"])


def audit_bench(folder, table):
    report = document(folder / "summary.json")
    keys = set()
    inputs = [("python", "blood-anything.json"), ("leven", "leven.json")]
    if (folder/"plan.json").is_file():
        inputs = [("sweep", (folder/"plan.json").resolve())]
    for name, manifest in inputs:
        data = document(folder / (name + ".json"))
        root = ROOT / "examples" / "distance"
        plan = document(root / manifest)
        check(data["status"] == "sampled" and data["protocol"] == "json", "incomplete run")
        hashes(root, data["original"]["sources"])
        hashes(root, data["original"]["original"]["arguments"])
        hashes(root / "port", data["build"]["sources"])
        check(data["port"]["plan"] == identity(plan), "different plan")
        labels = plan["benchmark"]
        targets = set(plan["port"]["adapters"])
        check(targets == set(data["targets"]) == set(data["benchmark"]["results"]), "target set")
        check(data["fresh"] == plan["fresh"] and data["repeats"] >= 2, "incorrect corpus policy")
        expected = {}
        generated = set()
        for row in data["observations"]:
            inp = identity(row["input"])
            outcome = identity(row["expected"])
            check(inp not in expected or expected[inp] == outcome, "unstable oracle")
            if row["source"] == "generated":
                check(inp not in expected, "repeated generated input")
                generated.add(inp)
            expected[inp] = outcome
            check(set(row["results"]) == targets, "missing implementation")
            for target, obs in row["results"].items():
                check(obs["digest"] == outcome, "answer mismatch")
                check_receipt(obs["metrics"], data, target, row["input"])
        check(len(generated) == plan["fresh"], "missing generated inputs")
        check(all(identity(case) in expected for case in plan["cases"]), "missing recorded input")
        threshold = data["benchmark"]["min_speedup"]
        check(threshold == plan.get("min_speedup", 1.1), "incorrect threshold")
        for target, results in data["benchmark"]["results"].items():
            label = name + "/" + target
            keys.add(label)
            rows = report[label]
            check(len(results["buckets"]) == len(labels) == len(rows), "bucket count")
            for spec, bucket, short in zip(labels, results["buckets"], rows):
                check(spec == {"input": bucket["input"], "label": bucket["label"]}, "bucket changed")
                observed = expected[identity(spec["input"])]
                check(bucket["observed"] == observed, "bucket oracle")
                raw = bucket["raw"]
                check(len(raw) == bucket["pairs"] == short["pairs"], "missing pairs")
                ratios = []
                for i, pair in enumerate(raw):
                    check(pair["first"] == ("candidate" if i % 2 else "original"), "pair order")
                    for side in ("original", "candidate"):
                        check(pair[side]["observed"] == observed, "timed result changed")
                        check(pair[side]["wall_ns"] > 0 and pair[side]["max_rss_bytes"] > 0,
                              "invalid timing or RSS")
                    check_receipt(pair["candidate"], data, target, spec["input"])
                    ratios.append(pair["original"]["wall_ns"] / pair["candidate"]["wall_ns"])
                lo, hi = interval(ratios)
                decision = "migrate" if lo > threshold else "keep" if hi <= threshold else "inconclusive"
                for side in ("original", "candidate"):
                    for metric, value in bucket[side].items():
                        check(value == median(pair[side][metric] for pair in raw), f"{side} {metric}")
                for k, v in {"speedup": median(ratios), "interval": [lo, hi],
                             "decision": decision, "label": spec["label"]}.items():
                    check(bucket[k] == short[k] == v, f"{label} {k} differs")
                table.append(samples(label, bucket, data))
                print(f"{label:15} {bucket['label']:12} {len(ratios):2} pairs   {median(ratios):.2f}x   {decision}")
    check(keys == set(report), "summary has unaccounted targets")


def check_receipt(metrics, data, target, value):
    receipt = metrics["bridge"]
    check(receipt["traps"] == 0 and receipt["calls"] == value.get("repeat", 1),
          "expected one successful invocation per comparison")
    check(receipt["id"] == data["build"][target]["sha256"], "different artifact")


def audit_pixelmatch():
    root = ROOT / "examples" / "pixelmatch"
    data = document(EVIDENCE / "pixelmatch.json")
    check(sha((root / "upstream/pixelmatch.mjs").read_bytes()) == data["oracle"], "JS source drift")
    hashes(root / "port", data["fixed"]["build"]["sources"])
    bad = data["broken"]
    reduced = bad["reduced"]
    fixture = document(root / bad["regression"])
    check(identity(fixture["data"]) == fixture["sha256"], "damaged regression")
    check(fixture["data"]["input"] == reduced["input"] and
          fixture["data"]["expected"] == reduced["expected"], "different regression")
    html = (ROOT / "src/blood_anything/demo.html").read_text()
    payload = json.loads(re.search(r"^const dataset = (.*);$", html, re.M)[1])
    for version in ("broken", "fixed"):
        check(sha(base64.b64decode(payload[version], validate=True)) ==
              data[version]["build"]["wasm"]["sha256"], "different embedded Wasm")
    for label, row in (("full", bad), ("reduced", reduced)):
        check(row["input"] == payload[label], "wrong demo input")
        a, b = (row[side]["stdout"] for side in ("expected", "actual"))
        w, h = len(row["input"]["rows"][0]), len(row["input"]["rows"])
        check(a["return"] == b["return"] == (38 if label == "full" else 1), "different return")
        original, port = a["mutations"]["output"], b["mutations"]["output"]
        check(len(original) == len(port) == w*h*4, "missing bytes")
        diff = [i for i, (a,b) in enumerate(zip(original, port)) if a != b]
        check(len(diff) == 2 * a["return"] and
              row["difference"]["path"] == f"/stdout/mutations/output/{diff[0]}", "wrong diff")
    tap = (EVIDENCE / "upstream.tap").read_text()
    for section in ("original", "native", "wasm"):
        part = tap.split("## " + section + "\n")[1].split("\n## ")[0]
        check("# tests 26\n" in part and "# pass 26\n" in part and "# fail 0\n" in part, section)
    print("Pixelmatch       two Wasm digests, two inputs, one regression and three recorded TAP suites")


def audit_compilers():
    data = document(EVIDENCE / "compilers.json")
    a, b = data["runs"]
    check(data["status"] == a["status"] == b["status"] == "sampled", "compiler pass required")
    check(a["compiler"]["sha256"] != b["compiler"]["sha256"], "same compiler")
    check(a["trace"] == b["trace"] and a["recording"] == b["recording"] and
          a["targets"] == b["targets"] and a["cases"] == b["cases"] == 5, "compiler drift")
    hashes(ROOT / "examples/cli/port", a["build"]["sources"])
    print("Compiler replay   two binaries, same trace on", ", ".join(a["targets"]))


def audit_boundary(saved, table):
    root = ROOT / "examples/boundary"
    shared = document(EVIDENCE / "profiles.json")
    check(shared["workload"] == (root/"tasks.py").read_text(), "different competitor input")
    profile = document(saved/"profile.json")
    best = profile["candidates"][0]
    check(best["internal_calls"] == 150000 and best["crossings"] == 1, "different recommendation")
    binaries = set()
    for label, calls, manifest in (("split",150000,"split.json"),("group",1,"blood-anything.json")):
        data = document(saved/(label+".json"))
        binaries.add(data["build"]["native"]["sha256"])
        check(data["port"]["plan"] == identity(document(root/manifest)), "boundary plan drift")
        hashes(root / "port", data["build"]["sources"])
        hashes(root, data["original"]["original"]["arguments"])
        hashes(root, data["port"]["adapters"]["native"]["arguments"])
        observed = data["observations"][0]["expected"]
        check(base64.b64decode(observed["stdout"]) == b"133085076\n", "workload output")
        bucket = data["benchmark"]["results"]["native"]["buckets"][0]
        speeds = []
        check(len(bucket["raw"]) == bucket["pairs"], "boundary pair count")
        for i, pair in enumerate(bucket["raw"]):
            check(pair["first"] == ("candidate" if i % 2 else "original"), "boundary pair order")
            check(pair["original"]["wall_ns"] > 0 and pair["candidate"]["wall_ns"] > 0, "invalid timing")
            check(pair["candidate"]["observed"] == pair["original"]["observed"] == identity(observed),
                  "timed observation differs")
            check_receipt(pair["candidate"],data,"native",{"repeat":calls})
            speeds.append(pair["original"]["wall_ns"]/pair["candidate"]["wall_ns"])
        lo, hi = interval(speeds)
        policy = "migrate" if lo > 1.1 else "keep" if hi <= 1.1 else "inconclusive"
        check(bucket["speedup"] == median(speeds) and bucket["interval"] == [lo,hi] and
              bucket["decision"] == policy, "incorrect boundary decision")
        table.append(samples("boundary/" + label, bucket, data))
        print(f"Boundary {label:5}  {calls:>6} calls · {median(speeds):.2f}x · {policy}")
    check(len(binaries) == 1, "the shared-library boundary trial used different binaries")



def audit_hosted(reference):
    """Recompute the public repeat from portable [original, candidate] pairs."""
    first = document(EVIDENCE / "hosted.json")
    repeat = document(EVIDENCE / "repeat.json")
    wanted = {(row["experiment"], row["label"]) for row in reference}
    check(set(first["hosts"]) == set(repeat["hosts"]) == {"Linux", "macOS"}, "missing host")
    for host, run in repeat["hosts"].items():
        initial = first["hosts"][host]["rows"]
        rows = run["rows"]
        for suite in (initial, rows):
            labels = {(row["experiment"], row.get("label", "1")) for row in suite}
            check(len(suite) == len(labels) and labels == wanted, "incomplete hosted experiment")
            for row in suite:
                low, high = row["interval"]
                check(0 < low <= row["speedup"] <= high, "median outside interval")
                verdict = "migrate" if low > 1.1 else "keep" if high <= 1.1 else "inconclusive"
                check(row["decision"] == verdict, "incorrect hosted decision")
        for row in rows:
            pairs = row["wall_ns"]
            check(len(pairs) == 11 and all(len(p) == 2 and all(type(t) is int and t > 0 for t in p)
                                           for p in pairs), "invalid hosted sample")
            ratios = [original / candidate for original, candidate in pairs]
            check(row["speedup"] == median(ratios) and row["interval"] == interval(ratios),
                  "hosted summary differs from raw pairs")
        print(f"{host:16} {len(rows)} buckets · {sum(len(row['wall_ns']) for row in rows)} hosted pairs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", help="benchmark, sweep or boundary directory")
    parser.add_argument("--samples", action="store_true", help="emit checked wall time pairs as JSON lines")
    args = parser.parse_args()
    table = []
    with redirect_stdout(sys.stderr if args.samples else sys.stdout):
        audit_pixelmatch()
        audit_compilers()
        if args.directory:
            if (args.directory / "group.json").is_file():
                audit_boundary(args.directory, table)
            else:
                audit_bench(args.directory, table)
        else:
            audit_boundary(EVIDENCE / "boundary", table)
            audit_bench(EVIDENCE / "benchmarks", table)
            audit_bench(EVIDENCE / "sweep", table)
            audit_hosted(table)
        print("Evidence is internally consistent. Run the workloads to test behavior on your machine.")
    if args.samples:
        for row in table:
            print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
