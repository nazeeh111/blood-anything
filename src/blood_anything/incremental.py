"""Reuse one successful module in one live editor stream.

Python still parses and validates the complete input. Only unchanged functions
outside the edited call components can bypass lowering. No source text, AST,
malformed output, or caller-supplied examples survive in this cache.
"""
from __future__ import annotations

import ast

from .core import Problem, digest
from .snippet import MAX_RESPONSE_BYTES

MAX_FUNCTIONS = 256


def _index(data):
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
        parts[fn.name] = (fn, chunk, digest(chunk))
    return source, tree, parts


def _entries(units, report):
    if report["partial"] or len(units) != 1:
        return None
    record, code, exports = units[0]
    if (len(exports) != len(record["functions"]) or sum(map(len, code)) > MAX_RESPONSE_BYTES or
            any(s["result"] != "i32" or any(p != "i32" for p in s["params"]) for s in exports.values())):
        return None
    return {row["name"]: (row, block, exports[row["name"]])
            for row, block in zip(record["functions"], code, strict=True)}


class PythonEdits:
    """One bounded set of emitted definitions, shared only inside serve()."""

    def __init__(self):
        self.entries = {}
        self.stamps = {}
        self.report = None

    def lookup(self, filename, data):
        """Return stamps for a cacheable miss, or the reused result on a hit."""
        if filename != "snippet.py" or data.count(b"\n") < 2:
            return None, None
        try:
            index = _index(data)
            if not index:
                return None, None
            source, tree, parts = index
            stamps = {name: (fn.lineno, sha) for name, (fn, _, sha) in parts.items()}
            dirty = {name for name in stamps if stamps[name] != self.stamps.get(name)}
            # Global and assignment expressions can introduce bindings even
            # inside a function. Never carry them across an edit.
            references = {}
            for name in dirty:
                refs = references[name] = set()
                for item in ast.walk(parts[name][0]):
                    if isinstance(item, (ast.Global, ast.NamedExpr)):
                        return None, None
                    if isinstance(item, ast.Name) and item.id in parts:
                        refs.add(item.id)
            if list(stamps) == list(self.stamps) and len(dirty) < len(parts):
                result = self._edit(filename, data, source, tree, parts, references)
                if result:
                    self.stamps = stamps
                    return None, result
            return stamps, None
        except (Problem, SyntaxError, ValueError, RecursionError, OverflowError):
            # Preserve the standard translator's diagnostics and error positions.
            return None, None

    def remember(self, stamps, units, report):
        entries = _entries(units, report)
        if entries and list(entries) == list(stamps):
            self.entries, self.stamps = entries, stamps
            self.report = {k: v for k, v in report.items() if k != "code"}

    def _edit(self, filename, data, source, tree, parts, references):
        from .translate import _closure, _library_files, lower_snippet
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
        entries = self.entries.copy()
        if affected:
            chunks, line = [], 1
            for name, (fn, chunk, _) in parts.items():
                if name in affected:
                    chunks.extend((b"\n" * (fn.lineno - line), chunk))
                    line = fn.end_lineno + 1
            units, report, _ = lower_snippet(filename, b"".join(chunks))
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
