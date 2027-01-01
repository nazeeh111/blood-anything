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
    # Reconstruct each observable response from the line-counting contract.
    trace = []
    for value in document(ROOT / "examples/cli/blood-anything.json")["cases"]:
        raw = value.encode() if isinstance(value, str) else base64.b64decode(value["base64"], validate=True)
        answer = str(raw.count(b"\n")).encode() + b"\n"
        trace.append([value, {"exit": 0, "files": {}, "stderr": "",
                              "stdout": base64.b64encode(answer).decode()}])
    check(len(trace) == 5, "compiler corpus drift")
    # Derive the recorded release sequence from the artifacts alone.
    links = {p.stem.removeprefix("compilers-"): p for p in EVIDENCE.glob("compilers-*.json")}
    pins = document(ROOT / "src/blood_anything/releases.json")
    check("0.0.25" in pins and set(links) == set(pins) - {"0.0.25"}, "incomplete compiler replay chain")
    chain = ["0.0.24", "0.0.25", *sorted(links, key=lambda v: tuple(map(int, v.split("."))))]
    previous = {}
    for prior, current in zip(chain, chain[1:]):
        report = document(links[current] if previous else EVIDENCE / "compilers.json")
        pairs = {"darwin": {"status": report["status"], "runs": report["runs"]}}
        if "hosted" in report:
            meta = report["hosted"]
            check(meta["release"]["version"] == current and meta["release"]["sha256"] == pins[current]
                  and re.fullmatch("[0-9a-f]{40}", meta["revision"]), "compiler release metadata changed")
            pairs["linux"] = meta["linux"]
            check(all(a["compiler"]["sha256"] != b["compiler"]["sha256"] for a, b in
                      zip(report["runs"], meta["linux"]["runs"], strict=True)), "duplicate compiler image")
        for host, pair in pairs.items():
            a, b = pair["runs"]
            if "hosted" in report:
                job = meta["jobs"][host]
                check(identity(pair) == job["sha256"] and all(type(job[k]) is int and job[k] > 0
                      for k in ("job", "run", "attempt")), "hosted compiler record changed")
            check(pair["status"] == a["status"] == b["status"] == "sampled", "compiler pass required")
            check(a["compiler"]["sha256"] != b["compiler"]["sha256"], "same compiler")
            check(a["recording"] == b["recording"], "compiler recording changed")
            if host in previous:
                check(previous[host] == a["compiler"], "reference compiler changed")
            for row, version in zip((a, b), (prior, current)):
                build = row["build"]
                check(build["os"] == host and row["compiler"] == build["compiler"]
                      and row["compiler"]["version"].split()[1] == version, "compiler identity mismatch")
                check(row["cases"] == len(trace) and row["trace"] == identity(trace)
                      and row["targets"] == ["native", "wasm"], "compiler output drift")
                hashes(ROOT / "examples/cli/port", build["sources"])
                artifacts = build["artifacts"]
                check(set(artifacts) == {"app", "app.wasm", "wasi.mjs"} and len(set(artifacts.values())) == 3
                      and all(re.fullmatch("[0-9a-f]{64}", v) for v in artifacts.values()),
                      "incomplete compiler artifacts")
                for target, name in (("native", "app"), ("wasm", "app.wasm")):
                    item = build[target]
                    check(item["file"] == name and item["sha256"] == artifacts[name], "compiler artifact changed")
            previous[host] = b["compiler"]
        previous = {host: previous[host] for host in pairs}
    print(f"Compiler replay   {', '.join(chain)}, five line counts on native and WASI")


def audit_translations():
    """Share only the input generator. Recompute answers without running upstream or Blood."""
    if __package__:
        from .verify_translations import inputs, go_inputs
        from . import verify_distance as text
    else:
        from verify_translations import inputs, go_inputs
        import verify_distance as text

    def isleap(year):
        return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)

    def leapdays(start, stop):
        lo, hi = sorted((start, stop))
        count = sum(map(isleap, range(lo, hi)))
        return count if start <= stop else -count

    def paeth(left, above, corner):
        prediction = left + above - corner
        return min((left, above, corner), key=lambda v: abs(v - prediction))

    def lucas(n):
        # L(n) = 2 F(n+1) - F(n).
        a, b = 0, 1
        for _ in range(n):
            a, b = b, a + b
        return 2 * b - a

    def haar(width, height):
        # Count every possible placement at each size, for both polarities.
        def placements(side, blocks):
            return sum(side + 1 - size for size in range(blocks, side + 1, blocks))
        shapes = [(1, 2), (2, 1), (1, 3), (3, 1), (2, 2)]
        return 2 * sum(placements(width, x) * placements(height, y) for x, y in shapes)

    references = {
        "isleap": ("calendar.py", isleap),
        "leapdays": ("calendar.py", leapdays),
        "paethPredictor": ("paeth-predictor.cjs", paeth),
        "dynamic_lucas_number": ("algorithms.rs", lucas),
        "square_pyramidal_number": ("algorithms.rs", lambda n: 2 * comb(n+1, 3) + comb(n+1, 2)),
        "signum": ("algorithms.rs", lambda x: (x > 0) - (x < 0)),
        "number_of_haar_features": ("imageproc.rs", haar),
        "div5": ("ryu.rs", lambda n: n // 5),
        "div10": ("ryu.rs", lambda n: n // 10),
        "div100": ("ryu.rs", lambda n: n // 100),
    }
    data = document(EVIDENCE / "translated.json")
    manifest = document(ROOT / "scripts/translation-inputs.json")
    audit_exports(data, inputs(), references, manifest, helpers=1)
    go = document(EVIDENCE / "go-stdlib.json")
    go_refs = {
        "MaxEncodedLen": ("encoding/ascii85/ascii85.go", lambda n: ((n + 3) // 4) * 5),
        "lengthNL": ("encoding/csv/reader.go", lambda b: int(b[-1:] == [10])),
        "EncodedLen": ("encoding/hex/hex.go", lambda n: 2 * n),
        "DecodedLen": ("encoding/hex/hex.go", lambda n: n // 2),
        "sqDiff": ("image/color/color.go", lambda x, y: abs(x-y) ** 2 // 4),
    }
    audit_exports(go, go_inputs(), go_refs)
    source = text.SOURCE
    original = sha(source.read_bytes())
    check(original == text.SOURCE_SHA256, "upstream distance source drift")
    unicode_rows = text.inputs()
    check(len(set(map(tuple, unicode_rows))) == len(unicode_rows) == 1024, "Unicode input coverage")
    audit_exports(document(EVIDENCE / "unicode.json"),
                  {name: unicode_rows for name in text.FUNCTIONS},
                  {name: (source.name, text.distance) for name in text.FUNCTIONS},
                  {source.name: {"sha256": original}})


def audit_exports(data, batches, references, manifest=None, helpers=0):
    check(set(batches) == set(references) == set(data["results"]), "translation export set")
    check(set(data["files"]) == {source for source, _ in references.values()},
          "translation source set")
    if manifest is not None:
        check(set(manifest) == set(data["files"]), "translation manifest")
    for name, entry in data["files"].items():
        check(re.fullmatch("[0-9a-f]{64}", entry["original"]), f"invalid source digest for {name}")
        if manifest is not None:
            check(entry["original"] == manifest[name]["sha256"], f"translation source drift {name}")
        check(re.fullmatch("[0-9a-f]{64}", data["files"][name]["generated"]),
              f"invalid generated source digest for {name}")
    check(data["compiler"] == document(EVIDENCE / "compilers.json")["runs"][1]["compiler"],
          "translation compiler differs from recorded compiler")
    total = sum(map(len, batches.values()))
    targets = ["native", "wasm"]
    totals = dict(inputs=total, exports=len(batches), emitted=len(batches)+helpers, targets=targets)
    for field, value in totals.items():
        check(identity(data.get(field)) == identity(value), f"translation {field}")
    for name, (source, reference) in references.items():
        rows = batches[name]
        answers = [reference(*args) for args in rows]
        expected = dict(source=source, count=len(rows), calls={t: len(rows) for t in targets},
                        inputs_sha256=identity(rows), outputs_sha256=identity(answers))
        recorded = data["results"][name]
        check(set(recorded) == set(expected), f"{name} translation fields")
        for field, value in expected.items():
            check(identity(recorded[field]) == identity(value), f"{name} translation {field}")
    print(f"Translations      {len(batches)} exports · {total} recomputed answers · native and Wasm call counts")


def audit_application():
    """Recompute the paired decision for the generated standalone command."""
    data = document(EVIDENCE / "application.json")
    base = ROOT / "examples/boundary"
    check(data["workload"] == "examples/boundary/tasks.py" and
          data["method"] == "paired-fresh-process-v1", "unexpected application experiment")
    check(data["pairs"] == ["python_wall_ns", "python_max_rss_bytes", "native_wall_ns",
                            "native_max_rss_bytes"], "unknown application measurements")
    expected = f"{sum((2 * i) % 1777 for i in range(150000))}\n"
    platforms = {"Linux": ["linux", "x86_64"], "macOS": ["darwin", "arm64"]}
    check(set(data["hosts"]) == set(platforms), "missing application host")
    for host, row in data["hosts"].items():
        check(row["platform"] == platforms[host] and row["output"] == expected,
              f"{host} application output changed")
        hashes(base, {"tasks.py": row["source"]})
        check(set(row["generated"]) == {"package.blood", "port.blood"}, "incomplete generated app")
        hashes(base / "standalone", row["generated"])
        audit_pairs(row, f"{host} standalone")
        print(f"{host:16} standalone · 11 pairs · {row['speedup']:.2f}x · {row['decision']}")


def audit_pairs(row, name):
    pairs = row["pairs"]
    check(len(pairs) == 11 and all(len(p) == 4 and all(type(v) is int and v > 0 for v in p)
                                   for p in pairs), f"invalid paired measurements in {name}")
    ratios = [p[0] / p[2] for p in pairs]
    low, high = interval(ratios)
    decision = "migrate" if low > 1.1 else "keep" if high <= 1.1 else "inconclusive"
    check(row["speedup"] == median(ratios) and row["interval"] == [low, high]
          and row["decision"] == decision, f"inconsistent paired decision for {name}")


def audit_automatic():
    """Compare both application runs and recompute every timed Unicode test response."""
    first, again = (document(EVIDENCE / f) for f in ("application.json", "automatic.json"))
    check(again["method"] == first["method"] and set(again["hosts"]) == set(first["hosts"])
          and again["pairs"] == ["python_wall_ns", "python_max_rss_bytes", "candidate_wall_ns",
                                  "candidate_max_rss_bytes"], "automatic experiment scope")
    expected = {}
    for size, repeat in ((8, 1), (128, 16), (384, 16)):
        left, right = ("abcZ"*size)[:size], ("aZcd"*size)[:size]
        request = dict(function="levenshtein_distance_optimized", inputs=[[left, right]]*repeat)
        # Independent full DP grid. Even the largest trial has fewer than 150,000 cells.
        grid = [[i + j for j in range(size+1)] for i in range(size+1)]
        for i, a in enumerate(left, 1):
            for j, b in enumerate(right, 1):
                grid[i][j] = min(grid[i][j-1]+1, grid[i-1][j]+1, grid[i-1][j-1]+int(a != b))
        response = dict(exit=0, files={}, stderr="", stdout=[grid[-1][-1]]*repeat)
        expected[f"{size} x {repeat}"] = identity(request), identity(response)
    for host, suite in again["hosts"].items():
        app = suite["standalone"]
        previous = first["hosts"][host]
        for key in ("platform", "compiler", "generated", "source", "output"):
            check(app[key] == previous[key], f"{host} application {key} changed")
        audit_pairs(app, f"{host} standalone repeat")
        trials = suite["distance"]
        labels = {(row["target"], row["label"]) for row in trials}
        check(len(trials) == 6 and labels == {(t, label) for t in ("native", "wasm") for label in expected},
              f"{host} incomplete automatic edit distance comparison")
        for row in trials:
            check((row["inputs"], row["observed"]) == expected[row["label"]],
                  f"{host} different edit distance workload or answer")
            audit_pairs(row, f"{host} translated {row['target']} {row['label']}")
        print(f"{host:16} translated app repeat and 6 distance buckets · 77 pairs")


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
        audit_translations()
        audit_application()
        audit_automatic()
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
