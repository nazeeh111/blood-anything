"""Check a candidate Blood compiler against a private, disposable translation."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from .core import ROOT, Problem, blood_sources, digest, file_hash, key, parse, require, wire, within
from .process import checked
from .session import Session


_SOURCE = b"""def price(n: int) -> int:
    return (3 * n + 7) // 5

def position(s: str, token: str) -> int:
    return s.find(token)
"""
# Literal answers are independent of both the translator and the running Python.
_PROBES = (
    ("price", [[-10], [-4], [-3], [0], [2], [42]], [-5, -1, -1, 1, 2, 26]),
    ("position", [["a😀cd", "c"], ["e\u0301té", "té"], ["a\0β", "\0"],
                  ["😀😀A", "A"], ["g", "x"], ["", ""]], [2, 2, 1, 2, -1, 0]),
)


def _environment(work):
    # Keep the user's C/linker selection. The compiler, store and runtime
    # inputs are local to this process, independent of installed Blood pins.
    env = {k: os.environ[k] for k in ("PATH", "SDKROOT", "DEVELOPER_DIR", "CC", "CXX",
                                     "BLOOD_CC", "BA_WASM_CC", "BLOOD_WASM_LD")
           if k in os.environ}
    env.update(BLOOD_DB=str(work / "store"), BLOOD_TOOLCHAIN="local",
               HOME=str(work), TMPDIR=str(work), XDG_CACHE_HOME=str(work / "cache"),
               PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def _audit(draft, report, compiler, targets):
    # Session.audit verifies the actual inputs, artifacts, every result digest,
    # exact per-batch call counts, zero traps and per-target bridge receipts.
    session = Session.from_path(draft / "blood-anything.json", read_only=True)
    evidence = session.audit()
    abi = evidence["build"]
    rows = evidence["observations"]
    require(session.port["kind"] == "library" and session.port.get("calls") == "inputs"
            and report["status"] == "sampled" and not report["partial"]
            and report["verified_exports"] == len(_PROBES) == len(rows)
            and report["targets"] == evidence["targets"] == targets, "incomplete compiler replay")
    require(report["compiler"] == abi["compiler"] == compiler, "compiler identity changed")
    sources = blood_sources(draft / "port")
    require(sources == report["sources"] == report["verified_sources"] == abi["sources"]
            and {"package.blood", "port.blood"} <= sources.keys(), "translated package changed")
    checks, outputs = 0, []
    for row, (name, inputs, answers) in zip(rows, _PROBES, strict=True):
        expected = dict(exit=0, stdout=answers, stderr="", files={})
        require(row["source"] == "recorded" and len(inputs) == len(answers) > 0
                and key(row["input"]) == key(dict(function=name, inputs=inputs))
                and key(row["expected"]) == key(expected), f"unexpected {name} observations")
        outputs.append(row["expected"])
        checks += len(inputs)
    require(report["verified_samples"] == checks > 0, "wrong compiler sample count")
    out = within(draft, evidence["directory"])
    artifacts = {}
    for target in targets:
        item = abi[target]
        binary = within(out, item["file"])
        require(binary.is_file() and not binary.is_symlink() and binary.stat().st_size > 0
                and abi["artifacts"].get(item["file"]) == item["sha256"] == file_hash(binary),
                f"invalid {target} compiler artifact")
        artifacts[target] = item["sha256"]
    return dict(status="sampled", targets=targets, checks=checks, source_sha256=digest(_SOURCE),
                output_sha256=key(outputs), blood_sha256=key(sources), artifacts=artifacts)


def check_release(executable: Path, version: str, *, wasm: bool = False) -> dict:
    """Verify an already authenticated local release, with checks counted per target."""
    require(isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version),
            "expected an exact Blood release version")
    exe = Path(executable).resolve(strict=True)
    require(exe.is_file() and os.access(exe, os.X_OK), "expected an executable Blood compiler")
    sha = file_hash(exe)
    targets = ["native", "wasm"] if wasm else ["native"]
    with TemporaryDirectory(prefix="ba-release-check-") as tmp:
        work = Path(tmp).resolve()
        env = _environment(work)
        banner = checked([str(exe), "--version"], work, timeout=15, env=env)
        require(re.fullmatch(r"blood " + re.escape(version) + r"(?: \([^\r\n]*\))?", banner),
                f"expected Blood {version}")
        (work / "probe.py").write_bytes(_SOURCE)
        cases = b"".join(wire(dict(function=name, inputs=inputs)) + b"\n" for name, inputs, _ in _PROBES)
        (work / "cases.jsonl").write_bytes(cases)
        # -I shields the launcher from user site packages and PYTHONPATH.
        entry = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                 "from blood_anything.cli import main; raise SystemExit(main())")
        command = [sys.executable, "-I", "-B", "-c", entry, str(ROOT.parent),
                   "translate", "probe.py", "draft", "--strict", "--verify", "--json",
                   "--compiler", str(exe), "--target", "both" if wasm else "native",
                   "--cases", "cases.jsonl"]
        report = parse(checked(command, work, timeout=2400, env=env), "compiler replay")
        require((work / "probe.py").read_bytes() == _SOURCE and file_hash(exe) == sha,
                "source or compiler changed during the release check")
        try:
            result = _audit(work / "draft", report, dict(version=banner, sha256=sha), targets)
        except (KeyError, TypeError, IndexError) as exc:
            raise Problem("incomplete compiler evidence") from exc
    return dict(result, version=version, sha256=sha)
