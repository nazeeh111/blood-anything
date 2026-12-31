"""Paired, counterbalanced measurements of fresh processes, through the public adapter."""
from __future__ import annotations

from math import comb
from statistics import median

from .core import difference, key, require


def interval(values):
    """Exact sign-test interval for a median under independent pairs."""
    n = len(values)
    i = 0
    while 2 * sum(comb(n, j) for j in range(i + 1)) / 2**n <= .05:
        i += 1
    if not i:
        return None
    ordered = sorted(values)
    return [ordered[i - 1], ordered[n - i]]


def summary(rows, threshold):
    ratios = [r["original"]["wall_ns"] / r["candidate"]["wall_ns"] for r in rows]
    bounds = interval(ratios)
    speed = median(ratios)
    decision = "inconclusive"
    if bounds and bounds[0] > threshold:
        decision = "migrate"
    elif bounds and bounds[1] <= threshold:
        decision = "keep"
    result = dict(pairs=len(rows), speedup=speed, interval=bounds, decision=decision)
    for label in ("original", "candidate"):
        result[label] = {k: median(r[label][k] for r in rows)
                         for k in ("wall_ns", "cpu_ns", "max_rss_bytes", "encode_ns", "decode_ns",
                                   "input_bytes", "output_bytes")}
    return result


def measure(sizes, runners, execute, expected_by_input, *, pairs, threshold=1.1):
    require(type(pairs) is int and 1 <= pairs <= 200, "pairs must be 1..200")
    require(type(threshold) in (int, float) and 1 <= threshold <= 1000, "invalid speed threshold")
    require(sizes, "no benchmark inputs")
    results = {}
    for name, candidate in runners.items():
        buckets = []
        for label, value in sizes:
            # Both warmups use the same observations as the correctness gate.
            expected = expected_by_input[key(value)]
            warm, base = execute(None, value)
            require(not difference(expected, warm),
                    f"original drift between verification and timing at {label}")
            actual, probe = execute(candidate, value, detail=True)
            require(expected["exit"] == 0 and not difference(expected, actual),
                    f"cannot benchmark {name} at {label}, warmup disagrees or failed")
            raw = []
            for i in range(pairs):
                order = ["original", "candidate"]
                if i % 2:
                    order.reverse()
                row = {"first": order[0]}
                for side in order:
                    output, metrics = execute(None if side == "original" else candidate, value)
                    require(not difference(expected, output),
                            f"changed output during timing for {side} at {label}, pair {i+1}")
                    row[side] = {**metrics, "observed": key(output)}
                raw.append(row)
            buckets.append({"label": label, "input": value, "observed": key(expected), "raw": raw,
                            "diagnostic": {"original": base, "candidate": probe},
                            **summary(raw, threshold)})
        results[name] = {"buckets": buckets, "first_winning_intervals": crossovers(buckets)}
    return dict(min_speedup=threshold, results=results, method="paired-fresh-process-v1")


def crossovers(buckets):
    return [[prev["label"], curr["label"]] for prev, curr in zip(buckets, buckets[1:])
            if prev["decision"] != "migrate" and curr["decision"] == "migrate"]


def audit_timings(bench, sizes, answers, names, threshold, check_receipt):
    require(bench["method"] == "paired-fresh-process-v1" and bench["min_speedup"] == threshold,
            "benchmark method or speed threshold changed")
    require(set(bench["results"]) == set(names), "missing benchmark target")
    count = None
    for name, item in bench["results"].items():
        buckets = item["buckets"]
        require(len(sizes) == len(buckets), "benchmark sizes differ")
        for (label, value), bucket in zip(sizes, buckets, strict=True):
            require(("input" in bucket) != ("input_sha256" in bucket), "ambiguous benchmark input")
            identity = key(value)
            recorded = key(bucket["input"]) if "input" in bucket else bucket["input_sha256"]
            require(bucket["label"] == label and recorded == identity, "benchmark sizes differ")
            expected = answers[identity]
            require(bucket["observed"] == expected, "bucket oracle changed")
            pairs = bucket["raw"]
            if count is None:
                count = len(pairs)
            require(1 <= len(pairs) == count <= 200, "invalid paired sample count")
            check_receipt(name, bucket["diagnostic"]["candidate"], value)
            for i, pair in enumerate(pairs):
                require(pair["first"] == ("candidate" if i % 2 else "original"),
                        "unexpected pair order")
                for side in ("original", "candidate"):
                    m = pair[side]
                    require(m["observed"] == expected, "timed results differ from verification")
                    require(type(m["wall_ns"]) is int and m["wall_ns"] > 0 and all(
                        type(m[field]) is int and m[field] >= 0 for field in
                        ("cpu_ns", "max_rss_bytes", "encode_ns", "decode_ns", "input_bytes", "output_bytes")),
                        "invalid sample metrics")
                check_receipt(name, pair["candidate"], value)
            for field, value in summary(pairs, threshold).items():
                require(bucket[field] == value, "benchmark summary differs from raw pairs")
        require(item["first_winning_intervals"] == crossovers(buckets), "crossover changed")
