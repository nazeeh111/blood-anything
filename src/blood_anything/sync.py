"""Compare an editable translation with live input, without running either side."""
from __future__ import annotations

import os
import sys
from collections import defaultdict
from functools import cache
from pathlib import Path
from shlex import join
from tempfile import TemporaryDirectory

from .agent import verification_options
from .core import (
    ROOT,
    Problem,
    atomic,
    blood_sources,
    digest,
    file_hash,
    key,
    load,
    path_argument,
    require,
    save,
)
from .status import _path, _pending
from .sync_cases import bind_replays, transfer_cases
from .translate import _batches, _closure, lower
from .translate_tree import discover

_MODULE_FILES = {"types.blood", "wire.blood"}


@cache
def _generator_id():
    """One fingerprint per translator process, independent of install location."""
    modules = {p.name: file_hash(p) for p in ROOT.glob("*.py")
               if p.name.startswith(("translat", "rust_")) or p.name in {"sync.py", "core.py", "cargo_graph.py"}}
    return key([sys.implementation.name, list(sys.version_info), modules])


def _cargo_inputs(base, report):
    """A workspace or package can change edition without changing any .rs file."""
    seen, files = set(), {}
    for rec in report["files"]:
        if rec["language"] != "rust":
            continue
        for folder in Path(rec["path"]).parents:
            if folder in seen:
                break
            seen.add(folder)
            path = base / folder / "Cargo.toml"
            if path.is_file() and not path.is_symlink():
                files[path.relative_to(base).as_posix()] = file_hash(path)
                build = path.with_name("build.rs")
                if build.exists() or build.is_symlink():
                    require(build.is_file() and not build.is_symlink(), "unsupported local build.rs")
                    files[build.relative_to(base).as_posix()] = file_hash(build)
            require(not path.is_symlink(), "unsupported symlinked Cargo.toml")
    return files


def check_cargo_inputs(base, report):
    require(_cargo_inputs(base, report) == report.get("generator", {}).get("cargo", {}),
            "stale draft, Cargo manifests or build inputs changed")


def generation_key(report, base=None):
    """Bind a draft to its generator and immutable selection, excluding later verification."""
    data = {name: report[name] for name in (
        "source_root", "selection", "selected", "entry_file", "hints", "kind", "entry",
        "arity", "app_result", "node_args", "python_args", "python_module", "dependencies", "watch",
        "sources", "emitted", "exports", "partial",
    ) if name in report}
    data["files"] = [{name: rec[name] for name in (
        "path", "language", "sha256", "functions", "output", "imports", "protocol", "error", "replay",
    ) if name in rec} for rec in report["files"]]
    cargo = (_cargo_inputs(base, report) if base is not None
             else report.get("generator", {}).get("cargo", {}))
    context = {"cargo": cargo} if cargo else {}
    data.update(context)
    return {"engine": _generator_id(), "baseline": key(data), **context}


def _files(report):
    return {rec["path"]: rec for rec in report["files"]}


def _functions(report):
    return {f"{rec['path']}:{fn['name']}": fn
            for rec in report["files"] for fn in rec["functions"]}


def _baseline(report):
    """A damaged report must never make an edited file disappear during a merge."""
    files = report["files"]
    require(len(_files(report)) == len(files), "duplicate translation input")
    for rec in files:
        names = [fn["name"] for fn in rec["functions"] if fn["status"] == "emitted"]
        require(len(names) == len(set(names)) and bool(names) == ("output" in rec),
                "ambiguous emitted function map")
    outputs = [r["output"] for r in files if "output" in r]
    if report.get("kind") == "module":
        require(len(files) == 1 and "wire.blood" in report["sources"], "incomplete module harness")
        outputs.extend(_MODULE_FILES & report["sources"].keys())
    require("package.blood" in report["sources"] and len(set(outputs)) == len(outputs)
            and set(outputs) == set(report["sources"]) - {"package.blood"},
            "incomplete generated file map")
    if "generator" not in report:
        return False
    recorded, expected = report["generator"], generation_key(report)
    require(recorded["baseline"] == expected["baseline"], "translation selection or baseline changed")
    return recorded == expected


def _export(fn):
    return fn.get("exported") or fn.get("entry")


def _impact(result, old, new, changed, dependencies=()):
    # Use both graphs: a removed edge or export must not vanish from the review.
    callers = defaultdict(set)
    exports = set()
    for report in old, new:
        for rec in report["files"]:
            for fn in rec["functions"]:
                name = f"{rec['path']}:{fn['name']}"
                if _export(fn):
                    exports.add(name)
                for callee in fn.get("calls", ()):
                    key = callee if ":" in callee else f"{rec['path']}:{callee}"
                    callers[key].add(name)
    affected = _closure(changed | set(dependencies), callers)
    result.update(changed_functions=sorted(changed), affected_functions=sorted(affected),
                  affected_exports=sorted(exports & affected))


def _split(rec, data):
    """Split only at exact, ordered emitter markers. Keep original bytes in each body."""
    path = rec["path"]
    location = path.encode("unicode_escape")
    rows = [fn for fn in rec["functions"] if fn["status"] == "emitted"]
    start, spans = 0, {}
    for fn in rows:
        marker = b"// " + location + b":" + str(fn["line"]).encode() + b"\n"
        require(data.startswith(marker, start), f"changed source marker in {rec['output']}")
        start += len(marker)
        end = data.find(b"\n\n// " + location + b":", start)
        if end == -1:
            require(data.endswith(b"\n"), f"changed end of {rec['output']}")
            end = len(data) - 1
        spans[f"{path}:{fn['name']}"] = (start, end)
        start = end + 2
    require(start == len(data) + 1 and len(spans) == len(rows),
            f"ambiguous source markers in {rec['output']}")
    return spans


def _merge(result, old, new, out, stage, actual, dependencies):
    """Use the old generated hashes as the base of a three-way merge."""
    base, fresh = old["sources"], new.get("sources", {})
    previous, current = _functions(old), _functions(new)
    changed = previous.keys() ^ current.keys()
    edited, conflicts, keep = set(), set(), set()
    generated, manual = {}, {}
    managed = _MODULE_FILES if old.get("kind") == "module" else set()
    for name in managed & actual.keys():
        if actual[name] != base.get(name):
            edited.add("port/" + name)
            conflicts.add("port/" + name)
    if any(base.get(name) != fresh.get(name) for name in managed):
        # A record layout or dispatch order can alter every method's
        # inputs without changing the generated method body.
        dependencies.update(previous.keys() | current.keys())
    for name in base.keys() - actual.keys():
        conflicts.add(f"missing port/{name}")
    for name in actual.keys() - base.keys():
        edited.add("port/" + name)
        if name in fresh or name in managed or not name.endswith(".blood"):
            conflicts.add("port/" + name)
        else:
            keep.add("port/" + name)
            atomic(stage / "port" / name, (out / "port" / name).read_bytes(), new=True)
    name = "package.blood"
    if name in actual and actual[name] != base.get(name):
        edited.add("port/" + name)
        if fresh.get(name) != base.get(name):
            conflicts.add("port/" + name)
        else:
            keep.add("port/" + name)
            atomic(stage / "port" / name, (out / "port" / name).read_bytes())

    # Unchanged files need no parsing to preserve even free-form local edits.
    files = _files(new)
    for path, rec in _files(old).items():
        name = rec.get("output")
        if not name or name not in actual:
            continue
        dirty = actual[name] != base[name]
        nxt = files.get(path, {})
        target = nxt.get("output")
        identical = target and fresh[target] == base[name]
        functions = {f"{path}:{fn['name']}" for fn in rec["functions"] if fn["status"] == "emitted"}
        if not dirty and all(previous[k].get("generated_sha256") for k in functions):
            continue
        data = (out / "port" / name).read_bytes()
        if dirty and identical:
            atomic(stage / "port" / target, data)
            keep.add("port/" + target)
            edited.add("port/" + name)
            continue
        try:
            spans = _split(rec, data)
        except Problem as exc:
            conflicts.add(str(exc))
            continue
        for key, (start, end) in spans.items():
            body = data[start:end]
            original = previous[key].get("generated_sha256")
            if original is None:
                if dirty:
                    conflicts.add(f"{key} has no generated baseline")
                    continue
                original = digest(body)
            generated[key] = original
            if digest(body) != original:
                edited.add(key)
                manual[key] = body

    for key in previous.keys() & current.keys():
        before, after = previous[key], current[key]
        if (before.get("generated_sha256", generated.get(key)) != after.get("generated_sha256")
                or before.get("calls") != after.get("calls")
                or before.get("status") != after.get("status")):
            changed.add(key)

    conflicts.update(changed & manual.keys())
    for rec in new["files"]:
        name = rec.get("output")
        if not name or not any(f"{rec['path']}:{fn['name']}" in manual for fn in rec["functions"]):
            continue
        file = stage / "port" / name
        data = file.read_bytes()
        for key, (start, end) in reversed(_split(rec, data).items()):
            if key in manual and key not in conflicts:
                data = data[:start] + manual[key] + data[end:]
                keep.add(key)
        atomic(file, data)
    result.update(edited=sorted(edited), conflicts=sorted(conflicts), preserved=sorted(keep))
    _impact(result, old, new, changed, dependencies)


def _dependencies(base, old, new, result):
    """Account for imports outside the lowered graph. Never invoke a native preprocessor."""
    before, after = _files(old), _files(new)
    known = {base / name: rec["sha256"] for name, rec in after.items()}
    affected = set()

    def record(name, previous, current):
        kind = "added" if name not in previous else "removed" if name not in current else "changed"
        if name not in result[kind]:
            result[kind].append(name)
            result[kind].sort()

    if old is not new and "generator" in old:
        cargo = old["generator"].get("cargo", {})
        updated = new["generator"].get("cargo", {})
        for name in cargo.keys() | updated.keys():
            if cargo.get(name) == updated.get(name):
                continue
            record(name, cargo, updated)
            # A selected export can depend on private helpers across several
            # crates. Seed those helpers too, then follow callers in _impact.
            for report in old, new:
                affected.update(f"{item['path']}:{fn['name']}" for item in report["files"]
                                if item["language"] == "rust" and Path(item["path"]).is_relative_to(Path(name).parent)
                                for fn in item["functions"] if fn["status"] == "emitted")
    for path, rec in before.items():
        if path not in after:
            continue
        source = base / path
        if "node_args" in old and rec is old["files"][0]:
            previous, current = old["dependencies"], new["dependencies"]
        elif "plan" in rec or path in old.get("watch", {}):
            previous = (rec.get("dependencies", {}) | rec.get("crate", {})
                        if "plan" in rec else old["watch"][path])
            if rec["language"] in ("javascript", "typescript"):
                from .translate_links import js_dependencies
                imports = js_dependencies(base, source, new["files"])
                current = {p.relative_to(base).as_posix(): sha for p, sha in imports.items()}
            elif rec["language"] == "python":
                from .translate_py import dependencies
                imports = dependencies(source, known)
                current = {p.relative_to(base).as_posix(): sha for p, sha in imports.items()}
            else:
                current = {}
                for name in previous:
                    item = _path(base, name, inside=True)
                    if item.is_file():
                        current[name] = file_hash(item)
            # A newly synced draft has no plans yet. Carry over file watches
            # so a second edit before verification cannot go unnoticed.
            if new is not old:
                new.setdefault("watch", {})[path] = current
        else:
            continue
        for name in previous.keys() | current.keys():
            if previous.get(name) == current.get(name):
                continue
            if name in before or name in after:
                # The graph covers explicit helper calls, but not a file
                # imported for its side effects or a native header.
                if name == path or name in rec.get("imports", ()) and before.get(name, {}).get("output"):
                    continue
            else:
                record(name, previous, current)
            affected.update(f"{path}:{fn['name']}" for fn in rec["functions"]
                            if _export(fn))
    return affected


def _regenerate(out, old, stage, result, *, reuse=False):
    root = old["source_root"]
    require(isinstance(root, str) and root and not Path(root).is_absolute(), "invalid source root")
    base = _path(out, root)
    require(base.is_dir() and not base.is_relative_to(out), "invalid source directory")
    app = old.get("kind") == "app"
    module = old.get("kind") == "module"
    selection = old.get("selection")
    if selection is None:
        result["warnings"].append("Older draft. Only recorded source paths can be checked.")
        selection = {"file": old["files"][0]["path"] if app else None,
                     "paths": None if app else list(_files(old)), "languages": None}
    file = selection["file"]
    source = _path(base, file, inside=True) if file is not None else base
    paths = selection["paths"]
    for rel, rec in _files(old).items():
        path = _path(base, rel, inside=True)
        if not path.is_file():
            result["removed"].append(rel)
        elif file_hash(path) != rec["sha256"]:
            result["changed"].append(rel)
    if result["removed"]:
        removed = {key for key in _functions(old) if key.rsplit(":", 1)[0] in result["removed"]}
        _impact(result, old, old, removed)
    if paths is not None:
        for rel in paths:
            require(_path(base, rel, inside=True).is_file(), f"missing selected source {rel}")
    elif file is None:
        # Never translate the original draft's generated callers as extra user files.
        paths = [p.relative_to(base).as_posix()
                 for p in discover(base, languages=selection["languages"], exclude=out)
                 if not any((base / d / "translation.json").is_file()
                            and (base / d / "port/package.blood").is_file()
                            for d in p.relative_to(base).parents if d.parts)]
    else:
        require(source.is_file(), f"missing selected source {file}")
    pending = dict(_pending(out, old.get("sampling", old.get("pending", {})), app or module))
    # For a clean inspection, an exact selection and source snapshot under
    # the same generator need no parsing or disk writes. JS commands, Cargo
    # workspaces and custom batches can change outside the recorded file set.
    if (reuse and not old["partial"] and "cases" not in pending
            and "node_args" not in old and file != "Cargo.toml"
            and not result["removed"] and not result["changed"]
            and _cargo_inputs(base, old) == old["generator"].get("cargo", {})
            and (paths if paths is not None else [file]) == list(_files(old))):
        transfer_cases(out, old, stage, old, (), result)
        return base, old
    custom = None
    if "cases" in pending:
        cases = _path(out, pending["cases"])
        pending["cases"] = os.path.relpath(cases, stage)
        custom = _batches(cases)
    require(app or not old.get("hints") or custom, "original example batches unavailable")
    primary = next((r["path"] for r in old["files"] if r.get("output") == "port.blood"), "")
    _, units, new = lower(source, stage, functions=() if app else old["selected"], primary=primary,
                          languages=selection["languages"], app=app, paths=paths,
                          entry_file=old.get("entry_file"), custom=custom, pending=pending)
    require(old.get("kind", "library") == new.get("kind", "library"),
            "translation kind changed. Review a fresh translation.")
    new["selection"]["paths"] = selection["paths"]
    before, after = _files(old), _files(new)
    result.update(added=sorted(after.keys() - before.keys()), removed=sorted(before.keys() - after.keys()),
                  changed=sorted(p for p in before.keys() & after.keys()
                                 if before[p]["sha256"] != after[p]["sha256"]))
    if not new["emitted"] or new["partial"]:
        issues = result["blockers"]
        issues.extend("missing function " + name for name in new["missing"])
        for rec in new["files"]:
            if "error" in rec:
                issues.append(f"{rec['path']} · {rec['error']}")
            issues.extend(f"{rec['path']}:{fn['name']} · {fn['reason']}" for fn in rec["functions"]
                          if "reason" in fn)
        if not issues:
            issues.append("No supported function bodies remain.")
    contracts = ("arity", "node_args", "python_args", "python_module", "entry", "hints")
    if app and (any(old.get(k) != new.get(k) for k in contracts)
                or "app_result" in old and old["app_result"] != new["app_result"]):
        result["blockers"].append("Application entry, input or output contract changed. Review a fresh translation.")
    if custom is not None and not app and not module:
        names = [name for _, _, exports in units for name in exports]
        require(len(names) == len(set(names)) and set(names) == {batch["function"] for batch in custom},
                "update the case batches to cover every selected export")
    if not result["blockers"]:
        transfer_cases(out, old, stage, new, units, result)
    return base, new


def sync(out: Path, *, destination: Path | None = None) -> dict:
    """Inspect by default. Publish a new, unverified package only after a clean merge."""
    result = {"status": "blocked", "draft": str(out), "destination": None, "verify": None, "replay_inputs": 0,
              "added": [], "removed": [], "changed": [], "changed_functions": [], "affected_functions": [],
              "affected_exports": [], "edited": [], "preserved": [], "conflicts": [], "blockers": [], "warnings": []}
    try:
        require(not out.is_symlink() and out.is_dir(), "expected a local translation directory")
        folder = out.resolve()
        if destination is not None:
            target = _path(Path.cwd(), destination)
            require(not target.exists() and not destination.is_symlink() and target == destination.resolve()
                    and not target.is_relative_to(folder), "use a new --out outside the draft")
        manifest = _path(folder, "translation.json")
        old = load(manifest)
        require(old["version"] == 1 and old["files"] and old["emitted"], "expected an editable translation")
        require(old.get("kind", "library") in ("library", "app", "module"), "unsupported translation kind for sync")
        current = _baseline(old)
        port = _path(folder, "port")
        require(not any(p.is_symlink() for p in port.rglob("*")), "symlink in editable package")
        actual = blood_sources(port)
        # Stage on the destination filesystem so a failed save cannot
        # publish a partial port or leave a draft that blocks a retry.
        parent = next(p for p in target.parents if p.is_dir()) if destination is not None else None
        with TemporaryDirectory(prefix=".ba-sync-", dir=parent) as tmp:
            stage = Path(tmp) / "draft"
            reuse = destination is None and current and actual == old["sources"]
            base, new = _regenerate(folder, old, stage, result, reuse=reuse)
            dependencies = _dependencies(base, old, new, result)
            if old is not new:
                _merge(result, old, new, folder, stage, actual, dependencies)
            elif dependencies:
                _impact(result, old, new, set(), dependencies)
            if result["conflicts"]:
                result["status"] = "conflict"
            elif not result["blockers"]:
                changed = any(result[k] for k in ("added", "removed", "changed", "changed_functions",
                                                  "affected_functions"))
                result["status"] = "changed" if changed else "current"
                if destination is not None:
                    require(old == load(manifest) and actual == blood_sources(port), "draft changed during sync")
                    require(_cargo_inputs(base, new) == new["generator"].get("cargo", {}),
                            "Cargo inputs changed during sync")
                    observed = {r["path"]: r["sha256"] for r in new["files"]}
                    for watched in (new.get("dependencies", {}), *new.get("watch", {}).values()):
                        for name, sha in watched.items():
                            require(observed.setdefault(name, sha) == sha, "source changed during sync")
                    for name, sha in observed.items():
                        require(file_hash(_path(base, name, inside=True)) == sha,
                                "source changed during sync")
                    new["source_root"] = os.path.relpath(base, target)
                    new["generator"] = generation_key(new)
                    bind_replays(stage, new, new["files"])
                    pending = new.get("pending", {})
                    if "cases" in pending:
                        pending["cases"] = os.path.relpath(stage / pending["cases"], target)
                    save(stage / "translation.json", new)
                    require(_path(Path.cwd(), destination) == target, "destination changed during sync")
                    target.mkdir(mode=0o700, parents=True)  # Reserve exclusively before rename.
                    stage.rename(target)
                    result.update(status="written", destination=str(destination))
                    if new["exports"] or new.get("kind") in ("app", "module"):
                        result["verify"] = ["blood-anything", "verify", *verification_options(destination, pending),
                                            path_argument(destination)]
    except (Problem, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            RuntimeError, OverflowError) as exc:
        result["status"] = "blocked"
        result["blockers"].append(str(exc))
    return result


def verify_synced(out, *, compiler="blood"):
    """Validate saved sampling options without executing any saved command."""
    from .translate import verify_draft
    report = load(out / "translation.json")
    options = _pending(out, report.get("pending", {}), report.get("kind") in {"app", "module"})
    return verify_draft(out, compiler=compiler, target=options.get("target"),
                        inputs=out / options["cases"] if "cases" in options else None,
                        count=options.get("count"), low=options.get("min"), high=options.get("max"),
                        seed=options.get("seed"))


def describe_sync(report):
    lines = [f"Sync {report['status']} · {report['draft']}"]
    if report.get("replay_inputs"):
        lines.append(f"Regression inputs   {report['replay_inputs']} · recheck against the new original")
    for key in ("added", "removed", "changed", "changed_functions", "affected_functions", "affected_exports",
                "edited", "preserved", "conflicts", "blockers", "warnings"):
        values = report[key]
        if values:
            more = f" (+{len(values) - 8} more)" if len(values) > 8 else ""
            lines.append(key.replace("_", " ").capitalize() + "   " + ", ".join(values[:8]) + more)
    if report["destination"]:
        lines.append(f"Unverified draft   {report['destination']}")
    elif report["status"] == "changed":
        lines.append("Use --out NEW_DIRECTORY to write an unverified draft.")
    if report["verify"]:
        lines.append("Verify trusted source   " + join(report["verify"]))
    return "\n".join(lines)
