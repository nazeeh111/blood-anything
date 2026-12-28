"""Read Python functions without importing their module or evaluating annotations."""
from __future__ import annotations

import ast
from collections import Counter
import math

from .core import Problem, require
from .translation import Function
from .translate_types import resolve_results


_TYPES = {"int": "i32", "float": "f64", "bool": "bool", "bytes": "bytes",
          "i32": "i32", "u32": "u32", "i64": "i64", "u64": "u64", "f64": "f64"}
_BUILTINS = {"abs", "min", "max", "len", "range", "int", "float", "bool"}
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _annotation(node):
    value = node.id if isinstance(node, ast.Name) else (
        node.value if isinstance(node, ast.Constant) else None)
    require(value in _TYPES, f"line {node.lineno}: use int, float, bool, bytes or a fixed-width scalar annotation")
    return _TYPES[value]


def _literal(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float, bool):
        return node.value
    if (isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float)):
        return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
    return None


def _bindings(module):
    """Only inline a module literal with one unambiguous, unconditional binding."""
    names = Counter()
    values = {}
    for stmt in module.body:
        if isinstance(stmt, (*_DEFS, ast.ClassDef)):
            names[stmt.name] += 1
            continue
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            value = _literal(stmt.value)
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                if isinstance(target, ast.Name) and value is not None:
                    values[target.id] = value
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names[node.id] += 1
            elif isinstance(node, ast.alias):
                names[node.asname or node.name.split(".")[0]] += 1
            elif isinstance(node, (*_DEFS, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
                names[node.name] += 1
            elif isinstance(node, ast.MatchMapping):
                names[node.rest] += 1
    for node in ast.walk(module):
        if isinstance(node, ast.Global):
            names.update(node.names)
        elif isinstance(node, ast.NamedExpr):
            # Expressions in decorators and defaults also run at definition time.
            names[node.target.id] += 1
    constants = {name: value for name, value in values.items() if names[name] == 1 and "*" not in names}
    return names, constants


class _Body(ast.NodeTransformer):
    """Validate Python-specific semantics before the common emitter checks types and flow."""

    def __init__(self, fn, params, names, constants, helpers):
        self.locals = {name for name, _ in params}
        # A store anywhere in the function shadows a global throughout its body.
        self.locals.update(n.id for n in ast.walk(fn)
                           if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
        self.names, self.constants, self.helpers = names, constants, helpers

    def visit(self, node):
        try:
            return super().visit(node)
        except Problem as exc:
            if isinstance(node, ast.stmt) and not str(exc).startswith("line "):
                raise Problem(f"line {node.lineno}: {exc}") from exc
            raise

    def generic_visit(self, node):
        if not isinstance(node, (
            ast.Assign, ast.AugAssign, ast.If, ast.While, ast.Return, ast.Break, ast.Continue,
            ast.Pass, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Subscript,
            ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.LShift, ast.RShift,
            ast.BitAnd, ast.BitOr, ast.BitXor, ast.UAdd, ast.USub, ast.Not, ast.Invert,
            ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Load,
        )):
            raise Problem(f"unsupported Python {type(node).__name__}")
        require(not getattr(node, "type_comment", None), "use inline annotations instead of type comments")
        if isinstance(node, ast.While):
            require(not node.orelse, "loop else blocks need a manual port")
        if isinstance(node, ast.Return):
            require(node.value is not None, "return a scalar value on every path")
        if isinstance(node, ast.AugAssign):
            require(isinstance(node.target, ast.Name), "only local variables can be updated")
        return super().generic_visit(node)

    def visit_For(self, node):
        require(not node.orelse, "loop else blocks need a manual port")
        require(not node.type_comment, "use inline annotations instead of type comments")
        require(isinstance(node.target, ast.Name), "iterate a single variable over range or bytes")
        if isinstance(node.iter, ast.Name):
            node.iter = self.visit(node.iter)
        else:
            call = node.iter
            require(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "range" and 1 <= len(call.args) <= 3 and not call.keywords,
                    "only range and bytes loops are supported")
            require("range" not in self.locals and "range" not in self.names and "*" not in self.names,
                    "shadowed range builtin")
            call.func.builtin = True
            call.args = [self.visit(arg) for arg in call.args]
        node.body = [self.visit(stmt) for stmt in node.body]
        return node

    def visit_Assign(self, node):
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple):
            target = node.targets[0]
            require(isinstance(node.value, ast.Tuple) and len(target.elts) == len(node.value.elts) == 2
                    and all(isinstance(t, ast.Name) for t in target.elts),
                    "simultaneous assignment requires two names and two values")
            require(not node.type_comment, "use inline annotations instead of type comments")
            node.value.elts = [self.visit(v) for v in node.value.elts]
            return node
        require(all(isinstance(t, ast.Name) for t in node.targets), "only local variables can be assigned")
        return self.generic_visit(node)

    def visit_AnnAssign(self, node):
        require(isinstance(node.target, ast.Name) and node.value is not None,
                "initialize each annotated local variable")
        node.annotation = ast.copy_location(ast.Name(_annotation(node.annotation), ast.Load()), node.annotation)
        node.value = self.visit(node.value)
        return node

    def visit_Name(self, node):
        if node.id in self.locals:
            return node
        require(node.id in self.constants, f"line {node.lineno}: unresolved or mutable global {node.id!r}")
        return self.visit_Constant(ast.copy_location(ast.Constant(self.constants[node.id]), node))

    def visit_Constant(self, node):
        value = node.value
        require(type(value) in (int, bool) or (type(value) is float and math.isfinite(value)),
                f"line {node.lineno}: only finite scalar literals are supported")
        return node

    def visit_Call(self, node):
        require(isinstance(node.func, ast.Name) and not node.keywords,
                "use direct helper calls with positional arguments")
        name = node.func.id
        require(name not in self.locals and "*" not in self.names,
                f"line {node.lineno}: cannot resolve shadowed call {name!r}")
        if name in self.helpers:
            require(self.names[name] == 1, f"line {node.lineno}: ambiguous helper {name!r}")
        elif name in _BUILTINS:
            require(name not in self.names, f"line {node.lineno}: shadowed builtin {name!r}")
            require(name != "range", "range is only supported in a for loop")
            enough = len(node.args) >= 2 if name in ("min", "max") else len(node.args) == 1
            require(enough, f"unsupported argument count for {name!r}")
            node.func.builtin = True
            node.func.id = _TYPES.get(name, name)
        else:
            raise Problem(f"line {node.lineno}: expected a local helper, found {name!r}")
        node.args = [self.visit(arg) for arg in node.args]
        return node


def _function(node, names, constants, helpers):
    require(isinstance(node, ast.FunctionDef), "async functions need a manual port")
    require(names[node.name] == 1, f"multiple bindings for {node.name!r}")
    require(not node.decorator_list, "decorated functions need a manual port")
    require(not getattr(node, "type_params", None), "generic functions need concrete parameter types")
    args = node.args
    require(not (args.kwonlyargs or args.vararg or args.kwarg or args.defaults),
            "use positional parameters without defaults or variadic arguments")
    positional = args.posonlyargs + args.args
    require(not node.type_comment and not any(arg.type_comment for arg in positional),
            "use inline annotations instead of type comments")
    params = [(arg.arg, _annotation(arg.annotation) if arg.annotation else "i32") for arg in positional]
    result = _annotation(node.returns) if node.returns else ""
    require(result != "bytes", "bytes can only be passed as read-only input")
    visitor = _Body(node, params, names, constants, helpers)
    body = node.body[1:] if ast.get_docstring(node) is not None else node.body
    body = [visitor.visit(stmt) for stmt in body]
    require(any(isinstance(n, ast.Return) for n in ast.walk(node)), "expected a scalar return")
    return Function(node.name, params, result, body, node.lineno)


def parse(source: str, path: str) -> list[Function]:
    try:
        module = ast.parse(source.removeprefix("\ufeff"), filename=path, type_comments=True)
        # ast.parse alone accepts invalid scopes, duplicate parameters and misplaced break/return.
        compile(module, path, "exec", dont_inherit=True)
    except SyntaxError as exc:
        raise Problem(f"{path}:{exc.lineno}: {exc.msg}") from exc
    except (ValueError, RecursionError, OverflowError) as exc:
        raise Problem(f"{path}: invalid Python module: {exc}") from exc
    names, constants = _bindings(module)
    definitions = [node for node in module.body if isinstance(node, _DEFS)]
    helpers = {node.name for node in definitions}
    functions = []
    for node in definitions:
        try:
            fn = _function(node, names, constants, helpers)
        except (Problem, RecursionError) as exc:
            fn = Function.blocked(node.name, node.lineno, str(exc))
        fn.public = not node.name.startswith("_")
        functions.append(fn)
    resolve_results(functions)
    return functions
