"""Lower Go scalar functions, strings and read-only byte slices without running Go."""
from __future__ import annotations

import ast
from collections import Counter
from copy import copy, deepcopy
from itertools import pairwise

from .core import Problem
from .translate_tokens import Cursor, Token, lex
from .translation import Function

# The native Go adapter targets 64-bit hosts.
_TYPES = {"int": "i64", "uint": "u64", "int32": "i32", "uint32": "u32",
          "int64": "i64", "uint64": "u64", "rune": "i32", "bool": "bool", "float64": "f64"}
_KEYWORDS = set("""break case chan const continue default defer else fallthrough for func go
                   goto if import interface map package range return select struct switch type var""".split())
_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _builtin(name):
    ref = ast.Name(name, ast.Load())
    ref.builtin = True
    return ref


def _byte(value):
    return isinstance(value, ast.Subscript) or getattr(value, "go_byte", False)


def _zero(kind):
    return ast.Constant(False if kind == "bool" else 0.0 if kind == "f64" else 0)


def _assign(target, value, declare=True):
    stmt = ast.Assign([target], value)
    # An initializer moved before an if/while may reuse an earlier loop's name.
    stmt.declare = declare
    return stmt


class _ByteArithmetic(ast.NodeTransformer):
    """Wrap at each byte operation, before an enclosing conversion or division."""

    def narrow(self, node):
        if isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.LShift, ast.Invert, ast.USub)):
            node = ast.BinOp(node, ast.BitAnd(), ast.Constant(255))
        node.go_byte = True
        return node

    def visit_UnaryOp(self, node):
        self.generic_visit(node)
        return self.narrow(node) if _byte(node.operand) else node

    def visit_BinOp(self, node):
        self.generic_visit(node)
        shift = isinstance(node.op, (ast.LShift, ast.RShift))
        if _byte(node.left) or (not shift and _byte(node.right)):
            return self.narrow(node)
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        if node.func.id in ("min", "max") and any(_byte(arg) for arg in node.args):
            node.go_byte = True
        return node


def _units(tokens: list[Token]):
    """Split at declaration boundaries, skipping balanced bodies and import lists."""
    cursor = Cursor(tokens, "go")
    while cursor.peek():
        if cursor.accept(";"):
            continue
        start = cursor.i
        while text := cursor.peek():
            if text == ";":
                break
            if text in _CLOSE:
                cursor.group(text, _CLOSE[text])
            elif text in _CLOSE.values():
                raise cursor.error(f"unmatched {text!r}")
            else:
                cursor.take()
            last = cursor.peek(-1)
            if cursor.newline() and (last in _CLOSE.values() or last[0] in "'\"\x60"
                                     or last[0].isdigit() or last.isidentifier() and last not in _KEYWORDS):
                break
        yield tokens[start:cursor.i]


class _Go(Cursor):
    def __init__(self, tokens, constants=None, utf8_package=None, rune_conversion=True):
        super().__init__(tokens, "go")
        self.constants = constants or {}
        self.utf8_package = utf8_package
        self.rune_conversion = rune_conversion
        self.locals: dict[str, str | ast.Constant] = {}
        self.step = []
        self.in_expr = False
        self.result_name = ""

    def scalar(self):
        name = self.take()
        if name not in _TYPES:
            raise self.error(f"unsupported Go type {name!r}, use a scalar, string or []byte input")
        return _TYPES[name]

    def names(self):
        names = [self.identifier()]
        while self.accept(","):
            names.append(self.identifier())
        return names

    def declare(self, name, kind=""):
        if name == "_" or name in _KEYWORDS or name in {"true", "false", "nil"}:
            raise self.error(f"unsupported Go variable name {name!r}")
        if name in self.locals:
            raise self.error(f"duplicate or shadowed local {name!r}")
        self.locals[name] = kind

    def definition(self, name, line):
        if self.peek() == "[":
            raise self.error("generic functions need concrete type arguments")
        self.take("(")
        params = []
        while self.peek() != ")":
            names = self.names()
            if self.accept("["):
                if not self.accept("]") or self.take() not in {"byte", "uint8"}:
                    raise self.error("only read-only []byte or []uint8 slices are supported")
                kind = "bytes"
            elif self.accept("string"):
                kind = "utf8"
            else:
                kind = self.scalar()
            for arg in names:
                self.declare(arg, kind)
                params.append((arg, kind))
            if not self.accept(","):
                break
        self.take(")")
        if self.peek() in {"{", ""}:
            raise self.error("a Go function must return one scalar")
        parens = self.accept("(")
        if parens and self.peek(1) not in {")", ","}:
            self.result_name = self.identifier()
        if parens and self.peek(1) == "," and self.peek(2) != ")":
            raise self.error("multiple Go results need a manual port")
        result = self.scalar()
        if parens:
            self.accept(",")
            if not self.accept(")"):
                raise self.error("multiple Go results need a manual port")
        if self.newline() or self.peek() != "{":
            raise self.error("expected a function body on the signature line")
        body = []
        if self.result_name:
            self.declare(self.result_name, result)
            body.append(ast.AnnAssign(ast.Name(self.result_name, ast.Store()),
                                      ast.Name(result, ast.Load()), _zero(result), 1))
        body.extend(self.block())
        if self.peek():
            raise self.error("unexpected tokens after function definition")
        return Function(name, params, result, body, line, public=name[0].isupper())

    def primary(self):
        name = self.peek()
        constant = self.locals.get(name, self.constants.get(name))
        if isinstance(constant, ast.Constant):
            self.take()
            return copy(constant)
        if name.startswith("'"):
            rune = self.take()[1:-1]
            rune = {r"\n": "\n", r"\t": "\t", r"\r": "\r", r"\\": "\\", r"\'": "'"}.get(rune, rune)
            if len(rune) != 1:
                raise self.error("use a single character or a numeric rune value")
            return ast.Constant(ord(rune))
        count = (name == self.utf8_package and name not in self.locals
                 and self.peek(1) == "." and self.peek(2) == "RuneCountInString")
        convert = (self.rune_conversion and name == "len" and self.peek(1) == "("
                   and self.peek(2) == "[" and "len" not in self.locals and "rune" not in self.locals)
        if count or convert:
            prefix = (name, ".", "RuneCountInString", "(") if count else ("len", "(", "[", "]", "rune", "(")
            for token in prefix:
                self.take(token)
            arg = self.expr()
            if not isinstance(arg, ast.Name) or self.locals.get(arg.id) != "utf8":
                raise self.error("rune counting requires a string parameter")
            self.take(")")
            if convert:
                self.take(")")
            return ast.Call(_builtin("__utf8_count"), [arg], [])
        if self.peek(1) == ".":
            raise self.error("Go selectors and package calls need a manual port")
        if name in _TYPES and name not in self.locals and self.peek(1) == "(":
            self.take()
            return _builtin(_TYPES[name])
        if (name.isidentifier() and name not in self.locals and name not in {"true", "false"}
                and self.peek(1) != "("):
            raise self.error(f"unsupported expression or non-local value {name!r}")
        value = super().primary()
        if self.locals.get(name) == "byte":
            value.go_byte = True
        return value

    def expr(self, min_prec=0):
        if self.in_expr:
            return super().expr(min_prec)
        self.in_expr = True
        value = super().expr(min_prec)
        self.in_expr = False
        # Indexing a Go string yields a byte, including inside a multibyte rune.
        if any(kind in ("bytes", "utf8") for kind in self.locals.values()):
            return _ByteArithmetic().visit(value)
        return value

    def block(self):
        previous = self.locals.copy()
        body = super().block()
        self.locals = previous
        return body

    def variables(self):
        self.take("var")
        names = self.names()
        kind = "" if self.peek() == "=" else self.scalar()
        values = [_zero(kind) for _ in names]
        if self.accept("="):
            values = [self.expr()]
            while self.accept(","):
                values.append(self.expr())
        if len(names) != len(values):
            raise self.error("expected one initializer per Go variable")
        self.end()
        result = []
        for name, value in zip(names, values):
            self.declare(name, kind or ("byte" if _byte(value) else ""))
            target = ast.Name(name, ast.Store())
            result.append(ast.AnnAssign(target, ast.Name(kind, ast.Load()), value, 1)
                          if kind else _assign(target, value))
        return result

    def constant(self):
        # Keep untyped literals contextual, e.g. the same mask can be u32 or u64.
        self.take("const")
        name = self.identifier()
        kind = None if self.peek() == "=" else self.scalar()
        self.take("=")
        value = self.expr()
        if not isinstance(value, ast.Constant):
            raise self.error("use a single literal for a Go constant")
        self.end()
        value.kind = kind or value.kind
        self.declare(name, value)
        return []

    def assignment(self):
        names = self.names()
        fresh = self.accept(":=")
        if not fresh:
            self.take("=")
            for name in names:
                self.writable(name)
        values = [self.expr()]
        while self.accept(","):
            values.append(self.expr())
        self.end()
        if len(names) != len(values):
            raise self.error("expected one value per Go assignment target")
        if fresh:
            for name, value in zip(names, values):
                self.declare(name, "byte" if _byte(value) else "")
        targets = [ast.Name(name, ast.Store()) for name in names]
        if len(names) == 1:
            return [_assign(targets[0], values[0], fresh)]
        # The emitter saves every RHS in a temporary before updating any target.
        return [_assign(ast.Tuple(targets, ast.Store()), ast.Tuple(values, ast.Load()), fresh)]

    def writable(self, name):
        if name not in self.locals:
            raise self.error(f"cannot assign non-local {name!r}")
        if self.locals[name] == "bytes":
            raise self.error("byte slices are read-only")
        if self.locals[name] == "utf8":
            raise self.error("string inputs are read-only")
        if self.locals[name] == "byte":
            raise self.error("convert the byte to a wider integer before updating it")
        if isinstance(self.locals[name], ast.Constant):
            raise self.error(f"cannot assign constant {name!r}")

    def header(self):
        # Parse the clauses in a bounded cursor so the last update can end at '{'.
        start = self.i
        while self.peek() != "{":
            self.take()
        if self.newline() and self.peek(-1) not in {"for", "if", ";"}:
            raise self.error("expected '{' on the same line as the condition")
        head = copy(self)
        head.tokens, head.i = self.tokens[start:self.i], 0
        return head

    def initializer(self):
        if self.accept(";"):
            return []
        if self.peek(1) not in {":=", "=", ","}:
            raise self.error("expected a Go initializer assignment")
        return self.assignment()

    def conditional(self):
        previous = self.locals.copy()
        self.take("if")
        head = self.header()
        init = head.initializer() if any(t.text == ";" for t in head.tokens) else []
        test = head.expr()
        if head.peek():
            raise head.error("unsupported if condition")
        body, other = self.block(), []
        if not self.newline() and self.accept("else"):
            other = self.conditional() if self.peek() == "if" else self.body()
        self.locals = previous
        return [*init, ast.If(test, body, other)]

    def range_loop(self):
        names = [] if self.peek() == "range" else self.names()
        if names and not self.accept(":="):
            raise self.error("use := to declare Go range variables")
        self.take("range")
        source = self.expr()
        if self.peek() or len(names) > 2:
            raise self.error("unsupported range clause")
        kind = self.locals.get(source.id) if isinstance(source, ast.Name) else None
        if kind == "utf8" and len(names) == 2 and names[1] != "_":
            raise self.error("string values are runes, use an index-only range or an explicit byte loop")
        sequence = kind in ("bytes", "utf8")
        if len(names) == 2 and not sequence:
            raise self.error("two range variables require a []byte input")
        if names and all(name == "_" for name in names):
            raise self.error("omit blank variables in a range without bindings")
        for pos, name in enumerate(names):
            if name != "_":
                self.declare(name, "byte" if pos == 1 else "")
        index = names[0] if names else "_"
        value = names[1] if len(names) == 2 else "_"
        if kind == "bytes" and index == "_" and value != "_":
            return ast.For(ast.Name(value, ast.Store()), source, [], [])
        limit = ast.Call(_builtin("len"), [source], []) if sequence else source
        iterator = ast.Call(_builtin("range"), [limit], [])
        prefix = []
        if kind == "utf8" or value != "_":
            item = ast.Subscript(source, ast.Name(index, ast.Load()), ast.Load())
            if kind == "utf8":
                # The bridge requires valid UTF-8. Skip continuation bytes so the
                # user sees the byte offset at the start of each Unicode scalar.
                bits = ast.BinOp(item, ast.BitAnd(), ast.Constant(0xC0))
                continuation = ast.Compare(bits, [ast.Eq()], [ast.Constant(0x80)])
                prefix.append(ast.If(continuation, [ast.Continue()], []))
            else:
                prefix.append(_assign(ast.Name(value, ast.Store()), item))
        return ast.For(ast.Name(index, ast.Store()), iterator, prefix, [])

    def loop(self):
        previous, old_step = self.locals.copy(), self.step
        self.take("for")
        head, init, self.step = self.header(), [], []
        if any(t.text == "range" for t in head.tokens):
            loop = head.range_loop()
        else:
            clauses = any(t.text == ";" for t in head.tokens)
            if clauses:
                init = head.initializer()
            test = head.expr() if head.peek() not in {"", ";"} else ast.Constant(True)
            if clauses:
                head.take(";")
                if head.peek():
                    if any(t.text == ":=" for t in head.tokens[head.i:]):
                        raise head.error("a for update cannot declare variables")
                    self.step = head.statement()
                    if not all(isinstance(s, (ast.Assign, ast.AugAssign)) for s in self.step):
                        raise head.error("expected a simple for update")
            if head.peek():
                raise head.error("unsupported for clause")
            loop = ast.While(test, [], [])
        loop.body.extend(self.block())
        if not loop.body or not isinstance(loop.body[-1], (ast.Continue, ast.Break, ast.Return)):
            loop.body.extend(self.step)
        self.locals, self.step = previous, old_step
        return [*init, loop]

    def statement(self):
        line = self.tokens[self.i].line
        result = self._statement()
        for stmt in result:
            if not hasattr(stmt, "lineno"):
                stmt.lineno = line
        return result

    def _statement(self):
        keyword = self.peek()
        if self.accept(";"):
            return []
        if keyword in {"if", "for"}:
            result = self.conditional() if keyword == "if" else self.loop()
            self.end()
            return result
        if keyword == "var":
            return self.variables()
        if keyword == "const":
            return self.constant()
        if keyword == "continue":
            # A Go continue executes the current loop's post statement first.
            return [*deepcopy(self.step), *super().statement()]
        if keyword == "return" and self.result_name and (
                self.peek(1) in {"", "}", ";"} or self.tokens[self.i + 1].line > self.tokens[self.i].line):
            self.take()
            self.end()
            return [ast.Return(ast.Name(self.result_name, ast.Load()))]
        if keyword in {"return", "break"}:
            return super().statement()
        if keyword in _KEYWORDS:
            raise self.error(f"unsupported Go statement {keyword!r}")
        if self.peek(1) == ".":
            raise self.error("Go selectors and package calls need a manual port")
        if self.peek(1) in {":=", ","}:
            return self.assignment()
        self.writable(keyword)
        return super().statement()


def parse(source: str, path: str) -> list[Function]:
    units = _units(lex(source, "go"))
    package = next(units, [])
    if (len(package) != 2 or package[0].text != "package"
            or not package[1].text.isidentifier() or package[1].text in _KEYWORDS | {"_"}):
        raise Problem(f"{path}: expected a Go package declaration")
    # Go package constants can follow their uses. Keep unsupported declarations
    # unresolved so only functions that depend on them are declined.
    declarations = list(units)
    constants = {}
    utf8_package, rune_conversion = None, True
    for unit in declarations:
        if unit[0].text == "import":
            # Resolve the standard library by import path, never by name alone.
            for prev, token in pairwise(unit):
                if token.text in {'"unicode/utf8"', '`unicode/utf8`'} and prev.text not in {".", "_"}:
                    utf8_package = prev.text if prev.text.isidentifier() and prev.text != "import" else "utf8"
        elif len(unit) > 1 and unit[1].text in {"len", "rune"}:
            rune_conversion = False
        if unit[0].text == "const":
            parser = _Go(unit)
            try:
                parser.constant()
            except (Problem, RecursionError):
                continue
            if not parser.peek():
                constants.update(parser.locals)
    functions = []
    for unit in declarations:
        parser = _Go(unit, constants, utf8_package, rune_conversion)
        if parser.peek() in {"const", "import", "type", "var"}:
            continue
        line = unit[0].line
        parser.take("func")
        method = parser.peek() == "("
        if method:
            parser.group("(", ")")
        name = parser.identifier()
        try:
            if method:
                raise parser.error("Go methods require a receiver and need a manual port")
            functions.append(parser.definition(name, line))
        except Problem as exc:
            functions.append(Function.blocked(name, line, str(exc)))
        except RecursionError:
            functions.append(Function.blocked(name, line, "Go expression or block nested too deeply"))
    counts = Counter(fn.name for fn in functions)
    return [fn if counts[fn.name] == 1 else
            Function.blocked(fn.name, fn.line, "duplicate Go function name") for fn in functions]
