"""Audit a published comparison or one native.json offline, without running either CLI."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from statistics import median

if __package__:
    from .audit import EVIDENCE, check, identity, sha
    from .comparison_peer import check_decline
    from .comparison_tasks import tasks
else:
    from audit import EVIDENCE, check, identity, sha
    from comparison_peer import check_decline
    from comparison_tasks import tasks

TOOLS = ("nazeeh111", "vincentkoc")
PEER = "8119453d9958005fea70ecec985a385c58dfc80b"
COMPILERS = {
    "Linux": ("x86_64", "1b4f8035447afe307ce1c48239579948ddab8b0014e09f44661e7eafd63192de"),
    "Darwin": ("arm64", "50913458f1b8177e8a094bb49efec55f5c7d13c6fedd06feef828207a2eba1c6"),
}
# Score-free digest of regenerate(). Pins IDs, groups, seed/probe counts and all three hashes.
CORPUS = "4a1eac463b87f229055f31b5538af580c9beaf3bd3b31dee981d91e84c37ea8c"


def regenerate(peer, cache):
    manifest = []
    for task in tasks(peer, cache):
        rows = task.seed + task.probe
        check(len(task.probe) == 32 and len(set(map(identity, rows))) == len(rows) == len(task.expected),
              f"{task.id} repeated or missing calls")
        manifest.append({
            "id": task.id, "group": task.group, "seeds": len(task.seed), "probes": len(task.probe),
            "source": identity({name: sha(data) for name, data in task.files.items()}),
            "inputs": identity(rows), "expected": identity(task.expected),
        })
    return manifest


def score(row, tool):
    """Return CLI verification and native agreement including any separate diagnostic."""
    name, result = row["id"], row[tool]
    count = row["seeds"] + row["probes"]
    reason = result.get("reason")
    label = f"{name} {tool}"
    failure = {"reason", "detail"}
    if reason:
        check(isinstance(result["detail"], str) and result["detail"].strip(), f"{label} missing failure")
    if reason == "draft":
        check(set(result) == failure, f"{label} conflicting refusal")
        check_decline(reason, result["detail"])
        return 0, 0
    stages = {"drafted", "compiled", "digest"}
    check(result["drafted"] is True and result["compiled"] is True
          and re.fullmatch("[0-9a-f]{64}", result["digest"]), f"{label} missing build evidence")
    if reason == "record":
        # The signed C observer is the only independent replay in this experiment.
        hits = result["independent"]
        check(set(result) == stages | failure | {"observer", "independent"}
              and name == "loop" and tool == "vincentkoc" and result["detail"] == "result type differs from i64"
              and identity(result["observer"]) == identity({"input": [1, 2], "raw": 4294967294, "declared": -2})
              and type(hits) is int and 0 <= hits <= count, f"{label} invalid observer diagnostic")
        return 0, int(hits == count)
    if reason == "mismatch":
        check(set(result) == stages | failure, f"{label} conflicting mismatch")
        return 0, 0
    check(set(result) == stages | {"matched", "verified"} and result["verified"] is True
          and type(result["matched"]) is int and result["matched"] == count, f"{label} incomplete replay")
    return 1, 1


def audit(data, peer=None, cache=None, *, native=False):
    if native:
        check(data["system"] in COMPILERS, "expected a Linux or Darwin host")
        hosts = [data]
    else:
        check(type(data["run"]) is int and data["run"] > 0, "invalid run ID")
        hosts = data["hosts"]
        check(isinstance(hosts, list) and len(hosts) == 2 and {h["system"] for h in hosts} == COMPILERS.keys(),
              "expected one Linux and one Darwin host")
    if peer is not None or cache is not None:
        check(peer and cache, "use --peer and --cache together")
        check(identity(regenerate(peer, cache)) == CORPUS, "source, inputs or reference outputs changed")
    summaries, drafts = {}, {}
    for host in hosts:
        system, versions = host["system"], host["tools"]
        check(type(host["version"]) is int and host["version"] == 1 and host["peer"] == PEER
              and re.fullmatch("[0-9a-f]{40}", host["revision"]) and host["revision"] == hosts[0]["revision"],
              f"{system} unexpected revisions")
        check((host["machine"], host["blood_sha256"]) == COMPILERS[system]
              and versions["blood"] == "blood 0.0.25 (store vintage #e480e909)"
              and all(isinstance(versions[k], str) and versions[k].strip()
                      for k in ("python3", "node", "ruby", "rustc", "go", "clang")), f"{system} toolchain")
        rows = host["tasks"]
        manifest = [{k: v for k, v in row.items() if k not in TOOLS} for row in rows]
        check(identity(manifest) == CORPUS, f"{system} challenge manifest changed")
        check(set(host["draft_ns"]) == set(TOOLS), f"{system} missing timing series")
        for tool in TOOLS:
            times = host["draft_ns"][tool]
            check(isinstance(times, list) and len(times) == 10 and all(type(t) is int and t > 0 for t in times),
                  f"{system} {tool} invalid draft timings")
            scores = {r["id"]: score(r, tool) for r in rows}
            for row in rows:
                digest = row[tool].get("digest")
                if digest:
                    key = tool, row["id"]
                    check(drafts.setdefault(key, digest) == digest, f"{key} generated source differs across hosts")
            check(scores["pricing-py"][0], f"{system} {tool} failed timing control")
            groups = {}
            for group in ("peer", "ours", "external", "total", "control"):
                values = [scores[r["id"]] for r in rows
                          if r["group"] == group or (group == "total" and r["group"] != "control")]
                verified, matched = zip(*values)
                groups[group] = (sum(verified), sum(matched), len(values))
            summaries[system, tool] = {"median_ms": median(times) / 1e6, "groups": groups}
    return summaries


def replay_timings(data):
    """Restore the second native.json from identical task rows and new timing data."""
    other = data["repeat"]
    check(type(other["run"]) is int and other["run"] > 0 and other["run"] != data["run"],
          "expected two distinct workflow runs")
    check(set(other["hosts"]) == set(COMPILERS), "missing repeat host")
    repeated = []
    wins = pairs = 0
    for first in data["hosts"]:
        sample = other["hosts"][first["system"]]
        host = {**first, "revision": other["revision"], "draft_ns": sample["draft_ns"]}
        raw = json.dumps(host, sort_keys=True, indent=2) + "\n"
        check(sha(raw.encode()) == sample["sha256"], "repeat does not reconstruct the published host file")
        repeated.append(host)
        for item in (first, host):
            for left, right in zip(*(item["draft_ns"][key] for key in TOOLS), strict=True):
                wins += int(left < right)
                pairs += 1
    return audit({"run": other["run"], "hosts": repeated}), wins, pairs


def unique(pairs):
    result = dict(pairs)
    check(len(result) == len(pairs), "duplicate field")
    return result


def report(path, summary):
    """Display a job summary and retain per-group receipts in the public Checks API."""
    host = json.loads(path.read_bytes(), object_pairs_hook=unique)
    rows = host.pop("tasks")
    lines = [f"## Native translation on {host['system']} {host['machine']}", "",
             "A pass requires all seed and held-out cases. Controls are separate.", "",
             "| Task | Inputs | nazeeh111 | vincentkoc |", "| --- | ---: | --- | --- |"]

    def notice(title, payload):
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        print(f"::notice title={title}::{text.replace('%', '%25')}")

    def cell(row, tool):
        verified, independent = score(row, tool)
        if verified:
            return "Pass"
        return "Matched separately" if independent else row[tool]["reason"].capitalize()

    times = host["draft_ns"]
    medians = [f"{median(times[t]) / 1e6:.2f} ms" for t in TOOLS]
    totals = [sum(score(row, tool)[0] for row in rows if row["group"] != "control") for tool in TOOLS]
    notice("Toolchain and 10 paired draft times (ns)", host)
    for group in ("peer", "ours", "external", "control"):
        subset = [r for r in rows if r["group"] == group]
        notice(f"Native verification — {group}", subset)
        for row in subset:
            name = row["id"]
            count = row["seeds"] + row["probes"]
            lines.append(f"| {name} | {count} | {cell(row, TOOLS[0])} | {cell(row, TOOLS[1])} |")
    lines += [f"| **Verified tasks** | **12** | **{totals[0]}** | **{totals[1]}** |",
              f"| Python draft median | 10 pairs | {medians[0]} | {medians[1]} |",
              "", f"SHA-256 of native.json `{sha(path.read_bytes())}`", "",
              "Download native.json for the complete report. The C diagnostic cannot add a CLI pass."]
    with summary.open("a") as out:
        print("\n".join(lines), file=out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("path", type=Path, nargs="?", help="two-host report (default: evidence/comparison.json)")
    source.add_argument("--native", type=Path, metavar="FILE", help="one host's native.json from compare_tools.py")
    parser.add_argument("--peer", type=Path, help="local v0.3.0 checkout")
    parser.add_argument("--cache", type=Path, help="directory of prepared upstream files")
    args = parser.parse_args()
    try:
        path = args.native or args.path or EVIDENCE / "comparison.json"
        data = json.loads(path.read_bytes(), object_pairs_hook=unique)
        results = audit(data, args.peer, args.cache, native=args.native is not None)
        repeat = replay_timings(data) if args.native is None and "repeat" in data else None
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, AttributeError) as exc:
        parser.error(f"invalid comparison evidence ({exc})")
    if args.native:
        print(f"Single host from {path} at {data['revision']}.")
    print("Each group lists CLI verifications / native matches including diagnostics / tasks.")
    for (system, tool), stats in results.items():
        groups = "  ".join(f"{g} {a}/{b}/{n}" for g, (a, b, n) in stats["groups"].items())
        print(f"{system:6} {tool:10}  {groups}  median Python draft {stats['median_ms']:.2f} ms")
    if repeat:
        again, wins, pairs = repeat
        for (system, tool), stats in again.items():
            print(f"Repeat {system:6} {tool:10}  median Python draft {stats['median_ms']:.2f} ms")
        print(f"Same task results on repeat. {TOOLS[0]} had lower draft latency in {wins}/{pairs} pairs.")
