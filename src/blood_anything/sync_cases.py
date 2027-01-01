"""Carry test inputs and local failures between drafts. Each original supplies its own answers."""
from __future__ import annotations

import os
from pathlib import Path
import stat

from .core import LIMIT, Problem, atomic, digest, key, parse, require, wire
from .runtime.call import arguments
from .status import _path

_FOLDER = "synced-inputs"
_MAX_FILES = 512
_MAX_INPUTS = 10000


def _read(path, remaining=LIMIT):
    """Do not dereference a symlink, device, FIFO or external hard link."""
    try:
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                "expected a local regular regression file")
        require(info.st_size <= remaining, "regression corpus exceeds the byte limit")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            require(os.path.samestat(info, os.fstat(fd)), "regression file changed during sync")
            data = stream.read(info.st_size + 1)
        require(len(data) == info.st_size, "regression file changed during sync")
        return data
    except OSError as exc:
        raise Problem("missing or unreadable regression file") from exc


def _path_for(record):
    return Path(_FOLDER) / (key(record["path"]) + ".json")


def _protocol(report):
    if report.get("kind") == "app":
        return "argv" if "node_args" in report or "python_args" in report else "stdio"
    return "json"


def _app_args(report):
    require(not ("python_args" in report and "node_args" in report), "ambiguous application signature")
    return report.get("python_args", report.get("node_args", []))


def _requests(protocol, batch, signatures, record):
    """Validate a complete old request before considering compatibility with new code."""
    if protocol == "json":
        require(isinstance(batch, dict) and set(batch) == {"function", "inputs"}
                and isinstance(batch["function"], str) and batch["function"] in signatures
                and isinstance(batch["inputs"], list) and batch["inputs"], "invalid regression batch")
        params = signatures[batch["function"]]
        require(isinstance(params, list) and all(isinstance(p, str) for p in params),
                "invalid regression signature")
        for row in batch["inputs"]:
            try:
                arguments(params, row)
            except (ValueError, TypeError, OverflowError, KeyError) as exc:
                raise Problem("regression input does not match its signature") from exc
        return len(batch["inputs"])
    if protocol == "argv":
        if record["language"] == "python":
            from .translate_app import check_args
        else:
            from .translate_js_app import check_args
        check_args(signatures, [batch])
    else:
        require(protocol == "stdio" and isinstance(batch, str), "invalid regression stdin")
    return 1


def pin_inputs(out, record, protocol, signatures, inputs):
    """Store only the arguments. Every replay asks the current original for answers."""
    count = sum(_requests(protocol, batch, signatures, record) for batch in inputs)
    data = wire(dict(path=record["path"], protocol=protocol, signatures=signatures, inputs=inputs)) + b"\n"
    require(0 < count <= _MAX_INPUTS and len(data) <= LIMIT, "replay inputs exceed limits")
    atomic(out / _path_for(record), data, new=True)
    record["replay"] = dict(protocol=protocol, sha256=digest(data), count=count)
    return count


def _pinned(out, record, protocol):
    pin = record["replay"]
    require(pin["protocol"] == protocol, "regression protocol changed")
    data = _read(_path(out, _path_for(record), inside=True))
    require(digest(data) == pin["sha256"], "synced regression inputs changed")
    doc = parse(data, "synced inputs")
    require(doc.keys() == {"path", "protocol", "signatures", "inputs"}
            and doc["path"] == record["path"] and doc["protocol"] == protocol
            and isinstance(doc["inputs"], list), "invalid synced regression inputs")
    count = sum(_requests(protocol, b, doc["signatures"], record) for b in doc["inputs"])
    require(0 < count == pin["count"] <= _MAX_INPUTS, "incorrect regression input count")
    return doc, len(data)


def bind_replays(out, report, records):
    """Reconnect generated records to pinned inputs before caller plans are prepared."""
    saved = {r["path"]: r for r in report["files"] if "replay" in r}
    folder = _path(out, _FOLDER, inside=True)
    # Losing the last replay field must not silently opt a draft out of its
    # regression checks, even when the corresponding folder also disappeared.
    if "generator" in report:
        from .sync import _baseline
        _baseline(report)
    if not saved and not folder.exists():
        return
    require("generator" in report and report.get("kind") != "module" and saved and folder.is_dir(),
            "missing or unexpected synced regression corpus")
    expected = {_path_for(r).name for r in saved.values()}
    for file in folder.iterdir():
        require(file.name in expected, "unexpected synced regression file")
        expected.remove(file.name)
    require(not expected, "missing synced regression file")
    protocol = _protocol(report)
    total = size = 0
    for rec in records:
        previous = saved.pop(rec["path"], None)
        if previous is None:
            continue
        doc, length = _pinned(out, previous, protocol)
        if protocol == "json":
            names = {f["name"] for f in rec["functions"] if f.get("exported")}
            require(doc["signatures"].keys() <= names, "synced export changed")
        else:
            require(previous is report["files"][0] and doc["signatures"] == _app_args(report),
                    "synced application signature changed")
        size += length
        total += previous["replay"]["count"]
        require(total <= _MAX_INPUTS and size <= LIMIT, "synced regression corpus exceeds limits")
        if rec is not previous:
            rec["replay"] = previous["replay"]
    require(not saved, "missing synced source")


def _additional(protocol, requests, extras):
    """Compare typed rows per export. Keep all deliberate repetitions in the requested cases."""
    seen = set()
    for batches, fresh in ((requests, False), (extras, True)):
        for batch in batches:
            if protocol == "json":
                name, added = batch["function"], []
                for row in batch["inputs"]:
                    marker = (name, key(row))
                    if fresh and marker not in seen:
                        added.append(row)
                    seen.add(marker)
                if added:
                    yield {"function": name, "inputs": added}
            else:
                marker = key(batch)
                if fresh and marker not in seen:
                    yield batch
                seen.add(marker)


def replay_cases(out, record, requests, *, protocol, functions=None):
    """Add unique test and regression inputs to the ordinary verification cases."""
    if "replay" not in record:
        return requests
    doc, _ = _pinned(out, record, protocol)
    if protocol == "json":
        require(functions and all(name in functions and functions[name]["params"] == params
                                  for name, params in doc["signatures"].items()),
                "synced regression signature changed")
    combined = [*requests, *_additional(protocol, requests, doc["inputs"])]
    require(len(combined) <= 10000, "synced regressions exceed the case limit. Reduce --count.")
    return combined


def _fixtures(out, report, rec, budget, multiple):
    """Resolve only paths used by generated plans, never a plan-supplied directory."""
    if "plan" not in rec:
        return
    library = report.get("kind", "library") == "library"
    from .translate_plans import caller_label
    label = caller_label(rec, multiple) if library else ""
    plan_name = label + ".json" if multiple else "blood-anything.json"
    directory = Path(label) / "regressions"
    folder = _path(out, directory, inside=True)
    if not folder.exists():
        return
    require(folder.is_dir(), "invalid local regression directory")
    paths = []
    for path in folder.iterdir():
        if path.name.startswith("ba-") and path.name.endswith(".json"):
            budget["files"] -= 1
            require(budget["files"] >= 0, "too many regression files to sync")
            paths.append(path)
    if not paths:
        return
    require(rec["plan"] == plan_name, "expected a generated caller plan")
    data = _read(_path(out, plan_name, inside=True))
    require(digest(data) == rec["plan_sha256"], "generated caller plan changed")
    plan = parse(data, "caller plan")
    protocol = "stdio" if report.get("kind") == "module" else _protocol(report)
    require(plan["protocol"] == protocol and plan["port"]["kind"] == ("library" if library else "app")
            and plan.get("regressions", "regressions") == directory.as_posix(),
            "unexpected generated regression scope")
    signatures = _app_args(report)
    if protocol == "argv":
        field = "python_args" if rec["language"] == "python" else "node_args"
        require(field in report and field in plan["port"] and _app_args(plan["port"]) == signatures,
                "regression application signature changed")
    if library:
        signatures = plan.get("domain", {}).get("functions")
        if signatures is None:
            spec = parse(_read(_path(out, Path(label) / "spec.json", inside=True)), "caller signatures")
            require(spec["source_sha256"] == rec["sha256"], "changed source signatures")
            signatures = {name: fn["params"] for name, fn in spec["functions"].items()}
        require(signatures.keys() == {f["name"] for f in rec["functions"] if f.get("exported")},
                "regression export selection changed")
    for path in sorted(paths):
        data = _read(path, budget["bytes"])
        budget["bytes"] -= len(data)
        fixture = parse(data, "regression")
        doc = fixture["data"]
        identity = key(doc)
        require(doc.keys() == {"protocol", "input", "expected"} and doc["protocol"] == protocol
                and identity == fixture["sha256"] and path.name == f"ba-{identity[:16]}.json",
                "regression file changed or mislabeled")
        budget["rows"] -= _requests(protocol, doc["input"], signatures, rec)
        require(budget["rows"] >= 0, "too many regression inputs to sync")
        yield doc["input"], signatures


def transfer_cases(out, old, stage, new, units, result):
    """Preserve compatible counterexamples under the original relative source path."""
    bind_replays(out, old, old["files"])
    destinations = {rec["path"]: (rec, functions) for rec, _, functions in units}
    if new.get("kind") == "app":
        # The command owns regressions even when only its sibling emits code.
        driver = new["files"][0]
        destinations = {driver["path"]: (driver, {})}
    budget = {"files": _MAX_FILES, "bytes": LIMIT, "rows": _MAX_INPUTS}
    multiple = sum("plan" in rec for rec in old["files"]) > 1
    protocol = _protocol(old)
    for rec in old["files"]:
        earlier = []
        if "replay" in rec:
            doc, length = _pinned(out, rec, protocol)
            budget["bytes"] -= length
            budget["rows"] -= rec["replay"]["count"]
            require(min(budget.values()) >= 0, "regression corpus exceeds sync limits")
            earlier.extend((batch, doc["signatures"]) for batch in doc["inputs"])
        earlier.extend(_fixtures(out, old, rec, budget, multiple))
        if not earlier:
            continue
        target, functions = destinations.get(rec["path"], (None, {}))
        if old.get("kind") == "module":
            result["warnings"].append("Rust dispatch IDs can change. Reproduce old failures by operation name.")
            continue
        if old is new:
            result["replay_inputs"] += sum(len(b["inputs"]) if protocol == "json" else 1
                                           for b in _additional(protocol, [], (b for b, _ in earlier)))
            continue
        if target is None:
            result["warnings"].append(f"{rec['path']} has no matching caller. Its regressions stay in the old draft.")
            continue
        compatible, skipped = [], set()
        signatures = {} if protocol == "json" else _app_args(old)
        for batch, previous in earlier:
            if protocol == "json":
                name = batch["function"]
                if name not in functions or functions[name]["params"] != previous[name]:
                    skipped.add(name)
                    continue
                signatures[name] = previous[name]
            compatible.append(batch)
        for name in sorted(skipped):
            result["warnings"].append(f"{rec['path']}:{name} changed signature or disappeared. Review old failures.")
        inputs = list(_additional(protocol, [], compatible))
        if not inputs:
            continue
        result["replay_inputs"] += pin_inputs(stage, target, protocol, signatures, inputs)
