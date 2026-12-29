#!/usr/bin/env python3
"""Exercise the public CLI against fresh projects and the real compiler."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_cargo_oracle import WORKSPACE
from test_rust_wire import SOURCE as RUST
from test_rust_generics import EXAMPLE, FUNCTIONS
from test_translate_bash import PROGRAM as BASH


def check(value, detail):
    if not value:
        raise SystemExit(f"Migration check failed: {detail}")


def cli(root, *args, code=0):
    env = dict(os.environ, BLOOD_DB=str(root / ".db"))
    result = subprocess.run([ROOT / "bin/blood-anything", *args, "--agent"], cwd=root, env=env,
                            capture_output=True, timeout=1500)
    check(result.returncode == code, f"{args} {result.stderr[:400]} {result.stdout[:800]}")
    reply = json.loads(result.stdout)
    check(reply["exit"] == code, args)
    return reply


def detached(root, name, target):
    report = cli(root, "export", "draft", name, "--target", target)
    check(report["status"] == "exported", report)
    audit = cli(root, "audit", "--export", name, "--sha256", report["manifest_sha256"])
    check(audit["status"] == "intact", audit)
    return root / name


def arithmetic(root):
    src = root / "fees.py"
    src.write_text("def fee(n): return n * 3 + 7\n")
    cli(root, "translate", src, "draft")
    proof = cli(root, "prove", "draft", "--min", "-500", "--max", "500")
    check(proof["status"] == "proved", proof)
    report = cli(root, "verify", "draft", "--target", "both", "--min", "-500", "--max", "500",
                 "--fresh", "4", "--seed", "8")
    check(report["verified_samples"] == 36 and report["targets"] == ["native", "wasm"], report)
    for target in ("native", "wasm"):
        out = detached(root, target, target)
        if target == "native":
            command = [sys.executable, "-B", "-c", "import native; print(native.exports['port_fee'](-4))"]
        else:
            command = ["node", "--input-type=module", "-e",
                       "import port from './bridge.mjs'; console.log(port.port_fee(-4))"]
        answer = subprocess.check_output(command, cwd=out, timeout=30,
                                         env=dict(os.environ, BA_TARGET=target))
        check(answer.strip() == b"-5", answer)
    mutant = cli(root, "mutate", "draft", "--limit", "1")
    check(mutant["detected"] == 1 and not mutant["inconclusive"], mutant)
    path = root / "draft/port/port.blood"
    initial = path.read_bytes()
    wrong = initial.replace(b"7i32", b"8i32")
    check(initial != wrong, "missing literal in fee")
    path.write_bytes(wrong)
    failure = cli(root, "prove", "draft", code=1)
    check(failure["status"] == "counterexample", failure)
    check(cli(root, "verify", "draft", code=1)["status"] == "mismatch", "regression")
    path.write_bytes(initial)
    check(cli(root, "verify", "draft")["status"] == "sampled", "repaired program")
    src.write_text("def fee(n): return n * 3 + 9\n")
    report = cli(root, "sync", "draft", "--out", "fresh")
    check(report["status"] == "written" and path.read_bytes() == initial, report)
    check(cli(root, "prove", "fresh")["status"] == "proved", "updated fee")


def module(root):
    (root / "meter.rs").write_text(RUST)
    cli(root, "translate", "meter.rs", "draft", "--strict")
    report = cli(root, "verify", "draft", "--count", "12", "--target", "both")
    check(report["exports"] == 5 and report["kind"] == "module" and report["verified_samples"] > 24, report)
    for state in (cli(root, "status", "draft"), cli(root, "audit", "--plan", "draft/blood-anything.json")):
        check(state["verified_samples"] == report["verified_samples"], state)
    for target in ("native", "wasm"):
        out = detached(root, target, target)
        command = ([str(out / "app")] if target == "native" else
                   ["node", "--disable-warning=ExperimentalWarning", "wasi.mjs"])
        result = subprocess.check_output(command, cwd=out, input=b"1 10 4 -7\n", timeout=30)
        check(result == b"Meter__record () self Meter units= i64 3 visits= u64 5\n", result)


def generics(root):
    (root / "generic.rs").write_text(EXAMPLE)
    flags = [v for name in FUNCTIONS for v in ("-f", name)]
    report = cli(root, "translate", "generic.rs", "draft", *flags, "--strict", "--verify",
                 "--min", "-255", "--max", "255", "--target", "both")
    check((report["emitted"], report["exports"], report["verified_samples"]) == (4, 4, 128), report)


def workspace(root):
    for name, text in WORKSPACE.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
    report = cli(root, "translate", "Cargo.toml", "draft", "-f", "total", "--strict", "--verify",
                 "--target", "both")
    check((report["emitted"], report["exports"], report["verified_samples"]) == (3, 1, 32), report)
    path = root / "unit/Cargo.toml"
    path.write_text(path.read_text() + "\n# changed\n")
    check(cli(root, "status", "draft")["status"] == "stale", "manifest drift")


def shell(root):
    (root / "maths.sh").write_text(BASH)
    report = cli(root, "translate", "maths.sh", "draft", "--verify", "--strict", "--target", "both")
    check(report["exports"] == 5 and report["verified_samples"] == 160, report)


if __name__ == "__main__":
    for test in (arithmetic, module, generics, workspace, shell):
        if len(sys.argv) == 1 or test.__name__ in sys.argv[1:]:
            with TemporaryDirectory(prefix="ba-check-") as directory:
                test(Path(directory).resolve())
                print(f"Passed {test.__name__} on native and WebAssembly", flush=True)
