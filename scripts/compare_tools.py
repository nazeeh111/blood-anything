#!/usr/bin/env python3
"""Compare automatic native ports on identical, fixed tasks. Never accept a missing tool as a loss."""
from __future__ import annotations

import argparse
from base64 import b64decode
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
from time import perf_counter_ns

from comparison_peer import compare as compare_peer, _same, check_decline
from comparison_tasks import tasks
from upstream_functions import prepare

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/blood-anything"
PEER = "8119453d9958005fea70ecec985a385c58dfc80b"
NAMES = ("nazeeh111", "vincentkoc")


def checksum(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode()).hexdigest()


def expect(condition, message):
    if not condition:
        raise RuntimeError(message)


def decline(result, stage, doc):
    detail = doc.get("reason") or doc.get("error") or next((fn["reason"] for f in doc.get("files", [])
                                        for fn in f["functions"] if "reason" in fn), "")
    detail = detail or next((f["error"] for f in doc.get("files", []) if "error" in f), "")
    expect(doc.get("status") in ("blocked", "emitted"), "malformed refusal")
    check_decline(stage, detail)
    result.update(reason=stage, detail=detail)


def ours(task, root):
    """Generate without executing the source. Only seed rows can influence the signature."""
    args = [CLI, "translate", task.entry, "converted", "--strict", "--json"]
    if task.function is None:
        return [*args, "--app"]
    (root / "seed.jsonl").write_text(json.dumps(dict(function=task.function, inputs=task.seed)) + "\n")
    return [*args, "--function", task.function, "--cases", "seed.jsonl"]


def compare_ours(peer, task, root, run, result):
    code, doc = run(ours(task, root))
    if code:
        expect(code == 2, "inconsistent draft exit")
        return decline(result, "draft", doc)
    dest = root / "converted"
    target = doc.get("kind") == "app" if task.function is None else doc["exports"] == 1
    expect(doc["status"] == "emitted" and target and not doc["partial"], "incomplete draft")
    outputs = {p.name: sha256(p.read_bytes()).hexdigest() for p in (dest / "port").glob("*.blood")}
    expect(outputs and outputs == doc["sources"], "generated source changed")
    result.update(drafted=True, digest=checksum(outputs))
    rows = task.seed + task.probe
    cases = rows if task.function is None else [dict(function=task.function, inputs=rows)]
    (root / "cases.jsonl").write_text("".join(json.dumps(value) + "\n" for value in cases))
    code, doc = run([CLI, "verify", dest, "--cases", "cases.jsonl", "--target", "native", "--json"])
    if doc.get("status") == "mismatch":
        diff = doc.get("difference")
        expect(code == 1 and isinstance(diff, dict) and diff.get("path") and doc.get("target") == "native",
               "invalid mismatch")
        index = cases.index(doc["input"])
        baseline = doc["expected"]
        if task.function is None:
            reference = {k: b64decode(baseline[k]).decode() if k != "exit" else baseline[k]
                         for k in ("exit", "stdout", "stderr")}
            valid = _same(reference, task.expected[index])
        else:
            valid = (baseline["exit"] == 0 and not baseline["stderr"]
                     and _same(baseline["stdout"], task.expected))
        expect(valid and not _same(baseline, doc["actual"]), "invalid source or mismatch")
        result.update(compiled=True, reason="mismatch", detail=json.dumps(diff))
        return
    if code:
        return decline(result, "replay", doc)
    expect(doc["status"] == "sampled" and doc["verified_samples"] == len(rows)
           and doc["verified_sources"] == outputs and doc["targets"] == ["native"], "incomplete replay")
    result.update(compiled=True, verified=True)
    plan, = [dest / record["plan"] for record in doc["files"] if "plan" in record]
    code, audit = run([CLI, "audit", "--plan", plan, "--json"])
    expect(not code and audit["targets"] == ["native"] and audit["build"]["sources"] == outputs,
           "missing audit evidence")
    saved = audit["observations"]
    expect(_same([item["input"] for item in saved], cases), "recorded inputs changed")
    values = []
    for event in saved:
        baseline, port = event["expected"], event["results"]["native"]
        expect(port["digest"] == checksum(baseline), "native response digest changed")
        if task.function is None:
            values.append({k: b64decode(baseline[k]).decode() if k != "exit" else baseline[k]
                           for k in ("exit", "stdout", "stderr")})
        else:
            expect(baseline["exit"] == 0 and baseline["stderr"] == ""
                   and port["metrics"]["bridge"]["calls"] == len(rows), "incomplete call receipt")
            values = baseline["stdout"]
    if not _same(values, task.expected):
        result.update(reason="oracle", detail="source recording disagrees with independent expectations")
        return
    result["matched"] = len(values)


def write_sources(task, path):
    for name, content in task.files.items():
        file = path / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(content)


def invoke(args, root):
    env = {**os.environ, "BLOOD_DB": str(root.parent / "store"), "PYTHONDONTWRITEBYTECODE": "1"}
    start = perf_counter_ns()
    p = subprocess.run(args, cwd=root, capture_output=True, env=env, timeout=240)
    elapsed = perf_counter_ns() - start
    try:
        doc = json.loads(p.stdout)
    except ValueError as err:
        raise RuntimeError((p.stderr or p.stdout)[:480].decode(errors="replace")) from err
    expect(isinstance(doc, dict), "invalid CLI response")
    return p.returncode, doc, elapsed


def run_one(peer, task, tool):
    with tempfile.TemporaryDirectory(prefix="ba-comparison-") as tmp:
        root = Path(tmp).resolve() / "input"
        write_sources(task, root)
        result = {}

        def run(args):
            code, data, _ = invoke(args, root)
            return code, data

        driver = compare_ours if tool == NAMES[0] else compare_peer
        driver(peer, task, root, run, result)
        expect(result.get("reason") != "oracle", "unexpected original output")
        expect(all((root / name).read_bytes() == data for name, data in task.files.items()),
               "source changed")
        if "detail" in result:
            detail = result["detail"].replace(str(root.parent), "<work>").replace(str(peer), "<peer>")
            result["detail"] = " ".join(detail.split())[:230]
        return result


def check_timed(tool, path, verified):
    body = path.read_bytes()
    expect(body.strip() and b"TODO_PORT" not in body, "empty timed draft")
    if tool == NAMES[0]:
        fingerprint = checksum({p.name: sha256(p.read_bytes()).hexdigest()
                                for p in path.parent.glob("*.blood")})
    else:
        fingerprint = sha256(body).hexdigest()
    expect(fingerprint == verified[tool]["digest"], "timed draft differs from the verified implementation")


def latency(peer, task, verified, pairs=10):
    """Time first editable draft on one common task. Include process startup and file I/O."""
    times = {tool: [] for tool in NAMES}
    for i in range(pairs + 2):
        for tool in (NAMES if i % 2 == 0 else NAMES[::-1]):
            with tempfile.TemporaryDirectory(prefix="ba-latency-") as tmp:
                root = Path(tmp).resolve() / "input"
                write_sources(task, root)
                if tool == NAMES[0]:
                    cmd = ours(task, root)
                    path = root / "converted/port/port.blood"
                else:
                    (root / "seed.json").write_text(json.dumps(task.seed))
                    cmd = ["node", peer / "bin/blood-anything.mjs", "bridge", task.source, task.function,
                           "converted", "--draft", "--cases", "seed.json", "--json"]
                    path = root / "converted/port.blood"
                code, doc, elapsed = invoke(cmd, root)
                ok = (doc.get("status") == "emitted" and doc["exports"] == 1 if tool == NAMES[0]
                      else doc.get("status") == "BRIDGED" and doc["translation"] == "automatic")
                expect(not code and ok, "invalid timed draft")
                check_timed(tool, path, verified)
                if i >= 2:
                    times[tool].append(elapsed)
    return times


def command(*args):
    return subprocess.check_output(args, text=True).strip().splitlines()[0]


def environment(peer):
    expect(command("git", "-C", peer, "rev-parse", "HEAD") == PEER, "expected vincentkoc v0.3.0")
    expect(not subprocess.check_output(["git", "-C", peer, "status", "--porcelain"]),
           "expected a clean peer checkout")
    versions = {tool: command(tool, flag) for tool, flag in [
        ("python3", "-V"), ("node", "--version"), ("rustc", "--version"), ("go", "version"),
        ("ruby", "--version"), ("clang", "--version"), ("blood", "--version")]}
    expect("0.0.25" in versions["blood"], "expected Blood 0.0.25")
    expect(int(versions["node"][1:].split(".")[0]) >= 24, "expected Node 24+")
    return dict(version=1, revision=command("git", "-C", ROOT, "rev-parse", "HEAD"), peer=PEER,
                system=platform.system(), machine=platform.machine(), tools=versions,
                blood_sha256=sha256(Path(shutil.which("blood")).read_bytes()).hexdigest())


def run_all(peer: Path, prepared: Path):
    data = environment(peer)
    prepare(prepared)
    items = list(tasks(peer, prepared))
    control = next(t for t in items if t.id == "pricing-py")
    print("BA_HOST", json.dumps(data), flush=True)
    data["tasks"] = []
    errors = []
    for i, task in enumerate(items):
        row = dict(id=task.id, group=task.group, seeds=len(task.seed), probes=len(task.probe),
                   source=checksum({p: sha256(b).hexdigest() for p, b in task.files.items()}),
                   inputs=checksum(task.seed + task.probe), expected=checksum(task.expected))
        for tool in (NAMES if i % 2 == 0 else NAMES[::-1]):
            try:
                row[tool] = run_one(peer, task, tool)
            except (RuntimeError, OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as e:
                errors.append((task.id, tool))
                print("INCOMPLETE", task.id, tool, type(e).__name__, str(e)[:500], flush=True)
        data["tasks"].append(row)
        print("BA_TASK", json.dumps(row, sort_keys=True), flush=True)
    expect(not errors, f"incomplete runs {errors}")
    control_row = next(row for row in data["tasks"] if row["id"] == control.id)
    expect(all(control_row[tool].get("matched") == len(control.expected) for tool in NAMES),
           "Python control failed, inconclusive comparison")
    data["draft_ns"] = latency(peer, control, control_row)
    print("BA_TIMES", json.dumps(data["draft_ns"]), flush=True)
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peer", type=Path, required=True, help="clean v0.3.0 checkout with locked production dependencies")
    parser.add_argument("--out", type=Path, required=True, help="new output JSON")
    parser.add_argument("--cache", type=Path, help="reuse verified upstream input files")
    args = parser.parse_args()
    if args.out.exists() or args.out.is_symlink():
        parser.error("choose a new --out file")
    with tempfile.TemporaryDirectory(prefix="ba-inputs-") as directory:
        result = run_all(args.peer.resolve(), args.cache or Path(directory))
    with args.out.open("x") as f:
        json.dump(result, f, sort_keys=True, indent=2)
        f.write("\n")
