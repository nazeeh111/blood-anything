"""Screen a trusted Node driver before repeating it with one library function replaced."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re

from .core import Problem, argv, digest, executable, file_hash, key, load, require, save
from .process import checked
from .translate_js import _JS, _chunks, _constants
from .translate_js_app import _RESERVED, _cursor, _prefix, validate_helper
from .translate_links import _javascript, _js_tokens, _local_js, js_dependencies, resolve
from .translate_text import string_literal


def _node(root, command):
    require(Path(argv(command)[0]).name == "node" and not os.environ.get("NODE_OPTIONS"),
            "automatic Node replay requires node without NODE_OPTIONS")
    binary = executable(command, root)
    require(binary.samefile(executable(["node"], root)), "use the same node as the verification runtime")
    return binary


def check_node_runtime(root, command):
    """Probe only during a trial. Inspecting saved evidence must never start Node."""
    version = checked([str(_node(root, command)), "--version"], root, timeout=10)
    major = version.removeprefix("v").partition(".")[0]
    require(major.isdecimal() and len(major) <= 3 and int(major) >= 24,
            "Node library acceleration requires Node 24 or newer")


def replaceable(source):
    """Only function declarations can be rebound without rewriting the body."""
    declarations = {}
    for tokens, _ in _chunks(*_js_tokens(source.name, source.read_text(encoding="utf-8-sig"))):
        offset = int(tokens[0].text == "export")
        if len(tokens) > offset + 1 and tokens[offset].text == "function":
            name = tokens[offset + 1].text
            if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name):
                declarations[name] = tokens[0].line if name not in declarations else None
    return {(name, line) for name, line in declarations.items() if line is not None}


def workload_spec(path, spec, source, driver, files, absent, *, read_only):
    """Pin driver-only imports too, leaving the isolated function caller intact."""
    linked = {os.path.relpath(p, path.parent): h for p, h in files.items() if p not in {source, driver}}
    missing = [os.path.relpath(p, path.parent) for p in sorted(absent)]
    if linked == spec.get("imports", {}) and missing == spec.get("absent_packages", []):
        return path
    extended = dict(spec, imports=linked, absent_packages=missing)
    dest = path.with_name(f"workload-{key(extended)[:16]}.json")
    if not read_only and not dest.exists():
        save(dest, extended, new=True)
    require(dest.is_file() and not dest.is_symlink() and key(load(dest)) == key(extended),
            "missing or changed Node workload imports")
    return dest


_BUILTINS = _RESERVED | {"JSON", "Boolean", "globalThis", "global"}
_MATH = {"abs", "ceil", "floor", "imul", "max", "min", "pow", "round", "sign", "sqrt", "trunc"}
_META = {"__proto__", "constructor", "prototype"}


class _Replay(_JS):
    """Reuse lexical scope, arithmetic and control flow. Extra values stay in Node."""

    driver = False

    def declare(self, name, writable):
        if name in _BUILTINS or name in self.module:
            raise self.error(f"shadowed binding {name}")
        super().declare(name, writable)

    def initializer(self, statements):
        return self.expr()  # No higher-order callbacks.

    def items(self, end):
        while not self.accept(end):
            if end != "}":
                self.expr()
            else:
                name = self.identifier()
                if name in _META:
                    raise self.error("expected a data field")
                if self.accept(":"):
                    self.expr()
                elif name not in self.locals:
                    raise self.error("expected a local field value")
            if not self.accept(","):
                self.take(end)
                break
        return ast.Constant(None)

    def primary(self):
        if self.peek().startswith(("'", '"')):
            return string_literal(self.take())
        if self.accept("{"):
            return self.items("}")
        if self.accept("["):
            return self.items("]")
        if self.driver and self.accept("process"):
            self.take(".")
            self.take("argv")
            self.take("[")
            slot = self.take()
            if not slot.isascii() or not slot.isdecimal() or len(slot) > 4 or int(slot) < 2:
                raise self.error("expected a fixed argument position starting at process.argv[2]")
            self.take("]")
            if self.accept("??"):
                self.expr()
            return ast.Constant(None)
        if self.peek() in {"String", "Number", "Boolean", "JSON", "Math"}:
            library = self.take()
            if library in {"JSON", "Math"}:
                self.take(".")
                if self.take() not in ({"stringify"} if library == "JSON" else _MATH):
                    raise self.error(f"unsupported {library} operation")
            self.take("(")
            return self.items(")")
        return super().primary()

    def postfix(self, value):
        if isinstance(value, ast.Name) and self.peek(-1) == value.id and self.accept("("):
            value = self.items(")")  # _JS.primary already checked the binding.
        while self.accept("."):
            member = self.identifier()
            if member in _META:
                raise self.error("expected a data field")
            if self.accept("("):
                if member not in {"charCodeAt", "includes", "startsWith", "endsWith"}:
                    raise self.error(f"unsupported method {member}")
                self.items(")")
            value = ast.Constant(None)
        return value


def _screen(path, source, driver):
    cursor, source = _cursor(source, path)
    require(all(t.text not in {"globalThis", "global"} for t in cursor.tokens), "unexpected Node global")
    if driver:
        imports = cursor.declarations(path)
        prefix = cursor.tokens[:cursor.i]
        require(imports and not imports & _BUILTINS
                and not any(t.text in {"export", "function", "const"} for t in prefix),
                "use named imports in a separate Node driver")
        body = _Replay(cursor.tokens[cursor.i:], cursor.language, imports, {})
        body.driver = True
        printed = False
        while body.peek():
            if body.accept("console"):
                body.take(".")
                body.take("log")
                body.take("(")
                body.items(")")
                body.end()
                printed = True
            elif not body.accept(";"):
                body.statement()
        require(printed, "expected console.log output from the Node driver")
        return _prefix(source, prefix), imports

    # validate_helper rules out top-level effects. Check every body too,
    # including unselected functions that stay in the original application.
    validate_helper(source, path)
    scope = _javascript(path, source)
    require(not scope.bindings.keys() & _BUILTINS, "shadowed Node binding")
    chunks = list(_chunks(cursor.tokens, cursor.language))
    constants = _constants(chunks, cursor.language, set())
    functions = scope.bindings.keys() - constants.keys()
    for tokens, head in chunks:
        if "function" in head or "=>" in head:
            c = _Replay(tokens, cursor.language, functions, constants)
            c.accept("export")
            arrow = c.accept("const")
            if not arrow:
                c.take("function")
            name = c.identifier()
            if arrow:
                c.take("=")
            c.function(name, tokens[0].line, arrow, {})
    return source, {name for name, target in scope.bindings.items() if target and target[0] != path}


def preflight_node_workload(root: Path, command: list[str], *, absent=None) -> dict[Path, str]:
    """Check every tracked input without executing the driver or importing its helpers."""
    _node(root, command)
    require(len(command) >= 2 and not command[1].startswith("-"), "expected node script.mjs [args...]")
    entry = _local_js(root, root / command[1])
    record = dict(path=entry.relative_to(root).as_posix(), sha256=file_hash(entry))
    files = js_dependencies(root, entry, [record], absent=absent)
    files[entry] = record["sha256"]
    sources, imports = {}, {}
    for filename, sha in files.items():
        if filename.name == "package.json":
            continue
        path = filename.relative_to(root).as_posix()
        require(filename.suffix in {".mjs", ".mts"}, "use explicit .mjs or .mts modules for Node replay")
        data = filename.read_bytes()
        require(digest(data) == sha, "Node source changed during preflight")
        try:
            sources[path], imports[path] = _screen(path, data.decode("utf-8-sig"), filename == entry)
        except (Problem, RecursionError, UnicodeError) as exc:
            raise Problem(f"{path}: cannot automatically replay this Node workload: {exc}") from exc
    links = resolve(sources)
    for path, names in imports.items():
        missing = names - links.get(path, {}).keys()
        require(not missing, f"{path}: unresolved Node imports {sorted(missing)}")
    return files
