"""Turn a trusted source selection into a new, editable Blood package.

Reading and lowering never imports user modules. Only the verification path
invokes the original compiler, source or adapters.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from copy import deepcopy
from importlib import import_module
from itertools import chain
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .core import (ROOT, Failure, Problem, atomic, blood_sources, digest, file_hash, key, mkdir,
                   load, parse, path_argument, require, save, within)
from .translate_cases import cases, input_hints
from .translate_emit import TYPES, analyze_body, emit
from .translate_tagged import TAGGED, wrapper
from .translate_tree import discover, language

_PARSERS = {"python": "py", "ruby": "ruby", "rust": "rust", "javascript": "js", "typescript": "js",
            "go": "go", "c": "c", "cpp": "c", "bash": "bash"}
_JS = {"javascript", "typescript"}
_NATIVE = {"rust", "c", "cpp", "go"}


def _closure(roots, graph):
    selected = set(roots)
    work = list(selected)
    while work:
        for name in graph.get(work.pop(), ()):
            if name not in selected:
                selected.add(name)
                work.append(name)
    return selected


def _read_modules(paths, base, hints=None, node_entry=None, *, inline=None, rust_tokens=None, rust_items=None):
    """Read each source exactly once. The resolved graph never imports user code."""
    sources, records = {}, {}
    for path in paths:
        rel = path.relative_to(base).as_posix()
        raw = path.read_bytes() if inline is None else inline
        records[rel] = dict(path=rel, language=language(path), sha256=digest(raw), functions=[])
        try:
            sources[rel] = raw.decode("utf-8" if language(path) in ("python", "bash") else "utf-8-sig")
        except UnicodeError as exc:
            records[rel]["error"] = str(exc)
    if node_entry:
        from .translate_js_app import parse_command, specialize, validate_helper
        require(len(sources) == len(paths), "expected UTF-8 command sources")
        command = parse_command(sources[node_entry], node_entry)
        sources[node_entry] = command.source
        for rel in sources.keys() - {node_entry}:
            validate_helper(sources[rel], rel)
        hints = {command.name: command.params}
    links = {}
    if len(sources) > 1:
        from .translate_links import resolve
        links = resolve(sources)
        if inline is None and any(r["language"] == "rust" for r in records.values()):
            from .cargo_graph import cargo_graph
            graph = cargo_graph(base, list(records.values()))
            for rel, reason in graph.link(sources, links).items():
                records[rel]["error"] = reason
        from .translate_py import sibling_links
        for rel, text in sources.items():
            if rel.endswith(".py") and (siblings := sibling_links(rel, text, sources)):
                links[rel] = siblings
    # Only linked sources need a dependency order for return inference.
    order = list(sources)
    if links:
        from graphlib import CycleError, TopologicalSorter
        ordering = TopologicalSorter({name: {t for t, _ in links.get(name, {}).values()} for name in sources})
        try:
            ordering.prepare()
        except CycleError:
            require(not node_entry, "cyclic command imports are unsupported")
        order = []
        while ordering.is_active():
            batch = ordering.get_ready()
            order.extend(batch)
            ordering.done(*batch)
        order.extend(sorted(set(sources) - set(order)))
    parsed = {rel: [] for rel in records}
    types = {}
    for rel in order:
        if "error" in records[rel]:
            continue
        kind = records[rel]["language"]
        parser = import_module(".translate_" + _PARSERS[kind], __package__)
        kwargs = {}
        if kind == "rust" and rust_tokens is not None:
            kwargs["tokens"] = rust_tokens
        if kind == "rust" and rust_items is not None:
            kwargs["items"] = rust_items
        if hints and kind in ("python", "ruby"):
            kwargs["hints"] = hints
        if hints and kind in _JS:
            kwargs["hints"] = {name: ["utf16" if t == "str" else t for t in kinds]
                               for name, kinds in hints.items()}
        if (kind in _JS or kind == "python") and rel in links:
            kwargs["imported"] = {alias: types[ref] for alias, ref in links[rel].items()
                                  if ref in types}
        try:
            parsed[rel] = parser.parse(sources[rel], rel, **kwargs)
        except (SyntaxError, UnicodeError, RecursionError, Problem) as exc:
            records[rel]["error"] = f"{type(exc).__name__}: {str(exc)[:250]}"
            continue
        for fn in parsed[rel]:
            if not fn.reason:
                types[rel, fn.name] = fn.result
    if node_entry:
        require(all("error" not in r for r in records.values()), "invalid JavaScript command module")
        specialize(sources, parsed, links, node_entry, order)
    return records, parsed, links


def _lower_modules(paths, base, wanted, entry_file=None, hints=None, *, node=False, inline=None,
                   track_bodies=True, primary=None, prepared=None, rust_items=None):
    """Select a transitive set of real bodies. Never leave unresolved stubs."""
    records, parsed, links = prepared or _read_modules(paths, base, hints, entry_file if node else None,
                                                        inline=inline, rust_items=rust_items)
    return _emit_modules(records, parsed, links, wanted, entry_file, hints,
                         track_bodies=track_bodies, primary=primary)


def _emit_modules(records, parsed, links, wanted, entry_file=None, hints=None, *,
                  track_bodies=True, primary=None, interfaces=()):
    # An editor can supply checked sibling signatures for name resolution.
    # Only parsed bodies are emitted, even when a changed body calls a sibling.
    require(not interfaces or len(records) == 1, "expected one module for an incremental edit")
    defs, bindings, tags, output_names = {}, {}, {}, {}
    counts = Counter()
    for rel, items in parsed.items():
        stem = re.sub("[^a-zA-Z0-9_]", "_", Path(rel).stem)[:42]
        # Sync keeps the original ABI even when a directory grows or shrinks.
        default = len(records) == 1 if primary is None else rel == primary
        tags[rel] = "port" if default else "m_" + stem + "_" + key(rel)[:10]
        prefix = tags[rel] + "_"
        table = bindings[rel] = dict(links.get(rel, {}))
        for fn in chain(items, interfaces):
            ref = (rel, fn.name)
            defs[ref] = fn
            counts[ref] += 1
            table[fn.name] = ref
            output_names[ref] = prefix + fn.name

    graph, dependents, info = {}, defaultdict(list), {}
    for ref, fn in defs.items():
        scope = bindings[ref[0]]
        info[ref] = analyze_body(fn, records[ref[0]]["language"])
        callees = {scope[name] for name in info[ref].calls if name in scope}
        graph[ref] = callees
        for call in sorted(callees):
            dependents[call].append(ref)
    roots = {ref for ref in defs if (not wanted or ref[1] in wanted)
             and (entry_file is None or ref[0] == entry_file)}
    selected = _closure(roots, graph)
    blocked, rendered = {}, {}
    for rel, table in bindings.items():
        symbols = {name: defs[ref] for name, ref in table.items() if ref in defs}
        targets = {name: output_names[ref] for name, ref in table.items() if ref in defs}
        reserved = frozenset(targets.values())
        for fn in parsed[rel]:
            ref = (rel, fn.name)
            if ref not in selected:
                continue
            try:
                require(not fn.reason, fn.reason)
                require(counts[ref] == 1, "overloaded or duplicate source name")
                require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", fn.name), "unsupported identifier")
                require(all(call in defs for call in graph[ref]), "missing imported helper")
                rendered[ref] = emit(fn, symbols, targets, records[rel]["language"],
                                     reserved=reserved, info=info.pop(ref))
            except Problem as exc:
                blocked[ref] = str(exc)
    queue = deque(blocked)
    while queue:
        callee = queue.popleft()
        for caller in dependents[callee]:
            if caller not in blocked:
                blocked[caller] = f"requires unsupported helper {callee[1]}"
                queue.append(caller)

    units = []
    for rel, items in parsed.items():
        record = records[rel]
        code, exports = [], {}
        linked = {ref[0] for ref in bindings[rel].values() if ref[0] != rel}
        if linked:
            record["imports"] = sorted(linked)
        for fn in items:
            ref = (rel, fn.name)
            if ref not in selected:
                continue
            row = dict(name=fn.name, line=fn.line)
            record["functions"].append(row)
            if ref in blocked:
                row.update(status="blocked", reason=blocked[ref])
                continue
            export = ref in roots and (bool(wanted) or fn.public)
            symbol = output_names[ref]
            calls = [name if path == rel else f"{path}:{name}" for path, name in sorted(graph[ref])]
            row.update(status="emitted", symbol=symbol, exported=export, calls=calls)
            definition = rendered[ref]
            if export:
                # Sample and validate the Rust source domain even if Blood
                # exposes a wider scalar through its foreign-function ABI.
                narrow = getattr(fn, "rust_narrow", {})
                exports[fn.name] = dict(symbol=symbol, origin=fn.origin or fn.name,
                                        params=[narrow.get(n, t) for n, t in fn.params], result=fn.result)
                if record["language"] in _JS and not fn.public:
                    # Explicit -f on a module-local function. Keep public calls
                    # bound to the original export, even if that later fails.
                    exports[fn.name]["local"] = True
                if hints and fn.name in hints:
                    row.update(params=exports[fn.name]["params"], result=fn.result)
                if fn.result in TAGGED:
                    wire = "wire_" + symbol
                    exports[fn.name].update(symbol=wire, result=TAGGED[fn.result])
                    definition += "\n\n" + wrapper(fn, symbol, wire, TYPES)
                    row.update(wire_symbol=wire, result=fn.result)
                else:
                    definition = f'@export("{symbol}")\n' + definition
            location = rel.encode("unicode_escape").decode("ascii")
            code.append(f"// {location}:{fn.line}\n{definition}")
            if track_bodies:
                row["generated_sha256"] = digest(definition.encode())
        if code:
            record["output"] = tags[rel] + ".blood"
            units.append((record, code, exports))
    return list(records.values()), units


def _library_files(units):
    symbols = [spec["symbol"] for _, _, table in units for spec in table.values()]
    symbols_text = ", ".join(f'"{s}"' for s in symbols)
    ffi = f", ffi: Ffi {{ symbols: [{symbols_text}] }}" if symbols else ""
    package = 'Package { name: "translated", caps: []' + ffi + ' }\n'
    files = {"package.blood": package}
    for record, code, _ in units:
        if code:
            files[record["output"]] = "\n\n".join(code) + "\n"
    return files


def lower(source, out, *, functions=(), languages=None, app=False, paths=None, entry_file=None,
          custom=None, pending=None, primary=None, preview=False, captured=None):
    """Render one package and optionally write it. Never run input or a compiler."""
    out = out.parent.resolve() / out.name
    if not preview:
        require(not out.exists() and not out.is_symlink(), f"{out} already exists, use a new --out")
    selection = dict(file=None if source.is_dir() else source.name,
                     paths=list(map(str, paths)) if paths is not None else None,
                     languages=sorted(languages) if languages is not None else None)
    if paths is None:
        paths = discover(source, languages=selection["languages"], exclude=out)
    else:
        paths = [within(source, p) for p in selection["paths"]]
    require(paths, "no supported source files found")
    base = source if source.is_dir() else source.parent
    base = base.resolve()
    units, summary, files = _render(source, paths, base, functions, app, entry_file, custom, primary=primary)
    if primary is not None:
        selection["primary"] = primary
    summary.update(source_root=os.path.relpath(base, out), selection=selection)
    if pending:
        summary["sampling"] = pending
        if files:
            summary["pending"] = pending
    if preview:
        for record, _, exports in units:
            for row in record["functions"]:
                if row.get("exported") or row.get("entry"):
                    spec = exports[row["name"]]
                    row.update(params=spec["params"], result=row.get("result", spec["result"]))
        summary.update(preview=True, status="preview" if files else "blocked", code=files)
        return base, units, summary
    if captured is not None:
        batches, metadata = captured
        require(len(units) == 1 and units[0][0]["sha256"] == metadata["source_sha256"],
                "Rust source changed since its tests ran")
    out.mkdir(parents=True, mode=0o700)
    if captured is not None:
        from .sync_cases import pin_inputs
        record, _, exports = units[0]
        signatures = {name: fn["params"] for name, fn in exports.items()}
        pin_inputs(out, record, "json", signatures, batches)
        record["replay"]["rust_tests"] = metadata
    if files:
        package = mkdir(out / "port")
        for name, text in files.items():
            atomic(package / name, text.encode(), new=True)
        summary["sources"] = blood_sources(package)
    from .sync import generation_key
    summary["generator"] = generation_key(summary, base)
    save(out / "translation.json", summary, new=True)
    return base, units, summary


def lower_snippet(filename, data, *, functions=(), app=False, custom=None, rust_items=None):
    """Render a single virtual source. No working directory or import resolution."""
    source = Path(filename)
    units, summary, files = _render(source, [source], source.parent, functions, app, None, custom,
                                    inline=data, rust_items=rust_items)
    if files:
        summary["sources"] = {name: digest(text.encode()) for name, text in files.items()}
    return units, summary, files


def _alternatives(parsed, wanted, missing):
    """Suggest unambiguous declarations from the existing parse. Never change selection."""
    from difflib import get_close_matches

    locations = {}
    for path, functions in parsed.items():
        for fn in functions:
            name = fn.name
            if name in wanted or len(name) > 96 or not name.isidentifier():
                continue
            if name in locations or fn.reason:
                locations[name] = None
            else:
                locations[name] = dict(name=name, line=fn.line)
                if len(parsed) > 1:
                    locations[name]["file"] = path
    names = [name for name, location in locations.items() if location]
    close = get_close_matches(missing[0][:96], names, n=5)
    ordered = close + [name for name in names if name not in close][:5]
    return [locations[name] for name in ordered[:5]]


def _render(source, paths, base, functions, app, entry_file, custom, *, inline=None, primary=None, rust_items=None):
    """Use the same parser, selection, reporting and package text for files and snippets."""
    wanted = set(functions)
    node = python_argv = False
    python_entry = None
    rust_input = None
    if not app and source.suffix == ".rs" and len(paths) == 1 and source.name == paths[0].name:
        raw = source.read_bytes() if inline is None else inline
        if re.search(rb"\b(struct|impl|enum)\b|&\s*\[\s*i64\s*\]|(?:Result|Option)\s*<\s*i64", raw):
            from .rust_project import read_module, render
            rust_input = read_module(source, raw)
            if project := render(source, raw, wanted, custom, inline=inline is not None, prepared=rust_input):
                return project
    hints = {} if app else input_hints(custom, defer_width=True)
    if app:
        require(not wanted and (inline is not None or source.is_file()) and language(source) in {"python", *_JS},
                "--app expects one Python, JavaScript or TypeScript file and no --function filter")
        original = source.read_bytes() if inline is None else inline
        node = language(source) in _JS
        if node:
            from .translate_js_app import ENTRY
            require(source.suffix in (".mjs", ".js", ".mts", ".ts"), "use an ES module as the command entry")
            entry_file = source.name
            if inline is not None:
                from .translate_links import _requests
                try:
                    dependency = next(_requests(source, inline.decode("utf-8-sig")), None)
                except Problem:
                    raise Problem("inline commands require a self-contained ES module") from None
                require(dependency is None, "inline commands require a self-contained ES module")
                dependencies = {}
            else:
                from .translate_links import js_dependencies
                dependencies = js_dependencies(base, base / source.name, [])
                paths += [path for path in dependencies if path.name != "package.json"]
            wanted = {ENTRY}
        else:
            from .translate_app import parse_program
            entry, params, python_argv, sibling = parse_program(
                original.decode("utf-8"), source if inline is None else None)
            if sibling is not None:
                paths = [paths[0], sibling]
                primary = python_entry = sibling.name
            wanted = {entry}
            if "str" in params:
                hints = {entry: params}
    # The Rust lookahead also sees comments. Whether it ran must not change
    # the stack depth available to the emitter for the same scalar expression.
    prepared = rust_input[0] if rust_input is not None else None
    if wanted and not app and prepared is None:
        prepared = _read_modules(paths, base, hints, inline=inline)
    records, units = _lower_modules(paths, base, wanted, python_entry or entry_file, hints, node=node,
                                    inline=inline, track_bodies=inline is None, primary=primary,
                                    prepared=prepared, rust_items=rust_items)
    if hints and not app:
        names = Counter(fn["name"] for rec in records for fn in rec["functions"])
        require(all(names[name] == 1 for name in hints),
                "example batches require a selected, unambiguous function. For repeated names, "
                "pass one self-contained source file.")
        _check_rows(units, custom)
    if app:
        require(digest(original) == records[0]["sha256"], "application changed during translation")
    rows = [fn for rec in records for fn in rec["functions"]]
    missing = sorted(wanted - {fn["name"] for fn in rows})
    generated = sum(fn["status"] == "emitted" for fn in rows)
    errors = sum("error" in rec for rec in records)
    partial = bool(errors or missing or generated < len(rows))
    summary = dict(version=1, status="emitted" if generated else "blocked", files=records,
                   selected=sorted(wanted),
                   emitted=generated, blocked=len(rows) - generated, unreadable=errors,
                   missing=missing, exports=sum(len(t) for _, _, t in units), partial=partial)
    if missing and prepared and not errors and not app:
        if choices := _alternatives(prepared[1], wanted, missing):
            summary["available"] = choices
    if hints:
        summary["hints"] = hints
    if entry_file is not None:
        summary["entry_file"] = entry_file
    if node:
        summary["dependencies"] = {p.relative_to(base).as_posix(): sha for p, sha in dependencies.items()}
        require(all(summary["dependencies"].get(r["path"]) == r["sha256"] for r in records[1:]),
                "command dependency changed during translation")
    if app:
        require(not partial and generated and len(units[0][2]) == 1,
                next((f"{rec['path']}:{f['line']} {f['reason']}" for rec in records
                      for f in rec["functions"] if "reason" in f), "application needs an unsupported function"))
        entry, = wanted
        spec = units[0][2][entry]
        if python_entry:
            require(records[0].get("imports") == [python_entry] and units[0][0]["path"] == python_entry
                    and spec["params"] == params, "sibling command signature or binding changed")
            summary["python_module"] = Path(python_entry).stem
        summary.update(kind="app", entry=entry, arity=len(spec["params"]), app_result=spec["result"], exports=0)
        if node or python_argv:
            from .translate_argv import main_function
            summary["node_args" if node else "python_args"] = spec["params"]
            main = main_function(spec["symbol"], spec["params"], spec["result"], python=python_argv)
        else:
            from .translate_app import main_function
            main = main_function(spec["symbol"], spec["params"], spec["result"])
        if custom is not None:
            # Validate caller examples during static preview and before writing a draft.
            if node:
                from .translate_js_app import check_args
                check_args(spec["params"], custom)
            elif python_argv:
                from .translate_app import check_args
                check_args(spec["params"], custom)
            else:
                require(custom and all(isinstance(s, str) for s in custom), "expected JSONL stdin strings")
    files = {}
    if generated:
        if app:
            files["package.blood"] = 'Package { name: "translated" }\n'
            for rec, code, table in units:
                bodies = [re.sub(r'(?m)^@export\("[a-zA-Z0-9_]+"\)\n', '', body) for body in code]
                if entry in table:
                    # The generated main shares the final source marker. Sync must
                    # keep that whole span together, including any local edits.
                    bodies[-1] += "\n\n" + main
                if inline is None:
                    emitted = (fn for fn in rec["functions"] if fn["status"] == "emitted")
                    for fn, block in zip(emitted, bodies, strict=True):
                        fn["generated_sha256"] = digest(block.split("\n", 1)[1].encode())
                files[rec["output"]] = "\n\n".join(bodies) + "\n"
            for row in rows:
                row["entry"] = bool(row.get("exported"))
                row["exported"] = False
        else:
            files = _library_files(units)
    return units, summary, files


def _manifest(base, out, record, exports, *, label, target, custom, count, seed, low, high,
              node, records, rust_cache=None, graph=None, draft=None):
    from .translate_oracle import compile_oracle, crate_sources

    original = base / record["path"]
    here = mkdir(out / label)
    kind = record["language"]
    spec = dict(source=os.path.relpath(original, here), language=kind, functions=exports,
                source_sha256=record["sha256"])
    require(file_hash(original) == record["sha256"], "original changed since translation")
    linked = {}
    if kind in _NATIVE:
        crate = crate_sources(base, original, records, graph=graph) if kind == "rust" else None
        if crate:
            record["crate"] = {str(file.relative_to(base)): sha for file, sha in crate.items()}
            spec["crate"] = {os.path.relpath(file, here): sha for file, sha in crate.items()}
        extra = {"rust_cache": rust_cache} if crate and rust_cache is not None else {}
        library = compile_oracle(original, here, kind, exports, rust_crate=crate, dependencies=linked, **extra)
        spec.update(library=library.name, library_sha256=file_hash(library))
    elif kind in _JS:
        from .translate_links import js_dependencies
        absent = set()
        linked = js_dependencies(base, original, records, absent=absent)
        spec["absent_packages"] = [os.path.relpath(p, here) for p in sorted(absent)]
    elif kind == "python":
        from .translate_py import dependencies
        linked = dependencies(original, {base / r["path"]: r["sha256"] for r in records})
    if linked:
        record["dependencies"] = {os.path.relpath(p, base): linked[p] for p in sorted(linked)}
        spec["imports"] = {os.path.relpath(p, here): linked[p] for p in sorted(linked)}
    save(here / "spec.json", spec, new=True)
    copied = set()

    def caller(js, mode):
        if mode == "original" and kind == "ruby":
            program, file = "ruby", "call.rb"
        else:
            program, file = ("node", "call.mjs") if js else ("python3", "call.py")
        if file not in copied:
            atomic(here / file, (ROOT / "runtime" / file).read_bytes(), new=True)
            copied.add(file)
        return [program, str((here / file).relative_to(out)), mode]

    adapters = {}
    if target in ("native", "both"):
        adapters["native"] = caller(kind in _JS, "blood")
    if target in ("wasm", "both"):
        adapters["wasm"] = caller(True, "blood")
    # Use argv as well as the adapter's own hash checks so audit can detect
    # stale source without executing it, including when the port is elsewhere.
    inputs = [original, *sorted(linked)] + [base / name for name in record.get("crate", {}) if base / name != original]
    command = caller(kind in _JS, "original") + [os.path.relpath(file, out) for file in inputs]
    tracked = [str((here / "spec.json").relative_to(out))]
    if any(fn["result"] == "strings" for fn in exports.values()):
        tracked.append("port.mjs")
    if "library" in spec:
        tracked.append(str(library.relative_to(out)))
    requests = custom if custom is not None else cases(exports, count, seed, low, high)
    if "replay" in record:
        from .sync_cases import replay_cases
        requests = replay_cases(draft or out, record, requests, protocol="json", functions=exports)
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
    tests = record.get("replay", {}).get("rust_tests", {})
    if "boundary" in tests:
        require("native" in adapters, "this Rust test capture needs its native bridge")
        manifest["rust_suite"] = tests
    if custom is None:
        manifest["domain"] = {"type": "calls", "min": low, "max": high,
                              "functions": {name: fn["params"] for name, fn in exports.items()}}
    path = out / ("blood-anything.json" if label == "caller" else label + ".json")
    save(path, manifest, new=True)
    record["plan"] = path.name
    return path


def _check_rows(units, batches):
    """Check inputs against resolved signatures before compiling or running any user code."""
    from .runtime.call import arguments

    for _, _, exports in units:
        for batch in batches:
            fn = exports.get(batch["function"])
            if fn is None:
                continue
            for index, row in enumerate(batch["inputs"], 1):
                try:
                    arguments(fn["params"], row)
                except (TypeError, ValueError) as exc:
                    raise Problem(f"{batch['function']} row {index}: {exc}") from exc


def _prepare(base, out, units, report, *, target, custom, count, seed, low, high, draft=None):
    """Configure every selected module before running any comparisons."""
    if report.get("kind") == "module":
        from .rust_project import prepare
        return prepare(base, out, units, target, custom, count, seed, low, high)
    if report.get("kind") == "app":
        require(target != "wasm", "choose native or both for applications")
        rec = report["files"][0]
        original = base / rec["path"]
        require(file_hash(original) == rec["sha256"], "application source changed")
        port = dict(kind="app", dir="port", entry="main",
                    targets=["native", "wasm"] if target == "both" else ["native"])
        requests = custom
        if "python_module" in report:
            port["python_module"] = report["python_module"]
        if "node_args" in report or "python_args" in report:
            if "node_args" in report:
                from .translate_js_app import check_args, sample_args
                from .translate_links import js_dependencies
                params = port["node_args"] = report["node_args"]
                dependencies = js_dependencies(base, original, report["files"])
                require({p.relative_to(base).as_posix(): h for p, h in dependencies.items()} == report["dependencies"],
                        "application imports changed")
                program = "node"
            else:
                from .translate_app import check_args, sample_args
                params = port["python_args"] = report["python_args"]
                program = "python3"
            if requests is None:
                requests = sample_args(params, count, seed, low, high)
            check_args(params, requests)
            protocol = "argv"
        else:
            if requests is None:
                batch, = cases(units[0][2], count, seed, low, high)
                # Each Python input() consumes one line. Keep CR and NUL on the wire.
                requests = ["".join(str(v).replace("\n", "␊") + "\n" for v in row)
                            for row in batch["inputs"]]
            require(requests and all(isinstance(s, str) for s in requests), "expected JSONL stdin strings")
            program, protocol = "python3", "stdio"
        if "replay" in rec:
            from .sync_cases import replay_cases
            requests = replay_cases(draft or out, rec, requests, protocol=protocol)
            if protocol == "argv":
                check_args(params, requests)
        plan = dict(version=1, original=[program, os.path.relpath(original, out)], protocol=protocol,
                    cases=requests, timeout=180, port=port)
        save(out / "blood-anything.json", plan, new=True)
        rec["plan"] = "blood-anything.json"
        return

    selected = [(rec, exports) for rec, _, exports in units if exports]
    require(selected, "no callable exports to verify, select a function explicitly")
    if custom is not None:
        input_hints(custom, defer_width=True)
        names = Counter(name for _, exports in selected for name in exports)
        require(all(isinstance(b, dict) and isinstance(b.get("function"), str)
                    and names[b["function"]] == 1 for b in custom)
                and {b["function"] for b in custom} == set(names),
                "supply batches for every selected export, each with one unambiguous name. "
                "For repeated names, translate one self-contained source file.")
        _check_rows(units, custom)
    js = any(rec["language"] in _JS for rec, _ in selected)
    if js:
        atomic(out / "port.mjs", (ROOT / "runtime" / "port.mjs").read_bytes(), new=True)
    graph, rust_cache = None, None
    if sum(r["language"] == "rust" for r, _ in selected) > 1:
        from .cargo_graph import cargo_graph
        graph = cargo_graph(base, report["files"])
        rust_cache = {}
    for rec, exports in selected:
        from .translate_plans import caller_label
        tag = caller_label(rec, len(selected) > 1)
        batch = None if custom is None else [b for b in custom if b["function"] in exports]
        _manifest(base, out, rec, exports, label=tag, target=target, custom=batch,
                  count=count, seed=seed, low=low, high=high, node=js and target != "wasm",
                  records=report["files"], rust_cache=rust_cache, graph=graph, draft=draft)


def _draft_sources(out, report, *, preparing=False):
    """Cover every selected file, including helpers and skipped siblings on replay."""
    require("source_root" in report, "this draft predates in-place verification, use translate --verify")
    base = (out / report["source_root"]).resolve()
    paths = []
    for rec in report["files"]:
        src = within(base, rec["path"])
        require(not any(p.startswith(".env") for p in src.parts)
                and src.is_file() and file_hash(src) == rec["sha256"],
                f"stale draft, original changed: {rec['path']}")
        paths.append(src)
    from .translate_links import check_js_draft
    check_js_draft(base, report)
    if "python_module" in report:
        from .translate_app import sibling
        require(len(paths) == 2 and sibling(paths[0], report["python_module"]) == paths[1],
                "stale Python command import")
    if not preparing:
        from .sync_cases import bind_replays
        bind_replays(out, report, report["files"])
    if "generator" in report:
        from .sync import check_cargo_inputs
        check_cargo_inputs(base, report)
    return base, paths


def _replay(out, report, compiler, budget=40, fresh=None, seed=None, *, pair=None):
    """Verify the editable port in place. A project shares one native and Wasm build."""
    from .session import Session

    from .translate_plans import callers

    selected = callers(out, report)
    app = report.get("kind") == "app"
    shared = None
    report.pop("rust_suite", None)
    report.update(status="incomplete", verified_samples=0, verified_exports=0, generated_samples=0)
    for rec, expected in selected:
        session = Session.from_path(expected.path)
        require(session.plan == expected.plan, "caller plan changed during verification")
        if pair:
            comparison, evidence = pair.verify(session, budget=budget, fresh=fresh, seed=seed)
            rec["comparison"] = key(comparison)
        else:
            evidence = session.verify(compiler=compiler, shared=shared, budget=budget, fresh=fresh, seed=seed)
            if shared is None:
                shared = (out / evidence["directory"], evidence["build"])
        rec["evidence"] = str(session.latest.relative_to(out))
        observations = evidence["observations"]
        if "rust_suite" in evidence:
            live = evidence["rust_suite"]
            report["rust_suite"] = {k: v for k, v in live.items() if k != "order"}
        if report.get("kind") == "module":
            from .rust_project import coverage
            rec["verified_samples"] = coverage(rec, observations)
            report["verified_exports"] += sum(bool(f.get("exported")) for f in rec["functions"])
        elif app:
            rec["verified_samples"] = len(observations)
        else:
            exports = {r["name"] for r in rec["functions"] if r.get("exported")}
            seen = {r["input"]["function"] for r in observations if r["expected"]["exit"] == 0}
            require(seen == exports, f"missing or unexpected export in {rec['plan']}")
            report["verified_exports"] += len(exports)
            report["generated_samples"] += sum(len(r["input"]["inputs"]) for r in observations
                                               if r["source"] == "generated")
            rec["verified_samples"] = sum(len(r["input"]["inputs"]) for r in observations)
        report["verified_samples"] += rec["verified_samples"]
        report.update(targets=evidence["targets"], compiler=evidence["build"]["compiler"],
                      directory=evidence["directory"], verified_sources=evidence["build"]["sources"])
    # A later module could have changed a dependency of an earlier one.
    for rec, session in callers(out, report):
        current = session.audit()
        if pair:
            from .matrix import audit_pair
            audit_pair(session, current, rec["comparison"])
    _draft_sources(out, report)
    report.pop("comparison_pending", None)
    if pair:
        report["compilers"] = [info["version"] for _, info in pair.compilers]
    report["status"] = "sampled"


def _prepare_plans(base, out, units, report, fresh, options):
    # Keep paths relative to a sibling of the final directory. A failed
    # compiler or invalid batch must leave the edited draft retryable.
    require(not base.is_relative_to(out), "source cannot be inside the translation output")
    staged_units, staged = deepcopy((units, report))
    with TemporaryDirectory(prefix=".ba-callers-", dir=out.parent) as scratch:
        stage = Path(scratch)
        _prepare(base, stage, staged_units, staged, draft=out, **options)
        if fresh:
            from .session import Session
            for rec in staged["files"]:
                if "plan" in rec:
                    session = Session.from_path(stage / rec["plan"], read_only=True)
                    session.preflight_fresh(fresh, options.get("seed"))
        for child in stage.iterdir():
            dest = out / child.name
            require(not dest.exists() and not dest.is_symlink(), f"kept existing {dest}")
        for child in sorted(stage.rglob("*")):
            dest = out / child.relative_to(stage)
            if child.is_dir():
                dest.mkdir(mode=0o700)
            else:
                os.link(child, dest)
    report["files"] = staged["files"]
    report.pop("pending", None)
    for rec in report["files"]:
        if "plan" in rec:
            rec["plan_sha256"] = file_hash(out / rec["plan"])


def _verify(base, out, units, report, *, compiler, budget=40, fresh=None, against=None, **options):
    # Resolve both binaries before committing a new plan or changing a previous verdict.
    pair = None
    if against is not None:
        from .matrix import CompilerPair
        pair = CompilerPair(out, against, compiler)
    # Validate all requested cases before changing the draft's saved state.
    if units is not None:
        _prepare_plans(base, out, units, report, fresh, options)
    report["status"] = "incomplete"
    report.pop("difference", None)
    report.pop("compilers", None)
    if pair:
        report["comparison_pending"] = True
    for rec in report["files"]:
        rec.pop("comparison", None)
    save(out / "translation.json", report)
    try:
        _replay(out, report, compiler, budget, fresh, options.get("seed"), pair=pair)
    except Failure as exc:
        report["status"] = "mismatch"
        report["difference"] = exc.report["difference"]
        raise
    except Exception:
        report["status"] = "blocked"
        raise
    finally:
        save(out / "translation.json", report)
    return report


def _case_path(inputs):
    """Resolve a CLI case file once for both reading and subsequent suggestions."""
    if inputs is None:
        return None
    # relpath would collapse link/.. before following the directory link.
    try:
        return inputs.resolve(strict=True)
    except RuntimeError as exc:  # Symlink loop on Python 3.11 and 3.12.
        raise Problem("cannot resolve case file") from exc


def _batches(inputs):
    if inputs is None:
        return None
    return [parse(line, "batch") for line in inputs.read_bytes().splitlines() if line.strip()]


def _sampling(out, target, inputs, count, seed, low, high):
    # Keep requested options for suggestions only, never the compiler or case contents.
    pending = {"target": target} if target != "native" else {}
    if inputs is not None:
        pending["cases"] = os.path.relpath(inputs, out)
    else:
        from .runtime.call import SAFE
        require(1 <= count <= 10000, "sample count must be 1..10000")
        require(-SAFE <= low <= high <= SAFE, "sample bounds must be ordered JSON-safe integers")
        for name, value, default in (("count", count, 32), ("min", low, -16),
                                     ("max", high, 16), ("seed", seed, 42)):
            if value != default:
                pending[name] = value
    return pending


def verify_draft(out: Path, *, target=None, inputs=None, count=None, seed=None, low=None, high=None,
                 compiler="blood", budget=40, fresh=None, against=None):
    """Prepare and verify an existing translation without regenerating any Blood files."""
    require(not out.is_symlink(), "expected a translation directory, not a symlink")
    out = out.resolve()
    path = out / "translation.json"
    require(path.is_file() and not path.is_symlink(), f"expected a draft with {path.name} in {out}")
    report = load(path)
    require(isinstance(report, dict) and report.get("version") == 1 and report.get("emitted")
            and report.get("files"), "expected a translation with emitted functions")
    blood_sources(within(out, "port"))
    prepared = any("plan" in r for r in report["files"])
    base, paths = _draft_sources(out, report, preparing=not prepared)
    if fresh:
        require(1 <= fresh <= 10000, "fresh sample count must be 1..10000")
        require(report.get("kind") not in ("app", "module") and inputs is None,
                "--fresh requires a library with generated inputs, not custom cases or an application")
    if prepared:
        require(all(v is None for v in (inputs, count, low, high)) and (seed is None or fresh),
                "this translation already has inputs. Use --fresh N with --seed to add new rows.")
        from .translate_plans import callers
        for _, session in callers(out, report):
            require(not fresh or session.plan.get("domain", {}).get("type") == "calls",
                    "--fresh needs a library translated with generated inputs and sample bounds")
            targets = list(session.port.get("adapters", session.port.get("targets", [])))
            require(target is None or targets == (["native", "wasm"] if target == "both" else [target]),
                    "this translation already has targets, replay without --target")
            # A stale sibling must not cause execution or evidence writes for any other caller.
            if session.baseline.exists():
                session._recording()
            else:
                session.inputs()
            session.candidate()
            session.preflight_fresh(fresh, seed)
        return _verify(None, out, None, report, compiler=compiler, budget=budget, fresh=fresh, seed=seed,
                       against=against)

    hints = report.get("hints", {})
    require(isinstance(hints, dict) and all(isinstance(t, list) and all(isinstance(k, str) for k in t)
                                            for t in hints.values()), "invalid translation hints")
    node = report.get("kind") == "app" and language(paths[0]) in _JS
    if report.get("kind") == "module":
        from .rust_project import render
        require(len(paths) == 1 and paths[0].suffix == ".rs", "expected one standalone Rust module")
        raw = paths[0].read_bytes()
        project = render(paths[0], raw, set(report["selected"]), None, inline=False)
        require(project is not None, "Rust module signature changed, review the draft")
        units, rebuilt, _ = project
        records = rebuilt["files"]
    else:
        owner = report["python_module"] + ".py" if "python_module" in report else report.get("entry_file")
        records, units = _lower_modules(paths, base, set(report.get("selected", [])),
                                        owner, hints, node=node,
                                        track_bodies="selection" in report,
                                        primary=report.get("selection", {}).get("primary"))
    if node:
        from .translate_js_app import ENTRY
        require("python_args" not in report and report["entry_file"] == records[0]["path"] and report["entry"] == ENTRY
                and units and ENTRY in units[0][2] and units[0][2][ENTRY]["params"] == report["node_args"],
                "application signature changed")
    elif report.get("kind") == "app":
        from .translate_app import parse_program
        require("node_args" not in report, "expected a Python application")
        entry, params, argv, sibling = parse_program(paths[0].read_text(encoding="utf-8"), paths[0])
        require(paths[1:] == ([sibling] if sibling else []) and report.get("python_module") ==
                (sibling.stem if sibling else None), "Python application imports changed")
        require(argv == ("python_args" in report) and (not argv or params == report["python_args"])
                and entry == report["entry"] and report["arity"] == len(params)
                and hints == ({entry: params} if "str" in params else {})
                and units and list(units[0][2]) == [entry] and units[0][2][entry]["params"] == params,
                "application signature changed")
    # Check caller signatures before reattaching inputs to regenerated records.
    from .sync_cases import bind_replays
    bind_replays(out, report, records)
    if report.get("kind") != "app":
        require(records == report["files"], "translation metadata changed, review the draft")
        report["files"] = records
    target = target or "native"
    count, seed = 32 if count is None else count, 42 if seed is None else seed
    low, high = -16 if low is None else low, 16 if high is None else high
    inputs = _case_path(inputs)
    report["sampling"] = _sampling(out, target, inputs, count, seed, low, high)
    return _verify(base, out, units, report, target=target, custom=_batches(inputs),
                   count=count, seed=seed, low=low, high=high,
                   compiler=compiler, budget=budget, fresh=fresh, against=against)


def translate(source: Path, out: Path, *, functions=(), languages=None, verify=False, check=False, app=False,
              target="native", inputs=None, count=32, seed=42, low=-16, high=16, compiler="blood", preview=False,
              rust_tests=False):
    require(not preview or not (check or verify), "--preview cannot run --check or --verify")
    out = out.parent.resolve() / out.name
    require(not app or target != "wasm", "choose native or both for applications")
    inputs = _case_path(inputs)
    custom = _batches(inputs)
    pending = _sampling(out, target, inputs, count, seed, low, high)
    captured = None
    if rust_tests:
        from .rust_tests import capture
        require(verify and not (check or app or preview), "--rust-tests requires translate --verify on a library")
        require(source.suffix == ".rs" and source.is_file() and not source.is_symlink(),
                "--rust-tests requires one standalone Rust source file")
        require(not out.exists() and not out.is_symlink(), f"{out} already exists, use a new --out")
        # Never leave a draft which can silently fall back to generated cases
        # if capture fails. Resolve the selection without writing anything.
        base, units, previewed = lower(source, out, functions=functions, languages=languages,
                                      custom=custom, preview=True)
        require(not previewed["missing"] and previewed.get("kind", "library") == "library"
                and len(units) == 1 and units[0][2],
                "select callable top-level Rust functions with -f before running tests")
        record, _, exports = units[0]
        require(set(functions) <= exports.keys(),
                "some requested functions cannot be observed. Inspect translate --preview first.")
        require(custom is None or {batch["function"] for batch in custom} == exports.keys(),
                "supply batches for every selected export before running Rust tests")
        captured = capture(base / record["path"], record, exports, native=target != "wasm")
    base, units, report = lower(source, out, functions=functions, languages=languages,
                                app=app, custom=custom, pending=pending, preview=preview, captured=captured)
    # Keep any useful bodies but never run an implicit check on a different selection.
    if report["missing"] or not report["emitted"] or (not verify and not check):
        return report
    if verify:
        return _verify(base, out, units, report, target=target, custom=custom, count=count,
                       seed=seed, low=low, high=high, compiler=compiler)
    from .build import _compiler_env, compiler_info
    from .process import checked
    try:
        exe, report["compiler"] = compiler_info(compiler, out)
        checked([str(exe), "check"], out / "port", timeout=1200, env=_compiler_env(None, out / "port"))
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
    if report["missing"]:
        text = [f"Selection incomplete · {report['emitted']} emitted · {len(report['missing'])} missing"]
    else:
        text = [f"{report['emitted']}/{total} function bodies emitted · {len(report['files'])} source files"]
    if report["emitted"]:
        text.append(f"Blood   {out / 'port'}")
    if report["status"] == "sampled":
        replay = report["files"][0].get("replay", {})
        if tests := replay.get("rust_tests"):
            text.append(f"Captured from Rust tests   {tests['passed']} passed · {tests['ignored']} ignored · "
                        f"{tests['calls']} calls · {replay['count']} distinct inputs retained")
            if live := report.get("rust_suite"):
                text.append(f"Rust suite through native Blood   {live['passed']} passed · "
                            f"{live['calls']} calls across the bridge")
            else:
                text.append("Replayed the inputs only. No native Rust suite substitution.")
        label = "Rust operations" if report.get("kind") == "module" else "exports"
        scope = "the application" if report.get("kind") == "app" else f"{report['verified_exports']} {label}"
        extra = f" including {report['generated_samples']} fresh rows" if report.get("generated_samples") else ""
        text.append(f"Matched {report['verified_samples']} inputs{extra} on {', '.join(report['targets'])} "
                    f"through {scope}. Sampled agreement only.")
        if report.get("compilers"):
            text.append("Compared  " + " → ".join(report["compilers"]))
    elif report["status"] == "checked":
        text.append("Blood check passed. No source comparison requested.")
    elif report["emitted"]:
        text.append("Unverified. Check trusted code before switching.")
    gaps = [f"Missing function {name}" for name in report["missing"]]
    for rec in report["files"]:
        if "error" in rec:
            gaps.append(f"{rec['path']} · {rec['error']}")
        gaps.extend(f"{rec['path']}:{row['line']} {row['name']} · {row['reason']}"
                    for row in rec["functions"] if "reason" in row)
    text.extend(gaps[:5])
    if report.get("available"):
        text.append("Try -f with a source name  " + ", ".join(row["name"] for row in report["available"]))
    if len(gaps) > 5:
        text.append(f"{len(gaps) - 5} more in the report")
    text.append(f"Report  {out / 'translation.json'}")
    from shlex import quote
    plans = [r["plan"] for r in report["files"] if "plan" in r]
    if report["status"] == "sampled" and report.get("compilers"):
        text.append(f"Inspect both builds   blood-anything status {quote(path_argument(out))}")
    elif report["status"] == "sampled" and len(plans) == 1:
        text.append(f"Audit   blood-anything audit --plan {quote(path_argument(out / plans[0]))}")
    elif not plans and not report["missing"] and (report.get("exports") or report.get("kind") == "app"):
        from .agent import selection_hint, verification_command
        if not selection_hint(report):
            text.append("Verify trusted source   " + verification_command(out, report.get("pending")))
    return "\n".join(text)
