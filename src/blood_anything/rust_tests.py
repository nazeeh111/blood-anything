"""Collect arguments from a trusted, standalone Rust test suite for ordinary replay."""
from __future__ import annotations

import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .core import Problem, digest, file_hash, key, load, parse, require
from .process import checked, spawn
from .runtime.call import arguments
from .rust_probes import instrument
from .translate_oracle import _local_rust, _rust_compiler, crate_sources

_SUMMARY = re.compile(rb"^test result: ok\. (\d+) passed; 0 failed; (\d+) ignored; "
                      rb"0 measured; 0 filtered out;", re.MULTILINE)


def _suite(binary, env):
    # Exit zero also occurs when every test is ignored. Check the actual inventory.
    with TemporaryDirectory(prefix="ba-test-run-") as cwd:
        out, err, code, *_ = spawn([str(binary), "--test-threads=1", "--color=never", "--format=pretty"],
                                   Path(cwd), env=env, timeout=120, limit=4 * 1024 * 1024)
    require(not code, f"Rust tests exited {code}.\n" + out[-1800:].decode(errors="replace"))
    counts = _SUMMARY.findall(out)
    require(len(counts) == 1 and int(counts[0][0]) > 0, "expected passing, non-ignored Rust tests")
    passed, ignored = map(int, counts[0])
    tests = [line for line in out.splitlines() if line.startswith(b"test ")]
    require(len(tests) == passed + ignored + 1 and sum(t.endswith(b" ... ok") for t in tests) == passed
            and tests[-1].startswith(b"test result: ok."), "unexpected Rust test inventory")
    return dict(passed=passed, ignored=ignored, tests_sha256=digest(b"\n".join(tests[:-1]))), err


def _trace(data, marker, exports, *, boundary=None):
    require(data.endswith(b"\n") and data.count(b"\n") <= (20000 if boundary is not None else 10000),
            "expected 1 to 10000 observed calls from Rust tests")
    captured = {name: {} for name in exports}
    stack = []
    for line in data.splitlines():
        if boundary is not None and line.startswith(marker + b"-"):
            require(stack and stack.pop() == line[len(marker) + 1:], "unbalanced Rust test call trace")
            continue
        tag, _, row = line.partition(b" ")
        name = tag.removeprefix(marker).decode("ascii", errors="replace")
        require(tag.startswith(marker) and name in exports, "unexpected Rust test trace output")
        params = exports[name]["params"]
        values = parse(row, "Rust test input")
        require(isinstance(values, list) and len(values) == len(params), "wrong Rust test argument count")
        try:
            for i, kind in enumerate(params):
                if kind == "utf8":
                    raw = arguments(["bytes"], [values[i]])[0]
                    values[i] = raw.decode("utf-8")
            arguments(params, values)
        except (TypeError, ValueError, OverflowError) as exc:
            raise Problem(f"Rust test input for {name} cannot cross the selected bridge losslessly") from exc
        captured[name][key(values)] = values
        if boundary is not None:
            if not stack:
                boundary.append((name, key(values)))
            stack.append(name.encode())
    require(not stack, "incomplete Rust test call trace")
    missing = [name for name, seen in captured.items() if not seen]
    require(not missing, "Rust tests never called " + ", ".join(missing[:5]) + ". Select tested functions with -f.")
    return [dict(function=name, inputs=list(seen.values())) for name, seen in captured.items()]


def capture(source: Path, record, exports, *, native=False):
    """Check the unmodified suite first, then make two identical, ordered observations."""
    require(source.is_file() and not source.is_symlink(), "expected a local Rust file")
    raw = source.read_bytes()
    require(digest(raw) == record["sha256"], "Rust source changed before capture")
    require(crate_sources(source.parent, source, [record]) is None,
            "--rust-tests supports a standalone Rust file without Cargo dependencies")
    _local_rust(source, raw)
    marker = "BA" + record["sha256"][:20]
    direct = native and all(spec["result"] in {"i32", "i64", "u32", "u64", "bool"} for spec in exports.values())
    observed = instrument(raw.decode("utf-8-sig"), exports, marker, mode="nested" if direct else "capture").encode()
    env = {k: v for k, v in os.environ.items() if not k.startswith("RUST_TEST_")}
    with TemporaryDirectory(prefix="ba-rust-tests-") as tmp:
        root = Path(tmp).resolve()
        compiler = _rust_compiler(root)

        def build(contents):
            (root / "input.rs").write_bytes(contents)
            # The untouched baseline must respect every user lint. Only the
            # generated copies can introduce unused imports or bindings.
            lints = [] if contents == raw else ["--cap-lints", "warn"]
            checked(["rustc", "--edition=2021", "--test", "-C", "overflow-checks=yes", "-C", "codegen-units=1",
                     *lints, "input.rs", "-o", "suite"], root, env=env)
            return root / "suite"

        suite, err = _suite(build(raw), env)
        require(not err, "standalone Rust tests wrote to stderr outside test capture")
        binary = build(observed)
        identity = file_hash(binary)
        measured, trace = _suite(binary, env)
        require(suite == measured and _suite(binary, env) == (suite, trace),
                "Rust test inventory or call order changed during capture")
        require(file_hash(binary) == identity and _rust_compiler(root) == compiler,
                "Rust test binary or compiler changed during capture")
    require(not source.is_symlink() and file_hash(source) == record["sha256"], "Rust source changed during tests")
    boundary = [] if direct else None
    batches = _trace(trace, marker.encode(), exports, boundary=boundary)
    calls = trace.count(b"\n") // (2 if direct else 1)
    metadata = dict(**suite, calls=calls, trace_sha256=digest(trace),
                    source_sha256=record["sha256"], rustc=compiler[-1].splitlines()[0])
    if direct:
        metadata["boundary"] = dict(calls=len(boundary), sha256=key(boundary))
    else:
        metadata["inputs_only"] = ("Native suite needs integer or boolean results for all selected exports"
                                  if native else "No native target requested")
    return batches, metadata


def suite_receipt(session, evidence):
    """Reconstruct the native test claim from the sealed capture and checked build."""
    policy = session.plan.get("rust_suite")
    require(isinstance(policy, dict) and "native" in evidence["targets"]
            and session.protocol == "json" and session.port.get("calls") == "inputs"
            and session.original[1:3] == ["caller/call.py", "original"] and len(session.original) == 4
            and "caller/spec.json" in session.sources, "expected a generated Rust suite plan")
    build = evidence["build"]
    boundary = policy["boundary"]
    require(type(boundary["calls"]) is int and 0 < boundary["calls"] <= policy["calls"] <= 10000
            and type(policy["passed"]) is int and policy["passed"] > 0, "invalid Rust test counts")
    return dict(passed=policy["passed"], ignored=policy["ignored"], calls=boundary["calls"],
                inputs_sha256=boundary["sha256"], tests_sha256=policy["tests_sha256"],
                bridge_sha256=build["artifacts"]["bridge.rs"], native_sha256=build["native"]["sha256"])


def _known(observations):
    # Intern duplicate answers once so the receipt need only store indexes.
    rows = {}
    for item in observations:
        batch = item["input"]
        for args, result in zip(batch["inputs"], item["expected"]["stdout"], strict=True):
            label = (batch["function"], key(args))
            value = key(result)
            require(rows.setdefault(label, (len(rows), value))[1] == value, "Rust output changed between batches")
    return rows


def _check_returns(trace, marker, exports, lookup, boundary):
    """Check every returned value, even when a passing test ignored the answer."""
    order, seen = [], []
    require(trace.endswith(b"\n") and trace.count(b"\n") == boundary["calls"],
            "wrong number of native Rust bridge calls")
    for line in trace.splitlines():
        call, _, value = line.rpartition(b" ")
        name = call.partition(b" ")[0].removeprefix(marker).decode("ascii", errors="replace")
        require(name in exports, "unexpected Rust bridge call")
        batch, = _trace(call + b"\n", marker, {name: exports[name]})
        args, = batch["inputs"]
        label = (name, key(args))
        actual = key(parse(value, "native Rust return"))
        require(label in lookup and lookup[label][1] == actual,
                f"Rust bridge returned an unexpected value on call {len(seen) + 1} to {name}")
        order.append(lookup[label][0])
        seen.append((*label, actual))
    require(key([item[:2] for item in seen]) == boundary["sha256"],
            "Rust test call order or inputs changed after substitution")
    return order, key(seen)


def audit_native(session, evidence):
    """Resolve the recorded call order against the independently replayed Rust answers."""
    receipt = suite_receipt(session, evidence)
    live = evidence.get("rust_suite")
    require(isinstance(live, dict), "missing native Rust suite receipt")
    order = live.get("order")
    rows = [(*label, result) for label, (_, result) in _known(evidence["observations"]).items()]
    require(isinstance(order, list) and len(order) == receipt["calls"]
            and all(type(i) is int and 0 <= i < len(rows) for i in order)
            and key([rows[i][:2] for i in order]) == receipt["inputs_sha256"],
            "native test inputs differ from the Rust trace")
    observed = key([rows[i] for i in order])
    require(key(live) == key(dict(receipt, order=order, runs=[observed, observed])),
            "missing or inconsistent native Rust test evidence")


def summary(tests, count, live):
    result = dict(passed=tests["passed"], ignored=tests["ignored"], calls=tests["calls"], distinct=count,
                  mode="native" if live else "inputs")
    if live:
        result.update(native_calls=live["calls"], runs=len(live["runs"]))
    else:
        result["reason"] = tests.get("inputs_only", "Earlier recording without native test substitution")
    return result


def run_native(session, evidence, out):
    """Recompile the original tests with only the selected bodies replaced by native calls."""
    from .build import EXT

    receipt = suite_receipt(session, evidence)
    policy = session.plan["rust_suite"]
    source = session.root / session.original[3]
    spec = load(session.root / "caller/spec.json")
    require(spec["language"] == "rust" and source.suffix == ".rs" and not source.is_symlink()
            and not any(p.startswith(".env") for p in source.resolve().parts),
            "expected a standalone Rust test source")
    raw = source.read_bytes()
    require(digest(raw) == spec["source_sha256"] == policy["source_sha256"], "Rust test source changed")
    _local_rust(source, raw)
    marker = "BA" + policy["source_sha256"][:20]
    exports = spec["functions"]
    routed = instrument(raw.decode("utf-8-sig"), exports, marker, mode="native")
    library = f"libport.{EXT}"
    require(evidence["build"]["native"]["file"] == library, "unexpected native library")
    with TemporaryDirectory(prefix="ba-native-suite-") as tmp:
        root = Path(tmp).resolve()
        files = {"bridge.rs": receipt["bridge_sha256"], library: receipt["native_sha256"]}
        for name, sha in files.items():
            contents = (out / name).read_bytes()
            require(digest(contents) == sha, "Rust bridge changed before substitution")
            (root / name).write_bytes(contents)
        (root / "input.rs").write_text(routed, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("RUST_TEST_", "DYLD_", "LD_"))}
        # Bind only the measured library. Do not look up a system libport.
        env["DYLD_LIBRARY_PATH" if EXT == "dylib" else "LD_LIBRARY_PATH"] = str(root)
        compiler = _rust_compiler(root)
        require(compiler[-1].splitlines()[0] == policy["rustc"], "Rust test compiler changed. Capture again.")
        checked(["rustc", "--edition=2021", "--test", "-C", "overflow-checks=yes", "-C", "codegen-units=1",
                 "--cap-lints", "warn", "input.rs", "-L", "native=.", "-o", "suite"], root, env=env)
        binary = root / "suite"
        files["suite"] = file_hash(binary)
        receipt["runs"] = []
        lookup = _known(evidence["observations"])
        for _ in range(2):
            suite, trace = _suite(binary, env)
            require(all(policy[k] == v for k, v in suite.items()), "native Rust test inventory changed")
            order, observed = _check_returns(trace, marker.encode(), exports, lookup, policy["boundary"])
            require(receipt.setdefault("order", order) == order, "native Rust test calls changed")
            receipt["runs"].append(observed)
            require(all(file_hash(root / k) == sha for k, sha in files.items()), "native suite files changed")
    return receipt
