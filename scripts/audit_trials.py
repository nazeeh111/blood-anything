#!/usr/bin/env python3
"""Recompute the inline, Rust and application scorecards without running a compiler."""
from __future__ import annotations

import argparse
import base64
import gzip
import os
from pathlib import Path
import re
from statistics import median
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import bench_engine as engine
import bench_rust_peer as rust
import bench_scale as scale
from bench_application import CASES, DRIVER, SOURCE_SHA256
from check_programs import DISTANCE_CLI
from blood_anything.bench import audit_timings, interval
from blood_anything.core import digest, key, load, require, save, wire


def inline(data):
    rows = data["raw"]
    require(data["method"] == "paired-inline-v1" and data["labels"] == list(engine.LABELS)
            and len(rows) == data["pairs"] >= 11, "missing inline trials")
    for i, row in enumerate(rows, 1):
        require(row["input_sha256"] == [digest(s.encode()) for s in engine.sources(i)]
                and row["first"] == engine.MODES[1 - i % 2], "unexpected inline pair")
        hashes = row["generated_sha256"]
        require(len(hashes) == 5 and len(set(hashes)) == 4 and hashes[1] == hashes[2],
                "unstable inline output")
        for mode in engine.MODES:
            run = row[mode]
            require(len(run["reply_ns"]) == 5 and min(run["reply_ns"]) > 0
                    and run["wall_ns"] >= sum(run["reply_ns"]) and run["max_rss_bytes"] > 0,
                    "invalid inline timing")
    require(data["summary"] == engine.summarize(rows), "inline summary changed")


def linked(data, *, replay=False):
    """Check every measured edit, including the untimed initial input."""
    from blood_anything.snippet import snippet

    count = data["pairs"]
    require(data["method"] == "paired-linked-rust-v1" and data["functions"] == 180
            and type(count) is int and 1 <= count <= 200 and data["cases"].keys() == engine.LINKED.keys(),
            "unexpected Rust edit inventory")
    if replay:
        require(all(data[k] == v for k, v in engine.identity().items()),
                "rerun on the measured translation sources")
    lines = ["| Rust edit | Full | Reuse | Paired speedup |", "| --- | ---: | ---: | ---: |"]
    for shape, label in engine.LINKED.items():
        case = data["cases"][shape]
        rows = case["pairs"]
        require(len(rows) == count, "missing Rust edit pair")
        generated = set()
        for row, source in zip([case["initial"], *rows], engine.linked_documents(shape, count), strict=True):
            require(row["source_sha256"] == digest(source.encode()), "different Rust edit input")
            output = row["generated_sha256"]
            require(re.fullmatch("[0-9a-f]{64}", output) and output not in generated,
                    "stale Rust edit output")
            generated.add(output)
            for k in ("full_ns", "reuse_ns", "full_cpu_ns", "reuse_cpu_ns"):
                require(type(row[k]) is int and row[k] > 0, "invalid Rust edit time")
            if replay:
                draft = snippet(source, "rust")
                require(draft["emitted"] == 180 and not draft["partial"]
                        and digest(draft["code"]["port.blood"].encode()) == output,
                        "fresh Rust translation differs from the measured output")
        elapsed = scale.summary(rows, "full_ns", "reuse_ns")
        require(elapsed == case["summary"] and case["cpu"] == scale.summary(rows, "full_cpu_ns", "reuse_cpu_ns"),
                "Rust edit statistics changed")
        bounds = elapsed["interval"]
        span = f" [{bounds[0]:.2f}, {bounds[1]:.2f}]" if bounds else ""
        lines.append(f"| {label} | {elapsed['full_ns']/1e6:.2f} ms | {elapsed['reuse_ns']/1e6:.2f} ms "
                     f"| {elapsed['ratio']:.2f}×{span} |")
    return "\n".join(lines)


def published_edits():
    record = load(ROOT / "evidence/linked-rust.json")
    require(key(record) == "0624084c06d2991aca017bddb11d8541de9037dd77790318bf8ad7400bc108ea",
            "published Rust edit record changed")
    first = record["raw"]
    linked(first)
    hosts = [r["raw"] for r in record["repeat"]]
    require([(h["system"], h["machine"]) for h in hosts] == [("Linux", "x86_64"), ("Darwin", "arm64")]
            and len({(h["revision"], h["sources_sha256"]) for h in hosts}) == 1,
            "expected matched Rust edit runners")
    tables = []
    for label, host in zip(("Linux x64", "macOS arm64"), hosts, strict=True):
        tables.append(f"**{label} · Python {host['python']}**\n\n" + linked(host))
        for name, case in host["cases"].items():
            original = first["cases"][name]
            require(case["initial"]["generated_sha256"] == original["initial"]["generated_sha256"]
                    and [r["generated_sha256"] for r in case["pairs"]] ==
                        [r["generated_sha256"] for r in original["pairs"]],
                    "generated Rust edits differ across published runs")
    return "\n\n".join(tables)


def cold(stage, expected, local=False):
    tools = (rust.PEER_NAME, rust.OURS)
    require(local or len(stage["pairs"]) == 11, "expected eleven cold pairs")
    require(set(stage["tools"]) == set(tools) and len(stage["warmup"]) == 2, "missing translation")
    for index, row in enumerate(stage["warmup"] + stage["pairs"]):
        require(row["first"] == tools[index % 2] and all(
            row[name]["exit"] == 0 and row[name]["wall_ns"] > 0 and row[name]["max_rss_bytes"] > 0
            for name in tools), "invalid Rust timing pair")
    for name in tools:
        values = [row[name]["wall_ns"] for row in stage["pairs"]]
        require(stage["summary"][name] == dict(median_ns=median(values), interval_ns=interval(values),
                median_peak_rss_bytes=median(row[name]["max_rss_bytes"] for row in stage["pairs"])),
                "Rust latency changed")
        require(set(stage["tools"][name]["functions"]) == set(expected), "Rust denominator changed")
    if not all(rust.complete(row) for row in stage["tools"].values()):
        require("blood_anything_ns_over_rust2blood_ns" not in stage["summary"], "incomplete timing credited")
        return False
    ratios = [row[rust.OURS]["wall_ns"] / row[rust.PEER_NAME]["wall_ns"] for row in stage["pairs"]]
    require(stage["summary"]["blood_anything_ns_over_rust2blood_ns"] ==
            dict(median=median(ratios), interval=interval(ratios)), "Rust paired ratio changed")
    return True


def _times(data, first, second):
    rows = data["pairs"]
    require(len(rows) == 11 and all(row[first] > 0 and row[second] > 0 for row in rows)
            and data["summary"] == scale.summary(rows, first, second), "worker timing changed")


def numeric(data):
    for label, names in (("small_numeric", scale.SMALL), ("large_numeric", scale.LARGE)):
        report = data[label]
        require(report["source_sha256"] == scale.SOURCES[label], "numeric input drift")
        cold(report["translation"], names)
        warm = report["in_process"]
        require(warm["iterations"] == scale.ITERS, "different warm loop count")
        _times(warm, "ours_ns", "peer_ns")
        replay = report["replay"]
        expected = scale.expected(label)
        require(replay["oracle_sha256"] == digest(expected) and replay["calls"] == expected.count(b"\n"),
                "Rust disagrees with independent observations")
        for tool in (rust.PEER_NAME, rust.OURS):
            observation = replay["tools"][tool]
            if not rust.complete(report["translation"]["tools"][tool]):
                require(observation == {"status": "blocked"}, "unexpected numeric replay credit")
                continue
            require(observation["driver_sha256"] == digest(scale.driver(label, tool).encode()), "driver changed")
            if observation["build"]["exit"]:
                require(observation["status"] == "build-failed", "failed numeric build credited")
            else:
                matched = (observation["exit"] == 0 and observation["stderr_sha256"] == digest(b"")
                           and observation["sha256"] == digest(expected))
                require(observation["status"] == ("sampled" if matched else "mismatch"), "numeric replay drift")
    edits = data["edits"]
    _times(edits, "full_ns", "reuse_ns")
    rows = [edits["initial"], *edits["pairs"]]
    require(rows[0]["source_sha256"] == scale.SOURCES["large_numeric"]
            and edits["cpu"] == scale.summary(rows[1:], "full_cpu_ns", "reuse_cpu_ns")
            and all(len({row[k] for row in rows}) == len(rows) for k in ("source_sha256", "generated_sha256")),
            "stale or repeated edit in the benchmark")


def rust_module(data, *, local=False):
    # Older records can use only the versions measured at their own revisions.
    first = "fea3d0567bfc5b17c7e4df46c4b019fcde660665"
    initial = data["revision"] == first
    historical = {
        first: ("362834160a326b07b8e6e0236941572eba807b42", "0.1.9", "0.0.26"),
        "28922e5a9beb990451d7d7138d3afaee41ad8c21": (
            "ef7584defa0b665c38a2b7e78c8cb57676433dba", "0.1.11", "0.0.28"),
    }
    expected = historical.get(data["revision"], (rust.PEER, rust.PEER_VERSION, rust.BLOOD_VERSION))
    require(data["peer"] == expected[0] and data["source_sha256"] == rust.SHA256
            and data["versions"]["blood"].startswith(f"blood {expected[2]} ")
            and data["versions"]["rust2blood"].startswith(f"rust2blood {expected[1]} "), "unexpected peer input")
    tools = (rust.PEER_NAME, rust.OURS)
    if not local:
        require(data["build"]["kind"] == "clean", "expected a clean peer build")
        if not initial:
            numeric(data["scale"])
            own = data["peer_verify"]
            if own["status"] == "sampled":
                counts = own["calls"]
                require(not own["exit"] and counts and counts.keys() <= rust.vectors().keys()
                        and set(counts.values()) == {rust.VERIFY_COUNT}
                        and own["cli"] == dict(passed=True, verified_fns=len(counts), total_samples=sum(counts.values()))
                        and re.fullmatch("[0-9a-f]{64}", own["harness_sha256"]), "unverified peer counts")
            else:
                require(own["status"] == ("failed" if own["exit"] else "unverified")
                        and "calls" not in own, "failed peer verification credited")
    replay = data["shared_native_replay"]
    if not cold(data["translation"], rust.vectors(), local):
        require(replay["status"] == "blocked", "unverified Rust draft credited")
        return
    rows = replay["functions"]
    require(rows.keys() == rust.inputs().keys() and replay["calls"] == sum(row["calls"] for row in rows.values()),
            "replay inventory changed")
    for label, inputs in rust.inputs().items():
        row = rows[label]
        require(row["input"] == digest(inputs) and row["calls"] == inputs.count(b"\n"), "different Rust input")
        for tool in tools:
            require((row[tool]["matched"] == row["calls"]) == (row[tool]["sha256"] == row["rust"]),
                    "Rust observation digest disagrees with matched count")
    matched = {tool: sum(r[tool]["matched"] == r["calls"] for r in rows.values()) for tool in tools}
    require(matched == replay["matched_functions"] and
            replay["status"] == ("sampled" if min(matched.values()) == len(rows) else "mismatch"),
            "Rust replay summary changed")


def command_trials(record, *, imported=False):
    """Recompute the decisions for both sizes on both hosts."""
    require(record["columns"] == ["original_wall_ns", "original_max_rss_bytes",
            "candidate_wall_ns", "candidate_max_rss_bytes"], "changed command measurements")
    hosts = record["hosts"]
    require([(v["data"]["system"], v["data"]["machine"]) for v in hosts]
            == [("Linux", "x86_64"), ("Darwin", "arm64")]
            and len({v["revision"] for v in hosts}) == 1, "expected two hosts at one revision")
    compilers = load(ROOT / "evidence/compilers-0.0.30.json")
    source = SOURCE_SHA256 if imported else digest((ROOT / "examples/subtotal/workload.py").read_bytes())
    sizes = [1152, 8] if imported else [4000000, 10]
    unit = "Code points" if imported else "Iterations"
    table = [f"| Host | {unit} | Python | Guarded Blood | Paired speedup | Decision |",
             "| --- | ---: | ---: | ---: | ---: | --- |"]
    for host, builds, name in zip(hosts, [compilers["hosted"]["linux"], compilers],
                                  ["Linux x64", "macOS arm64"], strict=True):
        data = host["data"]
        require(data["sha256"] == source and data["compiler"] == builds["runs"][1]["compiler"]
                and data["samples"] == 32 and [r["n"] for r in data["rows"]] == sizes,
                "changed command source, compiler or workloads")
        if imported:
            require(data["driver_sha256"] == digest(DISTANCE_CLI.encode()) and data["portable_samples"] == 5,
                    "changed distance driver or export tests")
        for row in data["rows"]:
            n = row["n"]
            expected = n if imported else n // 7 * 21 + sum(range(n % 7))
            require(row["output"] == str(expected), "wrong command result")
            pairs = row["pairs"]
            require(len(pairs) == 11 and all(len(p) == 4 and all(type(v) is int and v > 0 for v in p)
                                             for p in pairs), "invalid command pairs")
            ratios = [p[0]/p[2] for p in pairs]
            low, high = interval(ratios)
            passed = low > 1.1
            require(row["speedup"] == median(ratios) and row["interval"] == [low, high]
                    and row["status"] == ("prepared" if passed else "kept"), "wrong command decision")
            times = [median(p[i] for p in pairs) / 1e6 for i in (0, 2)]
            table.append(f"| {name} | {n:,} | {times[0]:.2f} ms | {times[1]:.2f} ms | "
                         f"{median(ratios):.2f}× [{low:.2f}, {high:.2f}] | "
                         f"{'Offer launcher' if passed else 'Keep Python'} |")
    return "\n".join(table)


def application(data, *, local=False):
    require(data["source_sha256"] == SOURCE_SHA256 and data["driver_sha256"] == digest(DRIVER.encode())
            and data["stale_check"] is True and data["rollback"] is True, "workload identity changed")
    if "observed" in data:
        require(data["observed"] == len(CASES), "observed boundary replay changed")
    sizes = [(label, [str(n), str(k)]) for label, n, k in CASES]
    calls = {key(value): int(value[1]) for _, value in sizes}
    bench = data["timings"]
    rows = bench["results"]["native"]["buckets"]
    expected = {}
    for (label, n, k), row in zip(CASES, rows, strict=True):
        require(local or len(row["raw"]) == 11, "wrong application pair count")
        answer = f"{n*k}"
        require(data["outputs"][label] == dict(length=n, calls=k, output=answer,
                status="prepared" if row["decision"] == "migrate" else "kept"), "wrong application result")
        expected[key([str(n), str(k)])] = key(dict(exit=0, stdout=base64.b64encode((answer + "\n").encode()).decode(),
                                                  stderr="", files={}))

    def receipt(_target, metrics, value):
        bridge = metrics["bridge"]
        require(bridge["calls"] == calls[key(value)] and not bridge["traps"]
                and bridge["id"] == rows[0]["diagnostic"]["candidate"]["bridge"]["id"],
                "application did not execute all verified calls")

    audit_timings(bench, sizes, expected, ["native"], 1.1, receipt)


def audit(host):
    revision = host["revision"]
    require(bool(re.fullmatch("[0-9a-f]{40}", revision)) and
            all(r["revision"] == revision for r in (host["engine"], host["rust"])), "unpinned source")
    require(len({(host[name]["system"], host[name]["machine"]) for name in ("application", "rust", "engine")}) == 1
            and host["application"]["python"] == host["engine"]["python"] == host["rust"]["versions"]["python"],
            "mixed benchmark hosts")
    require(host["application"]["compiler"] == host["rust"]["versions"]["blood"], "mixed Blood releases")
    inline(host["engine"])
    rust_module(host["rust"])
    application(host["application"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record", type=Path, help="validate new results from a clean workflow run")
    mode.add_argument("--linked", type=Path, help="replay and audit a fresh --linked-rust measurement")
    parser.add_argument("file", nargs="?", type=Path)
    args = parser.parse_args()
    if args.file and (args.linked or args.record):
        parser.error("choose one input to audit")
    if args.linked:
        data = load(args.linked)
        table = linked(data, replay=True)
        print("### Rust translation in the persistent worker\n")
        print(table)
        print(f"\n{data['pairs']} pairs per fixture. Every output matched fresh translation. "
              "Medians exclude the initial document. Brackets give 95% sign intervals when available. "
              "These timings exclude compilation and application runtime.")
    elif args.record:
        data = {k: load(args.record / f"{k}.json") for k in ("application", "rust", "engine")}
        data.update(revision=os.environ["GITHUB_SHA"], run=int(os.environ["GITHUB_RUN_ID"]))
        require(data["rust"]["peer"] == rust.PEER and "scale" in data["rust"], "outdated benchmark protocol")
        audit(data)
        save(args.record / "report.json", data, new=True)
        encoded = base64.b64encode(gzip.compress(wire(data), mtime=0)).decode()
        for i in range(0, len(encoded), 3600):
            print(f"::notice title=Trials {i//3600+1} {key(data)}::{encoded[i:i+3600]}")
    else:
        published = [
            ("trials.json", "377b55f0efe013cd57b126ae3ca363cc9c0cc31b4c26c01bfa5df2db2988823f"),
            ("trials-0.0.30.json", "6069e044087d42a07bdfa7f5a0585d8422f7502f4997a75c44af4dfefc581554"),
        ]
        for filename, sha in [(args.file, None)] if args.file else published:
            record = load(args.file or ROOT / "evidence" / filename)
            require(sha is None or key(record) == sha, f"published {filename} changed")
            hosts = record["hosts"]
            require({item["engine"]["system"] for item in hosts} == {"Linux", "Darwin"} and len(hosts) == 2
                    and len({item["revision"] for item in hosts}) == 1, "expected two hosts at the same revision")
            for host in hosts:
                audit(host)
        tables = []
        if not args.file:
            tables.append(published_edits())
            for name, sha in (
                ("subtotal", "6f14cc5e76d3035459632770af6c0b6aab32baac3577b35a6b6812b097537c78"),
                ("command", "7bb87f309f76c69cb3725b089e58189bda30b58cacfa341753973d8c4d90c08b"),
            ):
                record = load(ROOT / f"evidence/{name}.json")
                require(key(record) == sha, f"published {name} record changed")
                tables.append(command_trials(record, imported=name == "command"))
        print("Verified raw translation times, Rust observations and application decisions on both hosts")
        for table in tables:
            print("\n" + table)


if __name__ == "__main__":
    main()
