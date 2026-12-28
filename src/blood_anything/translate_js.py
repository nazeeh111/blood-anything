"""Read synchronous JavaScript and erasable TypeScript functions without running a module."""
from __future__ import annotations

import ast
from collections import Counter
import math
from pathlib import Path
import re

from .core import Problem, require
from .translate_tokens import ASSIGN, Cursor, Token, _number, lex
from .translate_types import resolve_results
from .translation import Function


_GROUP = {"(": ")", "[": "]", "{": "}"}
_DECL = {"let", "const", "var"}
_START = _DECL | {"function", "export", "import", "declare", "class", "interface",
                  "type", "module", "exports", "async"}
_TYPES = {"number": "i32", "boolean": "bool", "Uint8Array": "bytes"}
_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


def _chunks(tokens: list[Token], language: str):
    """Keep balanced declarations together, including unsupported function bodies."""
    c = Cursor(tokens, language)
    while c.peek():
        if c.accept(";"):
            continue
        start = c.i
        head = []
        while c.peek() and c.peek() != ";":
            word = c.peek()
            if head and word in _START:
                prev = tokens[c.i - 1]
                if prev.text == "}" or (tokens[c.i].line > prev.line and prev.text not in
                                         {"=", ".", "export", "default", "declare", "function"}):
                    break
            head.append(word)
            if word in _GROUP:
                c.group(word, _GROUP[word])
                if word == "{" and "function" in head and "=" not in head:
                    break
            elif word in _GROUP.values():
                raise c.error(f"unexpected {word}")
            else:
                c.take()
        prefix = 1 if head[0] == "export" else 0
        if ("," in head and prefix < len(head) and head[prefix] in _DECL
                and "=" in head and head.index("=") < head.index(",")):
            prefix += 1
            for item in _items(tokens[start + prefix:c.i], language):
                yield from _chunks(tokens[start:start + prefix] + item, language)
        else:
            yield tokens[start:c.i], head


def _items(tokens, language):
    """Split comma lists only at their outer level."""
    c = Cursor(tokens, language)
    while c.peek():
        start = c.i
        while c.peek() and c.peek() != ",":
            word = c.peek()
            if word in _GROUP:
                c.group(word, _GROUP[word])
            else:
                c.take()
        yield tokens[start:c.i]
        c.accept(",")


def _exports(tokens, head, language):
    """Resolve only direct, named references, ignoring unrelated module values."""
    if head == ["export", "{"]:
        for item in _items(tokens[2:-1], language):
            if len(item) == 1:
                yield item[0].text, item[0].text
            elif len(item) == 3 and item[1].text == "as":
                yield item[0].text, item[2].text
    elif head[:2] == ["export", "default"] and len(head) == 3:
        yield head[2], "default"
    elif head[:4] == ["module", ".", "exports", "="] and len(head) == 5:
        if head[4] == "{":
            for item in _items(tokens[5:-1], language):
                if len(item) == 1:
                    yield item[0].text, item[0].text
                elif len(item) == 3 and item[1].text == ":" and _NAME.fullmatch(item[0].text):
                    yield item[2].text, item[0].text
        else:
            yield head[4], "default"
    else:
        if head[:2] == ["module", "."]:
            head = head[2:]
        if len(head) == 5 and head[:2] == ["exports", "."] and head[3] == "=":
            yield head[4], head[2]


def _constants(chunks, language, excluded):
    """Inline only immutable numeric literals and ratios of two literals."""
    names = Counter()
    values = {}
    for _, head in chunks:
        words = head[int(head[0] == "export"):]
        if len(words) < 2 or words[0] not in _DECL:
            continue
        name = words[1]
        names[name] += 1
        if words[0] != "const" or name in excluded or not _NAME.fullmatch(name):
            continue
        rhs = words[2:]
        if language == "typescript" and rhs[:2] == [":", "number"]:
            rhs = rhs[2:]
        if rhs[:1] != ["="] or not (len(rhs) == 2 or len(rhs) == 4 and rhs[2] == "/"):
            continue
        try:
            value = _number(rhs[1], language).value
            if len(rhs) == 4:
                value = float(value) / float(_number(rhs[3], language).value)
            if math.isfinite(value):
                values[name] = value
        except (ValueError, ZeroDivisionError, OverflowError):
            continue
    return {k: v for k, v in values.items() if names[k] == 1}


class _JS(Cursor):
    def __init__(self, tokens, language, bindings, constants):
        super().__init__(tokens, language)
        self.ts = language == "typescript"
        self.module = bindings
        # A var nested in a block can shadow a module name throughout the function.
        self.constants = {} if constants and any(t.text == "var" for t in tokens) else constants
        self.locals = {}  # name -> writable
        self.byte_inputs = set()
        self.references = set()
        self.reductions = 0

    def annotation(self):
        if not self.ts or not self.accept(":"):
            return None
        name = self.identifier()
        if name not in _TYPES:
            raise self.error(f"unsupported TypeScript type {name}")
        return _TYPES[name]

    def declare(self, name, writable):
        if name in self.locals or name in self.references:
            raise self.error(f"duplicate or shadowed binding {name}")
        self.locals[name] = writable

    def block(self):
        outer = self.locals.copy()
        result = super().block()
        self.locals = outer
        return result

    def body(self):
        if self.peek() in _DECL:
            raise self.error("use braces around a declaration")
        return super().body()

    def primary(self):
        name = self.peek()
        if name == "Math" and self.peek(1) == ".":
            if name in self.locals or name in self.module:
                raise self.error("shadowed Math operation")
            self.references.add(name)
            if self.peek(2) == "floor":
                self.take("Math")
                self.take(".")
                self.take("floor")
                self.take("(")
                value = self.expr()
                self.take(")")
                if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div):
                    return ast.BinOp(value.left, ast.FloorDiv(), value.right)
                raise self.error("Math.floor requires a quotient of integers")
            value = super().primary()
            value.builtin = True
            return value
        if _NAME.fullmatch(name) and name not in {"true", "false"}:
            if self.peek(1) == "(":
                if name in self.locals or name not in self.module:
                    raise self.error(f"expected an unshadowed local helper, found {name}")
                self.references.add(name)
            elif name not in self.locals:
                if name in self.constants:
                    self.references.add(self.take())
                    return ast.Constant(self.constants[name])
                raise self.error(f"unknown or uninitialized local {name}")
        return super().primary()

    def postfix(self, value):
        node = super().postfix(value)
        if isinstance(node, ast.Call) and node.func.id == "len" and self.peek(-1) == "length":
            node.func.builtin = True
            if isinstance(value, ast.Name):
                self.byte_inputs.add(value.id)
        elif isinstance(node, ast.Subscript) and isinstance(value, ast.Name):
            self.byte_inputs.add(value.id)
        return node

    def statement(self):
        line = self.tokens[self.i].line
        statements = self._statement()
        for node in statements:
            node.lineno = line
            node.end_lineno = self.tokens[self.i - 1].line
        return statements

    def reducer(self):
        """Parse a pure arrow callback in its own lexical scope."""
        self.take("(")
        params = []
        while self.peek() != ")":
            name = self.identifier()
            if name in params or self.annotation() not in {None, "i32"}:
                raise self.error("expected distinct numeric reducer parameters")
            params.append(name)
            if not self.accept(","):
                break
        self.take(")")
        if len(params) not in (2, 3) or self.annotation() not in {None, "i32"} or self.newline():
            raise self.error("expected (accumulator, byte[, index]) => expression")
        self.take("=>")
        outer = self.locals
        self.locals = {**outer, **dict.fromkeys(params, False)}
        braced = self.accept("{")
        if braced:
            self.take("return")
            if self.newline():
                raise self.error("line break after return leaves no value")
        update = self.expr()
        if braced:
            self.end()
            self.take("}")
        self.locals = outer
        # Callback names can shadow the source array, a helper or the initial value.
        # Keep them private to this loop, even across consecutive reductions.
        self.reductions += 1
        names = {name: f"{name}#{self.reductions}" for name in params}
        for node in ast.walk(update):
            if isinstance(node, ast.Name) and node.id in names and not getattr(node, "builtin", False):
                node.id = names[node.id]
        return list(names.values()), update

    def initializer(self, statements):
        """Lower a whole byte-array reduction in a return or local initializer."""
        if self.peek(1) != "." or self.peek(2) != "reduce":
            return self.expr()
        data = self.identifier()
        if data not in self.locals:
            raise self.error("expected a local byte array")
        self.byte_inputs.add(data)
        self.take(".")
        self.take("reduce")
        if self.ts and self.accept("<"):
            self.take("number")
            self.take(">")
        self.take("(")
        (acc, item, *index), update = self.reducer()
        if not self.accept(","):
            raise self.error("provide an initial value for empty byte arrays")
        initial = self.expr()
        self.accept(",")
        self.take(")")

        statements.append(ast.Assign([ast.Name(acc, ast.Store())], initial))
        source = ast.Name(data, ast.Load())
        body = []
        if index:
            offset = ast.Name(index[0], ast.Load())
            body.append(ast.Assign([ast.Name(item, ast.Store())], ast.Subscript(source, offset, ast.Load())))
            size = ast.Call(ast.Name("len", ast.Load()), [source], [])
            source = ast.Call(ast.Name("range", ast.Load()), [size], [])
            size.func.builtin = source.func.builtin = True
            item = index[0]
        body.append(ast.Assign([ast.Name(acc, ast.Store())], update))
        statements.append(ast.For(ast.Name(item, ast.Store()), source, body, []))
        return ast.Name(acc, ast.Load())

    def _statement(self):
        if self.accept("return"):
            if self.newline():
                raise self.error("line break after return leaves no value")
            statements = []
            value = self.initializer(statements)
            self.end()
            return [*statements, ast.Return(value)]
        if self.peek() == "for":
            return [self.loop()]
        if self.peek() in {"'use strict'", '"use strict"'}:
            self.take()
            self.end()
            return []
        if self.peek() in _DECL:
            mutable = self.take() != "const"
            statements = []
            while True:
                name = self.identifier()
                typ = self.annotation()
                self.take("=")
                value = self.initializer(statements)
                self.declare(name, mutable)
                target = ast.Name(name, ast.Store())
                if typ and typ != "i32":
                    statements.append(ast.AnnAssign(target, ast.Name(typ, ast.Load()), value, 1))
                else:
                    statements.append(ast.Assign([target], value))
                if not self.accept(","):
                    break
            self.end()
            return statements
        result = super().statement()
        for node in result:
            if isinstance(node, (ast.Assign, ast.AugAssign)):
                target = node.targets[0] if isinstance(node, ast.Assign) else node.target
                if not isinstance(target, ast.Name) or not self.locals.get(target.id):
                    raise self.error("assignment requires a declared, writable local")
        return result

    def step(self, name):
        if self.peek() in {"++", "--"}:
            op = self.take()
            self.take(name)
        else:
            self.take(name)
            op = self.take()
            if op == "=":
                self.take(name)
                op = self.take() + "="
            if op in {"+=", "-="}:
                step = self.expr()
                if isinstance(step, ast.Constant) and type(step.value) is int and step.value > 0:
                    return step.value if op == "+=" else -step.value
                raise self.error("expected a positive integer loop increment")
        if op not in {"++", "--"}:
            raise self.error("expected a constant loop increment")
        return 1 if op == "++" else -1

    def loop(self):
        self.take("for")
        self.take("(")
        kind = self.take()
        if kind not in _DECL:
            raise self.error("declare the loop variable in the for header")
        name = self.identifier()
        typ = self.annotation()
        if self.accept("of"):
            if typ:
                raise self.error("type annotations on for-of bindings are unsupported")
            data = self.identifier()
            if data not in self.locals:
                raise self.error("expected a local byte array")
            self.byte_inputs.add(data)
            iterator = ast.Name(data, ast.Load())
            bounds = {data}
        else:
            if kind == "const" or typ not in {None, "i32"}:
                raise self.error("expected a mutable numeric counter")
            self.take("=")
            start = self.expr()
            self.take(";")
            self.take(name)
            cmp = self.take()
            stop = self.expr()
            self.take(";")
            step = self.step(name)
            if cmp not in ({"<", "<="} if step > 0 else {">", ">="}):
                raise self.error("loop direction and bound must agree")
            key = "range_inclusive" if cmp.endswith("=") else "range"
            iterator = ast.Call(ast.Name(key, ast.Load()), [start, stop, ast.Constant(step)], [])
            iterator.func.builtin = True
            bounds = {n.id for n in ast.walk(stop) if isinstance(n, ast.Name)}
        self.take(")")
        self.declare(name, False)
        body = self.body()
        del self.locals[name]
        # range captures its end once, whereas JavaScript rechecks it every iteration.
        writes = {n.id for stmt in body for n in ast.walk(stmt)
                  if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        if name in bounds or writes & bounds:
            raise self.error("loop bounds must stay fixed")
        return ast.For(ast.Name(name, ast.Store()), iterator, body, [])

    def function(self, name, line, arrow):
        params = []
        if arrow and self.peek() != "(":
            params.append((self.identifier(), None))
        else:
            self.take("(")
            while self.peek() != ")":
                params.append((self.identifier(), self.annotation()))
                if self.peek() == "=":
                    raise self.error("default parameters are unsupported")
                if not self.accept(","):
                    break
            self.take(")")
        for key, _ in params:
            self.declare(key, True)
        result = self.annotation()
        if arrow:
            if self.newline():
                raise self.error("line break before arrow")
            self.take("=>")
        if arrow and self.peek() != "{":
            body = []
            value = self.initializer(body)
            body.append(ast.Return(value, lineno=line, end_lineno=self.tokens[self.i - 1].line))
        else:
            body = self.block()
        if self.peek():
            raise self.error("unexpected syntax after function")
        if not any(isinstance(node, ast.Return) for stmt in body for node in ast.walk(stmt)):
            raise self.error("expected a scalar return")
        if any(k in self.byte_inputs and t not in {None, "bytes"} for k, t in params):
            raise self.error("byte operations require a Uint8Array parameter")
        types = [(k, t or ("bytes" if k in self.byte_inputs else "i32")) for k, t in params]
        if result == "bytes":
            raise self.error("expected a scalar return type")
        return Function(name, types, result or "", body, line)


def _definition(tokens, head, language, bindings, constants):
    c = _JS(tokens, language, bindings, constants)
    public = c.accept("export")
    default = public and c.accept("default")
    ambient = c.accept("declare")
    name = ""
    if c.peek() in _DECL:
        if "=>" not in head and "function" not in head:
            return None
        c.take()
        if c.peek() in {"{", "["}:
            return None
        name = c.identifier()
    elif c.peek() == "exports" or head[:3] == ["module", ".", "exports"]:
        if "=>" not in head and "function" not in head:
            return None
        if c.accept("module"):
            c.take(".")
        c.take("exports")
        public = True
        if c.accept("."):
            name = c.identifier()
        else:
            default = True
    elif not default and c.peek() not in {"async", "function"}:
        return None
    if name or c.peek() == "=":
        if not c.accept("="):
            fn = Function.blocked(name, tokens[0].line, "expected a simple function binding")
            fn.public = public
            return fn
    async_ = c.accept("async")
    regular = c.accept("function")
    generator = regular and c.accept("*")
    internal = c.identifier() if regular and c.peek() != "(" else ""
    if not regular and "=>" not in head:
        return None
    name = name or internal or ("default" if default else "")
    require(name, "expected a named function")
    line = tokens[0].line
    try:
        require(not (ambient or generator or async_), "expected a synchronous function with a body")
        require(not internal or internal == name, "function expression has a different internal name")
        fn = c.function(name, line, not regular)
    except (Problem, RecursionError) as exc:
        fn = Function.blocked(name, line, str(exc))
    fn.public = public
    if default:
        fn.origin = "default"
    return fn


def parse(source: str, path: str, *, imported: dict[str, str] | None = None) -> list[Function]:
    """Use only import names and scalar result types resolved by the project scanner."""
    language = "typescript" if Path(path).suffix in {".ts", ".mts", ".cts", ".tsx"} else "javascript"
    source = source.removeprefix("\ufeff")
    if source.startswith("#!"):
        source = "\n" + source.partition("\n")[2]
    chunks = list(_chunks(lex(source, language), language))
    bindings = set(imported or {})
    exports = {}
    reassigned = set()
    for tokens, head in chunks:
        if len(head) > 1 and (head[1] == "=" or head[1] in ASSIGN):
            reassigned.add(head[0])
        if head[:2] == ["Math", "."] and len(head) > 3 and head[3] == "=":
            bindings.add("Math")
        for i, word in enumerate(head[:-1]):
            if word == "function" or (word in _DECL and ("=>" in head or "function" in head)):
                bindings.add(head[i + 1])
            if word in _DECL | {"class"} and head[i + 1] == "Math":
                bindings.add("Math")
        if head[0] == "import" and any(t.text == "Math" for t in tokens):
            bindings.add("Math")
        exports.update(_exports(tokens, head, language))
    constants = _constants(chunks, language, bindings | reassigned)
    functions = []
    for tokens, head in chunks:
        fn = _definition(tokens, head, language, bindings, constants)
        if fn is not None:
            if fn.name in exports:
                fn.public = True
                alias = exports[fn.name]
                fn.origin = alias if alias != fn.name else ""
            functions.append(fn)
    names = Counter(fn.name for fn in functions)
    for fn in functions:
        if names[fn.name] > 1 or fn.name in reassigned:
            fn.reason = "duplicate, overloaded or reassigned function"
            fn.params, fn.result, fn.body = [], "", []
    # A TS number result can be integer or fractional. Infer its representation
    # from the return expressions and verify the annotation after helper resolution.
    numbers = [fn for fn in functions if fn.result == "i32"]
    for fn in numbers:
        fn.result = ""
    resolve_results(functions, imported=imported)
    for fn in numbers:
        if not fn.reason and fn.result not in {"i32", "f64"}:
            fn.reason = "expected a TypeScript number result"
            fn.params, fn.result, fn.body = [], "", []
    return functions
