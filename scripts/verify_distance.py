#!/usr/bin/env python3
"""Translate both upstream Levenshtein functions and replay Unicode strings."""
from __future__ import annotations

import argparse
from functools import cache
from itertools import product
import json
from pathlib import Path
import shutil
import sys
import tempfile

if __package__:
    from .verify_translations import DEFAULT, ROOT, checked_file, checksum, compare, compiler_option, reference, run
else:
    from verify_translations import DEFAULT, ROOT, checked_file, checksum, compare, compiler_option, reference, run

SOURCE = ROOT / "examples/distance/upstream/levenshtein_distance.py"
SOURCE_SHA256 = "04cb19784ea8abf20e5b298b8761056cfc834f58489de8017cc45fc738bc0298"
FUNCTIONS = ("levenshtein_distance", "levenshtein_distance_optimized")


def inputs():
    # All short strings over four distinct code points, plus normalization,
    # right-to-left text, variation selectors and multi-code-point glyphs.
    words = ["".join(w) for n in range(3) for w in product("a\0界🦀", repeat=n)]
    words.extend(["é", "e\u0301", "كتاب", "كتابان", "猫", "👩\u200d💻",
                  "👩💻", "✈", "✈\ufe0f", "x\0y", "𝄞"])
    return [[a, b] for a in words for b in words]


def distance(a, b):
    """Minimize remaining edits by suffix, independent of upstream row updates."""
    @cache
    def edits(i, j):
        if i == len(a) or j == len(b):
            return len(a) - i + len(b) - j
        if a[i] == b[j]:
            return edits(i + 1, j + 1)
        return 1 + min(edits(i + 1, j), edits(i, j + 1), edits(i + 1, j + 1))

    return edits(0, 0)


def measure(folder, pairs):
    """Time the generated adapter against the upstream function in fresh processes."""
    from blood_anything.core import save
    from blood_anything.session import Session

    out = folder / "translated"
    baseline = Session.from_path(out / "blood-anything.json")
    verified = baseline.audit()
    workloads = []
    for length, repeat in [(8, 1), (128, 16), (384, 16)]:
        left, right = ("abcZ" * length)[:length], ("aZcd" * length)[:length]
        batch = {"function": FUNCTIONS[1], "inputs": [[left, right]] * repeat}
        workloads.append({"label": f"{length} x {repeat}", "input": batch})
    plan = out / "timings.json"
    save(plan, {**baseline.plan, "cases": [case["input"] for case in workloads],
                "benchmark": workloads, "regressions": "timing-regressions"}, new=True)
    # A separate recording preserves the original correctness evidence. Recheck the
    # exact build before and after timing, without a second compiler workspace.
    shared = (out / verified["directory"], verified["build"])
    trial = Session.from_path(plan)
    proof = trial.verify(pairs=pairs, shared=shared)
    if proof != trial.audit():
        raise SystemExit("timings changed after verification")
    for target, result in proof["benchmark"]["results"].items():
        for row in result["buckets"]:
            batch = row["input"]
            counters = [r["candidate"]["bridge"]["calls"] for r in row["raw"]]
            if counters != [len(batch["inputs"])] * pairs:
                raise SystemExit("incomplete measurements")
            record = dict(target=target, label=row["label"], inputs=checksum(batch),
                          observed=row["observed"], speedup=row["speedup"], interval=row["interval"],
                          decision=row["decision"], pairs=[
                              [r[side][key] for side in ("original", "candidate")
                               for key in ("wall_ns", "max_rss_bytes")] for r in row["raw"]])
            print("BA_TEXT", json.dumps(record, separators=(",", ":")), flush=True)


def probe(folder):
    """Observe real adapter returns and reject substitution by the Python oracle."""
    sys.path.insert(0, str(ROOT / "src"))
    from blood_anything.api import load_port

    out = folder / "translated"
    metadata = json.loads((out / "translation.json").read_bytes())
    bridge = str(out / metadata["directory"] / "native.py")
    original = str(folder / "inputs" / SOURCE.name)
    probes = [("a", "\U00010061"), ("a" * 48 + "🦀", "a" * 48 + "🐍"),
              ("東京\0京都", "東京京都"), ("café", "cafe\u0301")]
    events, calls, python = [], [], []

    def observe(frame, event, result):
        code = frame.f_code
        if event == "return" and code.co_filename == bridge and code.co_name == "call":
            calls.append((frame.f_locals["name"], result))
        if event == "call" and code.co_filename == original and code.co_name in FUNCTIONS:
            python.append(code.co_name)

    for mode in ("shadow", "blood"):
        port = load_port(out / "blood-anything.json", mode=mode, report=events.append)
        for name in FUNCTIONS:
            for a, b in probes:
                calls.clear()
                python.clear()
                before = sys.getprofile()
                try:
                    sys.setprofile(observe)
                    result = getattr(port, name)(first_word=a, second_word=b)
                finally:
                    sys.setprofile(before)
                if (events or type(result) is not int or result != distance(a, b)
                        or calls != [("port_" + name, result)] or bool(python) != (mode == "shadow")):
                    raise SystemExit(f"{name} {mode} on {a!r}, {b!r}: {result!r}, {events!r}, {calls}, {python}")
    print(f"Checked {len(probes)} fresh pairs per export in shadow and native modes. "
          "One native return per call and no Python fallback.", flush=True)


def verify(folder, pairs=0, *, version=DEFAULT):
    saved = reference("unicode.json", version)
    source = folder / "inputs"
    source.mkdir()
    copy = source / SOURCE.name
    shutil.copyfile(SOURCE, copy)
    checked_file(copy, SOURCE_SHA256)
    shutil.copyfile(SOURCE.with_name("LICENSE.python"), folder / "LICENSE.python")
    rows = inputs()
    expected = checksum([distance(a, b) for a, b in rows])
    report = run(folder, source, {name: rows for name in FUNCTIONS})
    for name in FUNCTIONS:
        if report["results"][name]["outputs_sha256"] != expected:
            raise SystemExit(f"{name} disagrees with the independent edit distances")

    compare(saved, report)
    probe(folder)
    if pairs:
        measure(folder, pairs)
    print(f"Matched {len(rows)} pairs per export on native and Wasm.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="retain the source, generated port and evidence in a new directory")
    parser.add_argument("--bench", action="store_true", help="include 11 process pairs for each size and target")
    compiler_option(parser)
    args = parser.parse_args()
    pairs = 11 if args.bench else 0
    if args.out:
        args.out.mkdir(parents=True)
        verify(args.out.resolve(), pairs, version=args.blood_version)
    else:
        with tempfile.TemporaryDirectory(prefix="ba-distance-") as tmp:
            verify(Path(tmp).resolve(), pairs, version=args.blood_version)
