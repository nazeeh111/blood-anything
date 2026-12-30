"""Reuse one successful module in one live editor stream.

Python still validates the complete input. Rust reuse requires standalone
scalar functions with no references to one another. No source text, AST,
malformed output, or caller-supplied examples survive in this cache.
"""
from __future__ import annotations

import ast

from .core import Problem, digest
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


def _rust_lines(data, siblings=()):
    """Account for every token. The Rust parser otherwise skips unknown items."""
    from .translate_rust import _items
    from .translate_tokens import Cursor, lex

    tokens = lex(data.decode("ascii"), "rust")
    items = _items(Cursor(tokens, "rust"))
    names = {item.header[1].text for item in items if len(item.header) > 1}
    if not items or len(names) != len(items) or names & _RUST_SCALARS:
        return None
    names.update(siblings)
    lines, start = {}, 0
    for item in items:
        h, body = item.header, item.body
        if (not item.public or item.reason or item.module or not body or len(h) < 6
                or h[0].text != "fn" or h[2].text != "(" or h[-1].text not in _RUST_SCALARS):
            return None
        end = start + len(h) + len(body) + 3  # pub, opening brace, closing brace
        if (end > len(tokens) or tokens[start].text != "pub" or tokens[start + 1] is not h[0]
                or tokens[start].line != h[0].line or tokens[end - 1].text != "}"
                or end < len(tokens) and tokens[end].line <= tokens[end - 1].line
                or any(t.text in names or t.text in _RUST_CONTEXT for t in h[2:] + body)):
            return None
        # Keep name-resolution changes on the full path, including shadowing.
        bound = {t.text for t in h[3:]}
        for i, token in enumerate(body):
            if token.text in {"let", "for"}:
                j = i + 1
                if j < len(body) and body[j].text == "mut":
                    j += 1
                if j >= len(body) or not body[j].text.isidentifier() or body[j].text in bound:
                    return None
                bound.add(body[j].text)
        lines[h[1].text] = h[0].line
        start = end
    return lines if start == len(tokens) else None


def _rust_parts(data, starts):
    """Include every byte between items. A changed gap invalidates the preceding item."""
    lines = data.split(b"\n")
    if any(line.strip() for line in lines[:next(iter(starts.values())) - 1]):
        return None
    ends = [*list(starts.values())[1:], len(lines) + 1]
    parts = {}
    for (name, start), end in zip(starts.items(), ends, strict=True):
        chunk = b"\n".join(lines[start - 1:end - 1]) + b"\n"
        parts[name] = (start, chunk, digest(chunk))
    return parts


def _entries(units, report):
    if report["partial"] or len(units) != 1:
        return None
    record, code, exports = units[0]
    rust = record["language"] == "rust"
    allowed = _RUST_SCALARS if rust else {"i32"}
    if (rust and any(row["calls"] for row in record["functions"]) or
            len(exports) != len(record["functions"]) or sum(map(len, code)) > MAX_RESPONSE_BYTES or
            any(s["result"] not in allowed or any(p not in allowed for p in s["params"]) for s in exports.values())):
        return None
    return {row["name"]: (row, block, exports[row["name"]])
            for row, block in zip(record["functions"], code, strict=True)}


class ModuleEdits:
    """One bounded set of emitted definitions, shared only inside serve()."""

    def __init__(self):
        self.entries = {}
        self.stamps = {}
        self.report = None

    def lookup(self, filename, data):
        """Return stamps for a cacheable miss, or the reused result on a hit."""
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
                result = self._edit(filename, data, source, tree, parts, references)
                if result:
                    self.stamps = stamps
                    return None, result
            return stamps, None
        except (Problem, SyntaxError, ValueError, RecursionError, OverflowError):
            # Preserve the standard translator's diagnostics and error positions.
            return None, None

    def _same(self, filename, stamps):
        return (self.report is not None and self.report["files"][0]["path"] == filename
                and list(stamps) == list(self.stamps))

    def _rust(self, filename, data):
        # No tokens can cross a cached line boundary without literals or
        # comments. One initial line comment is isolated and never lowered.
        if not data.isascii() or b"\r" in data:
            return None, None
        code = data[data.find(b"\n"):] if data.startswith((b"// ", b"//\t")) else data
        if any(t in code for t in (b"//", b"/*", b"#", b"'", b'"', b"\\")):
            return None, None
        if self.report and self.report["files"][0]["path"] == filename:
            starts = {name: stamp[0] for name, stamp in self.stamps.items()}
            if parts := _rust_parts(code, starts):
                dirty = {name for name, (_, _, sha) in parts.items() if sha != self.stamps[name][1]}
                if len(dirty) < len(parts):
                    result = self._merge(filename, data, parts, dirty)
                    if result:
                        self.stamps = {name: (line, sha) for name, (line, _, sha) in parts.items()}
                        return None, result
        starts = _rust_lines(code)
        if starts and 3 <= len(starts) <= MAX_FUNCTIONS and (parts := _rust_parts(code, starts)):
            return {name: (line, sha) for name, (line, _, sha) in parts.items()}, None
        return None, None

    def remember(self, stamps, units, report):
        entries = _entries(units, report)
        if entries and list(entries) == list(stamps):
            self.entries, self.stamps = entries, stamps
            self.report = {k: v for k, v in report.items() if k != "code"}

    def _edit(self, filename, data, source, tree, parts, references):
        from .translate import _closure
        from .translate_py import _check_encoding

        _check_encoding(source, filename)
        compile(tree, filename, "exec", dont_inherit=True)
        # Traverse both directions. Newly referenced helpers enter through the
        # changed AST, existing callers through the previous emitted call graph.
        graph = {name: set(row["calls"]) for name, (row, _, _) in self.entries.items()}
        for name, refs in references.items():
            graph[name].update(refs)
        for name, calls in graph.items():
            for call in calls:
                graph[call].add(name)
        affected = _closure(references, graph)
        if len(affected) == len(parts):
            return None
        return self._merge(filename, data, parts, affected)

    def _merge(self, filename, data, parts, affected):
        from .translate import _library_files, lower_snippet
        entries = self.entries.copy()
        if affected:
            chunks, line = [], 1
            for name, (start, chunk, _) in parts.items():
                if name in affected:
                    chunks.extend((b"\n" * (start - line), chunk))
                    line = start + chunk.count(b"\n")
            changed_data = b"".join(chunks)
            if filename == "snippet.rs":
                # Changed bodies must still be independent, with exactly the
                # same names and line starts. Invalidate on insertions or shifts.
                expected = {name: parts[name][0] for name in affected}
                if _rust_lines(changed_data, self.stamps) != expected:
                    return None
            units, report, _ = lower_snippet(filename, changed_data)
            changed = _entries(units, report)
            if not changed or changed.keys() != affected:
                return None
            entries.update(changed)
        rows, bodies, specs = zip(*entries.values())
        if sum(map(len, bodies)) > MAX_RESPONSE_BYTES:
            return None
        record = dict(self.report["files"][0], sha256=digest(data), functions=list(rows))
        units = [(record, list(bodies), dict(zip(entries, specs)))]
        files = _library_files(units)
        hashes = {name: digest(text.encode()) for name, text in files.items()}
        self.entries = entries
        return units, dict(self.report, files=[record], sources=hashes), files
