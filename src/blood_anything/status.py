"""Read saved migration state without starting commands or creating project files."""
from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

from .build import blood_sources
from .core import STATE, Problem, file_hash, key, load, open_seal, require
from .runtime.call import SAFE
from .session import PLAN, Session, plan_path

_ERRORS = (Problem, OSError, TypeError, ValueError, KeyError, AttributeError, IndexError,
           RuntimeError, OverflowError)


def _path(base, name, *, inside=False):
    path = Path(os.path.abspath(base / name))
    # Python's macOS temp directory often starts at /var, while getcwd()
    # reports /private/var. Normalize only the two OS-owned temp aliases.
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        alias = Path("/") / path.parts[1]
        target = Path("/private") / alias.name
        if alias.is_symlink() and alias.resolve() == target:
            path = target / path.relative_to(alias)
    require(not inside or path.is_relative_to(base), "path escapes the project")
    require(not any(part.startswith(".env") for part in path.parts), "private file")
    # Inspect before resolving. A symlinked report must never redirect inspection.
    component = Path(os.path.commonpath([base, path]))
    for part in path.relative_to(component).parts:
        component /= part
        require(not component.is_symlink(), "symlinked status input")
    return path


def _plan(root, path, *, record=None, sources=None):
    """Use the live evidence of a plan, never a cached translation verdict."""
    result = {"scope": "plan", "plan": os.path.relpath(path, root), "status": "planned"}
    try:
        if record is not None:
            require(file_hash(path) == record["plan_sha256"], "generated plan changed")
        session = Session.from_path(path, read_only=True)
        port = None
        if session.port and "dir" in session.port:
            port = _path(session.root, session.port["dir"], inside=True)
            result["port"] = os.path.relpath(port, root)
            if (session.port["kind"] == "app" and path == session.work / "plan.json"
                    and port == session.work / "draft" / "port"):
                result["workload_draft"] = True
        first = _path(session.work, "first.json")
        baseline = _path(session.work, session.baseline)
        latest = _path(session.work, session.latest)
    except _ERRORS:
        return dict(result, status="stale" if record else "blocked",
                    reason="Plan is missing, changed or invalid.")

    try:
        session.check_js_library()
        if latest.is_file():
            result["evidence"] = os.path.relpath(latest, root)
            current = open_seal(latest)
            if current["status"] == "incomplete":
                return dict(result, status="incomplete", reason="No current passing verification.")
            if current["status"] == "mismatch":
                require(current["recording"] == key(session._recording())
                        and current["port"] == session.candidate(), "changed since mismatch")
                fixture = _path(session.root, current["regression"], inside=True)
                reduced = current["reduced"]
                require(key(open_seal(fixture)) == key(dict(protocol=session.protocol,
                        input=reduced["input"], expected=reduced["expected"])), "regression changed")
                return dict(result, status="mismatch", regression=os.path.relpath(fixture, root),
                            target=current["target"], reason="Replay the reduced regression after repair.")
            data = session.audit()
            rows = data["observations"]
            batched = session.port.get("calls") == "inputs"
            count = sum(len(row["input"]["inputs"]) for row in rows) if batched else data.get("rust_calls", len(rows))
            if record is not None:
                require(data["build"]["sources"] == sources and port == path.parent / "port",
                        "verified a different package")
                if "comparison" in record:
                    from .matrix import audit_pair
                    result["compilers"] = audit_pair(session, data, record["comparison"])
                names = {fn["name"] for fn in record["functions"] if fn.get("exported")}
                if record.get("protocol") == "rust-lines-v1":
                    from .rust_project import coverage, check_oracle
                    require(session.port["kind"] == "app" and session.protocol == "stdio", "expected Rust module")
                    check_oracle(path.parent, record)
                    count = coverage(record, rows)
                elif names:
                    require(batched and names == {row["input"]["function"] for row in rows
                                                   if row["expected"]["exit"] == 0}, "export coverage")
                else:
                    require(session.port["kind"] == "app", "expected an application")
            if record and (tests := record.get("replay", {}).get("rust_tests")):
                from .rust_tests import summary
                result["rust_tests"] = summary(tests, record["replay"]["count"], data.get("rust_suite"))
            return dict(result, status="sampled", targets=data["targets"], verified_samples=count)
        if baseline.is_file():
            session._recording()
            return dict(result, status="recorded", evidence=os.path.relpath(baseline, root))
        if first.is_file():
            saved = open_seal(first)
            session.check_first(session.plan.get("workload", session.cases[0]), saved["outcome"])
            require(key(saved["input"]) == key(session.plan.get("workload", session.cases[0])),
                    "first request changed")
            return dict(result, status="profiled", evidence=os.path.relpath(first, root))
        return result
    except _ERRORS:
        # Errors can contain the captured request or response. Do not relay them.
        return dict(result, status="stale", reason="Saved evidence no longer matches this plan or its files.")


def _pending(folder, options, app):
    """Check a saved suggestion without reading cases or accepting arbitrary argv."""
    require(isinstance(options, dict), "invalid check options")
    if "target" in options:
        targets = ("both",) if app else ("wasm", "both")
        require(options["target"] in targets, "invalid target")
    if "cases" in options:
        name = options["cases"]
        require(options.keys() <= {"target", "cases"} and isinstance(name, str)
                and name and "\0" not in name and not Path(name).is_absolute()
                and name == os.path.normpath(name) and _path(folder, name).is_file(), "invalid cases path")
    else:
        require(options.keys() <= {"target", "count", "min", "max", "seed"}
                and all(type(value) is int for key, value in options.items() if key != "target")
                and 1 <= options.get("count", 32) <= 10000
                and -SAFE <= options.get("min", -16) <= options.get("max", 16) <= SAFE,
                "invalid sample options")
    return options


def _translation(root, folder):
    rel = os.path.relpath(folder, root)
    result = dict(scope="translation", translation=rel, report=os.path.relpath(folder / "translation.json", root))
    try:
        data = load(_path(folder, "translation.json"))
        require(data["version"] == 1 and isinstance(data["files"], list) and data["files"],
                "expected a translation report")
        files = data["files"]
        rows = [fn for rec in files for fn in rec["functions"]]
        app = data.get("kind") == "app"
        emitted = sum(fn["status"] == "emitted" for fn in rows)
        blocked = len(rows) - emitted
        exports = sum(bool(fn.get("exported")) for fn in rows)
        unreadable = sum("error" in r for r in files)
        result.update(emitted=emitted, blocked=blocked, exports=exports, unreadable=unreadable,
                      kind=data.get("kind", "library"), partial=bool(blocked or unreadable or data.get("missing")))
        require((emitted, blocked, exports) == (data["emitted"], data["blocked"], data["exports"]),
                "translation counts changed")
        if result["partial"]:
            result["diagnostics"] = [
                dict(file=rec["path"], line=fn["line"], function=fn["name"], reason=fn["reason"][:200])
                for rec in files for fn in rec["functions"] if "reason" in fn][:3]
            result["missing"] = data.get("missing", [])[:3]
        if not emitted and not result.get("missing"):
            return dict(result, status="blocked", reason="No supported function bodies were emitted.")
        if emitted:
            port = _path(folder, "port")
            result["port"] = os.path.relpath(port, root)
    except _ERRORS:
        return dict(result, status="blocked", reason="Expected a valid translation.json and a local port.")

    try:
        base = _path(folder, data["source_root"])
        for rec in files:
            source = _path(base, rec["path"], inside=True)
            if file_hash(source) != rec["sha256"]:
                return dict(result, status="stale", reason="Original source changed.", file=rec["path"])
        from .agent import selection_hint
        result.update(selection_hint(data))
        if result.get("missing"):
            # Saved reports are untrusted. Only surface bounded declaration locations.
            paths = {rec["path"] for rec in files}
            choices = [r for r in data.get("available", [])[:5]
                       if isinstance(r, dict) and set(r) in ({"name", "line"}, {"name", "line", "file"})
                       and isinstance(r["name"], str) and len(r["name"]) <= 96 and r["name"].isidentifier()
                       and type(r["line"]) is int and r["line"] > 0
                       and ("file" not in r or r["file"] in paths)]
            if choices:
                result["available"] = choices
            if not emitted:
                return dict(result, status="blocked", reason="No requested function was emitted.")
        from .translate_links import check_js_draft
        check_js_draft(base, data)
        if "python_module" in data:
            from .translate_app import sibling
            require(len(files) == 2 and sibling(base / files[0]["path"], data["python_module"]) ==
                    base / files[1]["path"], "Python command import changed")
        from .sync_cases import bind_replays
        bind_replays(folder, data, files)
        if "generator" in data:
            from .sync import check_cargo_inputs
            check_cargo_inputs(base, data)
        actual = blood_sources(port)
        result["edited"] = actual != data["sources"]
        selected = [r for r in files if "plan" in r]
        if not selected:
            require(data["status"] in {"checked", "emitted", "blocked", "incomplete"},
                    "missing verification plans")
            if "pending" in data:
                try:
                    result["pending"] = _pending(folder, data["pending"], app)
                except _ERRORS:
                    return dict(result, status="stale", reason="Check options or the cases path are invalid.")
            return dict(result, status="edited" if result["edited"] else data["status"])
        from .translate_plans import callers
        checks = [_plan(root, session.path, record=rec, sources=actual)
                  for rec, session in callers(folder, data)]
        result["plans"] = [c["plan"] for c in checks]
        if len(checks) == 1:
            result["plan"] = checks[0]["plan"]
        # A failure on the edited package can leave other callers on their old builds.
        # Keep the live, validated regression visible even if a sibling needs replay.
        for state in ("mismatch", "stale", "blocked", "incomplete", "recorded", "profiled", "planned"):
            failed = next((c for c in checks if c["status"] == state), None)
            if failed:
                pending = [c["plan"] for c in checks if c is not failed and c["status"] != "sampled"]
                if pending:
                    result.update(recheck=pending[:5], recheck_count=len(pending))
                if state in {"recorded", "profiled", "planned"}:
                    return dict(result, status="stale" if data["status"] == "sampled" else "incomplete",
                                reason="A caller is missing verification evidence.", plan=failed["plan"])
                return {**result, **{k: v for k, v in failed.items() if k not in {"scope", "port"}}}
        if data.get("comparison_pending"):
            return dict(result, status="incomplete", reason="Compiler comparison did not finish for every caller.")
        targets = checks[0]["targets"]
        require(all(c["status"] == "sampled" and c["targets"] == targets for c in checks),
                "inconsistent target coverage")
        if "compilers" in data or any("compilers" in c for c in checks):
            require(all(c["compilers"] == data["compilers"] for c in checks),
                    "inconsistent compiler comparison across callers")
            result["compilers"] = data["compilers"]
        if len(checks) == 1 and "rust_tests" in checks[0]:
            result["rust_tests"] = checks[0]["rust_tests"]
        evidence = [c["evidence"] for c in checks]
        return dict(result, status="sampled", targets=targets,
                    verified_samples=sum(c["verified_samples"] for c in checks),
                    evidence=evidence[0] if len(evidence) == 1 else evidence)
    except _ERRORS:
        return dict(result, status="stale", reason="Translation files or verification plans are missing or changed.")


def latest_trial_path(state: Path):
    """Inspect only the newest trial. Never fall back to an older win."""
    if not state.is_dir():
        return None
    require(not state.is_symlink(), "refusing linked project state")
    latest = None
    for path in state.iterdir():
        if re.fullmatch(r"acceleration-[0-9a-f]{12}\.json", path.name):
            info = path.lstat()
            item = (info.st_mtime_ns, path, info)
            if latest is None or item[:2] > latest[:2]:
                latest = item
    if latest is None:
        return None
    _, path, info = latest
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "expected a local trial report")
    return path


def _latest_trial(state: Path):
    path = None
    try:
        path = latest_trial_path(state)
        if path is None:
            return None
        from .accelerate import audit_acceleration
        from .agent import acceleration_summary
        return dict(acceleration_summary(audit_acceleration(path)), scope="acceleration")
    except _ERRORS:
        stale = dict(scope="acceleration", status="stale",
                     reason="The latest trial no longer passes audit. Keep the original active.")
        if path is not None:
            try:
                from .accelerate import _read_trial
                from .session import trial_folder
                work = trial_folder(state.parent, _read_trial(path).get("scope"))
                draft = _path(work, "draft")
                if _path(draft, "translation.json").is_file():
                    stale["draft"] = str(draft.relative_to(state.parent))
                    stale["reason"] += " After source edits, review the changes before using --refresh."
            except _ERRORS:
                pass  # A damaged receipt must never supply a path to an agent.
        return stale


def inspect_status(root: Path, path: Path | None = None, *, plan: Path | None = None) -> dict:
    """Inspect a specific translation, a plan, or the conventional project paths."""
    root = Path(root).resolve()
    require(path is None or plan is None, "select a translation directory or --plan, not both")
    if path is not None:
        result = _translation(root, _path(root, path))
    elif plan is not None:
        result = _plan(root, _path(root, plan))
    else:
        state = _path(root, STATE)
        _path(root, PLAN)
        _path(state, "plan.json")
        default = plan_path(root)
        if default.is_file():
            if default == state / "plan.json" and (trial := _latest_trial(state)):
                return {"root": ".", **trial}
            result = _plan(root, default)
            draft = _path(state, "draft")
            if _path(draft, "translation.json").is_file():
                result["draft"] = os.path.relpath(draft, root)
        elif _path(root, "blood-port/translation.json").is_file():
            result = _translation(root, root / "blood-port")
        else:
            result = dict(scope="project", status="empty")
    return {"root": ".", **result}
