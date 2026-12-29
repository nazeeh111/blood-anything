#!/usr/bin/env python3
"""Time fresh CLI drafts of cinderflaer/rust2blood's pinned medium_module.rs.

This runs third-party code. Use a trusted, disposable host. Keep native CLI
verification separate from our shared replay, which adds a test driver to the
peer package. Neither translation time nor a successful check implies a speedup.
"""
from __future__ import annotations

import argparse
from collections import Counter
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
from statistics import median
import struct
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.bench import interval
from blood_anything.core import Problem, digest, file_hash, key, parse, require, save
from blood_anything.process import checked, spawn

PEER = "362834160a326b07b8e6e0236941572eba807b42"
SOURCE = "benches/medium_module.rs"
SHA256 = "4c8763c3af47df83f5c2b670376c919e77ecf3d53cbc597e56e5a4cab1752df8"
PEER_NAME, OURS = "rust2blood", "blood-anything"


def vectors():
    """Held out from both translators. Position is the dispatch ID in source order."""
    def floats(*xs):
        return tuple(int.from_bytes(struct.pack(">d", x), "big") for x in xs)

    lo, hi, umax = -(2**63), 2**63 - 1, 2**64 - 1
    xy = [(0, -0.), (1, 2), (3, -4), (-0.125, 1.5), (1e-80, -1e80)]
    return {
        "Vec2::new": [floats(*v) for v in xy],
        "Vec2::dot": [floats(*v, *w) for v in xy for w in xy],
        "Vec2::norm_sq": [floats(*v) for v in xy],
        "Vec2::scale": [floats(*v, k) for v in xy for k in (-1, 0, .75)],
        "Accumulator::new": [()],
        "Accumulator::push": [(0, 0, lo, lo), (-2, 1, -2, -5), (3, 2, 4, 5), (0, umax-1, 0, hi)],
        "Accumulator::average": [(0, 0, lo), (lo, 1, lo), (-7, 2, -1), (7, 2, 6), (9, umax, 9)],
        "hash_step": [(n, b) for n in (0, 1, 2**63, umax) for b in (0, 1, 127, 255)],
        "fnv1a": [(len(v), *v) for v in (b"", b"\0", b"\xff", b"foo", bytes(range(256)))],
        "fibonacci": [(n,) for n in (0, 1, 2, 3, 21, 92, 93, 94, 95, 256, 1024)],
        "sum_even_squares": [(n,) for n in (-1, 0, 1, 2, 3, 4, 11, 128, 5000)],
        "mode_weight": [(m, x) for m in range(3) for x in (-15, 0, 1, 50)],
        "classify_byte": [(i,) for i in range(256)],
        "checked_div_add": [(0, 0, 0), (lo, 1, 0), (hi, -1, -1), (-7, 2, 1), (7, -2, -3)],
        "run_pipeline": [(len(v), *v, m) for m in range(3) for v in ((), (-1,), (1, 5), (-9, 3, 1))],
    }


def inputs():
    return {name: "".join(" ".join(map(str, (i, *args))) + "\n" for args in cases).encode()
            for i, (name, cases) in enumerate(vectors().items())}


def inventory(source, tool):
    """Count named public bodies independently, excluding rust2blood's TODO stubs."""
    counts = {}
    for block in re.split(r"(?m)(?=^pub fn )", source):
        match = re.match(r"pub fn ([\w#.]+)\(", block)
        if not match:
            continue
        symbol = match[1].replace("r#", "")
        name = (symbol.removeprefix("port_").replace("__", "::") if tool == OURS
                else symbol.replace(".", "::"))
        require(name not in counts, f"duplicate generated function {name}")
        counts[name] = "stub" if "assert(false) // TODO(rust2blood)" in block else "emitted"
    return {name: counts.get(name, "missing") for name in vectors()}


def peer_driver(driver):
    """Adapt only names, receiver syntax and byte width. Never edit translated bodies."""
    swaps = {
        "port_Vec2__new(arg0, arg1)": "Vec2.new(arg0, arg1)",
        "port_Vec2__dot(arg0, arg1)": "arg0.dot(arg1)",
        "port_Vec2__norm_sq(arg0)": "arg0.norm_sq()",
        "port_Vec2__scale(arg0, arg1)": "arg0.scale(arg1)",
        "port_Accumulator__new()": "Accumulator.new()",
        "port_Accumulator__push(mut arg0, arg1)": "arg0.push(arg1)",
        "port_Accumulator__average(arg0)": "arg0.average()",
        "port_hash_step(arg0, arg1.to_u32())": "hash_step(arg0, arg1)",
        "port_classify_byte(arg0.to_u32())": "classify_byte(arg0)",
    }
    for name in vectors():
        if "::" not in name and name not in ("hash_step", "classify_byte"):
            swaps[f"port_{name}("] = f"{name}("
    for old, new in swaps.items():
        require(driver.count(old) == 1, f"unexpected replay call {old}")
        driver = driver.replace(old, new)
    return "namespace baport\n\n" + driver


def verified_calls(report, harness):
    """Cross-check the peer's own --verify totals with the generated Rust harness."""
    pattern = r"(?m)^ +match std::panic::catch_unwind\(std::panic::AssertUnwindSafe\(\|\| original::(\w+)\("
    names = re.findall(pattern, harness)
    returned = re.findall(r"(?m)^ +Ok\(__orig_v\) => assert_eq!\(__orig_v, bindings::(\w+)\(", harness)
    trapped = re.findall(r"(?m)^ +Err\(_\) => assert!\(bindings::(\w+)\(", harness)
    calls = Counter(names)
    require(calls and names == returned == trapped and calls.keys() <= vectors().keys()
            and set(calls.values()) == {32}
            and report.get("passed") is True
            and report == dict(passed=True, verified_fns=len(calls), total_samples=calls.total()),
            "peer verification count disagrees with generated harness")
    return dict(calls)


def checkout(repo, dest):
    """Read the exact Git objects. Ignore local changes, ignored files and build products."""
    require(checked(["git", "rev-parse", "HEAD"], repo) == PEER, f"expected rust2blood {PEER}")
    data = subprocess.check_output(["git", "--no-replace-objects", "archive", PEER, "--",
                                    "src", "package.blood", SOURCE], cwd=repo)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for item in archive:
            if item.isdir():
                continue
            require(item.isfile() and re.fullmatch(r"src/\w+\.blood|package\.blood|benches/medium_module\.rs",
                                                    item.name), f"unexpected peer file {item.name}")
            path = dest / item.name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(archive.extractfile(item).read())
    require(file_hash(dest / SOURCE) == SHA256, "unexpected fixture")


def timed(cmd, cwd, env):
    out, err, code, wall_ns, max_rss_bytes, cpu_ns = spawn(cmd, cwd, env=env, timeout=1800)
    return out, err, dict(exit=code, wall_ns=wall_ns, max_rss_bytes=max_rss_bytes, cpu_ns=cpu_ns)


def drafts(root, env, tools, runs):
    """Record two warmups separately. Every invocation writes a fresh package."""
    source = f"peer/{SOURCE}"
    commands = {PEER_NAME: ["./rust2blood", "translate", source, "{out}", "--package", "--json"],
                OURS: [sys.executable, "-m", "blood_anything", "translate", source, "{out}", "--json"]}
    results, packages, raw = {}, {}, []
    for i in range(runs + 2):
        order = tools[::-1] if i % 2 else tools
        row = {"first": order[0]}
        for tool in order:
            dest = f"{tool}-{i}"
            cmd = [v.replace("{out}", dest) for v in commands[tool]]
            out, err, stats = timed(cmd, root, env)
            require(not stats["exit"], f"{tool} failed to draft: {err[:300]!r}")
            require(file_hash(root / source) == SHA256, "input changed")
            data = parse(out, tool)
            folder = root / dest
            package = folder / "port" if tool == OURS else folder
            code = package / ("port.blood" if tool == OURS else "src/port.blood")
            files = {p.relative_to(package).as_posix(): file_hash(p) for p in sorted(package.rglob("*.blood"))}
            require("package.blood" in files, f"{tool} did not write a package")
            fields = ("status", "kind", "exports", "emitted", "partial", "blocked") if tool == OURS else (
                "translated", "blocked", "parse_errors", "diagnostics")
            report = dict(sha256=files, functions=inventory(code.read_text(), tool),
                          cli={k: data[k] for k in fields if k in data})
            require(report == results.setdefault(tool, report), f"{tool} output changed across runs")
            packages[tool] = package
            row[tool] = stats
        raw.append(row)
    summary = {}
    for tool, report in results.items():
        command = list(commands[tool])
        if tool == OURS:
            command[0] = "python3"
        report["command"] = command
        walls = [row[tool]["wall_ns"] for row in raw[2:]]
        summary[tool] = dict(median_ns=median(walls), interval_ns=interval(walls),
                             median_peak_rss_bytes=median(row[tool]["max_rss_bytes"] for row in raw[2:]))
        _, err, check = timed(["blood", "check"], packages[tool], {**env, "BLOOD_DB": str(root / f"check-{tool}")})
        report["check"] = check
        if check["exit"]:
            check["error"] = err.decode(errors="replace").replace(str(root), "{work}")[:600]
    if OURS in tools and all(complete(report) for report in results.values()):
        ratios = [r[OURS]["wall_ns"] / r[PEER_NAME]["wall_ns"] for r in raw[2:]]
        summary["blood_anything_ns_over_rust2blood_ns"] = dict(median=median(ratios), interval=interval(ratios))
    return dict(tools=results, warmup=raw[:2], pairs=raw[2:], summary=summary), packages


def complete(report):
    return report["check"]["exit"] == 0 and set(report["functions"].values()) == {"emitted"}


def peer_verify(root, env, source):
    cmd = ["./rust2blood", "translate", f"peer/{SOURCE}", str(root / "verify"),
           "--verify", "--count", "32", "--seed", "42", "--json"]
    out, err, result = timed(cmd, root, env)
    result["command"] = [a.replace(str(root), "{work}") for a in cmd]
    if result["exit"]:
        result["error"] = err.decode(errors="replace").replace(str(root), "{work}")[:300]
    else:
        require((root / "verify/port.blood").read_bytes() == source, "peer --verify changed the draft")
        result["cli"] = parse(out, "peer --verify")
        result["calls"] = verified_calls(result["cli"], (root / "verify/verify.rs").read_text())
    return result


def observe(name, data, reference, actual):
    expected = reference.splitlines(keepends=True)
    require(len(expected) == data.count(b"\n") and
            all(line.startswith(name.replace("::", "__").encode() + b" ") for line in expected),
            f"incomplete or misrouted Rust observations for {name}")
    result = dict(calls=len(expected), input=digest(data), rust=digest(reference))
    for tool, candidate in actual.items():
        if candidate == reference:
            result[tool] = dict(matched=len(expected), sha256=digest(candidate))
        else:
            received = candidate.splitlines(keepends=True)
            detail = dict(matched=None, sha256=digest(candidate), mismatch=True, lines=len(received))
            if len(received) == len(expected):
                changed = [i for i, pair in enumerate(zip(received, expected)) if pair[0] != pair[1]]
                i = changed[0]
                detail.update(matched=len(expected) - len(changed), index=i,
                              expected=expected[i].decode(), actual=received[i][:300].decode(errors="replace"))
            result[tool] = detail
    return result


def replay(root, env, packages):
    """Compile both unedited outputs and compare the same typed observations to rustc."""
    # Draft generation never compiles or copies the original. Build its harness
    # after timed runs, and bind it to the exact dispatch used by both tools.
    from blood_anything.rust_wire import rust_program
    from blood_anything.translate import lower_snippet

    original = root / "original.rs"
    raw = (root / "peer" / SOURCE).read_bytes()
    units, _, files = lower_snippet(Path(SOURCE).name, raw)
    require(files["wire.blood"].encode() == (packages[OURS] / "wire.blood").read_bytes(), "dispatch changed")
    original.write_text(rust_program(units[0][1], raw.decode("utf-8")), encoding="utf-8")
    require(original.read_bytes().startswith(raw), "Rust source changed")
    checked(["rustc", "--edition=2024", "-C", "overflow-checks=yes", str(original), "-o", "oracle"], root,
            env=env)
    driver = peer_driver((packages[OURS] / "wire.blood").read_text())
    adapter = packages[PEER_NAME] / "src/wire.blood"
    with adapter.open("x") as file:
        file.write(driver)
    binaries = {}
    for tool, cwd in packages.items():
        binaries[tool] = str(root / f"native-{tool}")
        entry = "main" if tool == OURS else "baport.main"
        checked(["blood", "build", entry, "--release", "-o", binaries[tool]], cwd,
                env={**env, "BLOOD_DB": str(root / f"check-{tool}")})
    rows = {}
    for name, data in inputs().items():
        reference, err, code, *_ = spawn(["./oracle"], root, data, env=env)
        require(code == 0 and not err, f"original failed on {name}")
        actual = {}
        for tool, binary in binaries.items():
            out, err, code, *_ = spawn([binary], root, data, env=env)
            require(not code and not err, f"{tool} failed on {name} with exit {code}: {err[:240]!r}")
            actual[tool] = out
        rows[name] = observe(name, data, reference, actual)
    matched = {tool: sum(row[tool]["matched"] == row["calls"] for row in rows.values()) for tool in packages}
    return dict(status="sampled" if all(v == len(rows) for v in matched.values()) else "mismatch",
                driver_sha256=file_hash(adapter), oracle_sha256=file_hash(original),
                matched_functions=matched, calls=sum(r["calls"] for r in rows.values()), functions=rows)


def build_peer(root, env, reuse=None, sha256=None):
    path = root / "rust2blood"
    if reuse:
        require(reuse.is_file() and not reuse.is_symlink(), "expected a regular --reuse-peer binary")
        shutil.copyfile(reuse, path)
        require(file_hash(path) == sha256, "reused binary digest mismatch")
        path.chmod(0o700)
        return dict(kind="local-reuse", sha256=sha256, source_revision_verified=False)
    cmd = ["blood", "build", "--release", "--opt", "3", "-o", "../rust2blood"]
    _, err, stats = timed(cmd, root / "peer", {**env, "BLOOD_DB": str(root / "build-db")})
    require(stats["exit"] == 0, f"peer build failed: {err[:450]!r}")
    return dict(kind="clean", command=cmd, sha256=file_hash(path), **stats)


def identity():
    files = [Path(__file__).resolve(), *(ROOT / "src/blood_anything").rglob("*.py")]
    hashes = {str(f.relative_to(ROOT)): file_hash(f) for f in files}
    dirty = not (ROOT / ".git").exists() or checked(["git", "status", "--porcelain", "--", *hashes], ROOT)
    return dict(revision=None if dirty else checked(["git", "rev-parse", "HEAD"], ROOT), sources_sha256=key(hashes))


def benchmark(repo, root, runs, paired, reuse=None, sha256=None):
    checkout(repo.resolve(), root / "peer")
    env = {k: os.environ[k] for k in ("PATH", "BLOOD_STD_STORE", "BLOOD_CC", "BLOOD_TOOLCHAIN",
                                     "RUSTUP_TOOLCHAIN", "SDKROOT", "MACOSX_DEPLOYMENT_TARGET") if k in os.environ}
    env.update(HOME=str(root), TMPDIR=str(root), PYTHONPATH=str(ROOT / "src"),
               PYTHONPYCACHEPREFIX=str(root / "bytecode"),
               RUSTUP_HOME=os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup")))
    tools = {tool: checked([tool, "--version"], root, env=env).splitlines()[0]
             for tool in ("rustc", "blood", "clang")}
    require(tools["blood"].startswith("blood 0.0.26 "), "expected Blood 0.0.26")
    build = build_peer(root, env, reuse, sha256)
    tools[PEER_NAME] = checked(["./rust2blood", "--version"], root, env=env)
    require(tools[PEER_NAME].startswith("rust2blood 0.1.9 "), "unexpected peer version")
    tools["python"] = platform.python_version()
    start = identity()
    report = dict(version=1, **start,
                  peer=PEER, source=SOURCE, source_sha256=SHA256,
                  blood_sha256=file_hash(shutil.which("blood")), versions=tools,
                  system=platform.system(), machine=platform.machine(), build=build)
    names = (PEER_NAME, OURS) if paired else (PEER_NAME,)
    report["translation"], packages = drafts(root, env, names, runs)
    require(identity() == start or reuse, "benchmark sources changed during timing")
    report["peer_verify"] = peer_verify(root, env, (packages[PEER_NAME] / "src/port.blood").read_bytes())
    if paired:
        if not all(complete(tool) for tool in report["translation"]["tools"].values()):
            report["shared_native_replay"] = dict(status="blocked", reason="incomplete or unchecked package")
        else:
            report["shared_native_replay"] = replay(root, env, packages)
    require(file_hash(root / "peer" / SOURCE) == SHA256, "input changed")
    for tool, folder in packages.items():
        for file, sha in report["translation"]["tools"][tool]["sha256"].items():
            require(file_hash(folder / file) == sha, f"{tool} changed generated file {file}")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True, help=f"rust2blood at {PEER}")
    parser.add_argument("--out", type=Path, required=True, help="new result file")
    parser.add_argument("--runs", type=int, default=11, help="timed runs after two warmups")
    parser.add_argument("--paired", action="store_true", help="also run Blood Anything and shared native replay")
    parser.add_argument("--reuse-peer", type=Path, help="local diagnostics only, reuse a trusted binary")
    parser.add_argument("--reuse-sha256", help="required SHA-256 digest of --reuse-peer")
    args = parser.parse_args()
    if not 1 <= args.runs <= 200 or args.out.exists() or args.out.is_symlink():
        parser.error("use 1..200 runs and a fresh --out file")
    if bool(args.reuse_peer) != bool(args.reuse_sha256):
        parser.error("use --reuse-peer and --reuse-sha256 together for local diagnostics only")
    try:
        with tempfile.TemporaryDirectory(prefix="ba-rust-") as tmp:
            report = benchmark(args.checkout, Path(tmp).resolve(), args.runs, args.paired,
                               args.reuse_peer, args.reuse_sha256)
        save(args.out, report, new=True)
        print(json.dumps(report["translation"]["summary"], indent=2))
    except (Problem, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"benchmark incomplete: {exc}\n")


if __name__ == "__main__":
    main()
