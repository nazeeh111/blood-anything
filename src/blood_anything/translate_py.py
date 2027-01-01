"""Read Python functions without importing their module or evaluating annotations."""
from __future__ import annotations

import ast
from collections import Counter
from encodings import normalize_encoding
from encodings.aliases import aliases
from io import StringIO
import math
from pathlib import Path
import sys
import tokenize

from .core import Problem, digest, require
from .translation import Function
from .translate_text import text_call
from .translate_types import resolve_results


_TYPES = {"int": "i32", "float": "f64", "bool": "bool", "bytes": "bytes", "str": "str",
          "i32": "i32", "u32": "u32", "i64": "i64", "u64": "u64", "f64": "f64"}
_BUILTINS = {"abs", "min", "max", "len", "range", "int", "float", "bool"}
_REDUCTIONS = {"sum", "any", "all"}
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)
_TEXT_METHODS = {"startswith": "__text_starts", "endswith": "__text_ends",
                 "find": "__text_find", "count": "__text_count"}


def _annotation(node):
    value = node.id if isinstance(node, ast.Name) else (
        node.value if isinstance(node, ast.Constant) else None)
    require(value in _TYPES, f"line {node.lineno}: use int, float, bool, bytes, str or a fixed-width scalar annotation")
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


class _Reductions(ast.NodeTransformer):
    """Expand direct reductions before validating the resulting scalar loop."""

    def __init__(self, fn, params, names):
        self.params = dict(params)
        referenced = [n for n in ast.walk(fn) if isinstance(n, ast.Name)]
        self.taken = set(self.params) | {n.id for n in referenced}
        self.builtins = _REDUCTIONS - names.keys()
        self.assigned = {n.id for n in referenced if isinstance(n.ctx, ast.Store)}
        self.shadowed = set(self.params) | self.assigned

    def fresh(self, stem):
        name, n = stem, 1
        while name in self.taken:
            n += 1
            name = f"{stem}_{n}"
        self.taken.add(name)
        return name

    def expand(self, stmt):
        call = stmt.value
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in self.builtins):
            return stmt
        name = call.func.id
        prefix = f"line {call.lineno}: "
        require(name not in self.shadowed, prefix + f"shadowed {name} builtin")
        require(len(call.args) == 1 and not call.keywords,
                prefix + f"{name} expects one iterable" + (" without a start" if name == "sum" else ""))
        source = call.args[0]
        item = self.fresh(f"{name}_item")
        total = self.fresh("subtotal" if name == "sum" else f"{name}_result")
        target = ast.Name(item, ast.Store())
        value, filters = ast.Name(item, ast.Load()), []
        sequence = source
        text = False
        if isinstance(source, ast.GeneratorExp):
            require(len(source.generators) == 1, prefix + f"{name} expects one generator loop")
            loop = source.generators[0]
            require(not loop.is_async, prefix + f"{name} needs a synchronous loop")
            value, filters, source = source.elt, loop.ifs, loop.iter
            match loop.target, source:
                case ast.Name(variable), _:
                    bindings = {variable: item}
                    sequence = source
                case (ast.Tuple([ast.Name(i), ast.Name(variable)]),
                      ast.Call(ast.Name("enumerate"), [ast.Name() as sequence], [])):
                    require(i != variable, prefix + "enumerate needs distinct index and item variables")
                    require(self.params.get(sequence.id) in {"bytes", "str"},
                            prefix + "enumerate needs a bytes or str parameter")
                    index = self.fresh(f"{name}_index")
                    bindings = {i: index, variable: item}
                    target = ast.Tuple([ast.Name(index, ast.Store()), target], ast.Store())
                case _:
                    raise Problem(prefix + f"{name} needs one variable or an index and item from enumerate(sequence)")
            text = isinstance(sequence, ast.Name) and self.params.get(sequence.id) == "str"
            # A comprehension has its own scope. Keep its binding out of the
            # enclosing function, including inside the iterable expression.
            for expr in [value, *filters]:
                if text and not isinstance(expr, ast.Compare):
                    # A sum can count matches or add positions. Characters
                    # themselves are neither integers nor truth predicates.
                    require(name == "sum" and expr is value and not any(
                        isinstance(n, ast.Name) and n.id == variable for n in ast.walk(expr)),
                        prefix + f"{name} needs a character comparison")
                for part in ast.walk(expr):
                    require(not isinstance(part, (ast.Call, ast.NamedExpr, ast.Await)),
                            prefix + f"calls and side effects in {name} generators need a manual port")
                    if isinstance(part, ast.Div) or (isinstance(part, ast.Constant) and
                            type(part.value) not in (int, bool) and not (
                                text and isinstance(expr, ast.Compare) and type(part.value) is str)):
                        raise Problem(prefix + f"{name} requires integer terms")
                    if isinstance(part, ast.Name):
                        if part.id in bindings and isinstance(part.ctx, ast.Load):
                            part.id = bindings[part.id]
                        else:
                            kind = self.params.get(part.id)
                            safe = (kind == "i32" and part.id not in self.assigned
                                    if name == "sum" else kind in {"i32", "bool"})
                            require(safe and isinstance(part.ctx, ast.Load),
                                    prefix + f"{name} generator cannot capture {part.id!r}")
        is_bytes = isinstance(sequence, ast.Name) and self.params.get(sequence.id) == "bytes"
        is_range = isinstance(source, ast.Call) and isinstance(source.func, ast.Name) and source.func.id == "range"
        require(is_bytes or is_range or text,
                prefix + f"{name} expects a bytes parameter or range, or a supported generator")
        if name == "sum":
            # Python counts true predicates as one. Blood requires explicit integers.
            match value:
                case ast.Compare() | ast.UnaryOp(ast.Not()) | ast.Constant(True | False):
                    value = ast.IfExp(value, ast.Constant(1), ast.Constant(0))
            initial = 0
            body = ast.AugAssign(ast.Name(total, ast.Store()), ast.Add(), value)
        else:
            # The initial result covers empty inputs and fully filtered generators.
            initial = name == "all"
            stop = ast.UnaryOp(ast.Not(), value) if initial else value
            change = ast.Assign([ast.Name(total, ast.Store())], ast.Constant(not initial))
            body = ast.If(stop, [change, ast.Break()], [])
        init = ast.Assign([ast.Name(total, ast.Store())], ast.Constant(initial))
        for condition in reversed(filters):
            body = ast.If(condition, [body], [])
        loop = ast.For(target, source, [body], [])
        stmt.value = ast.Name(total, ast.Load())
        return [ast.fix_missing_locations(ast.copy_location(n, stmt)) for n in (init, loop, stmt)]

    visit_Return = visit_Assign = visit_AnnAssign = expand


class _Body(ast.NodeTransformer):
    """Validate Python-specific semantics before the common emitter checks types and flow."""

    def __init__(self, fn, params, names, constants, helpers):
        self.params = dict(params)
        self.locals = set(self.params)
        self.vectors = set()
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
            match node.value:
                case ast.Name(name):
                    require(name not in self.vectors and self.params.get(name) not in {"str", "bytes"},
                            "return a scalar instead of a sequence")
                case ast.Subscript(ast.Name(name)) if self.params.get(name) == "str":
                    raise Problem("use ord to return a character's numeric value")
        if isinstance(node, ast.AugAssign):
            require(isinstance(node.target, ast.Name), "only local variables can be updated")
        return super().generic_visit(node)

    def _builtin(self, call):
        name = call.func.id
        require(name not in self.locals and name not in self.names and "*" not in self.names,
                f"line {call.lineno}: shadowed {name} builtin")
        call.func.builtin = True

    def visit_For(self, node):
        require(not node.orelse, "loop else blocks need a manual port")
        require(not node.type_comment, "use inline annotations instead of type comments")
        match node.target, node.iter:
            case ast.Name(), ast.Name():
                node.iter = self.visit(node.iter)
            case ast.Name(), ast.Call(ast.Name("range"), args, []) if 1 <= len(args) <= 3:
                self._builtin(node.iter)
                node.iter.args = [self.visit(arg) for arg in args]
            case ast.Tuple([ast.Name(i), ast.Name(item)]), ast.Call(ast.Name("enumerate"), [ast.Name() as seq], []):
                require(i != item, "enumerate needs distinct index and item variables")
                self._builtin(node.iter)
                node.iter.args[0] = self.visit(seq)
            case _:
                raise Problem("use a range, named sequence or index and item from enumerate(sequence)")
        node.body = [self.visit(stmt) for stmt in node.body]
        return node

    def _vector_item(self, item):
        value = self.visit(item)
        require(not isinstance(value, ast.Constant) or type(value.value) is int,
                "local lists require integer elements")
        return value

    def _vector_init(self, expr):
        """Accept only fresh local lists. Keep their construction visible to the emitter."""
        match expr:
            case ast.Call(ast.Name("list"), [ast.Call(ast.Name("range"), [stop], []) as span], []):
                self._builtin(expr)
                self._builtin(span)
                span.args[0] = self.visit(stop)
                return True
            case ast.List():
                literals = [expr]
            case ast.BinOp(ast.List([_]) as seed, ast.Mult(), count):
                literals = [seed]
                expr.right = self.visit(count)
            case ast.BinOp(ast.List() as prefix, ast.Add(), ast.BinOp(ast.List([_]) as seed, ast.Mult(), count)):
                literals = [prefix, seed]
                expr.right.right = self.visit(count)
            case _:
                return False
        for literal in literals:
            literal.elts = [self._vector_item(item) for item in literal.elts]
        return True

    def visit_Expr(self, node):
        match node.value:
            case ast.Call(ast.Attribute(ast.Name(name), "append"), [item], []) if name in self.vectors:
                node.value.args[0] = self._vector_item(item)
                return node
            case _:
                raise Problem("unsupported expression statement, expected local_list.append(value)")

    def visit_Assign(self, node):
        require(not node.type_comment, "use inline annotations instead of type comments")
        match node.targets:
            case [ast.Name(name)] if self._vector_init(node.value):
                require(name not in self.params, "use a new local variable for a list")
                self.vectors.add(name)
                return node
            case [ast.Subscript(ast.Name(name), index) as target]:
                require(name in self.vectors, "indexed updates require a local list")
                target.slice = self.visit(index)
                node.value = self._vector_item(node.value)
                return node
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple):
            target = node.targets[0]
            require(isinstance(node.value, ast.Tuple) and len(target.elts) == len(node.value.elts) == 2
                    and all(isinstance(t, ast.Name) for t in target.elts),
                    "simultaneous assignment requires two names and two values")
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

    def _character_or_value(self, node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            require(len(node.value) == 1 and not 0xD800 <= ord(node.value) <= 0xDFFF,
                    f"line {node.lineno}: expected one Unicode scalar")
            return node
        return self.visit(node)

    def _text(self, node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            require(not any(0xD800 <= ord(c) <= 0xDFFF for c in node.value),
                    f"line {node.lineno}: string literals require Unicode scalars")
            return True
        return isinstance(node, ast.Name) and self.params.get(node.id) == "str"

    def visit_Compare(self, node):
        # Only whole strings use the byte-slice operations. Indexed characters
        # and loop variables still compare as individual Unicode scalars.
        if (len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq, ast.In, ast.NotIn))
                and self._text(node.left) and self._text(node.comparators[0])):
            op, left, right = node.ops[0], node.left, node.comparators[0]
            if isinstance(op, (ast.In, ast.NotIn)):
                call = text_call("__text_includes", right, left)
            else:
                call = text_call("__text_equal", left, right)
            return ast.UnaryOp(ast.Not(), call) if isinstance(op, (ast.NotEq, ast.NotIn)) else call
        node.left = self._character_or_value(node.left)
        node.ops = [self.visit(op) for op in node.ops]
        node.comparators = [self._character_or_value(arg) for arg in node.comparators]
        return node

    def visit_Call(self, node):
        match node:
            case ast.Call(ast.Attribute(data, method), args, keywords) if method in _TEXT_METHODS and self._text(data):
                require(len(args) == 1 and not keywords and self._text(args[0]),
                        f"str.{method} expects one str parameter or string literal")
                return text_call(_TEXT_METHODS[method], data, args[0])
            case ast.Call(ast.Name("len"), [ast.Call(ast.Attribute(data, "split"), [], [])], []) if self._text(data):
                self._builtin(node)
                return text_call("__text_words", data)
        require(isinstance(node.func, ast.Name) and not node.keywords,
                "use direct helper calls with positional arguments")
        name = node.func.id
        if name == "ord":
            self._builtin(node)
            require(len(node.args) == 1, "ord expects one character")
            node.args[0] = self._character_or_value(node.args[0])
            return node
        require(name not in self.locals and "*" not in self.names,
                f"line {node.lineno}: cannot resolve shadowed call {name!r}")
        if name in self.helpers:
            require(self.names[name] == 1, f"line {node.lineno}: ambiguous helper {name!r}")
        elif name in _REDUCTIONS:
            require(name not in self.names, f"line {node.lineno}: shadowed {name} builtin")
            raise Problem(f"line {node.lineno}: assign or return {name} directly")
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


def _parameters(name, positional, hints):
    """Specialize missing annotations before validating operations such as sum(bytes)."""
    kinds = hints.get(name)
    require(name not in hints or (isinstance(kinds, (list, tuple)) and len(kinds) == len(positional)),
            f"{name} expects {len(positional)} parameter types")
    params = []
    for i, arg in enumerate(positional):
        declared = _annotation(arg.annotation) if arg.annotation else None
        kind = "i32"
        if kinds is not None:
            kind = kinds[i]
            require(isinstance(kind, str) and kind in _TYPES.values(),
                    f"unsupported input type for {arg.arg}")
            require(not declared or kind == declared
                    or (kind == "i32" and declared in {"i64", "u32", "u64", "f64"}),
                    f"input type for {arg.arg} conflicts with the Python annotation")
        params.append((arg.arg, declared or kind))
    return params


def _function(node, names, constants, helpers, hints):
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
    params = _parameters(node.name, positional, hints)
    result = _annotation(node.returns) if node.returns else ""
    require(result not in {"bytes", "str"}, "bytes and str can only be passed as read-only input")
    if "*" not in names:
        reductions = _Reductions(node, params, names)
        if reductions.builtins & reductions.taken:
            reductions.visit(node)
    visitor = _Body(node, params, names, constants, helpers)
    body = node.body[1:] if ast.get_docstring(node) is not None else node.body
    body = [visitor.visit(stmt) for stmt in body]
    require(any(isinstance(n, ast.Return) for n in ast.walk(node)), "expected a scalar return")
    return Function(node.name, params, result, body, node.lineno)


def _check_encoding(source: str, path: str):
    """Check the original header before parsing text, which ignores coding cookies."""
    lines = StringIO(source, newline=None)

    def readline():
        line = lines.readline()
        # detect_encoding can load a codec and decode the header with it. Only
        # pass UTF-8 names to that lookup, even for a user-registered codec.
        header = line.removeprefix("\ufeff")
        cookie = tokenize.cookie_re  # Matches bytes from Python 3.14 onward.
        match = cookie.match(header if isinstance(cookie.pattern, str) else header.encode())
        if match:
            name = match[1] if isinstance(match[1], str) else match[1].decode("ascii")
            key = normalize_encoding(name).lower()
            require(aliases.get(key, key) in {"utf_8", "utf_8_sig"}
                    or name.lower().replace("_", "-").startswith("utf-8-"),
                    f"{path}: expected UTF-8 Python source, found coding declaration {name!r}")
        return line.encode()

    try:
        tokenize.detect_encoding(readline)
    except (SyntaxError, LookupError, UnicodeError) as exc:
        raise Problem(f"{path}: invalid UTF-8 Python source header: {exc}") from exc


def parse(source: str, path: str, *, imported=None,
          hints: dict[str, list[str]] | None = None) -> list[Function]:
    require(hints is None or isinstance(hints, dict), "expected a mapping of function names to input types")
    _check_encoding(source, path)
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
    helpers = {node.name for node in definitions} | set(imported or {})
    functions = []
    for node in definitions:
        try:
            fn = _function(node, names, constants, helpers, hints or {})
        except (Problem, RecursionError) as exc:
            fn = Function.blocked(node.name, node.lineno, str(exc))
        fn.public = not node.name.startswith("_")
        functions.append(fn)
    resolve_results(functions, imported=imported)
    return functions


def sibling_links(path: str, text: str, files) -> dict[str, tuple[str, str]]:
    """Resolve direct 'from sibling import name' bindings inside the selected tree."""
    try:
        module = ast.parse(text.removeprefix("\ufeff"))
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return {}  # The real parser reports unreadable input.
    result = {}
    for node in module.body:
        if (not isinstance(node, ast.ImportFrom) or node.level or not node.module
                or "." in node.module or node.module in sys.stdlib_module_names):
            continue
        other = Path(path).with_name(node.module + ".py").as_posix()
        package = Path(path).parent / node.module / "__init__.py"
        if other in files and other != path and package.as_posix() not in files:
            for name in node.names:
                if name.name != "*":
                    result[name.asname or name.name] = (other, name.name)
    return result


def dependencies(source: Path, records: dict[Path, str]) -> dict[Path, str]:
    """Track the source module's local Python imports without executing them."""
    seen = {source}
    pending = [source]
    hashes = {}
    while pending:
        path = pending.pop()
        data = path.read_bytes()
        sha = digest(data)
        require(sha == records.get(path, sha), f"{path.name} changed since translation")
        if path != source:
            hashes[path] = sha
        try:
            tree = ast.parse(data, filename=str(path))
        except SyntaxError as exc:
            raise Problem(f"{path.name}:{exc.lineno}: {exc.msg}") from exc
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                require(not node.level, "package-relative imports require a project-specific caller")
                names = [node.module]
            else:
                continue
            for name in names:
                head = name.split(".")[0]
                if head == "__future__":
                    continue
                package = source.parent / head
                local = source.with_name(head + ".py")
                require(not package.is_symlink() and not (package / "__init__.py").is_file(),
                        f"local package {head} needs a project-specific caller")
                require(not local.is_symlink(), f"refusing symlink {local}")
                if local.is_file():
                    require(name == head and head not in sys.stdlib_module_names,
                            f"ambiguous local Python import {name}")
                    if local not in seen:
                        seen.add(local)
                        pending.append(local)
    return hashes
