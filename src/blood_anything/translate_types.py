"""Infer missing result types in the shared scalar AST for Python and JavaScript."""
from __future__ import annotations

import ast
from collections import defaultdict, deque

from .translation import Function
from .translate_text import TEXT_RESULTS


def _infer(fn, signatures):
    """Infer unannotated signatures. The emitter verifies every use against the chosen type."""
    types = dict(fn.params)
    returns = []

    def combine(kinds):
        # A literal takes its enclosing width. Unknown calls gain a type as their helpers
        # are visited. Conflicting operands are diagnosed by the emitter.
        priority = ("", "int", "i32", "u32", "i64", "u64", "f64", "bool",
                    "bytes", "str", "utf8", "utf16", "char", "list", "strings")
        return max(kinds, key=priority.index, default="")

    def kind(expr):
        if isinstance(expr, ast.Name):
            return types.get(expr.id, "")
        if isinstance(expr, ast.Constant):
            return {bool: "bool", int: "int", float: "f64", str: "char"}[type(expr.value)]
        if isinstance(expr, (ast.Compare, ast.BoolOp)):
            return "bool"
        if isinstance(expr, ast.UnaryOp):
            return "bool" if isinstance(expr.op, ast.Not) else kind(expr.operand)
        if isinstance(expr, ast.List):
            return "list"
        if isinstance(expr, ast.Subscript):
            return "char" if kind(expr.value) == "str" else "i32"
        if isinstance(expr, ast.BinOp):
            if isinstance(expr.op, ast.Div):
                return "f64"
            values = [kind(expr.left), kind(expr.right)]
            if isinstance(expr.op, ast.Add) and "bool" in values:
                values = ["i32" if v == "bool" else v for v in values]
            return combine(values)
        if isinstance(expr, ast.IfExp):
            return combine(map(kind, (expr.body, expr.orelse)))
        if isinstance(expr, ast.Call):
            name = expr.func.id
            if getattr(expr.func, "builtin", False) and name in TEXT_RESULTS:
                return TEXT_RESULTS[name]
            if name in signatures and not getattr(expr.func, "builtin", False):
                return signatures[name]
            if name == "list":
                return "list"
            if name == "ord":
                return "i32"
            if name in ("abs", "min", "max"):
                return combine(map(kind, expr.args))
            if name in ("bool", "i32", "i64", "u32", "u64", "f64"):
                return name
            if name != "len":
                return signatures.get(name, "")
        return "i32"  # len(bytes) and bytes[index]

    def block(stmts):
        for stmt in stmts:
            if isinstance(stmt, ast.Return):
                returns.append(kind(stmt.value))
            elif isinstance(stmt, ast.Assign):
                if isinstance(stmt.targets[0], ast.Tuple):
                    values = list(map(kind, stmt.value.elts))
                    types.update((t.id, v) for t, v in zip(stmt.targets[0].elts, values))
                else:
                    value = kind(stmt.value)
                    types.update((t.id, value) for t in stmt.targets if isinstance(t, ast.Name))
            elif isinstance(stmt, ast.AnnAssign):
                types[stmt.target.id] = stmt.annotation.id
            elif isinstance(stmt, ast.AugAssign):
                types[stmt.target.id] = kind(ast.BinOp(stmt.target, stmt.op, stmt.value))
            elif isinstance(stmt, (ast.If, ast.For, ast.While)):
                if isinstance(stmt, ast.For):
                    if isinstance(stmt.target, ast.Tuple):
                        idx, item = stmt.target.elts
                        types[idx.id] = "i32"
                        types[item.id] = "char" if kind(stmt.iter.args[0]) == "str" else "i32"
                    else:
                        chars = isinstance(stmt.iter, ast.Name) and kind(stmt.iter) == "str"
                        types[stmt.target.id] = "char" if chars else "i32"
                block(stmt.body)
                block(stmt.orelse)

    block(fn.body)
    return combine(returns)


def resolve_results(functions: list[Function], *, imported: dict[str, str] | None = None) -> None:
    """Fill unannotated results in place and refuse functions without a scalar result."""
    signatures = dict(imported or {})
    signatures.update((fn.name, fn.result) for fn in functions)
    untyped = {fn.name: fn for fn in functions if not fn.result and not fn.reason}
    callers = defaultdict(set)
    for fn in untyped.values():
        for stmt in fn.body:
            for node in ast.walk(stmt):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in untyped
                        and not getattr(node.func, "builtin", False)):
                    callers[node.func.id].add(fn.name)
    # Revisit callers when a helper gains a more specific result type. This handles
    # forward references and recursive calls with a typed base case in either order.
    pending = deque(untyped)
    queued = set(untyped)
    while pending:
        name = pending.popleft()
        queued.remove(name)
        fn = untyped[name]
        try:
            result = _infer(fn, signatures)
        except RecursionError:
            fn.reason = "expression too deep to infer a result"
            continue
        if result == "int":
            result = "i32"
        if result != fn.result:
            signatures[name] = fn.result = result
            for caller in callers[name] - queued:
                pending.append(caller)
                queued.add(caller)
    for fn in untyped.values():
        if fn.result == "strings":
            fn.reason = "call a string filter as a top-level function"
        elif fn.result in ("str", "bytes", "utf8", "utf16", "list", "char"):
            fn.reason = f"{fn.result} cannot be returned, expected a scalar result"
        elif not fn.result and not fn.reason:
            fn.reason = "could not infer a scalar result, add a return annotation"
        if fn.reason:
            fn.params, fn.result, fn.body = [], "", []
