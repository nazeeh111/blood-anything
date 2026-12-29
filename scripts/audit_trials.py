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
from bench_application import CASES, DRIVER, SOURCE_SHA256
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


def rust_module(data, *, local=False):
    require(data["peer"] == rust.PEER and data["source_sha256"] == rust.SHA256, "unexpected peer input")
    stage, replay = data["translation"], data["shared_native_replay"]
    tools = (rust.PEER_NAME, rust.OURS)
    if not local:
        require(data["build"]["kind"] == "clean" and len(stage["pairs"]) >= 11, "expected a clean paired run")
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
        require(set(stage["tools"][name]["functions"]) == set(rust.vectors()), "Rust denominator changed")
    if replay["status"] == "blocked":
        require(not all(rust.complete(row) for row in stage["tools"].values()), "unexplained blocked replay")
        return
    ratios = [row[rust.OURS]["wall_ns"] / row[rust.PEER_NAME]["wall_ns"] for row in stage["pairs"]]
    require(stage["summary"]["blood_anything_ns_over_rust2blood_ns"] ==
            dict(median=median(ratios), interval=interval(ratios)), "Rust paired ratio changed")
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
        expected[key(row["input"])] = key(dict(exit=0, stdout=base64.b64encode((answer + "\n").encode()).decode(),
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
    inline(host["engine"])
    rust_module(host["rust"])
    application(host["application"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", type=Path, help="validate new results from a clean workflow run")
    parser.add_argument("file", nargs="?", type=Path, default=ROOT / "evidence/trials.json")
    args = parser.parse_args()
    if args.record:
        data = {k: load(args.record / f"{k}.json") for k in ("application", "rust", "engine")}
        data.update(revision=os.environ["GITHUB_SHA"], run=int(os.environ["GITHUB_RUN_ID"]))
        audit(data)
        save(args.record / "report.json", data, new=True)
        encoded = base64.b64encode(gzip.compress(wire(data), mtime=0)).decode()
        for i in range(0, len(encoded), 3600):
            print(f"::notice title=Trials {i//3600+1} {key(data)}::{encoded[i:i+3600]}")
    else:
        hosts = load(args.file)["hosts"]
        require({item["engine"]["system"] for item in hosts} == {"Linux", "Darwin"} and len(hosts) == 2
                and len({item["revision"] for item in hosts}) == 1, "expected two hosts at the same revision")
        for host in hosts:
            audit(host)
        print("Verified raw translation times, Rust observations and application decisions on both hosts")


if __name__ == "__main__":
    main()
