"""Emit fresh local Python integer lists without allowing escaping aliases."""
from __future__ import annotations

import ast

from .core import require
from .translation import Value


def _make(e, name, expr):
    """Translate each initializer once, before the list's name becomes visible."""
    size = seed = None
    prefix = []
    match expr:
        case ast.Call(ast.Name("list"), [ast.Call(ast.Name("range"), [size], [])], []):
            pass
        case ast.List(elts):
            prefix = elts
        case ast.BinOp(ast.List([seed]), ast.Mult(), size):
            pass
        case ast.BinOp(ast.List(elts), ast.Add(), ast.BinOp(ast.List([seed]), ast.Mult(), size)):
            prefix = elts
        case _:
            return None

    require(name not in e.env and e.depth == e.loops, "create each local list in one unconditional binding")
    target = e.fresh("v_" + name)
    parts = []
    values = []
    for item in prefix:
        part = e.fresh("item")
        parts.append(f"let {part} = {e.expr(item, 'i32').code}")
        values.append(part)
    if seed is not None:
        repeated = e.fresh("repeated")
        parts.append(f"let {repeated} = {e.expr(seed, 'i32').code}")
    capacity = f"{len(prefix)}u64"
    if size is not None:
        count = e.fresh("count")
        parts.append(f"let {count} = std.num.max(0i32, {e.expr(size, 'i32').code})")
        extra = f"{count}.to_u64()"
        capacity = f"{capacity} + {extra}" if prefix else extra
    parts.append(f"let {target} = Vec.with_capacity<i32>({capacity})")
    parts.extend(f"{target}.push({value})" for value in values)
    if size is not None:
        index = e.fresh("index")
        item = repeated if seed is not None else index
        parts.append(f"for {index} in 0i32..{count} {{ {target}.push({item}) }}")
    e.env[name] = Value(target, "list")
    e.vectors[target] = e.depth
    return parts


def vector_statement(e, node):
    """Only move a fresh loop-local vector into an existing outer vector."""
    match node:
        case ast.Assign([ast.Name(name)], ast.Name(src)) if src in e.env and e.env[src].kind == "list":
            old = e.env.get(name)
            row = e.env[src]
            require(old and old.kind == "list" and e.vectors[old.code] < e.depth
                    and e.vectors[row.code] == e.depth == e.loops,
                    "list aliasing is unsupported, move only fresh rows into an outer list")
            del e.env[src]
            return [f"{old.code} = move {row.code}"]
        case ast.Assign([ast.Name(name)], expr):
            return _make(e, name, expr)
        case ast.Assign([ast.Subscript(ast.Name(name), idx)], value):
            target = e.env.get(name)
            require(target and target.kind == "list", "only a local integer list is mutable")
            val = e.fresh("value")
            return [f"let {val} = {e.expr(value, 'i32').code}",
                    f"{target.code}[{e.offset(idx, target.code + '.len()')}] = {val}"]
        case ast.Expr(ast.Call(ast.Attribute(ast.Name(name), "append"), [value], [])):
            target = e.env.get(name)
            require(target and target.kind == "list", "append requires a local integer list")
            val = e.fresh("value")
            return [f"let {val} = {e.expr(value, 'i32').code}", f"{target.code}.push({val})"]
    return None
