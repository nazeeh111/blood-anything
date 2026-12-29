"""Discover source paths without loading a project or running its build tools."""
from __future__ import annotations

import os
from pathlib import Path

from .core import IGNORE, Problem, require


_LANGUAGES = {
    ".py": "python", ".rb": "ruby", ".go": "go", ".rs": "rust", ".bash": "bash", ".sh": "bash",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".C": "cpp",
    ".hh": "cpp", ".hpp": "cpp", ".hxx": "cpp", ".H": "cpp",
}
_SKIP = IGNORE | {"bower_components", "third_party", "CMakeFiles", "deps"}


def language(path: Path) -> str:
    require(path.suffix in _LANGUAGES, f"unsupported source extension: {path}")
    return _LANGUAGES[path.suffix]


def _walk(root, exclude):
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                path = Path(entry.path)
                if path == exclude:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in _SKIP:
                        pending.append(path)
                elif entry.is_file(follow_symlinks=False):
                    yield path


def _cargo(manifest, exclude):
    """Match workspace patterns against in-tree manifests, never glob user paths."""
    import tomllib

    root = manifest.parent
    with manifest.open("rb") as stream:
        config = tomllib.load(stream)
    workspace = config.get("workspace", {})
    require(isinstance(workspace, dict), f"invalid workspace in {manifest}")

    def patterns(key):
        values = workspace.get(key, [])
        require(isinstance(values, list), f"invalid workspace.{key} in {manifest}")
        for item in values:
            require(isinstance(item, str) and item and not Path(item).is_absolute()
                    and ".." not in Path(item).parts, f"invalid workspace.{key} path: {item!r}")
            yield str(Path("/") / item)

    members, ignored = list(patterns("members")), list(patterns("exclude"))
    crates = {root: "workspace" not in config or "package" in config or "lib" in config}
    sources = []
    for path in _walk(root, exclude):
        if path.name == "Cargo.toml" and path != manifest:
            relative = Path("/") / path.parent.relative_to(root)
            crates[path.parent] = (any(map(relative.match, members))
                                   and not any(map(relative.match, ignored)))
        elif path.suffix == ".rs":
            sources.append(path)
    for path in sources:
        crate = next(p for p in path.parents if p in crates)
        if crates[crate] and path != crate / "build.rs":
            yield path


def discover(source: Path, *, languages: set[str] | None = None,
             exclude: Path | None = None) -> list[Path]:
    """Return all matching regular files in deterministic order, pruning the output."""
    try:
        require(not any(p.startswith(".env") for p in source.parts)
                and not source.name.startswith("."), f"invalid source: {source}")
        require(not source.is_symlink(), f"refusing symlink: {source}")
        source = source.resolve(strict=True)
        if exclude is not None:
            exclude = exclude.resolve()
            require(not source.is_relative_to(exclude), f"source inside excluded path: {source}")
        if source.is_dir():
            paths = _walk(source, exclude)
        else:
            require(source.is_file(), f"invalid source: {source}")
            if source.name == "Cargo.toml":
                require(languages is None or "rust" in languages, f"language filter excludes {source}")
                paths = _cargo(source, exclude)
            else:
                kind = language(source)
                require(languages is None or kind in languages, f"language filter excludes {source}")
                return [source]
        return sorted(p for p in paths if p.suffix in _LANGUAGES
                      and (languages is None or language(p) in languages))
    except (OSError, ValueError, RuntimeError) as exc:
        raise Problem(f"cannot discover sources in {source}: {exc}") from exc
