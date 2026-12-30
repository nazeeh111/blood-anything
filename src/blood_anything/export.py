"""Copy a sampled artifact without rebuilding it or shipping private evidence."""
from __future__ import annotations

import json
from pathlib import Path
import re
from shlex import join
import shutil
from tempfile import TemporaryDirectory

from .build import read_abi
from .core import LIMIT, STATE, atomic, file_hash, key, load, open_seal, require, save, seal
from .session import Session
from .status import _path, inspect_status
from .sync import _baseline, generation_key

_MANIFEST = "manifest.json"
_NUMBER = r"(?:0|[1-9][0-9]*)"
_PRERELEASE = rf"(?:{_NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = (rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-{_PRERELEASE}(?:\.{_PRERELEASE})*)?"
           r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")
_NPM_NAME = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
# npm refuses these names, and Node would import its own module instead of the package.
_RESERVED = set("""assert async_hooks buffer child_process cluster console constants crypto
    dgram diagnostics_channel dns domain events favicon.ico fs http http2 https inspector
    module net node_modules os path perf_hooks process punycode querystring readline repl
    stream string_decoder sys timers tls trace_events tty url util v8 vm wasi
    worker_threads zlib""".split())


def _directory(path):
    return _path(Path.cwd(), Path(path))


def _npm(spec):
    """Split NAME@VERSION under npm's rules for new packages and Semantic Versioning."""
    require(isinstance(spec, str), "expected an npm NAME@VERSION")
    name, _, version = spec.rpartition("@")
    require(re.fullmatch(_NPM_NAME, name) and len(name) <= 214 and name not in _RESERVED,
            "--npm needs a valid lowercase NAME@VERSION, such as @scope/name@1.2.3")
    require(re.fullmatch(_SEMVER, version) and len(version) <= 256
            and all(int(n) < 2**53 for n in re.findall("[0-9]+", version)[:3]),
            "--npm needs an exact semantic version, such as 1.2.3 or 1.2.3-beta.1")
    return name, version


def _license(path):
    path = _directory(path)
    require(path.is_file(), "--license-file must name a regular file")
    with path.open("rb") as stream:
        text = stream.read(LIMIT + 1)
    require(text.strip() and len(text) <= LIMIT, "--license-file is empty or too large")
    return text


def _package(spec, files):
    """Render package.json. No scripts or dependencies, so installing it runs nothing."""
    name, version = _npm(spec)
    data = {"name": name, "version": version, "license": "SEE LICENSE IN LICENSE", "type": "module",
            "types": "./bridge.d.mts",
            # Resolvers take the first matching condition, so types must precede default.
            "exports": {".": {"types": "./bridge.d.mts", "default": "./bridge.mjs"},
                        **{f"./{n}": f"./{n}" for n in ("web.mjs", "port.wasm", "abi.json")}},
            "files": sorted(files)}
    return json.dumps(data, indent=2).encode() + b"\n"


def _layout(kind, target, host, npm=None):
    """An allowlist, never the contents of the compiler output directory."""
    require(kind in ("app", "module", "library") and target in ("native", "wasm"),
            "expected a native or wasm translation")
    library = kind == "library"
    require(npm is None or library and target == "wasm", "--npm needs a Wasm library")
    if target == "native":
        require(re.fullmatch(r"(darwin|linux)-[A-Za-z0-9_]+", host), "unsupported native platform")
        if library:
            lib = "libport.dylib" if host.startswith("darwin-") else "libport.so"
            return lib, {"native.py", "port.h", "checked.h", "abi.json"}
        return "app", set()
    require(host == ("wasm32-unknown-unknown" if library else "wasm32-wasip1"), "wrong Wasm platform")
    if library:
        extras = {"bridge.mjs", "web.mjs", "abi.json"}
        return "port.wasm", extras | ({"bridge.d.mts", "package.json", "LICENSE"} if npm else set())
    return "app.wasm", {"wasi.mjs"}


def _snapshot(draft, target, npm=None):
    """Revalidate every caller, including recordings and regression fixtures."""
    report = load(_path(draft, "translation.json"))
    require(report.get("status") == "sampled" and not report.get("partial"),
            "export requires a complete, sampled translation")
    require(npm is None or report.get("kind", "library") == "library",
            "--npm packages a Wasm library. This translation is a command")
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
    binary, extras = _layout(kind, target, host, npm)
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
    names = {binary, *extras} - {"abi.json", "package.json", "LICENSE"}
    require(names <= abi["artifacts"].keys(), "missing build artifact. Verify the draft again")
    artifacts = {n: abi["artifacts"][n] for n in names}
    manifest = dict(version=1, kind=kind, target=target, platform=host, artifacts=artifacts,
                    compiler=version[0], compiler_sha256=abi["compiler"]["sha256"],
                    verification="sampled", verified_samples=status["verified_samples"],
                    evidence_sha256=key(hashes), blood_sha256=key(abi["sources"]))
    if npm:
        manifest["npm"] = npm
    return directory, manifest, library


def audit_export(out, *, sha256=None):
    """Check a detached copy against its manifest, without executing it."""
    out = _directory(out)
    path = _path(out, _MANIFEST)
    require(path.is_file(), "missing export manifest")
    fingerprint = file_hash(path)
    require(sha256 is None or sha256 == fingerprint, "unexpected manifest SHA-256")
    data = open_seal(path)
    # Only npm packages record "npm". Every other bundle keeps the original fields.
    require(set(data) - {"npm"} == {"version", "verification", "kind", "target", "platform", "artifacts",
                          "compiler", "compiler_sha256", "evidence_sha256", "blood_sha256",
                          "verified_samples"} and data["version"] == 1
            and data["verification"] == "sampled" and re.fullmatch(r"blood \d+\.\d+\.\d+", data["compiler"])
            and all(re.fullmatch("[a-f0-9]{64}", data[k]) for k in data if k.endswith("_sha256"))
            and type(data["verified_samples"]) is int and data["verified_samples"] > 0,
            "invalid export scope")
    require("npm" not in data or _npm(data["npm"]), "invalid npm package")
    binary, extras = _layout(data["kind"], data["target"], data["platform"], data.get("npm"))
    expected = {binary, *extras}
    require(set(data["artifacts"]) == expected and {p.name for p in out.iterdir()} == expected | {_MANIFEST},
            "incomplete export or unexpected files")
    for name, sha in data["artifacts"].items():
        artifact = _path(out, name, inside=True)
        require(artifact.is_file() and file_hash(artifact) == sha, f"changed artifact {name}")
        if name == "app":
            require(artifact.stat().st_mode & 0o111, "native app lost execute permission")
    require(fingerprint == file_hash(path), "manifest changed during audit")
    return dict(data, status="intact", directory=str(out), manifest_sha256=fingerprint)


def export(draft, out, *, target="native", npm=None, license_file=None):
    """Copy only the audited target into a fresh directory. Never run user code."""
    require(npm is not None or license_file is None, "--license-file requires --npm")
    if npm is not None:
        require(target == "wasm", "--npm needs --target wasm")
        _npm(npm)
        require(license_file is not None, "--npm needs --license-file PATH with the license for this port")
        license_text = _license(license_file)
    draft, out = _directory(draft), _directory(out)
    require(not out.exists() and not out.is_relative_to(draft), "choose a fresh output outside the draft")
    original = _snapshot(draft, target, npm)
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
        if npm is not None:
            atomic(stage / "LICENSE", license_text, new=True)
            packed = [*manifest["artifacts"], "LICENSE", _MANIFEST]
            atomic(stage / "package.json", _package(npm, packed), new=True)
            added = {n: file_hash(stage / n) for n in ("LICENSE", "package.json")}
            manifest = dict(manifest, artifacts={**manifest["artifacts"], **added})
        seal(stage / _MANIFEST, manifest, new=True)
        before = audit_export(stage)
        require(_snapshot(draft, target, npm) == original, "draft changed during export")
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
        files = "checked.h or native.py (python3 -B)" if report["target"] == "native" else "bridge.mjs"
        lines.append(f"Use the library through {files}.")
        if "npm" in report:
            note = " Nothing was published. Review LICENSE first." if report["status"] == "exported" else ""
            lines.append(f"npm package {report['npm']}.{note}")
    else:
        command = ([str(folder / "app")] if report["target"] == "native" else
                   ["node", "--disable-warning=ExperimentalWarning", str(folder / "wasi.mjs")])
        lines.append("Run  " + join(command))
    lines.append("Manifest SHA-256  " + report["manifest_sha256"])
    return "\n".join(lines)
