"""Link explicit source imports using only files selected for translation."""
from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass, field
from pathlib import Path

from .core import Problem, digest, file_hash, load, require, within
from .translate_js import _chunks, _items
from .translate_rust import _INERT, _NARROW
from .translate_tokens import ASSIGN, Cursor, lex

_Target = tuple[str, str]
_JS = (".js", ".mjs", ".ts", ".mts")
_RUNTIME_JS = _JS + (".cjs", ".cts")
_ROOTS = {"lib.rs", "main.rs"}
_BUILTINS = set("""
    assert assert/strict async_hooks buffer child_process cluster console constants crypto
    dgram diagnostics_channel dns dns/promises domain events fs fs/promises http http2 https
    inspector inspector/promises module net os path path/posix path/win32 perf_hooks process
    punycode querystring readline readline/promises repl stream stream/consumers stream/promises
    stream/web string_decoder sys timers timers/promises tls trace_events tty url util util/types
    v8 vm wasi worker_threads zlib
""".split())


@dataclass
class _Module:
    bindings: dict[str, _Target | None] = field(default_factory=dict)
    exports: dict[str, str | None] = field(default_factory=dict)


def _add(table, key, value):
    # Never let a later declaration choose the winner of a collision.
    table[key] = value if key not in table else None


def _relative(path, token):
    if (token[:1] not in {"'", '"'} or not token[1:].startswith(("./", "../"))
            or any(c in token for c in "\\%?#")):
        return None
    target = posixpath.normpath(posixpath.join(posixpath.dirname(path), token[1:-1]))
    if target != path and not target.startswith("../") and target.endswith(_JS):
        return target
    return None


def _js_tokens(path, source):
    language = "typescript" if path.endswith((".ts", ".mts", ".cts")) else "javascript"
    source = source.removeprefix("\ufeff")
    if source.startswith("#!"):
        source = "\n" + source.partition("\n")[2]
    return lex(source, language), language


def _javascript(path, source):
    module = _Module()
    all_tokens, language = _js_tokens(path, source)
    for tokens, head in _chunks(all_tokens, language):
        if head[0] == "import":
            c = Cursor(tokens[1:], language)
            if c.peek() in {"(", "."} or c.peek().startswith(("'", '"')):
                continue
            if c.peek() not in {"{", "*"}:
                _add(module.bindings, c.identifier(), None)
                if not c.accept(","):
                    continue
            if c.accept("*"):
                c.take("as")
                _add(module.bindings, c.identifier(), None)
                continue
            names = c.group()
            c.take("from")
            other = _relative(path, c.take())
            for name, alias in _names(names, language):
                _add(module.bindings, alias, (other, name) if other and not c.peek() else None)
        elif head == ["export", "{"]:
            for name, alias in _names(tokens[2:-1], language):
                _add(module.exports, alias, name)
        else:
            public = head[0] == "export"
            words = head[int(public):]
            if words and words[0] == "default":
                public = False
                words = words[1:]
            if words and words[0] in {"async", "declare"}:
                words = words[1:]
            if len(words) < 2:
                continue
            kind, name = words[:2]
            if kind in {"const", "let", "var", "function", "class"}:
                function = kind == "function" or kind == "const" and (
                    "=>" in words or words[2:4] == ["=", "function"])
                _add(module.bindings, name, (path, name) if function else None)
                if public:
                    _add(module.exports, name, name)
            elif name == "=" or name in ASSIGN:
                module.bindings[kind] = None
    return module


def _names(tokens, language):
    for item in _items(tokens, language):
        spec = Cursor(item, language)
        name = spec.identifier()
        alias = spec.identifier() if spec.accept("as") else name
        if not spec.peek():
            yield name, alias


def _rust_items(tokens):
    """Read only module-level headers. Ignore macro arguments and nested items."""
    c = Cursor(tokens, "rust")
    while c.peek():
        active = True
        while c.accept("#"):
            inner = c.accept("!")
            attr = c.group("[", "]")
            if not attr or attr[0].text not in _INERT:
                if inner:
                    raise c.error("conditional module")
                active = False
        public = c.accept("pub")
        if public and c.peek() == "(":
            public = [t.text for t in c.group("(", ")")] in (["crate"], ["super"])
        start = c.i
        while c.peek() and c.peek() not in {";", "{"}:
            if c.peek() in {"(", "["}:
                c.group(c.peek(), ")" if c.peek() == "(" else "]")
            else:
                c.take()
        head = [t.text for t in tokens[start:c.i]]
        body = None if c.accept(";") else c.group()
        if head[:1] == ["use"] and body is not None:
            c.take(";")
        yield head, body, public, active


def rust_imports(head, body):
    """Expand a flat Rust use group into the same paths and aliases as individual imports."""
    require(len(head) > 1 and "*" not in head, "expected an explicit Rust import")
    if body is None:
        path = head[1:-2] if head[-2] == "as" else head[1:]
        yield path, head[-1]
        return
    reserved = {"self", "Self", "super", "crate", "_"}
    prefix = head[3:] if head[1:3] == ["crate", "::"] else head[1:]
    require(len(prefix) == 2 and prefix[1] == "::" and prefix[0].isidentifier()
            and prefix[0] not in reserved and body, "expected named imports from a direct Rust module")
    names = Cursor(body, "rust")
    while names.peek():
        require(names.peek() != "*", "Rust glob imports need an explicit list of names")
        name = names.identifier()
        alias = names.identifier() if names.accept("as") else name
        require(name not in reserved and alias not in reserved and names.peek() in {"", ","},
                "expected a flat Rust import group with named leaves and optional aliases")
        names.accept(",")
        yield [*head[1:], name], alias


def _rust_module(path, source):
    module, children, imports = _Module(), {}, []
    calls = set()
    root = posixpath.basename(path) in _ROOTS
    for head, body, public, active in _rust_items(lex(source, "rust")):
        if len(head) < 2:
            continue
        kind, name = head[:2]
        if kind == "mod":
            _add(children, name, active and body is None)
        if kind == "use":
            for parts, alias in rust_imports(head, body):
                absolute = parts[:2] == ["crate", "::"]
                if absolute:
                    parts = parts[2:]
                if active and (root or absolute) and len(parts) == 3 and parts[1] == "::" and alias.isidentifier():
                    imports.append((alias, parts[0], parts[2]))
                else:
                    _add(module.bindings, alias, None)
        if kind == "fn":
            # A widened narrow result would lose the original arithmetic width.
            safe = active and body is not None and head[-1] not in _NARROW
            _add(module.bindings, name, (path, name) if safe else None)
            if public:
                _add(module.exports, name, name)
            words = [t.text for t in body or ()]
            for i, word in enumerate(words):
                if word != "(" or i < 3 or words[i-2] != "::":
                    continue
                # Match the qualified identifier produced by _Rust._callee.
                if ((i >= 5 and words[i-5:i-3] == ["crate", "::"])
                        or (root and (i < 4 or words[i-4] != "::"))):
                    child, fn = words[i-3], words[i-1]
                    calls.add((child + "__" + fn, child, fn))
    imports.extend(sorted(calls))
    return module, children, imports


def _rust_links(rust, files):
    # A same-named file alone is insufficient. Require mod declarations in a
    # common crate root and reject both foo.rs + foo/mod.rs and multiple roots.
    owners = {}
    for root, (_, children, _) in rust.items():
        if posixpath.basename(root) not in _ROOTS:
            continue
        siblings = {}
        owners[root] = siblings
        for child, external in children.items():
            base = posixpath.join(posixpath.dirname(root), child)
            paths = [p for p in (base + ".rs", base + "/mod.rs") if p in files]
            if external and len(paths) == 1:
                siblings[child] = paths[0]
                _add(owners, paths[0], siblings)
    for path, (module, _, imports) in rust.items():
        siblings = owners.get(path)
        if siblings:
            for alias, child, name in imports:
                other = siblings.get(child)
                _add(module.bindings, alias, (other, name) if other and other != path else None)


def resolve(files: dict[str, str]) -> dict[str, dict[str, tuple[str, str]]]:
    """Map local aliases to the defining file and its original function name."""
    modules, rust = {}, {}
    for path, source in files.items():
        try:
            if path.endswith(_JS):
                modules[path] = _javascript(path, source)
            elif path.endswith(".rs"):
                rust[path] = _rust_module(path, source)
                modules[path] = rust[path][0]
        except (Problem, RecursionError):
            continue  # The frontend reports the malformed source independently.
    _rust_links(rust, files)
    result = {}
    for path, module in modules.items():
        for alias, target in module.bindings.items():
            if target and target[0] != path and target[0] in modules:
                other, external = target
                remote = modules[other]
                name = remote.exports.get(external)
                if name and remote.bindings.get(name) == (other, name):
                    result.setdefault(path, {})[alias] = (other, name)
    return result


def _requests(path, source):
    """Walk runtime imports independently of the subset of translatable functions."""
    c = Cursor(*_js_tokens(path.name, source))
    # A loader may be renamed inside an import clause, which is otherwise
    # consumed as a balanced group. Do not treat it as an ordinary binding.
    for token in c.tokens:
        if token.text in {"createRequire", "eval", "\\"}:
            raise Problem(f"line {token.line}: cannot verify dynamic JavaScript loading")
    while c.peek():
        word = c.take()
        if (word == "Function" and c.peek() == "("
                or word == "[" and c.peek()[1:-1] in {"require", "createRequire", "_load"}
                or word.startswith("`") and "${" in word and any(
                    op in word for op in ("import", "require", "eval", "Function", "\\"))):
            raise c.error("cannot verify dynamic JavaScript loading")
        if word not in {"require", "import", "export"}:
            continue
        if word == "import" and c.peek() == ".":
            continue  # import.meta
        if word == "require" or word == "import" and c.peek() == "(":
            if not c.accept("(") or c.peek(1) != ")":
                raise c.error(f"dynamic {word} requires one literal module path for verification")
            request = c.take()
            c.take(")")
        elif word == "import" and c.peek().startswith(("'", '"')):
            request = c.take()  # side-effect-only import
        else:
            if c.language == "typescript" and c.peek() == "type" and c.peek(1) not in {"from", ","}:
                continue  # erased type-only import or export
            if word == "import" and c.peek() not in {"{", "*"}:
                c.identifier()
                c.accept(",")
            if c.peek() == "{":
                c.group()
            elif c.accept("*"):
                if c.accept("as"):
                    c.identifier()
            elif word == "export":
                continue  # declaration or default expression
            if not c.accept("from"):
                if word == "export":
                    continue  # local export list
                raise c.error("expected a static import from a local module")
            request = c.take()
        if request[:1] not in {"'", '"'} or any(ch in request for ch in "\\%?#\0"):
            raise c.error("verification needs a literal, unescaped module path")
        name = request[1:-1]
        if name in _BUILTINS or name.startswith("node:"):
            continue
        if not name.startswith(("./", "../")):
            raise c.error(f"cannot verify external module {name!r}, use an explicit local path")
        yield name


def _local_js(base, path):
    """Check each lexical component before accessing it, including before '..'."""
    require(path.is_relative_to(base), f"JavaScript module outside selected tree: {path}")
    current = base
    for part in path.relative_to(base).parts:
        if part == "..":
            require(current != base, f"JavaScript import escapes selected tree: {path}")
            current = current.parent
            continue
        require(not part.startswith(".") and part != "node_modules",
                f"cannot verify private or installed module: {path}")
        current = current / part
        require(not current.is_symlink(), f"cannot verify symlink: {current}")
    require(current.suffix in _RUNTIME_JS,
            f"specify the exact JavaScript or TypeScript filename for verification: {current}")
    require(current.is_file(), f"missing JavaScript dependency: {current}")
    return current


def js_dependencies(base: Path, source: Path, records: list[dict], *, absent=None) -> dict[Path, str]:
    """Hash the explicit Node module closure, including the nearest local package scope."""
    base, source = base.absolute(), source.absolute()
    known = {base / record["path"]: record["sha256"] for record in records}
    seen = {}
    path = source
    try:
        require(not base.is_symlink(), f"cannot verify symlink: {base}")
        source = _local_js(base, source)
        pending = [source]
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            data = path.read_bytes()
            seen[path] = digest(data)
            require(path not in known or seen[path] == known[path],
                    f"JavaScript source changed since translation: {path}")
            for folder in path.parents:
                package = folder / "package.json"
                require(not package.is_symlink(), f"cannot verify symlink: {package}")
                if package.exists():
                    require(package.is_file(), f"expected a regular file: {package}")
                    if package not in seen:
                        seen[package] = file_hash(package)
                        require(package not in known or seen[package] == known[package],
                                f"package.json changed since translation: {package}")
                    break
                if absent is not None:
                    absent.add(package)
                if folder == base:
                    break
            for name in _requests(path, data.decode("utf-8-sig")):
                pending.append(_local_js(base, path.parent / name))
    except (OSError, UnicodeError, Problem) as exc:
        raise Problem(f"cannot verify dependencies of {path}: {exc}") from exc
    del seen[source]
    return dict(sorted(seen.items()))


def check_js_draft(base, report):
    """A nearer package.json can change resolution without touching a saved file."""
    files = report["files"]
    for rec in files:
        if "node_args" in report:
            expected = report["dependencies"]
        elif "plan" in rec and rec.get("language") in {"javascript", "typescript"}:
            expected = rec.get("dependencies", {})
        else:
            continue
        deps = js_dependencies(base, base / rec["path"], files)
        require({p.relative_to(base).as_posix(): h for p, h in deps.items()} == expected,
                "stale draft, original imports changed")
        if "node_args" in report:
            break


def check_js_plan(root, command, sources):
    """Validate the generated Node caller before recording, even without a baseline."""
    if (len(command) < 4 or command[2] != "original" or Path(command[1]).name != "call.mjs"
            or not Path(command[1]).parent.name.startswith("caller")):
        return
    name = str(Path(command[1]).with_name("spec.json"))
    require(name in sources, "missing tracked Node spec")
    path = within(root, name)
    spec = load(path)
    here = path.parent
    expected = {spec["source"]: spec["source_sha256"], **spec.get("imports", {})}
    require({os.path.relpath(here / p, root) for p in expected} == set(command[3:]),
            "stale Node caller, source or imports differ from the plan")
    for p, sha in expected.items():
        file = here / p
        require(not file.is_symlink() and file.is_file() and file_hash(file) == sha,
                f"stale Node caller, original or import changed: {file.name}")
    if "absent_packages" in spec:
        for name in spec["absent_packages"]:
            package = here / name
            require(package.name == "package.json" and not package.is_symlink() and not package.exists(),
                    "stale Node caller, package.json changed")
    elif (root / "translation.json").is_file():
        # Older generated specs did not record missing package scopes.
        report = load(root / "translation.json")
        check_js_draft((root / report["source_root"]).resolve(), report)
