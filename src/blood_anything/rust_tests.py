"""Collect arguments from a trusted, standalone Rust test suite for ordinary replay."""
from __future__ import annotations

import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .core import Problem, digest, file_hash, key, parse, require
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


def _trace(data, marker, exports):
    require(data.endswith(b"\n") and data.count(b"\n") <= 10000,
            "expected 1 to 10000 observed calls from Rust tests")
    captured = {name: {} for name in exports}
    for line in data.splitlines():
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
    missing = [name for name, seen in captured.items() if not seen]
    require(not missing, "Rust tests never called " + ", ".join(missing[:5]) + ". Select tested functions with -f.")
    return [dict(function=name, inputs=list(seen.values())) for name, seen in captured.items()]


def capture(source: Path, record, exports):
    """Check the unmodified suite first, then make two identical, ordered observations."""
    require(source.is_file() and not source.is_symlink(), "expected a local Rust file")
    raw = source.read_bytes()
    require(digest(raw) == record["sha256"], "Rust source changed before capture")
    require(crate_sources(source.parent, source, [record]) is None,
            "--rust-tests supports a standalone Rust file without Cargo dependencies")
    _local_rust(source, raw)
    marker = "BA" + record["sha256"][:20]
    observed = instrument(raw.decode("utf-8-sig"), exports, marker).encode()
    env = {k: v for k, v in os.environ.items() if not k.startswith("RUST_TEST_")}
    with TemporaryDirectory(prefix="ba-rust-tests-") as tmp:
        root = Path(tmp).resolve()
        compiler = _rust_compiler(root)

        def build(contents):
            (root / "input.rs").write_bytes(contents)
            checked(["rustc", "--edition=2021", "--test", "-C", "overflow-checks=yes", "-C", "codegen-units=1",
                     "input.rs", "-o", "suite"], root, env=env)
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
    batches = _trace(trace, marker.encode(), exports)
    metadata = dict(**suite, calls=trace.count(b"\n"), trace_sha256=digest(trace),
                    source_sha256=record["sha256"], rustc=compiler[-1].splitlines()[0])
    return batches, metadata
