"""Partition two return trees into disjoint integer boxes with fixed expressions.

Both readers validate the entire tree, even arms outside the requested bounds.
No original source, Blood or translated guard is executed.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import re

from .core import require

MIN, MAX = -(2**31), 2**31 - 1
_OPS = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}
_REVERSE = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}


@dataclass
class _Guard:
    name: str
    low: int
    high: int
    yes: _Guard | ast.expr
    no: _Guard | ast.expr


def _guard(left, op, right, bindings, yes, no):
    """Normalize to membership in one closed interval on a single parameter."""
    if not isinstance(left, ast.Name):
        left, right, op = right, left, _REVERSE[op]
    require(isinstance(left, ast.Name) and left.id in bindings,
            "compare a parameter to an i32 literal")
    sign = 1
    if isinstance(right, ast.UnaryOp) and isinstance(right.op, (ast.USub, ast.UAdd)):
        sign, right = (-1 if isinstance(right.op, ast.USub) else 1), right.operand
    require(isinstance(right, ast.Constant) and type(right.value) is int
            and MIN <= sign * right.value <= MAX, "expected an i32 threshold")
    k = sign * right.value
    if op == "!=":
        op, yes, no = "==", no, yes
    lo, hi = {"<": (MIN, k - 1), "<=": (MIN, k), "==": (k, k),
              ">=": (k, MAX), ">": (k + 1, MAX)}[op]
    return _Guard(bindings[left.id], lo, hi, yes, no)


def _check_leaf(expr, bindings):
    for item in ast.walk(expr):
        if isinstance(item, ast.Name):
            require(item.id in bindings, "expected an integer parameter")
        elif isinstance(item, ast.Constant):
            require(type(item.value) is int, "expected an integer literal")
        else:
            require(isinstance(item, (ast.BinOp, ast.UnaryOp, ast.Load, ast.Add, ast.Sub, ast.Mult,
                                      ast.UAdd, ast.USub)), "unsupported guarded return expression")
    return expr


def _tree(block, bindings):
    """Fold statements backwards so a missing else uses the actual continuation."""
    def branch(test, yes, no):
        require(isinstance(test, ast.Compare) and len(test.ops) == 1 and type(test.ops[0]) in _OPS,
                "expected a single threshold comparison")
        return _guard(test.left, _OPS[type(test.ops[0])], test.comparators[0], bindings, yes, no)

    def value(expr):
        if isinstance(expr, ast.IfExp):
            return branch(expr.test, value(expr.body), value(expr.orelse))
        return _check_leaf(expr, bindings)

    def lower(body, after):
        falls_through = True
        for i, stmt in enumerate(reversed(body)):
            if isinstance(stmt, ast.Return):
                require(stmt.value and not i, "expected a final return expression")
                after, falls_through = value(stmt.value), False
            else:
                require(isinstance(stmt, ast.If), "expected a threshold guard or return")
                yes, left = lower(stmt.body, after)
                no, right = lower(stmt.orelse, after)
                require(yes is not None and no is not None, "missing return after a guard")
                require(not i or left or right, "extra statements after guarded return")
                after = branch(stmt.test, yes, no)
                falls_through &= left or right
        return after, falls_through

    require(block, "missing function body")
    return lower(block, None)[0]


def _blood(lines, expression):
    """Read only complete Blood guard, else and return statements."""
    pos = 0

    def comparison(test):
        match = re.fullmatch(r"([^<>=!]+)(<=|>=|==|!=|<|>)([^<>=!]+)", test)
        require(match, "expected a single Blood threshold comparison")
        op = next(kind for kind, token in _OPS.items() if token == match[2])
        return ast.Compare(expression(match[1]), [op()], [expression(match[3])])

    def read():
        nonlocal pos
        result = []
        while pos < len(lines) and not lines[pos].startswith("}"):
            line = lines[pos]
            pos += 1
            if line.startswith("return "):
                text = line[7:].strip()
                inline = re.fullmatch(r"\(if \(([^{}]+)\) \{ ([^{}]+) \} else \{ ([^{}]+) \}\)", text)
                expr = (ast.IfExp(comparison(inline[1]), expression(inline[2]), expression(inline[3]))
                        if inline else expression(text))
                result.append(ast.Return(expr))
                continue
            test = re.fullmatch(r"if \(([^{}]+)\) \{", line)
            require(test, "expected a Blood threshold guard or return")
            yes = read()
            no = []
            if pos < len(lines) and lines[pos] == "} else {":
                pos += 1
                no = read()
            require(pos < len(lines) and lines[pos] == "}", "expected a closing Blood guard")
            pos += 1
            result.append(ast.If(comparison(test[1]), yes, no))
        require(result, "empty Blood block")
        return result

    body = read()
    require(pos == len(lines), "extra statements after guarded Blood return")
    return body


def _split(node, box):
    if not isinstance(node, _Guard):
        yield box, node
        return
    a, b = box[node.name]
    # Clip to [a,b]. Equality can leave two disconnected false arms.
    for lo, hi, child in ((a, min(b, node.low - 1), node.no),
                          (max(a, node.low), min(b, node.high), node.yes),
                          (max(a, node.high + 1), b, node.no)):
        if lo <= hi:
            yield from _split(child, {**box, node.name: (lo, hi)})


def regions(block, body, parameters, bounds, expression):
    """Refine each Python region with the actual guards in the edited port."""
    source = _tree(block, {n: n for n in bounds})
    port = _tree(_blood(body, expression), dict(zip(parameters, bounds, strict=True)))
    for outer, py in _split(source, bounds):
        for inner, blood in _split(port, outer):
            yield inner, py, blood
