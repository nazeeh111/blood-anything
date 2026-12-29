"""Resolve selected Cargo path dependencies without running Cargo or searching registries."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re
import tomllib

from .core import Problem, digest, require
from .translate_rust import _SCALARS, _items
from .translate_tokens import Cursor, lex


@dataclass
class Crate:
    root: Path
    files: dict[Path, str]
    lib: Path
    package: str = ""
    name: str = ""
    edition: str = "2015"
    deps: dict[str, Path] = field(default_factory=dict)
    reason: str = ""

    @property
    def manifest(self):
        return self.root / "Cargo.toml"


def _table(config, key):
    value = config.get(key, {})
    require(isinstance(value, dict), f"invalid Cargo {key} table")
    return value


def _identifier(name):
    require(isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name),
            "expected a Cargo name usable as a Rust identifier")
    return name.replace("-", "_")


def _package(crate, config, workspace):
    pkg, lib = _table(config, "package"), _table(config, "lib")
    crate.package = pkg.get("name")
    default = _identifier(crate.package)
    crate.name = _identifier(lib.get("name", default))
    require(crate.name == lib.get("name", default), "invalid Cargo library name")
    require("workspace" not in pkg, "explicit package.workspace paths are unsupported")
    edition = pkg.get("edition", "2015")
    if edition == {"workspace": True}:
        edition = _table(workspace, "package").get("edition")
    require(edition in ("2015", "2018", "2021", "2024"), "invalid or missing Rust edition")
    crate.edition = edition
    path = lib.get("path", "src/lib.rs")
    require(isinstance(path, str) and path and not Path(path).is_absolute()
            and ".." not in Path(path).parts, "Cargo library path escapes the package")
    crate.lib = crate.root / path
    if crate.lib not in crate.files and "lib" not in config and crate.root / "src/main.rs" in crate.files:
        crate.lib = crate.root / "src/main.rs"
    require(crate.lib in crate.files, "missing Rust crate root in selected sources")
    kinds = lib.get("crate-type", lib.get("crate_type", ["lib"]))
    require(not lib.get("proc-macro") and not lib.get("proc_macro") and isinstance(kinds, list)
            and "proc-macro" not in kinds, "Cargo proc-macro crates are unsupported")
    require(all(t in ("rlib", "lib") for t in kinds) and kinds, "unsupported Cargo library target")
    build = crate.root / "build.rs"
    require(pkg.get("build") is False or "build" not in pkg and not build.is_symlink() and not build.exists(),
            "Cargo build scripts are unsupported")
    require(not _table(config, "features").get("default"), "default Cargo features are unsupported")
    require(not config.get("features") and not lib.get("required-features") and not lib.get("required_features"),
            "Cargo features are unsupported")
    require(not any(config.get(k) for k in ("target", "patch", "replace", "build-dependencies", "build_dependencies")),
            "conditional, patched or build dependencies are unsupported")


def _dependency(base, root, path):
    # Never resolve a manifest-provided path through a symlink, including x/../y.
    require(isinstance(path, str) and path and "\0" not in path and not Path(path).is_absolute(),
            "expected an in-tree path dependency")
    for part in Path(path).parts:
        if part == "..":
            require(root != base, "Cargo dependency escapes the project")
            root = root.parent
        else:
            root /= part
            require(not part.startswith(".") and not root.is_symlink() and root.is_dir(),
                    "missing, hidden or symlinked Cargo dependency")
    return root


def _dependencies(base, crates, crate, config, workspace, parent):
    targets = set()
    for alias, spec in sorted(_table(config, "dependencies").items()):
        start = crate.root
        if spec == {"workspace": True}:
            spec = _table(workspace, "dependencies").get(alias)
            start = parent
        require(isinstance(spec, dict) and "path" in spec,
                f"{alias} must be a selected in-tree path dependency")
        require(not spec.get("features") and not spec.get("optional")
                and set(spec) <= {"path", "package", "features", "default-features", "optional"},
                f"unsupported Cargo version, feature or source on {alias}")
        require(crate.edition != "2015", "path dependencies need Rust edition 2018 or later")
        target = _dependency(base, start, spec["path"])
        require(target in crates, f"{alias} is not a selected Cargo member")
        other = crates[target]
        require(spec.get("package", alias) == other.package, f"Cargo package name mismatch for {alias}")
        require(other.lib != target / "src/main.rs", f"{alias} has no library target")
        name = _identifier(alias) if "package" in spec else other.name
        require(name not in crate.deps and name not in {"crate", "super", "self", "std", "core"}
                and target not in targets, f"ambiguous Cargo dependency {name}")
        targets.add(target)
        crate.deps[name] = target


@dataclass
class Graph:
    base: Path
    owners: dict[Path, Path]
    crates: dict[Path, Crate]

    def _ordered(self, roots):
        """Propagate refusals once in dependency order, retaining unrelated components."""
        pending, edges = list(roots), {}
        while pending:
            root = pending.pop()
            if root not in edges:
                edges[root] = sorted(self.crates[root].deps.values())
                pending.extend(edges[root])
        sorter = TopologicalSorter(edges)
        try:
            sorter.prepare()
        except CycleError:
            pass  # Acyclic components remain available via get_ready().
        failures = {}
        while sorter.is_active():
            ready = sorter.get_ready()
            for root in ready:
                crate = self.crates[root]
                failures[root] = (f"{crate.manifest.relative_to(self.base)}: {crate.reason}" if crate.reason
                                  else next((failures[p] for p in edges[root] if failures[p]), ""))
                yield crate, failures[root]
            sorter.done(*ready)
        for root in (p for p in edges if p not in failures):
            yield self.crates[root], "cyclic Cargo path dependencies"

    def order(self, source: Path):
        """Return the dependency closure of just the requested source."""
        root = self.owners.get(self.base / source)
        require(root is not None, "missing Rust source record")
        order = []
        for crate, reason in self._ordered([root]):
            require(not reason, reason)
            order.append(crate)
        return order

    def provenance(self, source):
        """Include every consulted manifest and the selected source hashes of each crate."""
        return {path.relative_to(self.base).as_posix(): sha
                for crate in self.order(source) for path, sha in sorted(crate.files.items())}

    def link(self, sources, links):
        """Merge explicit direct imports and qualified calls into the existing file graph."""
        errors, exports = {}, {}
        needed = {d for c in self.crates.values() for d in c.deps.values()}
        for crate, reason in self._ordered(self.crates):
            aliases = {name: exports[p] for name, p in crate.deps.items() if p in exports}
            for path in crate.files:
                public_root = path == crate.lib and crate.root in needed
                if path.suffix != ".rs" or not (public_root or crate.deps or reason):
                    continue
                rel = path.relative_to(self.base).as_posix()
                if rel not in sources:
                    continue
                try:
                    require(not reason, reason)
                    require(len(aliases) == len(crate.deps), "unreadable Rust dependency")
                    items = _module(sources[rel])
                    if crate.deps:
                        additions = _imports(items, aliases)
                        if additions:
                            prior = links.get(rel, {})
                            require(not additions.keys() & prior.keys(), "ambiguous local and Cargo imports")
                            links[rel] = {**prior, **additions}
                    if public_root:
                        exports[crate.root] = _public(rel, items)
                except (Problem, RecursionError) as exc:
                    errors[rel] = str(exc)
        return errors


def _module(source):
    return [item for item in _items(Cursor(lex(source, "rust"), "rust")) if not item.module]


def _public(path, items):
    # pub(crate) is not public to a consumer. Do not widen narrow results across crates.
    names = Counter(i.header[1].text for i in items if i.header[0].text == "fn")
    return {i.header[1].text: (path, i.header[1].text) for i in items
            if i.header[0].text == "fn" and names[i.header[1].text] == 1
            and i.public and not i.reason and i.body is not None
            and i.header[-2].text == "->" and i.header[-1].text in _SCALARS | {"usize", "isize"}}


def _imports(items, dependencies):
    """Resolve top-level use statements and alias::function calls, never globs."""
    bindings, calls = {}, set()
    crates = dict(dependencies)
    used = {i.header[1].text for i in items if i.header[0].text != "use"}
    for item in items:
        head = [t.text for t in item.header]
        if head[0] != "use":
            if head[0] == "fn":
                words = [t.text for t in item.body or ()]
                for i in range(len(words) - 3):
                    if words[i+1] == "::" and words[i+3] == "(" and (i == 0 or words[i-1] != "::"):
                        calls.add((words[i], words[i+2]))
            continue
        require(len(head) >= 2 and not item.reason and item.body is None and "*" not in head,
                "expected unconditional, individual Rust imports")
        alias = head[-1]
        require(alias not in used, f"ambiguous Rust alias {alias}")
        used.add(alias)
        path = head[1:-2] if head[-2] == "as" else head[1:]
        if len(path) == 1 and path[0] in dependencies and alias != path[0]:
            require(alias not in crates, f"ambiguous Rust crate alias {alias}")
            crates[alias] = dependencies[path[0]]
        if len(path) == 3 and path[1] == "::" and path[0] in dependencies:
            exports = dependencies[path[0]]
            if path[2] in exports:
                bindings[alias] = exports[path[2]]
    require(not used.intersection(dependencies), "Rust declaration shadows a Cargo dependency")
    for crate, name in sorted(calls):
        if crate in crates and name in crates[crate]:
            alias = crate + "__" + name
            require(alias not in used and alias not in bindings, f"ambiguous Rust call {alias}")
            bindings[alias] = crates[crate][name]
    return bindings


def cargo_graph(base: Path, records: list[dict]) -> Graph:
    """Read each in-tree ancestor manifest once. Never extend the source selection."""
    base = base.resolve()
    manifests, owners, crates, parents = {}, {}, {}, {}
    for rec in records:
        if rec["language"] != "rust":
            continue
        rel = Path(rec["path"])
        require(not rel.is_absolute() and all(not part.startswith(".") for part in rel.parts),
                "expected a relative Rust source path")
        path, parent, lineage = base / rel, base, []
        for part in ("", *rel.parent.parts):
            parent /= part
            if parent not in manifests:
                file = parent / "Cargo.toml"
                require(not parent.is_symlink() and not file.is_symlink(), "symlinked Cargo manifest or directory")
                if file.is_file():
                    data = file.read_bytes()
                    try:
                        config = tomllib.loads(data.decode())
                    except ValueError as exc:
                        raise Problem(f"invalid {file.relative_to(base)}: {exc}") from exc
                    manifests[parent] = config, digest(data)
                else:
                    manifests[parent] = None
            if manifests[parent]:
                lineage.append(parent)
        if not lineage:
            continue
        root = lineage[-1]
        if root not in crates:
            workspace = next((p for p in reversed(lineage) if "workspace" in manifests[p][0]), None)
            parents[root] = workspace
            files = {p / "Cargo.toml": manifests[p][1] for p in {root, workspace} if p is not None}
            crates[root] = Crate(root, files, root / "src/lib.rs")
        owners[path] = root
        crates[root].files[path] = rec["sha256"]
    for phase in ("package", "dependencies"):
        for root, crate in crates.items():
            if crate.reason:
                continue
            try:
                parent = parents[root]
                root_config = manifests[parent][0] if parent else {}
                require(not root_config.get("patch") and not root_config.get("replace"),
                        "patched or replaced workspace dependencies are unsupported")
                workspace = _table(root_config, "workspace")
                config = manifests[root][0]
                if phase == "package":
                    _package(crate, config, workspace)
                else:
                    _dependencies(base, crates, crate, config, workspace, parent)
            except Problem as exc:
                crate.reason = str(exc)
    return Graph(base, owners, crates)
