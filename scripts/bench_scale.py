"""Measure the pinned numeric fixtures, in-process generation and distinct editor changes."""
from __future__ import annotations

from collections import OrderedDict
from statistics import median
import struct
import subprocess
import sys
from time import perf_counter_ns, process_time_ns

if __package__:
    from . import bench_rust_peer as peer
else:
    import bench_rust_peer as peer

from blood_anything.bench import interval
from blood_anything.core import digest, file_hash, parse, require, wire
from blood_anything.engine import _reply
from blood_anything.incremental import ModuleEdits
from blood_anything.process import checked, spawn
from blood_anything.translate import lower_snippet

GENERATOR = "fc6193598db258fb699c622cddf208ecc3bbd4a162d9c6002616397a070022b4"
SOURCES = {"small_numeric": "aef0d0ebeb3c440a0b33043bd861d4979ab419f94cf8dd6399638238d92d8a66",
           "large_numeric": "a5c1ff3faffec9d3115b7d70941a11b887460f47164105d5e1f4c56401c80eb9"}
SMALL = ("add_i32", "sub_i32", "mul_i32", "clamp_score", "poly_f64", "abs_diff_u64",
         "step_energy", "weighted_mix")
LARGE = tuple(f"bench_fn_{i}" for i in range(200))
PAIRS = ((-317, 7), (0, 0), (325, -8))
ITERS = 5


def prepare(repo, root, env):
    """Run only the reviewed upstream generator from the pinned commit."""
    for name, sha in (("small_numeric.rs", SOURCES["small_numeric"]), ("run_bench.py", GENERATOR)):
        raw = subprocess.check_output(["git", "--no-replace-objects", "show",
                                       f"{peer.PEER}:benches/{name}"], cwd=repo)
        require(digest(raw) == sha, "numeric fixture or generator changed")
        with (root / name).open("xb") as f:
            f.write(raw)
    checked([sys.executable, "-I", "-B", "-c",
             "from pathlib import Path; import runpy; "
             "runpy.run_path('run_bench.py')['generate_large_fixture'](Path('large_numeric.rs'), 200)"],
            root, env=env)
    require(file_hash(root / "large_numeric.rs") == SOURCES["large_numeric"], "stress input changed")


def _bits(x):
    return struct.unpack(">Q", struct.pack(">d", x))[0]


def probes(label, a, b):
    """Independent arithmetic predictions, with floating-point comparisons by bits."""
    if label == "large_numeric":
        for i, name in enumerate(LARGE):
            delta = a + i - b * (1 + i % 7)
            yield name, ("a", "b"), "i64", abs(delta) + (i % 13 if delta > 0 else i % 5)
    else:
        x, v = a / 4, b / 2
        args = (f"{a}i32", f"{b}i32")
        yield SMALL[0], args, "i32", a + b
        yield SMALL[1], args, "i32", a - b
        yield SMALL[2], args, "i32", a * b
        yield SMALL[3], (f"{a}i64", "-8i64", "11i64"), "i64", max(-8, min(a, 11))
        yield SMALL[4], (str(x),), "f64", _bits((x + 1) ** 2)
        yield SMALL[5], (f"{abs(a)}u64", f"{abs(b)}u64"), "u64", abs(abs(a) - abs(b))
        yield SMALL[6], (str(x), str(v)), "f64", _bits(0.5 * x * v * v)
        yield SMALL[7], (f"{a}i64", f"{b}i64", "5i64"), "i64", abs(a * 3 + b * 5 - 35)


def expected(label):
    return "".join(f"{value}\n" for a, b in PAIRS for *_, value in probes(label, a, b)).encode()


def driver(label, tool):
    rust = tool == "rustc"
    many = label == "large_numeric"
    prefix = "port_" if tool == peer.OURS else ""
    if rust:
        lines = ["fn main() {"]
    else:
        lines = ["namespace baport" if tool == peer.PEER_NAME else "",
                 "pub fn main() fails { std.sys.IoError } {", "    provide { std.sys.Host } {",
                 '        let out = ""']
        if many:
            lines.append(f"        for i in 0i64..{len(PAIRS)}i64 {{")
            for index, name in enumerate(("a", "b")):
                expr = "".join(f"if i == {i}i64 {{ {pair[index]}i64 }} else "
                               for i, pair in enumerate(PAIRS[:-1]))
                lines.append(f"            let {name} = {expr}{{ {PAIRS[-1][index]}i64 }}")
    for a, b in (PAIRS if rust or not many else PAIRS[:1]):
        if rust and many:
            lines.append(f"    let (a, b) = ({a}i64, {b}i64);")
        for name, args, kind, _ in probes(label, a, b):
            call = prefix + name + "(" + ", ".join(args) + ")"
            call += ".to_bits()" if kind == "f64" else ""
            if rust:
                lines.append(f'    println!("{{}}", {call});')
            else:
                if kind == "i32":
                    call += ".to_i64()"
                width = "i64" if kind.startswith("i") else "u64"
                indent = "            " if many else "        "
                lines.append(f"{indent}std.text.push_{width}(mut out, {call})")
                lines.append(indent + 'out.push("\\n")')
    if not rust:
        if many:
            lines.append("        }")
        lines.extend(["        std.sys.Stdio.write_out(out)?", "    }"])
    return "\n".join([*lines, "}", ""])


def replay(root, env, label, stage, packages):
    predicted = expected(label)
    reference = root / f"{label}_oracle.rs"
    reference.write_bytes((root / f"{label}.rs").read_bytes() + b"\n" + driver(label, "rustc").encode())
    binary = root / (label + "_oracle")
    checked(["rustc", "--edition=2024", "-C", "overflow-checks=yes", str(reference), "-o", str(binary)], root, env=env)
    observed, err, rc, *_ = spawn([str(binary)], root, env=env)
    require(not rc and not err and observed == predicted, f"independent predictions disagree with Rust for {label}")
    report = dict(oracle_sha256=digest(observed), calls=predicted.count(b"\n"), tools={})
    for tool, package in packages.items():
        item = stage["tools"][tool]
        result = report["tools"][tool] = dict(status="blocked")
        if not peer.complete(item):
            continue
        # A library may explicitly forbid stdio. Add only the capability
        # needed by the observer, in a separate copy. Keep every body intact.
        folder = root / f"observe-{label}-{tool}"
        for name, sha in item["sha256"].items():
            data = (package / name).read_bytes()
            require(digest(data) == sha, "translated package changed")
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            if name == "package.blood":
                data = data.replace(b"caps: []", b"caps: [.Stdio]")
                result["observer_manifest_sha256"] = digest(data)
            (folder / name).write_bytes(data)
        external = tool == peer.PEER_NAME
        adapter = (folder / "src" if external else folder) / "numeric_driver.blood"
        with adapter.open("x") as f:
            f.write(driver(label, tool))
        exe = root / (label + "-" + tool + "-native")
        cmd = ["blood", "build", "baport.main" if external else "main", "--release", "-o", str(exe)]
        _, _, build = peer.timed(cmd, folder, {**env, "BLOOD_DB": str(root / f"observe-db-{label}-{tool}")})
        result.update(driver_sha256=file_hash(adapter), build=build)
        if build["exit"]:
            result.update(status="build-failed")
        else:
            out, err, rc, *_ = spawn([str(exe)], root, env=env)
            ok = not rc and not err and out == observed
            result.update(status="sampled" if ok else "mismatch", exit=rc, sha256=digest(out),
                          stderr_sha256=digest(err), artifact_sha256=file_hash(exe))
        require(all(file_hash(package / f) == h and (f == "package.blood" or file_hash(folder / f) == h)
                    for f, h in item["sha256"].items()), "translated source changed")
    return report


def summary(rows, first, second):
    ratios = [r[first] / r[second] for r in rows]
    return {first: median(r[first] for r in rows), second: median(r[second] for r in rows),
            "ratio": median(ratios), "interval": interval(ratios)}


def in_process(path, root, env, runs):
    """Exclude process launch, input file I/O and package writes on both sides."""
    raw = path.read_bytes()
    expected_count = len(LARGE if path.stem == "large_numeric" else SMALL)
    rows = []
    for i in range(runs + 1):
        row = {}
        for tool in ((peer.OURS, peer.PEER_NAME) if i % 2 else (peer.PEER_NAME, peer.OURS)):
            if tool == peer.PEER_NAME:
                output = checked(["./rust2blood", "bench", path.name, "--iters", str(ITERS)], root, env=env)
                details = dict(token.split("=", 1) for token in output.split() if "=" in token)
                require(int(details["iters"]) == ITERS and int(details["bytes"]) == len(raw)
                        and int(details["translated_fns"]) == expected_count, "incomplete peer bench")
                row["peer_ns"] = round(float(details["elapsed_ms"]) * 1e6 / ITERS)
            else:
                start = perf_counter_ns()
                for _ in range(ITERS):
                    _, report, _ = lower_snippet(path.name, raw)
                row["ours_ns"] = round((perf_counter_ns() - start) / ITERS)
                require(report["emitted"] == expected_count and not report["partial"], "incomplete lowering")
        rows.append(row)
    return dict(pairs=rows[1:], warmup=rows[0], iterations=ITERS,
                summary=summary(rows[1:], "ours_ns", "peer_ns"))


def edits(raw, runs):
    def documents(source):
        yield source
        for i in range(1, runs + 1):
            pos = (i * 37) % len(LARGE)
            before, after = f"let x = a + {pos};", f"let x = a + {pos + 1000 + i};"
            require(source.count(before) == 1, "expected one edit point")
            source = source.replace(before, after)
            yield source

    return measure_edits(documents(raw), len(LARGE))


def measure_edits(documents, count):
    """Interleave worker handlers on unique full documents. Never use the exact result cache."""
    cache, rows = ModuleEdits(), []
    for i, new in enumerate(documents):
        frame = wire(dict(id=i, source=new, language="rust"))
        row = dict(source_sha256=digest(new.encode()))
        replies = []
        for reuse in ((True, False) if i % 2 else (False, True)):
            cpu, start = process_time_ns(), perf_counter_ns()
            reply = _reply(frame, OrderedDict(), cache if reuse else None)
            row["reuse_ns" if reuse else "full_ns"] = perf_counter_ns() - start
            row["reuse_cpu_ns" if reuse else "full_cpu_ns"] = process_time_ns() - cpu
            replies.append(reply)
        require(replies[0] == replies[1], "incremental reply differs from full lowering")
        result = parse(replies[0])
        require(result["ok"] and result["result"]["emitted"] == count
                and not result["result"]["partial"]
                and result["result"]["files"][0]["sha256"] == row["source_sha256"], "missing edit")
        row["generated_sha256"] = digest(result["result"]["code"]["port.blood"].encode())
        rows.append(row)
    require(len({row["generated_sha256"] for row in rows}) == len(rows), "an edit did not change the output")
    return dict(pairs=rows[1:], initial=rows[0], summary=summary(rows[1:], "full_ns", "reuse_ns"),
                cpu=summary(rows[1:], "full_cpu_ns", "reuse_cpu_ns"))


def measure(repo, root, env, runs):
    prepare(repo, root, env)
    report = {}
    for label, names in (("small_numeric", SMALL), ("large_numeric", LARGE)):
        path = root / (label + ".rs")
        stage, packages = peer.drafts(root, env, (peer.PEER_NAME, peer.OURS), runs,
                                      label=label, names=names, sha=SOURCES[label])
        report[label] = dict(source_sha256=file_hash(path), translation=stage,
                             replay=replay(root, env, label, stage, packages),
                             in_process=in_process(path, root, env, runs))
    report["edits"] = edits((root / "large_numeric.rs").read_text(), runs)
    return report
