"""Workload attribution and costed cuts through the measured call graph."""
from __future__ import annotations

import ast
import collections
import os
from pathlib import Path
import pstats
import re
import tempfile
from urllib.parse import unquote, urlparse

from .core import digest, load, require
from .process import observe

LANGS = {".py": "Python", ".c": "C", ".cpp": "C++", ".cc": "C++", ".cxx": "C++",
         ".go": "Go", ".rs": "Rust", ".ts": "TypeScript", ".mts": "TypeScript",
         ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
         ".rb": "Ruby", ".java": "Java", ".swift": "Swift", ".blood": "Blood",
         ".h": "C/C++", ".hpp": "C++", ".cs": "C#", ".kt": "Kotlin",
         ".php": "PHP", ".lua": "Lua", ".zig": "Zig", ".sh": "Shell"}
IGNORE = {"node_modules", "vendor", "target", "dist", "build", "out", "coverage",
          "__pycache__", "venv", "env", "site-packages"}
IMPORT = re.compile(r'''(?:from\s+|require\(\s*|import\s*(?:\(\s*)?|#include\s*)["'<]([^"'>]+)|^\s*(?:use|mod)\s+([\w:]+)''', re.M)
RISK = re.compile(r"\b(?:fetch|fs|socket|connect|open|readFile|random|time|Date|exec|unsafe|global|eval|async|threading|os\.|sys\.)\b")


def inventory(root, excluded=()):
    result = {}
    skipped = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE and not d.startswith(".")
                         and not (Path(folder) / d).is_symlink()
                         and (Path(folder) / d).relative_to(root).as_posix() not in excluded)
        for name in sorted(files):
            path = Path(folder) / name
            if path.suffix not in LANGS or path.is_symlink() or name.startswith("."):
                continue
            rel = path.relative_to(root).as_posix()
            if path.stat().st_size > 1_000_000 or len(result) >= 2000:
                skipped.append(rel)
                continue
            raw = path.read_bytes()
            source = raw.decode(errors="replace")
            imports = []
            functions = {}
            if path.suffix == ".py":
                try:
                    for n in ast.walk(ast.parse(source)):
                        if isinstance(n, ast.Import):
                            imports.extend(item.name for item in n.names)
                        elif isinstance(n, ast.ImportFrom):
                            imports.append("." * n.level + (n.module or ""))
                        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            functions[str(n.lineno)] = (n.end_lineno or n.lineno) - n.lineno + 1
                except (SyntaxError, ValueError):
                    skipped.append(rel)
            else:
                imports = [a or b for a, b in IMPORT.findall(source)]
                if path.suffix == ".go":
                    imports += re.findall(r'^\s*(?:import\s+)?"([\w./-]+)"\s*$', source, re.M)
            lines = source.splitlines()
            result[rel] = dict(language=LANGS[path.suffix], imports=sorted(set(imports)), sha256=digest(raw),
                               lines=len(lines), spans=functions,
                               effects=[i for i, s in enumerate(lines, 1) if RISK.search(s)])
    for rel, info in result.items():
        dependencies = set()
        for name in info["imports"]:
            if info["language"] == "Python":
                parent = Path(rel).parent if name.startswith(".") else Path()
                base = (parent / name.lstrip(".").replace(".", "/")).as_posix()
                options = [base + ".py", base + "/__init__.py", str(Path(rel).parent / (base + ".py"))]
            else:
                base = os.path.normpath(Path(rel).parent / name.replace("::", "/"))
                options = [base] + [base + ext for ext in (".ts", ".js", ".mjs", ".rs", "/index.js")]
            dependencies.update(option for option in options if option in result and option != rel)
        info["local"] = sorted(dependencies)
    return {"files": result, "skipped": skipped, "languages": dict(collections.Counter(
        v["language"] for v in result.values()))}


def _relative(root, path):
    path = (root / path).resolve()
    if path.is_relative_to(root) and path.is_file():
        return path.relative_to(root).as_posix()


def _node(file, line, name):
    return f"{file}:{line}:{name}"


def _python(root, output, files):
    stats = pstats.Stats(str(output))
    nodes, edges, keys = {}, collections.Counter(), {}
    for signature, (_, count, own, cumulative, _) in stats.stats.items():
        path, line, name = signature
        file = _relative(root, path)
        if file not in files or name.startswith("<"):
            continue
        ident = _node(file, line, name)
        nodes[ident] = dict(file=file, line=line, name=name, calls=count,
                            ms=own * 1000, inclusive_ms=cumulative * 1000)
        keys[signature] = ident
    for signature, (_, _, own, _, callers) in stats.stats.items():
        if signature in keys:
            # Stats stores primitive then total calls on a node, but cProfile's
            # caller tuple records total calls first. Recursion exposes the difference.
            for caller, (count, _, *_) in callers.items():
                if caller in keys:
                    edges[keys[caller], keys[signature]] += count
        elif signature[0] == "~":
            # Time in directly called primitives belongs to the caller, once.
            for caller, (_, _, elapsed, _) in callers.items():
                if caller in keys:
                    nodes[keys[caller]]["ms"] += elapsed * 1000
    return nodes, edges, stats.total_tt * 1000


def _v8(root, folder, files):
    profiles = list(folder.glob("*.cpuprofile"))
    require(len(profiles) == 1, "expected one V8 profile, use --plain for workers or child processes")
    report = load(profiles[0])
    calls = collections.Counter()
    for coverage in folder.glob("coverage-*.json"):
        for script in load(coverage)["result"]:
            for f in script["functions"]:
                if f["functionName"]:
                    calls[script["url"], f["functionName"]] += f["ranges"][0]["count"]
    nodes, parents, keys = {}, {}, {}
    for n in report["nodes"]:
        for child in n.get("children", []):
            parents[child] = n["id"]
        frame = n["callFrame"]
        url, name = frame["url"], frame["functionName"]
        if not name or not url.startswith("file:"):
            continue
        file = _relative(root, unquote(urlparse(url).path))
        if file not in files:
            continue
        line = frame["lineNumber"] + 1
        ident = keys[n["id"]] = _node(file, line, name)
        nodes[ident] = dict(file=file, line=line, name=name, calls=calls.get((url, name)),
                            ms=0.0, inclusive_ms=0.0)
    edges = collections.Counter()
    for n, us in zip(report["samples"], report["timeDeltas"]):
        stack = []
        while n:
            if n in keys and keys[n] not in stack:
                stack.append(keys[n])
            n = parents.get(n)
        if stack:
            nodes[stack[0]]["ms"] += max(0, us) / 1000
            for item in stack:
                nodes[item]["inclusive_ms"] += max(0, us) / 1000
            for child, parent in zip(stack, stack[1:]):
                edges[parent, child] += 1
    # A sampled stack shows a relationship, not its exact invocation count.
    return nodes, edges, sum(max(0, x) for x in report["timeDeltas"]) / 1000


def _assumptions(kernel, boundary_us, target):
    require(1 < kernel <= 1000 and 0 <= boundary_us <= 1_000_000, "invalid cost assumptions")
    require(type(target) in (int, float) and 1 <= target <= 1000, "invalid speed target")


def rank(nodes, edges, total, files, *, boundary_us=1.0, kernel=4.0, sampled=False, target=1.1):
    _assumptions(kernel, boundary_us, target)
    if total <= 0:
        return []
    hottest = set(sorted(nodes, key=lambda i: (-nodes[i]["ms"], i))[:80])
    outgoing = collections.defaultdict(set)
    incoming = collections.defaultdict(set)
    for a, b in edges:
        if a != b:
            outgoing[a].add(b)
            incoming[b].add(a)
    groups = {frozenset([name]) for name in hottest}
    for parent, children in outgoing.items():
        if parent not in hottest and not children & hottest:
            continue
        direct = sorted(children, key=lambda k: (-nodes[k]["ms"], k))[:5]
        for child in direct:
            groups.add(frozenset((parent, child)))
        groups.add(frozenset([parent, *direct]))
        deep = {parent, *direct}
        deep.update(i for c in direct for i in outgoing.get(c, ()) if i in hottest)
        if len(deep) <= 8:
            groups.add(frozenset(deep))
    answers = []
    for members in sorted(groups, key=lambda group: sorted(group)):
        calls = sum(nodes[k]["calls"] or 0 for k in members)
        internal = 0 if sampled else sum(edges.get((k, k), 0) for k in members)
        crossings = 0
        unknown = any(nodes[k]["calls"] is None for k in members)
        for caller in members:
            for callee in outgoing[caller]:
                if sampled:
                    # Charge a child to its parent only when no other parent was observed.
                    attributable = len(incoming[callee]) == 1 and nodes[callee]["calls"] is not None
                    if not attributable and callee not in members:
                        unknown = True
                    n = nodes[callee]["calls"] if attributable else 0
                else:
                    n = edges[caller, callee]
                if callee in members:
                    internal += n
                else:
                    crossings += n
        entries = max(1, calls - internal)
        cut = entries + crossings
        cost = cut * boundary_us / 1000
        own = min(total, sum(nodes[i]["ms"] for i in sorted(members)))
        share = own / total
        if own <= 0:
            continue
        lines, risks, modules = 0, set(), set()
        for name in members:
            node = nodes[name]
            file, line = node["file"], node["line"]
            modules.add(file)
            meta = files[file]
            span = meta["spans"].get(str(line), max(1, min(35, meta["lines"] - line + 1)))
            lines += span
            if any(line <= at < line + span for at in meta["effects"]):
                risks.add("possible I/O, shared state or nondeterminism")
        if crossings:
            risks.add("calls outside the group")
        if unknown:
            risks.add("missing call counts")
        if len(modules) > 1:
            risks.add("multiple source files")
        kernel_saving = own * (1 - 1 / kernel)
        # The remaining time after accounting for the target must cover all
        # entries and callbacks. This is a budget, not a measured bridge cost.
        headroom = kernel_saving - total * (1 - 1 / target)
        budget = None if unknown else max(0.0, 1000 * headroom / cut)
        saved = kernel_saving - cost
        gain = total / (total - saved)
        complexity = 1 + lines / 150 + (len(members) - 1) * .12 + len(risks) * .35
        score = min(0, saved) + max(0, saved) / complexity
        answers.append(dict(members=sorted(members), self_ms=own, share=share,
                            ceiling=None if share >= 1 else 1 / (1 - share),
                            crossings=None if unknown else cut, internal_calls=internal,
                            max_crossing_us=budget, clears_target=None if unknown else gain > target,
                            boundary_ms=None if unknown else cost, estimated_lines=lines,
                            risks=sorted(risks), modeled_speedup=None if unknown else gain,
                            priority=score if not unknown else 0))
    return sorted(answers, key=lambda row: (row["clears_target"] is not True, -row["priority"],
                                            -row["self_ms"], row["members"]))


def profile(cmd, root, value, protocol, *, plain=False, timeout=60, boundary_us=1,
            kernel=4, target=1.1, excluded=(), allowed=(0,), scratch=False):
    _assumptions(kernel, boundary_us, target)
    # Match the physical filenames reported by cProfile and V8 even when
    # the project was entered through a symlink such as /var on macOS.
    root = Path(root).resolve()
    repo = inventory(root, excluded)
    name = Path(cmd[0]).name
    with tempfile.TemporaryDirectory(prefix="ba-profile-") as temp:
        folder = Path(temp)
        method, probe, env = "process", cmd, {}
        if not plain and len(cmd) > 1:
            if re.fullmatch(r"python(?:3(?:\.\d+)?)?", name) and (
                    cmd[1].endswith(".py") or cmd[1] == "-m"):
                method = "cProfile"
                probe = [cmd[0], "-m", "cProfile", "-o", str(folder / "python"), *cmd[1:]]
            elif name in {"node", "nodejs"} and not any(
                    flag.startswith(("--cpu-prof", "--prof", "--inspect")) for flag in cmd):
                method = "V8 + coverage"
                env["NODE_V8_COVERAGE"] = temp
                probe = [cmd[0], "--cpu-prof", f"--cpu-prof-dir={temp}",
                         "--cpu-prof-interval=250", *cmd[1:]]
        answer, metrics = observe(probe, root, value, protocol, timeout=timeout, extra=env,
                                  allowed=allowed, scratch=scratch)
        nodes, edges, total = {}, {}, metrics["wall_ns"] / 1e6
        if method == "cProfile":
            require((folder / "python").is_file(), "missing cProfile output, try --plain")
            nodes, edges, total = _python(root, folder / "python", repo["files"])
        elif method.startswith("V8"):
            nodes, edges, total = _v8(root, folder, repo["files"])
    sampled = method.startswith("V8")
    denominator = max(total, metrics["wall_ns"] / 1e6)
    choices = rank(nodes, edges, denominator, repo["files"], kernel=kernel,
                   boundary_us=boundary_us, sampled=sampled, target=target)
    notes = ["Model only. Self time is exclusive. Profile overhead and startup affect the estimate."]
    if method == "process":
        notes.append("No function profiler for this command. Only process and source data were measured.")
    elif sampled:
        notes.append("V8 edges are samples. Calls are coverage totals by file and name. Cuts are estimates.")
    if os.getloadavg()[0] > (os.cpu_count() or 1):
        notes.append("High host load. Repeat on a quiet machine before relying on these estimates.")
    if total < 100:
        notes.append("Short run. Increase the workload before using the ranking.")
    if repo["skipped"]:
        notes.append("Some files were skipped. Inspect the inventory.")
    return dict(method=method, profile_ms=total, modeled_total_ms=denominator, metrics=metrics, inventory=repo, nodes=nodes,
                edges=[dict(caller=a, callee=b, weight=count) for (a, b), count in sorted(edges.items())],
                edge_unit="samples" if sampled else "calls", notes=notes,
                assumptions=dict(boundary_us=boundary_us, kernel_speedup=kernel, min_speedup=target),
                candidates=choices), answer
