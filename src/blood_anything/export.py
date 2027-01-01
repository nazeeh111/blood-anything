"""Copy a sampled artifact without rebuilding it or shipping private evidence."""
from __future__ import annotations

from pathlib import Path
import re
from shlex import join
import shutil
from tempfile import TemporaryDirectory

from .build import read_abi
from .core import STATE, file_hash, key, load, open_seal, require, save, seal
from .session import Session
from .status import _path, inspect_status
from .sync import _baseline, generation_key

_MANIFEST = "manifest.json"


def _directory(path):
    return _path(Path.cwd(), Path(path))


def _layout(kind, target, host):
    """An allowlist, never the contents of the compiler output directory."""
    require(kind in ("app", "module", "library") and target in ("native", "wasm"),
            "expected a native or wasm translation")
    library = kind == "library"
    if target == "native":
        require(re.fullmatch(r"(darwin|linux)-[A-Za-z0-9_]+", host), "unsupported native platform")
        if library:
            lib = "libport.dylib" if host.startswith("darwin-") else "libport.so"
            return lib, {"native.py", "port.h", "checked.h", "abi.json"}
        return "app", set()
    require(host == ("wasm32-unknown-unknown" if library else "wasm32-wasip1"), "wrong Wasm platform")
    if library:
        return "port.wasm", {"bridge.mjs", "web.mjs", "abi.json"}
    return "app.wasm", {"wasi.mjs"}


def _snapshot(draft, target):
    """Revalidate every caller, including recordings and regression fixtures."""
    report = load(_path(draft, "translation.json"))
    require(report.get("status") == "sampled" and not report.get("partial"),
            "export requires a complete, sampled translation")
    _baseline(report)
    if "generator" in report:
        base = _path(draft, report["source_root"])
        require(generation_key(report, base)["baseline"] == report["generator"]["baseline"],
                "translation inputs changed")
    directory = _path(draft, report["directory"], inside=True)
    require(directory.parent == draft / STATE / "builds", "unexpected build directory")
    for folder in (directory, _path(draft, "port")):
        require(not any(p.is_symlink() for p in folder.rglob("*")), "symlink in package or build")
    abi = load(directory / "abi.json")
    for name in abi["artifacts"]:
        _path(directory, name, inside=True)
    require(abi["sources"] == report["verified_sources"] and abi["compiler"] == report["compiler"],
            "different translation build")
    kind = report.get("kind", "library")
    hashes = []
    for rec in report["files"]:
        if "plan" not in rec:
            continue
        session = Session.from_path(_path(draft, rec["plan"], inside=True), read_only=True)
        require(session.root == draft and session.port["dir"] == "port"
                and session.port["kind"] == ("library" if kind == "library" else "app"),
                "wrong caller for translation")
        for name in [*session.sources, session.plan.get("regressions", "regressions")]:
            _path(draft, name, inside=True)
        if session.port["kind"] == "library":
            for command in [session.original, *session.port["adapters"].values()]:
                _path(draft, command[1], inside=True)
        evidence = open_seal(_path(draft, session.latest, inside=True))
        require(evidence.get("status") == "sampled" and evidence["directory"] == report["directory"]
                and evidence["build"] == abi and evidence["targets"] == report["targets"],
                "callers have different or incomplete builds")
        hashes.append(key(evidence))
    # This compares the live port and originals and calls Session.audit for every plan.
    status = inspect_status(draft, Path("."))
    require(hashes and status["status"] == "sampled" and not status["partial"]
            and target in status["targets"] and status["targets"] == report["targets"]
            and status["verified_samples"] == report["verified_samples"] > 0,
            "no current, complete verification for this target")
    host = (f"{abi['os']}-{abi['machine']}" if target == "native" else
            "wasm32-unknown-unknown" if kind == "library" else "wasm32-wasip1")
    binary, extras = _layout(kind, target, host)
    require(abi[target]["file"] == binary and abi[target]["sha256"] == abi["artifacts"][binary],
            "wrong target artifact")
    if binary == "app":
        require((directory / binary).stat().st_mode & 0o111, "verified app lost execute permission")
    library = None
    if kind == "library":
        exports = read_abi((directory / "port.h").read_text())
        symbols = {f.get("wire_symbol", f["symbol"]) for r in report["files"]
                   for f in r["functions"] if f.get("exported")}
        require(exports == abi["exports"] and symbols == exports.keys(), "unverified library exports")
        # Bindings need only the selected artifact and its public signatures.
        library = {"exports": exports, target: {"file": binary, "sha256": abi[target]["sha256"]}}
    version = re.match(r"blood \d+\.\d+\.\d+", abi["compiler"]["version"])
    require(version, "missing Blood compiler version")
    if kind == "library" and target == "native":
        extras.add("bridge.rs")
    artifacts = {n: abi["artifacts"][n] for n in {binary, *extras} - {"abi.json"}}
    manifest = dict(version=1, kind=kind, target=target, platform=host, artifacts=artifacts,
                    compiler=version[0], compiler_sha256=abi["compiler"]["sha256"],
                    verification="sampled", verified_samples=status["verified_samples"],
                    evidence_sha256=key(hashes), blood_sha256=key(abi["sources"]))
    return directory, manifest, library


def audit_export(out, *, sha256=None):
    """Check a detached copy against its manifest, without executing it."""
    out = _directory(out)
    path = _path(out, _MANIFEST)
    require(path.is_file(), "missing export manifest")
    fingerprint = file_hash(path)
    require(sha256 is None or sha256 == fingerprint, "unexpected manifest SHA-256")
    data = open_seal(path)
    require(set(data) == {"version", "verification", "kind", "target", "platform", "artifacts",
                          "compiler", "compiler_sha256", "evidence_sha256", "blood_sha256",
                          "verified_samples"} and data["version"] == 1
            and data["verification"] == "sampled" and re.fullmatch(r"blood \d+\.\d+\.\d+", data["compiler"])
            and all(re.fullmatch("[a-f0-9]{64}", data[k]) for k in data if k.endswith("_sha256"))
            and type(data["verified_samples"]) is int and data["verified_samples"] > 0,
            "invalid export scope")
    binary, extras = _layout(data["kind"], data["target"], data["platform"])
    expected = {binary, *extras}
    # Older native bundles predate inclusion of the measured Rust binding.
    if data["kind"] == "library" and data["target"] == "native" and "bridge.rs" in data["artifacts"]:
        expected.add("bridge.rs")
    require(set(data["artifacts"]) == expected and {p.name for p in out.iterdir()} == expected | {_MANIFEST},
            "incomplete export or unexpected files")
    for name, sha in data["artifacts"].items():
        artifact = _path(out, name, inside=True)
        require(artifact.is_file() and file_hash(artifact) == sha, f"changed artifact {name}")
        if name == "app":
            require(artifact.stat().st_mode & 0o111, "native app lost execute permission")
    require(fingerprint == file_hash(path), "manifest changed during audit")
    return dict(data, status="intact", directory=str(out), manifest_sha256=fingerprint)


def export(draft, out, *, target="native"):
    """Copy only the audited target into a fresh directory. Never run user code."""
    draft, out = _directory(draft), _directory(out)
    require(not out.exists() and not out.is_relative_to(draft), "choose a fresh output outside the draft")
    original = _snapshot(draft, target)
    directory, manifest, library = original
    parent = next(p for p in out.parents if p.is_dir())
    with TemporaryDirectory(prefix=".ba-export-", dir=parent) as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir(mode=0o700)
        for name in manifest["artifacts"]:
            source = _path(directory, name, inside=True)
            require(source.is_file(), f"missing artifact {name}")
            shutil.copyfile(source, stage / name)
            (stage / name).chmod(0o700 if name == "app" else 0o600)
        if library:
            save(stage / "abi.json", library, new=True)
            manifest = dict(manifest, artifacts={**manifest["artifacts"], "abi.json": file_hash(stage / "abi.json")})
        seal(stage / _MANIFEST, manifest, new=True)
        before = audit_export(stage)
        require(_snapshot(draft, target) == original, "draft changed during export")
        require(_directory(out) == out, "output changed during export")
        out.mkdir(mode=0o700, parents=True)
        stage.rename(out)
    result = audit_export(out, sha256=before["manifest_sha256"])
    return dict(result, status="exported")


def describe_export(report):
    folder = Path(report["directory"])
    label = "Exported" if report["status"] == "exported" else "Export integrity checked"
    lines = [f"{label} · {report['platform']} · {folder}",
             f"Original verification covered {report['verified_samples']} samples. No code was rerun."]
    if report["kind"] == "library":
        files = "bridge.rs, checked.h or native.py (python3 -B)" if report["target"] == "native" else "bridge.mjs"
        lines.append(f"Use the library through {files}.")
    else:
        command = ([str(folder / "app")] if report["target"] == "native" else
                   ["node", "--disable-warning=ExperimentalWarning", str(folder / "wasi.mjs")])
        lines.append("Run  " + join(command))
    lines.append("Manifest SHA-256  " + report["manifest_sha256"])
    return "\n".join(lines)
