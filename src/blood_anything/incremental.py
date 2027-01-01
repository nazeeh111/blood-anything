"""Reuse one successful module in one live editor stream.

Python still validates the complete input. Rust reuse requires top-level
scalar functions with stable bindings. No source text, AST,
malformed output, or caller-supplied examples survive in this cache.
"""
from __future__ import annotations

import ast
import re
from typing import NamedTuple

from .core import Problem, digest, key
from .snippet import MAX_RESPONSE_BYTES

MAX_FUNCTIONS = 256


def _python_index(data):
    # AST lines are physical UTF-8 lines. Decline alternate newlines and BOMs
    # rather than attempting to reconcile offsets or coding declarations.
    if b"\r" in data or data.startswith(b"\xef\xbb\xbf"):
        return None
    source = data.decode()
    tree = ast.parse(source, filename="snippet.py", type_comments=True)
    if not 3 <= len(tree.body) <= MAX_FUNCTIONS:
        return None
    lines = data.split(b"\n")
    parts = {}
    for fn in tree.body:
        if (not isinstance(fn, ast.FunctionDef) or fn.col_offset or fn.decorator_list
                or fn.name in parts or fn.name.startswith("_") or not fn.end_lineno):
            return None
        chunk = b"\n".join(lines[fn.lineno - 1:fn.end_lineno]) + b"\n"
        parts[fn.name] = (fn.lineno, chunk, digest(chunk))
    return source, tree, parts


_RUST_SCALARS = {"i32", "i64", "u32", "u64", "bool", "f64"}
_RUST_CONTEXT = {"::", "!", "const", "use", "struct", "enum", "impl", "mod", "extern",
                 "trait", "type", "static", "fn", "macro", "macro_rules", "unsafe", "pub"}


class _Signature(NamedTuple):
    line: int
    fingerprint: str
    params: tuple[str, ...]
    result: str


class _Seed(NamedTuple):
    """A full translation can use these declarations once. Retain only the stamps."""
    stamps: dict | None
    rust_items: list | None = None


def _rust_scan(source):
    from .translate_rust import _items
    from .translate_tokens import Cursor, lex
    tokens = lex(source, "rust")
    return tokens, _items(Cursor(tokens, "rust"))


def _rust_index(tokens, items, siblings=(), references=None):
    """Account for every token. The Rust parser otherwise skips unknown items."""
    names = {item.header[1].text for item in items if len(item.header) > 1}
    if not items or len(names) != len(items) or names & (_RUST_SCALARS | {"Some", "None", "Ok", "Err"}):
        return None
    names.update(siblings)
    index, start = {}, 0
    for item in items:
        h, body = item.header, item.body
        if (item.reason or item.module or not body or len(h) < 6
                or h[0].text != "fn" or h[2].text != "(" or h[-2].text != "->"
                or h[-1].text not in _RUST_SCALARS):
            return None
        name = h[1].text
        fn = start + int(item.public)
        end = fn + len(h) + len(body) + 2  # opening brace, closing brace
        params = tuple(h[i+1].text for i, token in enumerate(h) if token.text == ":")
        if (end > len(tokens) or tokens[fn] is not h[0] or item.public and tokens[start].text != "pub"
                or tokens[start].line != h[0].line or tokens[end - 1].text != "}"
                or end < len(tokens) and tokens[end].line <= tokens[end - 1].line
                or any(t.text in names or t.text in _RUST_CONTEXT for t in h[2:])
                or any(kind not in _RUST_SCALARS for kind in params)):
            return None
        # Only direct calls are dependencies. A binding, path or method
        # with the same spelling needs the complete module's name resolution.
        calls = set()
        bound = {t.text for t in h[3:]}
        for i, token in enumerate(body):
            if token.text in _RUST_CONTEXT:
                return None
            if token.text in names:
                if (token.text == name or i and body[i-1].text == "."
                        or i+1 == len(body) or body[i+1].text != "("):
                    return None
                calls.add(token.text)
            if token.text in {"let", "for"}:
                j = i + 1
                if j < len(body) and body[j].text == "mut":
                    j += 1
                if j >= len(body) or not body[j].text.isidentifier() or body[j].text in bound:
                    return None
                bound.add(body[j].text)
        if references is not None:
            references[name] = calls
        index[name] = _Signature(h[0].line, key([item.public, [t.text for t in h]]), params, h[-1].text)
        start = end
    return index if start == len(tokens) else None


def _rust_parts(data, index):
    """Include every byte between items. A changed gap invalidates the preceding item."""
    starts = {name: signature.line for name, signature in index.items()}
    lines = data.split(b"\n")
    if any(line.strip() for line in lines[:next(iter(starts.values())) - 1]):
        return None
    ends = [*list(starts.values())[1:], len(lines) + 1]
    parts = {}
    for (name, start), end in zip(starts.items(), ends, strict=True):
        chunk = b"\n".join(lines[start - 1:end - 1]) + b"\n"
        parts[name] = (start, chunk, digest(chunk))
    return parts


def _chunks(parts, affected):
    chunks, line = [], 1
    for name, (start, chunk, _) in parts.items():
        if name in affected:
            chunks.extend((b"\n" * (start - line), chunk))
            line = start + chunk.count(b"\n")
    return b"".join(chunks)


def _rust_update(filename, source, items, signatures, imports):
    """Resolve direct calls using unchanged Rust signatures from a full translation."""
    from .translate import _emit_modules
    from .translate_rust import parse
    from .translation import Function

    interfaces = []
    for name in sorted(imports):
        sig = signatures[name]
        params = [("", kind) for kind in sig.params]
        interfaces.append(Function(name, params, sig.result, [], sig.line))
    functions = parse(source, filename, items=items, imported={fn.name: fn.result for fn in interfaces})
    record = dict(path=filename, language="rust", functions=[])
    _, units = _emit_modules({filename: record}, {filename: functions}, {}, set(),
                             interfaces=interfaces, track_bodies=False)
    return _entries(units)


def _entries(units):
    if len(units) != 1:
        return None
    record, code, exports = units[0]
    if len(code) != len(record["functions"]):
        return None
    rust = record["language"] == "rust"
    allowed = _RUST_SCALARS if rust else {"i32"}
    if ((not rust and len(exports) != len(record["functions"])) or sum(map(len, code)) > MAX_RESPONSE_BYTES or
            any(s["result"] not in allowed or any(p not in allowed for p in s["params"]) for s in exports.values())):
        return None
    return {row["name"]: (row, block, exports.get(row["name"]))
            for row, block in zip(record["functions"], code, strict=True)}


class ModuleEdits:
    """One bounded set of emitted definitions, shared only inside serve()."""

    def __init__(self):
        self.entries = {}
        self.stamps = {}
        self.report = None

    def lookup(self, filename, data):
        """Return work for a full translation, or the reused result on a hit."""
        if data.count(b"\n") < 2:
            return None, None
        try:
            if filename == "snippet.rs":
                return self._rust(filename, data)
            if filename != "snippet.py":
                return None, None
            index = _python_index(data)
            if not index:
                return None, None
            source, tree, parts = index
            stamps = {name: (line, sha) for name, (line, _, sha) in parts.items()}
            dirty = {name for name in stamps if stamps[name] != self.stamps.get(name)}
            # Global and assignment expressions can introduce bindings even
            # inside a function. Never carry them across an edit.
            references = {}
            for fn in tree.body:
                if fn.name not in dirty:
                    continue
                refs = references[fn.name] = set()
                for item in ast.walk(fn):
                    if isinstance(item, (ast.Global, ast.NamedExpr)):
                        return None, None
                    if isinstance(item, ast.Name) and item.id in parts:
                        refs.add(item.id)
            if self._same(filename, stamps) and len(dirty) < len(parts):
                from .translate_py import _check_encoding
                _check_encoding(source, filename)
                compile(tree, filename, "exec", dont_inherit=True)
                result = self._edit_python(filename, data, parts, references)
                if result:
                    self.stamps = stamps
                    return None, result
            return _Seed(stamps), None
        except (Problem, SyntaxError, ValueError, RecursionError, OverflowError):
            # Preserve the standard translator's diagnostics and error positions.
            return None, None

    def _same(self, filename, stamps):
        return (self.report is not None and self.report["files"][0]["path"] == filename
                and list(stamps) == list(self.stamps))

    def _rust(self, filename, data):
        # Rust // comments stop at the physical newline. Keep every newline
        # and fingerprint the original bytes for the report. A literal or
        # block comment opener before a // still forces a complete parse.
        if not data.isascii():
            return None, None
        code = data.replace(b"\r\n", b"\n") if b"\r" in data else data
        if b"//" in code:
            code = re.sub(rb"//[^\n]*", b"", code)
        if any(t in code for t in (b"\r", b"/*", b"#", b"'", b'"', b"`", b"\\")):
            return None, None
        if self.report and self.report["files"][0]["path"] == filename:
            signatures = {name: sig for name, (sig, _) in self.stamps.items()}
            if parts := _rust_parts(code, signatures):
                dirty = {name for name, (_, _, sha) in parts.items() if sha != self.stamps[name][1]}
                if not dirty:
                    return None, self._merge(data, {})
                if len(dirty) < len(parts) and (result := self._edit_rust(filename, data, parts, signatures, dirty)):
                    return None, result
        tokens, items = _rust_scan(data.decode("ascii"))
        if 3 <= len(items) <= MAX_FUNCTIONS:
            index = _rust_index(tokens, items)
            if index and (parts := _rust_parts(code, index)):
                stamps = {name: (index[name], part[2]) for name, part in parts.items()}
                return _Seed(stamps, items), None
        # Small modules and unsupported signatures still use the normal
        # translator. Pass along the scan without caching its results.
        return _Seed(None, items), None

    def _edit_rust(self, filename, data, parts, signatures, dirty):
        # Rust callers depend on the declared signature, not the helper body.
        # Any change to the header, visibility or line layout forces a full pass.
        refs = {}
        source = _chunks(parts, dirty).decode("ascii")
        tokens, items = _rust_scan(source)
        if _rust_index(tokens, items, signatures, refs) != {name: signatures[name] for name in dirty}:
            return None
        imports = set().union(*refs.values()) - dirty
        changed = _rust_update(filename, source, items, signatures, imports)
        if not changed or changed.keys() != dirty:
            return None
        if any(set(row["calls"]) != refs[name] for name, (row, _, _) in changed.items()):
            return None
        result = self._merge(data, changed)
        if result:
            for name in dirty:
                self.stamps[name] = (signatures[name], parts[name][2])
        return result

    def remember(self, stamps, units, report):
        entries = None if report["partial"] else _entries(units)
        if entries and list(entries) == list(stamps):
            self.entries, self.stamps = entries, stamps
            self.report = {k: v for k, v in report.items() if k != "code"}

    def _edit_python(self, filename, data, parts, references):
        from .translate import _closure, lower_snippet

        # Python infers return types. Revisit callers and dependencies,
        # including both the old and the new edges of an edited function.
        graph = {name: set(row["calls"]) for name, (row, _, _) in self.entries.items()}
        for name, refs in references.items():
            graph[name].update(refs)
        for name, calls in graph.items():
            for call in calls:
                graph[call].add(name)
        affected = _closure(references, graph)
        if len(affected) == len(parts):
            return None
        if not affected:
            return self._merge(data, {})
        units, report, _ = lower_snippet(filename, _chunks(parts, affected))
        changed = None if report["partial"] else _entries(units)
        if not changed or changed.keys() != affected:
            return None
        return self._merge(data, changed)

    def _merge(self, data, changed):
        from .translate import _library_files
        entries = {**self.entries, **changed}
        rows, bodies, specs = zip(*entries.values())
        if sum(map(len, bodies)) > MAX_RESPONSE_BYTES:
            return None
        record = dict(self.report["files"][0], sha256=digest(data), functions=list(rows))
        exports = {name: spec for name, spec in zip(entries, specs, strict=True) if spec is not None}
        units = [(record, list(bodies), exports)]
        files = _library_files(units)
        hashes = {name: digest(text.encode()) for name, text in files.items()}
        self.entries = entries
        return units, dict(self.report, files=[record], sources=hashes), files
