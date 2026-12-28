"""Turn a trusted source selection into a new, editable Blood package.

Reading and lowering never imports user modules. Only the verification path
invokes the original compiler, source or adapters.
"""
from __future__ import annotations

import ast
from collections import Counter, defaultdict, deque
from importlib import import_module
import os
from pathlib import Path
import re

from .build import blood_sources, build, compiler_info
from .core import (ROOT, Problem, atomic, digest, file_hash, key, load, mkdir,
                   parse, require, save)
from .process import checked
from .session import Session
from .translate_cases import cases
from .translate_emit import emit
from .translate_tree import discover, language

_PARSERS = {"python": "py", "rust": "rust", "javascript": "js", "typescript": "js",
            "go": "go", "c": "c", "cpp": "c"}
_JS = {"javascript", "typescript"}
_NATIVE = {"rust", "c", "cpp", "go"}


def _functions(path, kind):
    data = path.read_bytes()
    parser = import_module(".translate_" + _PARSERS[kind], __package__)
    try:
        functions = parser.parse(data.decode("utf-8-sig"), str(path))
    except (SyntaxError, UnicodeError, RecursionError, Problem) as exc:
        return digest(data), [], f"{type(exc).__name__}: {str(exc)[:250]}"
    return digest(data), functions, None


def _dependencies(fn, local):
    return {node.func.id for stmt in fn.body for node in ast.walk(stmt)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and not getattr(node.func, "builtin", False) and node.func.id in local}


def _closure(roots, graph):
    selected = set(roots)
    work = list(selected)
    while work:
        for name in graph.get(work.pop(), ()):
            if name not in selected:
                selected.add(name)
                work.append(name)
    return selected


def _module(path, rel, prefix, wanted):
    kind = language(path)
    sha, functions, error = _functions(path, kind)
    record = dict(path=rel, language=kind, sha256=sha, functions=[])
    if error:
        record["error"] = error
    index = {fn.name: fn for fn in functions}
    counts = Counter(fn.name for fn in functions)
    names = {name: prefix + name for name in index}
    graph = {fn.name: _dependencies(fn, index) for fn in functions}
    selected = _closure(set(wanted) & index.keys(), graph) if wanted else index.keys()
    rendered, blocked, dependents = {}, {}, defaultdict(list)
    for name in sorted(selected):
        fn = index[name]
        try:
            require(not fn.reason, fn.reason)
            require(counts[name] == 1, "overloaded or duplicate source name")
            require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name), "unsupported identifier")
            rendered[name] = emit(fn, index, names, kind)
        except Problem as exc:
            blocked[name] = str(exc)
        for callee in sorted(graph[name]):
            dependents[callee].append(name)
    # A caller must never silently survive with an absent or stubbed callee.
    work = deque(blocked)
    while work:
        callee = work.popleft()
        for name in dependents[callee]:
            if name not in blocked:
                blocked[name] = f"requires unsupported helper {callee}"
                work.append(name)
    code, exports = [], {}
    for fn in functions:
        name = fn.name
        if name not in selected:
            continue
        row = dict(name=name, line=fn.line)
        record["functions"].append(row)
        if name in blocked:
            row.update(status="blocked", reason=blocked[name])
            continue
        export = name in wanted if wanted else fn.public
        symbol = names[name]
        row.update(status="emitted", symbol=symbol, exported=export, calls=sorted(graph[name]))
        definition = rendered[name]
        if export:
            exports[name] = dict(symbol=symbol, origin=fn.origin or name,
                                 params=[t for _, t in fn.params], result=fn.result)
            definition = f'@export("{symbol}")\n' + definition
        # Escape arbitrary source paths in comments, including line separators.
        location = rel.encode("unicode_escape").decode("ascii")
        code.append(f"// {location}:{fn.line}\n{definition}")
    return record, code, exports


def _write_package(port, units):
    mkdir(port)
    symbols = [spec["symbol"] for _, _, table in units for spec in table.values()]
    symbols_text = ", ".join(f'"{s}"' for s in symbols)
    ffi = f", ffi: Ffi {{ symbols: [{symbols_text}] }}" if symbols else ""
    package = 'Package { name: "translated", caps: []' + ffi + ' }\n'
    atomic(port / "package.blood", package.encode(), new=True)
    for record, code, _ in units:
        if code:
            atomic(port / record["output"], ("\n\n".join(code) + "\n").encode(), new=True)


def lower(source, out, *, functions=(), languages=None):
    """Generate a manifest and package. Do not run the input or any compiler."""
    require(not out.exists() and not out.is_symlink(), f"{out} already exists, use a new --out")
    paths = discover(source, languages=languages, exclude=out)
    require(paths, "no supported source files found")
    base = source if source.is_dir() else source.parent
    base = base.resolve()
    wanted = set(functions)
    units, records = [], []
    for path in paths:
        rel = path.relative_to(base).as_posix()
        stem = re.sub("[^a-zA-Z0-9_]", "_", path.stem)[:42]
        tag = "m_" + stem + "_" + key(rel)[:10]
        prefix = "port_" if len(paths) == 1 else tag + "_"
        record, code, table = _module(path, rel, prefix, wanted)
        records.append(record)
        if code:
            record["output"] = "port.blood" if len(paths) == 1 else tag + ".blood"
            units.append((record, code, table))
    rows = [fn for rec in records for fn in rec["functions"]]
    missing = sorted(wanted - {fn["name"] for fn in rows})
    generated = sum(fn["status"] == "emitted" for fn in rows)
    errors = sum("error" in rec for rec in records)
    partial = bool(errors or missing or generated < len(rows))
    summary = dict(version=1, status="emitted" if generated else "blocked", files=records,
                   emitted=generated, blocked=len(rows) - generated, unreadable=errors,
                   missing=missing, exports=sum(len(t) for _, _, t in units), partial=partial)
    out.mkdir(parents=True, mode=0o700)
    if generated:
        _write_package(out / "port", units)
        summary["sources"] = blood_sources(out / "port")
    save(out / "translation.json", summary, new=True)
    return base, units, summary


def _manifest(base, out, record, exports, *, label, target, custom, count, seed, low, high,
              node, records):
    from .translate_oracle import compile_oracle, crate_sources

    original = base / record["path"]
    here = mkdir(out / label)
    kind = record["language"]
    spec = dict(source=os.path.relpath(original, here), language=kind, functions=exports,
                source_sha256=record["sha256"])
    require(file_hash(original) == record["sha256"], "original changed since translation")
    if kind in _NATIVE:
        crate = crate_sources(base, original, records) if kind == "rust" else None
        if crate:
            record["crate"] = {str(file.relative_to(base)): sha for file, sha in crate.items()}
            spec["crate"] = {os.path.relpath(file, here): sha for file, sha in crate.items()}
        library = compile_oracle(original, here, kind, exports, rust_crate=crate)
        spec.update(library=library.name, library_sha256=file_hash(library))
    save(here / "spec.json", spec, new=True)
    copied = set()

    def caller(js, mode):
        file = "call.mjs" if js else "call.py"
        if file not in copied:
            atomic(here / file, (ROOT / "runtime" / file).read_bytes(), new=True)
            copied.add(file)
        return ["node" if js else "python3", str((here / file).relative_to(out)), mode]

    adapters = {}
    if target in ("native", "both"):
        adapters["native"] = caller(kind in _JS, "blood")
    if target in ("wasm", "both"):
        adapters["wasm"] = caller(True, "blood")
    # Use argv as well as the adapter's own hash checks so audit can detect
    # stale source without executing it, including when the port is elsewhere.
    inputs = [original] + [base / name for name in record.get("crate", {}) if base / name != original]
    command = caller(kind in _JS, "original") + [os.path.relpath(file, out) for file in inputs]
    tracked = [str((here / "spec.json").relative_to(out))]
    if "library" in spec:
        tracked.append(str(library.relative_to(out)))
    requests = custom if custom is not None else cases(exports, count, seed, low, high)
    require(requests and all(isinstance(batch, dict) and set(batch) == {"function", "inputs"}
                             and batch["function"] in exports and isinstance(batch["inputs"], list)
                             and batch["inputs"] for batch in requests),
            "expected a JSONL request with function and nonempty inputs for each batch")
    require({r["function"] for r in requests} == set(exports),
            "include a batch for every selected export or narrow --function")
    manifest = dict(version=1, original=command, sources=tracked, protocol="json",
                    cases=requests, seed=seed, timeout=180,
                    regressions=f"{label}/regressions",
                    port=dict(kind="library", dir="port", entry="translated",
                              node=node, adapters=adapters, calls="inputs"))
    path = out / ("blood-anything.json" if label == "caller" else label + ".json")
    save(path, manifest, new=True)
    record["plan"] = path.name
    return path


def _verify(base, out, units, report, *, target, custom, count, seed, low, high, compiler):
    selected = [(rec, exports) for rec, _, exports in units if exports]
    require(selected, "no callable exports to verify, select a function explicitly")
    if custom is not None:
        names = Counter(name for _, exports in selected for name in exports)
        require(all(isinstance(b, dict) and isinstance(b.get("function"), str)
                    and names[b["function"]] == 1 for b in custom),
                "each custom batch must name one unambiguous selected function")
    node = target != "wasm" and any(rec["language"] in _JS for rec, _ in selected)
    shared = None
    report["verified_samples"] = 0
    report["verified_exports"] = 0
    for rec, exports in selected:
        tag = "caller" if len(selected) == 1 else "caller_" + key(rec["path"])[:12]
        batch = None if custom is None else [b for b in custom if b["function"] in exports]
        path = _manifest(base, out, rec, exports, label=tag, target=target, custom=batch,
                         count=count, seed=seed, low=low, high=high, node=node, records=report["files"])
        save(out / "translation.json", report)
        session = Session.from_path(path)
        evidence = session.verify(compiler=compiler, shared=shared)
        if shared is None:
            shared = (out / evidence["directory"], evidence["build"])
        rec["evidence"] = str(session.latest.relative_to(out))
        rec["verified_samples"] = sum(len(r["input"]["inputs"]) for r in evidence["observations"])
        report["verified_samples"] += rec["verified_samples"]
        report["verified_exports"] += len(exports)
        report.update(targets=evidence["targets"], compiler=evidence["build"]["compiler"],
                      directory=evidence["directory"])
    # A later module could have changed a dependency of an earlier one.
    for rec, _ in selected:
        Session.from_path(out / rec["plan"]).audit()
    report["status"] = "sampled"


def translate(source: Path, out: Path, *, functions=(), languages=None, verify=False, check=False,
              target="native", inputs=None, count=32, seed=42, low=-16, high=16, compiler="blood"):
    out = out.parent.resolve() / out.name
    require(verify or inputs is None, "--cases requires --verify")
    custom = ([parse(line, "batch") for line in inputs.read_bytes().splitlines() if line.strip()]
              if inputs is not None else None)
    base, units, report = lower(source, out, functions=functions, languages=languages)
    if not report["emitted"] or (not verify and not check):
        return report
    report["status"] = "incomplete"
    save(out / "translation.json", report)
    try:
        if verify:
            _verify(base, out, units, report, target=target, custom=custom, count=count,
                    seed=seed, low=low, high=high, compiler=compiler)
        else:
            exe, report["compiler"] = compiler_info(compiler, out)
            checked([str(exe), "check"], out / "port", timeout=1200)
            require(blood_sources(out / "port") == report["sources"], "generated files changed")
            report["status"] = "checked"
    except Exception:
        report["status"] = "blocked"
        raise
    finally:
        save(out / "translation.json", report)
    return report


def describe(report, out):
    total = report["emitted"] + report["blocked"]
    text = [f"{report['emitted']}/{total} function bodies emitted · {len(report['files'])} source files"]
    if report["emitted"]:
        text.append(f"Blood   {out / 'port'}")
    if report["status"] == "sampled":
        text.append(f"Matched {report['verified_samples']} inputs on {', '.join(report['targets'])} "
                    f"through {report['verified_exports']} exports. Sampled agreement only.")
    elif report["status"] == "checked":
        text.append("Blood check passed. No source comparison requested.")
    elif report["emitted"]:
        text.append("Unverified. Add --verify with a fresh output directory to run trusted source.")
    gaps = [f"Missing function {name}" for name in report["missing"]]
    for rec in report["files"]:
        if "error" in rec:
            gaps.append(f"{rec['path']} · {rec['error']}")
        gaps.extend(f"{rec['path']}:{row['line']} {row['name']} · {row['reason']}"
                    for row in rec["functions"] if "reason" in row)
    text.extend(gaps[:5])
    if len(gaps) > 5:
        text.append(f"{len(gaps) - 5} more in the report")
    text.append(f"Report  {out / 'translation.json'}")
    return "\n".join(text)
