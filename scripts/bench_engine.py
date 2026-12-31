#!/usr/bin/env python3
"""Compare fresh inline translations with a local JSON Lines worker on matched edits."""
from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Timer
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/blood-anything"
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.bench import interval
from blood_anything.core import Problem, digest, file_hash, key, require, save, wire
from blood_anything.snippet import MAX_RESPONSE_BYTES

LABELS = ("startup", "new", "repeat", "module", "edit")
MODES = ("fresh", "serve")
TIMEOUT = 60


def sources(i):
    """Fixed-width literal edits. Only the third request repeats a cache key."""
    base = 100 + 2 * i
    small = f"def fee(n): return 3 * n + {base}\n"
    changed = small.replace(str(base), str(base + 1))
    module = "".join(f"def tier_{j}(n): return {j+1} * n + {base}\n" for j in range(12))
    edit = module.replace(f"6 * n + {base}", f"6 * n + {base + 1}")
    return [small, changed, changed, module, edit]


def launch(work, mode, items):
    """Time through decoded replies, then through EOF and a clean process exit."""
    serve = mode == "serve"
    flags = ["serve"] if serve else ["translate", "-", "--language", "python", "--json"]
    cmd = [sys.executable, "-I", "-X", f"pycache_prefix={work}/cache", CLI, *flags]
    replies, times = [], []
    with TemporaryFile() as errors:
        start = before = perf_counter_ns()
        with subprocess.Popen(cmd, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=errors) as child:
            timer = Timer(TIMEOUT, child.kill)
            timer.start()
            try:
                for i, source in enumerate(items):
                    if serve:
                        child.stdin.write(wire(dict(source=source, language="python", id=i)) + b"\n")
                        child.stdin.flush()
                    else:
                        child.stdin.write(source.encode())
                        child.stdin.close()
                    line = child.stdout.readline(MAX_RESPONSE_BYTES + 1024)
                    require(line.endswith(b"\n"), f"{mode} timed out or returned an incomplete reply")
                    reply = json.loads(line)
                    now = perf_counter_ns()
                    times.append(now - before)
                    replies.append(reply)
                    before = now
                child.stdin.close()
                require(not child.stdout.read(1), f"extra {mode} output")
                _, status, usage = os.wait4(child.pid, 0)
                child.returncode = os.waitstatus_to_exitcode(status)
                elapsed = perf_counter_ns() - start
            except BrokenPipeError as exc:
                # A timeout can kill the worker during write or flush. Close
                # the buffered writer here so __exit__ cannot mask the cause.
                with suppress(BrokenPipeError):
                    child.stdin.close()
                raise Problem(f"{mode} timed out or stopped accepting requests") from exc
            finally:
                timer.cancel()
                if child.returncode is None:
                    child.kill()
            errors.seek(0)
            err = errors.read(500).decode(errors="replace")
            require(child.returncode == 0 and not err, f"{mode} exited {child.returncode} {err}")
    if serve:
        for i, reply in enumerate(replies):
            require(reply.get("ok") is True and reply.get("version") == 1 and reply.get("id") == i,
                    f"invalid worker response at {LABELS[i]}")
        replies = [r["result"] for r in replies]
    return replies, dict(reply_ns=times, wall_ns=elapsed,
                         cpu_ns=round((usage.ru_utime + usage.ru_stime) * 1e9),
                         max_rss_bytes=usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024))


def pair(work, i):
    items = sources(i)
    order = MODES if i % 2 else MODES[::-1]
    row = {"first": order[0], "input_sha256": [digest(s.encode()) for s in items]}
    results = {}
    for mode in order:
        groups = [items] if mode == "serve" else [[s] for s in items]
        runs = [launch(work, mode, group) for group in groups]
        results[mode] = [reply for replies, _ in runs for reply in replies]
        row[mode] = dict(reply_ns=[t for _, metrics in runs for t in metrics["reply_ns"]],
                         wall_ns=sum(m["wall_ns"] for _, m in runs),
                         cpu_ns=sum(m["cpu_ns"] for _, m in runs),
                         max_rss_bytes=max(m["max_rss_bytes"] for _, m in runs))
    generated = []
    for j, (fresh, served) in enumerate(zip(results["fresh"], results["serve"], strict=True)):
        require(wire(fresh) == wire(served), f"worker disagreed at {LABELS[j]}")
        require(fresh["status"] == "emitted" and not fresh["partial"] and
                fresh["files"][0]["sha256"] == row["input_sha256"][j] and
                fresh["emitted"] == (1 if j < 3 else 12) and fresh["code"]["port.blood"].strip(),
                f"incomplete draft at {LABELS[j]}")
        generated.append(key(fresh["code"]))
    require(len(set(generated)) == 4 and generated[1] == generated[2], "stale or unstable generated code")
    return dict(row, generated_sha256=generated)


def summarize(rows):
    result = {}
    for j, label in enumerate((*LABELS, "batch")):
        durations = {mode: [r[mode]["wall_ns"] if label == "batch" else r[mode]["reply_ns"][j]
                            for r in rows] for mode in MODES}
        ratios = [a / b for a, b in zip(*durations.values())]
        result[label] = dict(fresh_ns=median(durations["fresh"]), serve_ns=median(durations["serve"]),
                             speedup=median(ratios), interval=interval(ratios))
    result["requests_per_second"] = {mode: 1e9 * len(LABELS) * len(rows) / sum(r[mode]["wall_ns"] for r in rows)
                                     for mode in MODES}
    result["peak_rss_bytes"] = {mode: max(r[mode]["max_rss_bytes"] for r in rows) for mode in MODES}
    return result


def identity():
    files = [Path(__file__).resolve(), ROOT / "scripts/bench_scale.py", CLI, *(ROOT / "src/blood_anything").rglob("*.py")]
    fingerprint = {str(p.relative_to(ROOT)): file_hash(p) for p in files}
    head = None
    if (ROOT / ".git").exists():
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=ROOT, timeout=30, text=True).strip()

        if not git("status", "--porcelain", "--", *fingerprint):
            head = git("rev-parse", "HEAD")
    return dict(revision=head, sources_sha256=key(fingerprint))


def benchmark(pairs):
    require(1 <= pairs <= 200, "choose 1..200 pairs")
    start = identity()
    with TemporaryDirectory(prefix="ba-engine-") as work:
        pair(work, 0)  # Prime a private Python bytecode cache. No worker survives into a pair.
        rows = [pair(work, i) for i in range(1, pairs + 1)]
    require(identity() == start, "translation sources changed during timing")
    return dict(method="paired-inline-v1", **start, pairs=pairs,
                system=platform.system(), machine=platform.machine(), python=platform.python_version(),
                labels=LABELS, scope="Static Python drafts only. Each edit sends the complete source.",
                timing="Decoded replies. Startup includes launch. Batch and throughput include every exit.",
                confidence="Median fresh/serve per pair. 95% sign interval if available.",
                summary=summarize(rows), raw=rows)


LINKED = {"shared_helper": "Helper used by 179 callers", "all_dependencies": "Caller using 179 helpers"}


def linked_documents(shape, pairs):
    """Regenerate the original and each distinct edit for independent replay."""
    require(shape in LINKED, "unknown Rust fixture")
    callers = "".join(f"pub fn price_{i}(n:i64)->i64{{rate(n)+{i}}}\n" for i in range(179))
    helpers = "".join(f"fn extra_{i}(n:i64)->i64{{n+{i}}}\n" for i in range(179))
    body = "".join(f"    amount += extra_{i}(n);\n" for i in range(179))

    for i in range(pairs + 1):
        if shape == "shared_helper":
            yield f"fn rate(n:i64)->i64{{n+{i}}}\n" + callers
        else:
            yield (helpers + "pub fn total(n:i64)->i64{\n"
                   f"    let mut amount:i64={i};\n" + body + "    amount\n}\n")


def linked_rust(pairs):
    """Send full Rust modules and compare the same handlers with and without reuse."""
    if __package__:
        from .bench_scale import measure_edits
    else:
        from bench_scale import measure_edits

    require(1 <= pairs <= 200, "choose 1..200 pairs")
    start = identity()
    cases = {shape: measure_edits(linked_documents(shape, pairs), 180) for shape in LINKED}
    require(identity() == start, "translation sources changed during timing")
    return dict(method="paired-linked-rust-v1", **start, pairs=pairs, functions=180,
                system=platform.system(), machine=platform.machine(), python=platform.python_version(),
                scope="In-process JSON handlers, no exact repeats. Initial document excluded.",
                confidence="Median full/reuse per edit, 95% sign interval if available.", cases=cases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="write JSON to a new file instead of stdout")
    parser.add_argument("--pairs", type=int, default=11)
    parser.add_argument("--linked-rust", action="store_true",
                        help="compare in-process edits of a shared helper and a caller of every helper")
    args = parser.parse_args()
    try:
        if args.out:
            require(not args.out.exists() and not args.out.is_symlink(), "choose a new output file")
        report = linked_rust(args.pairs) if args.linked_rust else benchmark(args.pairs)
        if args.out:
            save(args.out, report, new=True)
        else:
            print(json.dumps(report, indent=2))
    except (OSError, Problem, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
