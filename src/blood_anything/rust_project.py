"""Standalone, concrete Rust modules with a typed, replayable command boundary.

Keep declarations, operations and dispatch separate. The source oracle is
compiled only on verification and uses the same operation IDs as the draft.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import os
from pathlib import Path

from .core import Problem, atomic, digest, file_hash, mkdir, require, save, un64
from .process import checked, payload
from .rust_model import Method, lower_records
from .rust_wire import blood_dispatch, encode, probes, rust_program


def _scalars(items, record, bodies):
    """Use only definitions checked by the regular scalar dependency resolver."""
    for fn, row in zip(items, record["functions"], strict=True):
        if row["status"] != "emitted":
            yield Method(fn.name, [], "", "", fn.line, reason=row["reason"])
            continue
        params = [(name, getattr(fn, "rust_narrow", {}).get(name, kind)) for name, kind in fn.params]
        body = next(bodies).split("\n", 1)[1]
        if body.startswith("@export("):
            body = body.split("\n", 1)[1]
        method = Method(fn.name, params, "", getattr(fn, "rust_narrow_result", fn.result), fn.line,
                        body, scalar=True, origin=fn.origin, calls=set(row["calls"]))
        # This boundary is numeric. The library adapter supports other scalar types.
        if (any(t in {"utf8", "i8", "u16", "i16"} for _, t in params)
                or "str" in fn.result):
            method.code = ""
            method.reason = "select this function alone for the scalar Rust library adapter"
        yield method


def read_module(source, raw):
    """Share one lexical pass between the scalar and record parsers."""
    from .translate import _read_modules
    from .translate_tokens import lex
    try:
        tokens = lex(raw.decode("utf-8-sig"), "rust")
    except (Problem, UnicodeError, RecursionError):
        tokens = None  # Let the standard reader report malformed source.
    return _read_modules([source], source.parent, inline=raw, rust_tokens=tokens), tokens


def render(source, raw, wanted, custom, *, inline, prepared=None):
    """Prefer the ordinary library ABI when a selection needs no structured operation."""
    from .translate import _closure, _emit_modules

    name = source.name
    parsed, tokens = prepared or read_module(source, raw)
    records, items, _ = parsed
    record = records[name]
    if "error" in record or tokens is None:
        return None
    model = lower_records(raw.decode("utf-8-sig"), name, scalars=items[name], tokens=tokens)
    structured = {m.name for m in model.functions}
    if not any(m.code and (not wanted or m.name in wanted) for m in model.functions):
        return None
    # Emit only after choosing the module path. Errors in scalar helpers
    # propagate through the operation graph before any package is written.
    _, units = _emit_modules(*parsed, set(), track_bodies=False)
    scalar = list(_scalars(items[name], record, iter(units[0][1] if units else [])))
    model.functions.extend(m for m in scalar if m.name not in structured)
    model.functions.sort(key=lambda m: m.line)
    counts = Counter(m.name for m in model.functions)
    for m in model.functions:
        if counts[m.name] > 1:
            m.reason = "duplicate Rust operation"
    graph = {m.name: m.calls for m in model.functions}
    roots = wanted or set(graph)
    selected = _closure(roots, graph)
    # A scalar caller can rely on an operation declined by this boundary.
    from .rust_model import _callers
    refused = {m.name for m in model.functions if m.reason}
    reasons = {caller: f"requires unsupported Rust operation {dep}"
               for caller, dep in _callers(refused, graph.items())}
    functions, exposed, rows, bodies = {}, [], [], []
    record["functions"] = rows
    record.pop("output", None)
    location = name.encode("unicode_escape").decode("ascii")
    for m in model.functions:
        if m.name not in selected:
            continue
        row = dict(name=m.name, line=m.line)
        rows.append(row)
        reason = m.reason or reasons.get(m.name)
        if reason:
            row.update(status="blocked", reason=reason)
            continue
        require(m.code, "missing implementation for Rust operation")
        exported = m.name in roots
        row.update(status="emitted", symbol="port_" + m.name, exported=exported,
                   params=[t for _, t in m.params], result=m.result, calls=sorted(m.calls))
        if m.receiver:
            row["receiver"] = m.receiver
        if not inline:
            row["generated_sha256"] = digest(m.code.encode())
        bodies.append(f"// {location}:{m.line}\n{m.code}")
        if exported:
            row["operation"] = len(exposed)
            exposed.append(m)
            functions[m.name] = row
    missing = sorted(wanted - graph.keys())
    blocked = len(rows) - len(bodies)
    summary = dict(version=1, kind="module", files=[record], selected=sorted(wanted),
                   status="emitted" if bodies else "blocked", emitted=len(bodies), unreadable=0,
                   blocked=blocked, missing=missing, exports=len(exposed), partial=bool(blocked or missing))
    if not exposed:
        return [], summary, {}
    record.update(output="port.blood", protocol="rust-lines-v1")
    wire = replace(model, functions=exposed)
    if custom is not None:
        _batches(wire, custom)
    files = {"package.blood": 'Package { name: "translated" }\n',
             "port.blood": "\n\n".join(bodies) + "\n",
             "wire.blood": blood_dispatch(wire)}
    if model.declarations:
        files["types.blood"] = model.declarations + "\n"
    return [(record, wire, functions)], summary, files


def _batches(model, custom):
    batches = []
    missing = {f.name for f in model.functions}
    for b in custom:
        require(isinstance(b, dict) and set(b) == {"function", "inputs"}
                and isinstance(b["function"], str) and isinstance(b["inputs"], list) and b["inputs"],
                "supply a Rust operation name and a nonempty array of inputs")
        missing.discard(b["function"])
        batches.append("".join(encode(model, b["function"], args) for args in b["inputs"]))
    require(not missing, "supply inputs for every selected Rust operation")
    return batches


def prepare(base, out, units, target, custom, count, seed, low, high):
    require(target in {"native", "both"}, "choose native or both for Rust modules")
    require((low, high) == (-16, 16), "use --cases for explicit Rust module values instead of --min/--max")
    (rec, wire, _), = units
    source = base / rec["path"]
    raw = source.read_bytes()
    require(digest(raw) == rec["sha256"], "original Rust module changed")
    if custom is None:
        requests = ["".join(lines) for lines in probes(wire, count, seed).values()]
    else:
        requests = _batches(wire, custom)
    here = mkdir(out / "caller")
    original = rust_program(wire, raw.decode("utf-8-sig"))
    atomic(here / "original.rs", original.encode(), new=True)
    checked(["rustc", "--edition=2021", "-C", "overflow-checks=yes", "original.rs", "-o", "oracle"], here)
    require(file_hash(source) == rec["sha256"], "original Rust module changed during compilation")
    rec["oracle"] = {p: file_hash(here / p) for p in ("original.rs", "oracle")}
    plan = dict(version=1, original=["caller/oracle", os.path.relpath(source, out)], protocol="stdio",
                sources=["caller/original.rs"], cases=requests, seed=seed, timeout=180,
                port=dict(kind="app", dir="port", entry="main", operations=[f.name for f in wire.functions],
                          targets=["native", "wasm"] if target == "both" else ["native"]))
    rec["plan"] = "blood-anything.json"
    save(out / rec["plan"], plan, new=True)


def check_oracle(out: Path, record):
    require(set(record["oracle"]) == {"original.rs", "oracle"}, "missing Rust oracle metadata")
    for name, sha in record["oracle"].items():
        path = out / "caller" / name
        require(not path.is_symlink() and not path.parent.is_symlink() and file_hash(path) == sha,
                f"Rust oracle changed: {name}")


def coverage(record, observations):
    """Count actual operation responses, not process launches or requested lines."""
    methods = [f for f in record["functions"] if f.get("exported")]
    names = [m["name"] for m in methods]
    require([m["operation"] for m in methods] == list(range(len(names))) and len(names) == len(set(names)),
            "Rust operation order changed")
    return count_calls(names, observations)


def count_calls(names, observations):
    seen = Counter()
    for row in observations:
        expected = row["expected"]
        inputs = payload(row["input"], "stdio").splitlines()
        responses = un64(expected["stdout"]).splitlines()
        require(expected["exit"] == 0 and inputs and len(inputs) == len(responses), "missing Rust response")
        for request, response in zip(inputs, responses):
            token = request.partition(b" ")[0]
            require(token.isdigit() and len(token) <= 9 and int(token) < len(names), "invalid Rust dispatch")
            name = names[int(token)]
            require(response.startswith(name.encode() + b" "), "unexpected Rust operation in response")
            seen[name] += 1
    require(set(names) == seen.keys(), "missing Rust operation coverage")
    return sum(seen.values())
