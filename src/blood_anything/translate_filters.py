"""Translate pure, stable JS/TS string-array filters to a single slice call."""
from __future__ import annotations

import ast

from .core import require
from .translation import Function, Value


def _expect(cursor, tokens):
    for word in tokens.split():
        cursor.take(word)


def _arrow(cursor, source):
    _expect(cursor, f"{source} . filter (")
    paren = cursor.accept("(")
    name = cursor.identifier()
    if paren:
        require(cursor.annotation() in (None, "utf16"), "filter items must be strings")
        cursor.take(")")
    require(not cursor.newline(), "unexpected newline before filter arrow")
    cursor.take("=>")
    cursor.declare(name, False)
    cursor.parameters.add(name)
    block = cursor.accept("{")
    if block:
        cursor.take("return")
        require(not cursor.newline(), "filter return must have a value")
    predicate = cursor.expr()
    if block:
        cursor.end()
        cursor.take("}")
    cursor.take(")")
    return name, predicate


def _loop(cursor, source):
    """Accept one push, guarded by if or by a preceding continue."""
    require(cursor.take() in {"let", "const"}, "expected a fresh result array")
    output = cursor.identifier()
    cursor.declare(output, False)
    require(cursor.annotation() in (None, "strings"), "expected a string array")
    _expect(cursor, "= [ ]")
    cursor.end()
    _expect(cursor, "for (")
    require(cursor.take() in {"let", "const"}, "expected a local loop variable")
    name = cursor.identifier()
    cursor.declare(name, False)
    cursor.parameters.add(name)
    _expect(cursor, f"of {source} ) {{ if (")
    predicate = cursor.expr()
    cursor.take(")")
    guard = cursor.accept("{")
    skip = cursor.accept("continue")
    if skip:
        cursor.end()
        if guard:
            cursor.take("}")
        predicate = ast.UnaryOp(ast.Not(), predicate)
    _expect(cursor, f"{output} . push ( {name} )")
    cursor.end()
    if guard and not skip:
        cursor.take("}")
    _expect(cursor, "} return")
    require(not cursor.newline(), "return must have a value")
    cursor.take(output)
    return name, predicate


def parse_filter(cursor, name, params, result, line, arrow):
    """Represent a stable subsequence as a comprehension with one predicate."""
    require(len(params) == 1 and params[0][1] == "strings" and result in (None, "strings"),
            "expected one string array and a string array result")
    source = params[0][0]
    block = cursor.accept("{")
    require(block or arrow, "expected a filter function body")
    if not block or cursor.accept("return"):
        require(not block or not cursor.newline(), "return must have a value")
        item, keep = _arrow(cursor, source)
    else:
        item, keep = _loop(cursor, source)
    if block:
        cursor.end()
        cursor.take("}")
    require(not cursor.peek(), "unexpected statements after the filter")
    require(not any(isinstance(n, ast.Name) and n.id == source and not getattr(n, "builtin", False)
                    for n in ast.walk(keep)), "filter must depend on one element at a time")
    gen = ast.comprehension(ast.Name(item, ast.Store()), ast.Name(source, ast.Load()), [keep], 0)
    expr = ast.ListComp(ast.Name(item, ast.Load()), [gen])
    return Function(name, params, "strings", [ast.Return(expr, lineno=line)], line)


def emit_filter(e):
    # Input and output share an encoding. Retaining whole records means output
    # capacity never exceeds input size, including empty strings and duplicates.
    gen, = e.fn.body[0].value.generators
    e.env[gen.target.id] = Value("item", "utf16")
    predicate = e.condition(gen.ifs[0])
    return f"""// Each record is a u32 byte length followed by UTF-16LE code units.
pub fn {e.target(e.fn.name)}(data: [u8], mut output: [u8]) -> u64 {{
    let pos = 0u64
    let used = 0u64
    while pos < data.len() {{
        let width = std.bytes.load_u32_le(data, pos).to_u64()
        let end = pos + 4u64 + width
        assert(width % 2 == 0 && end <= data.len())
        let item = data[pos + 4u64..end]
        if {predicate} {{
            for i in pos..end {{
                output[used] = data[i]
                used += 1u64
            }}
        }}
        pos = end
    }}
    used
}}"""
