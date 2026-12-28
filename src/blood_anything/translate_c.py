"""Scalar C and C++ functions with optional bounded reads from byte spans."""
from __future__ import annotations

import ast
from collections import Counter
from copy import copy, deepcopy
from itertools import groupby
from pathlib import Path
import re

from .core import Problem, require
from .translate_tokens import Cursor, Token, lex
from .translation import Function


_TYPES = {
    "int": "i32", "signed": "i32", "signed int": "i32", "int32_t": "i32",
    "unsigned": "u32", "unsigned int": "u32", "uint32_t": "u32",
    "long long": "i64", "long long int": "i64", "int64_t": "i64",
    "signed long long": "i64", "signed long long int": "i64",
    "unsigned long long": "u64", "unsigned long long int": "u64", "uint64_t": "u64",
    "_Bool": "bool", "bool": "bool", "double": "f64", "size_t": "u64",
}
_TYPE_START = {key.split()[0] for key in _TYPES} | {"const"}
_IDENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def _integer_kind(literal, spelling):
    # C selects a literal's type before the surrounding expression is evaluated.
    # In particular a double result cannot turn 1 / 2 into floating division.
    number, kind = literal.value, literal.kind
    if kind == "u32" and number >= 2**32:
        return "u64"
    if kind is None and number < 2**31:
        return "i32"
    if spelling.startswith("0"):
        if kind is None and number < 2**32:
            return "u32"
        if number >= 2**63:
            return "u64"
    return kind or "i64"


def _cast(typ, value):
    name = ast.Name(typ, ast.Load())
    name.builtin = True
    return ast.Call(name, [value], [])


def _index(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _bounds(test, truth, lengths):
    """Return (length, index) pairs known to satisfy index < length on this path."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _bounds(test.operand, not truth, lengths)
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) == truth:
        return set().union(*(_bounds(v, truth, lengths) for v in test.values))
    if isinstance(test, ast.Name) and test.id in lengths and truth:
        return {(lengths[test.id], 0)}
    if isinstance(test, ast.Compare):
        left, right, op = _index(test.left), _index(test.comparators[0]), type(test.ops[0])
        if not truth:
            op = {ast.Lt: ast.GtE, ast.LtE: ast.Gt, ast.Gt: ast.LtE, ast.GtE: ast.Lt,
                  ast.Eq: ast.NotEq, ast.NotEq: ast.Eq}[op]
        if op in (ast.Gt, ast.GtE):
            left, right = right, left
            op = ast.Lt if op is ast.Gt else ast.LtE
        if op in (ast.NotEq, ast.Eq) and left in lengths:
            left, right = right, left
        if right in lengths and left is not None:
            if op is ast.Lt or (op is ast.NotEq and left == 0):
                return {(lengths[right], left)}
            if op in (ast.LtE, ast.Eq) and isinstance(left, int) and left > 0:
                return {(lengths[right], left - 1)}
    return set()


def _check_reads(body, pairs):
    """Never run an unchecked pointer read in the native C comparison process."""
    lengths = {n: n for n in pairs.values()}
    # Accept unmodified top-level copies without trusting narrowing casts or
    # a second declaration of the same name in a different block.
    stores = Counter(n.id for s in body for n in ast.walk(s) if isinstance(n, ast.Name)
                     and isinstance(n.ctx, ast.Store))
    for stmt in body:
        if (isinstance(stmt, ast.AnnAssign) and stmt.annotation.id == "u64"
                and stores[stmt.target.id] == 1 and _index(stmt.value) in lengths):
            lengths[stmt.target.id] = lengths[stmt.value.id]

    def unchanged(bounds, stmt):
        if not bounds:
            return bounds
        writes = {w.id for w in ast.walk(stmt) if isinstance(w, ast.Name)
                  and isinstance(w.ctx, ast.Store)}
        return {(n, i) for n, i in bounds if i not in writes}

    def visit(node, bounds):
        if isinstance(node, list):
            for stmt in node:
                visit(stmt, bounds)
                if (isinstance(stmt, ast.If) and not stmt.orelse and stmt.body
                        and isinstance(stmt.body[-1], (ast.Return, ast.Break, ast.Continue))):
                    bounds = bounds | _bounds(stmt.test, False, lengths)
                else:
                    bounds = unchanged(bounds, stmt)
        elif isinstance(node, (ast.If, ast.IfExp, ast.While)):
            if isinstance(node, ast.While):
                # A write on a previous iteration can invalidate an outer guard.
                bounds = unchanged(bounds, node)
            visit(node.test, bounds)
            visit(node.body, bounds | _bounds(node.test, True, lengths))
            visit(node.orelse, bounds | _bounds(node.test, False, lengths))
        elif isinstance(node, ast.BoolOp):
            for term in node.values:
                visit(term, bounds)
                bounds = bounds | _bounds(term, isinstance(node.op, ast.And), lengths)
        elif isinstance(node, ast.Subscript):
            name = _index(node.value)
            require(name in pairs, "only named byte parameters can be indexed")
            length, index = pairs[name], _index(node.slice)
            if (isinstance(node.slice, ast.BinOp) and isinstance(node.slice.op, ast.Sub)
                    and lengths.get(_index(node.slice.left)) == length and _index(node.slice.right) == 1):
                index = 0  # n - 1 is valid exactly when n is nonzero.
            if isinstance(index, int) and any(n == length and isinstance(i, int) and i >= index
                                              for n, i in bounds):
                return
            require((length, index) in bounds, f"guard the index into {name} with its length {length}")
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, bounds)

    visit(body, set())


class _Parser(Cursor):
    def __init__(self, tokens, language):
        super().__init__(tokens, language)
        self.cpp = language == "cpp"
        self.locals: dict[str, bool] = {}  # name -> const
        self.step: list[ast.stmt] = []
        self.pairs: dict[str, str] = {}  # read-only pointer -> size_t length

    def starts_type(self, offset=0):
        token = self.peek(offset)
        return token in _TYPE_START or (
            self.cpp and token == "std" and self.peek(offset + 1) == "::"
            and self.peek(offset + 2) in _TYPE_START)

    def specifiers(self):
        const = self.accept("const")
        if self.cpp and self.accept("std"):
            self.take("::")
        words = [self.take()]
        if words[0] == "unsigned" and self.accept("char"):
            words.append("char")
        while words[0] in ("signed", "unsigned", "long") and self.peek() in ("long", "int"):
            words.append(self.take())
        return " ".join(words), self.accept("const") or const

    def scalar(self, *, parameter=False):
        typ, const = self.specifiers()
        if parameter and typ in ("uint8_t", "unsigned char"):
            return "bytes", const
        if parameter and typ == "size_t":
            raise self.error("expected size_t immediately after a read-only byte pointer")
        if typ not in _TYPES:
            raise self.error(f"unsupported scalar type {typ!r}, use a fixed-width integer, bool or double")
        return _TYPES[typ], const

    def parameter(self):
        typ, const = self.scalar(parameter=True)
        if typ != "bytes":
            name = self.local()
            self.locals[name] = const
            return name, typ
        if not const or not self.accept("*"):
            raise self.error("expected a const byte pointer followed by its size_t length")
        self.accept("const")
        name = self.local()
        self.locals[name] = True
        if not self.accept(",") or self.specifiers()[0] != "size_t":
            raise self.error(f"expected size_t length immediately after {name!r}")
        length = self.local()
        self.locals[length] = True
        self.pairs[name] = length
        return name, "bytes"

    def local(self):
        if self.peek() in ("*", "&", "&&"):
            raise self.error("pointer and reference parameters or locals need a manual port")
        name = self.identifier()
        if name in self.locals:
            raise self.error(f"duplicate or shadowed variable {name!r}")
        if self.peek() == "[":
            raise self.error("array declarators need a manual port")
        return name

    def definition(self, line):
        public = True
        if self.cpp and self.peek() == "[":
            for token in ("[", "[", "nodiscard", "]", "]"):
                self.take(token)
        while self.peek() in ("static", "inline", "extern", "constexpr"):
            modifier = self.take()
            if modifier == "static":
                public = False
            if modifier == "extern" and self.cpp:
                self.accept('"C"')
        trailing = self.cpp and self.accept("auto")
        if not trailing:
            result, _ = self.scalar()
        name = self.identifier()
        self.take("(")
        params = []
        if self.peek() == "void" and self.peek(1) == ")":
            self.take()
        elif self.peek() != ")":
            while True:
                params.append(self.parameter())
                if self.peek() == "=":
                    raise self.error("default arguments need a manual port")
                if not self.accept(","):
                    break
        self.take(")")
        if self.cpp:
            self.accept("noexcept")
        if trailing:
            self.take("->")
            result, _ = self.scalar()
        body = self.block()
        if self.peek():
            raise self.error("unexpected tokens after function body")
        if self.pairs:
            _check_reads(body, self.pairs)
            body[:0] = [ast.AnnAssign(ast.Name(length, ast.Store()), ast.Name("u64", ast.Load()),
                                      _cast("len", ast.Name(data, ast.Load())), 1)
                        for data, length in self.pairs.items()]
        return Function(name, params, result, body, line, public=public)

    def primary(self):
        if self.peek() == "(" and self.starts_type(1):
            self.take("(")
            typ, _ = self.scalar()
            self.take(")")
            return _cast(typ, self.expr(100))
        if self.cpp and self.accept("static_cast"):
            self.take("<")
            typ, _ = self.scalar()
            self.take(">")
            self.take("(")
            value = self.expr()
            self.take(")")
            return _cast(typ, value)
        spelling = self.peek()
        value = super().primary()
        if isinstance(value, ast.Constant) and type(value.value) is int and spelling != "(":
            value.kind = _integer_kind(value, spelling)
        if isinstance(value, ast.Name) and self.peek() != "(" and value.id not in self.locals:
            raise self.error(f"unknown or out-of-scope variable {value.id!r}")
        if isinstance(value, ast.Name) and value.id in self.pairs and self.peek() != "[":
            raise self.error(f"read-only pointer {value.id!r} may only be indexed")
        if self.cpp and spelling == "std" and isinstance(value, ast.Name) and value.id != "std":
            value.builtin = True
        return value

    def postfix(self, value):
        result = super().postfix(value)
        # C's integer promotions apply before the surrounding operation.
        return _cast("i32", result) if isinstance(result, ast.Subscript) else result

    def declaration(self):
        typ, const = self.scalar()
        declarations = []
        while True:
            name = self.local()
            if not self.accept("="):
                raise self.error(f"initialize {name!r} at its declaration")
            value = self.expr()
            self.locals[name] = const
            declarations.append(ast.AnnAssign(ast.Name(name, ast.Store()),
                                              ast.Name(typ, ast.Load()), value, 1))
            if not self.accept(","):
                break
        self.end()
        return declarations

    def body(self):
        previous = self.locals.copy()
        body = super().body()
        self.locals = previous
        return body

    def for_loop(self):
        # Re-evaluate the test at every iteration, preserving changes to a bound
        # in the body and the update that runs on a C 'continue'.
        previous = self.locals.copy()
        self.take("for")
        header = copy(self)
        header.tokens = self.group("(", ")")
        header.tokens.append(Token(";", self.tokens[self.i - 1].line))
        header.i = 0
        init = [] if header.accept(";") else header.statement()
        test = ast.Constant(True) if header.peek() == ";" else header.expr()
        header.take(";")
        update = [] if header.accept(";") else header.statement()
        if (header.peek() or not all(isinstance(s, (ast.Assign, ast.AugAssign, ast.AnnAssign))
                                    for s in init)
                or not all(isinstance(s, (ast.Assign, ast.AugAssign)) for s in update)):
            raise header.error("expected a simple for initializer, condition and update")
        old_step, self.step = self.step, update
        body = self.body()
        self.step = old_step
        self.locals = previous
        if not body or not isinstance(body[-1], (ast.Continue, ast.Break, ast.Return)):
            body.extend(update)
        return [*init, ast.While(test, body, [])]

    def statement(self):
        if self.accept(";"):
            return [ast.Pass()]
        if self.starts_type():
            return self.declaration()
        if self.peek() == "for":
            return self.for_loop()
        if self.peek() == "while":
            old_step, self.step = self.step, []
            result = super().statement()
            self.step = old_step
            return result
        if self.peek() == "continue":
            return [*deepcopy(self.step), *super().statement()]
        result = super().statement()
        for stmt in result:
            if isinstance(stmt, (ast.Assign, ast.AugAssign)):
                target = stmt.target if isinstance(stmt, ast.AugAssign) else stmt.targets[0]
                if not isinstance(target, ast.Name) or target.id not in self.locals:
                    raise self.error("only declared local variables and parameters can be assigned")
                if self.locals[target.id]:
                    raise self.error(f"assignment to const variable {target.id!r}")
        return result


def _directives(tokens):
    """Remove includes and conventional guards. Never guess which branch is active."""
    lines = [list(row) for _, row in groupby(tokens, key=lambda token: token.line)]
    macros = set()
    code = []
    guard = None
    skip = depth = 0
    for index, row in enumerate(lines):
        if index < skip:
            continue
        if row[0].text != "#":
            depth += sum((t.text == "{") - (t.text == "}") for t in row)
            code.extend(row)
            continue
        directive = [t.text for t in row[1:]]
        following = [t.text for t in lines[index + 1]] if index + 1 < len(lines) else []
        if (directive == ["ifdef", "__cplusplus"] and index + 2 < len(lines)
                and following in (["extern", '"C"', "{"], ["}"])
                and [t.text for t in lines[index + 2]] == ["#", "endif"]):
            # Keep the linkage block so an incomplete wrapper cannot go unnoticed.
            code.extend(lines[index + 1])
            skip = index + 3
            continue
        define = len(directive) >= 2 and directive[0] == "define"
        if define:
            macros.add(directive[1])
        if depth:
            # A directive in a body could insert statements. Keep a refusal
            # marker inside this definition so later definitions still parse.
            code.append(row[0])
            continue
        if define or directive == ["pragma", "once"] or directive[:1] == ["include"]:
            continue
        if (len(directive) == 6 and directive[:4] == ["if", "!", "defined", "("]
                and directive[-1] == ")"):
            directive = ["ifndef", directive[4]]
        if (not code and not guard and len(directive) == 2 and directive[0] == "ifndef"
                and following[:3] == ["#", "define", directive[1]]):
            guard = directive[1]
        elif guard and directive == ["endif"] and index == len(lines) - 1:
            guard = None
        else:
            raise Problem(f"line {row[0].line}: unsupported preprocessor directive, supply expanded source")
    require(not guard, f"unterminated header guard {guard!r}")
    return code, macros


def _definitions(tokens, language, macros, depth=0):
    require(depth < 32, "too many nested linkage or namespace blocks")
    cursor = Cursor(tokens, language)
    while cursor.peek():
        start = cursor.i
        while cursor.peek() not in ("", ";", "{", "}"):
            if cursor.peek() == "(":
                cursor.group("(", ")")
            else:
                cursor.take()
        if cursor.accept(";"):
            continue  # prototype, typedef, or file-scope declaration
        if cursor.peek() != "{":
            raise cursor.error("expected ';' or a function body")
        prefix = tokens[start:cursor.i]
        body = cursor.group()
        if [t.text for t in prefix] == ["extern", '"C"']:
            yield from _definitions(body, language, macros, depth + 1)
            continue
        if language == "cpp" and prefix and prefix[0].text == "namespace":
            scope = "".join(t.text for t in prefix[1:]) or "(anonymous)"
            for fn in _definitions(body, language, macros, depth + 1):
                yield Function.blocked(f"{scope}::{fn.name}", fn.line,
                                       "namespace lookup needs a manual port")
            continue
        name = next((t for t, following in zip(prefix, prefix[1:])
                     if _IDENT.fullmatch(t.text) and following.text == "("), None)
        if not name:
            if any(t.text in ("struct", "enum", "union", "class", "=") for t in prefix):
                continue
            raise Problem(f"line {tokens[start].line}: expected a top-level function definition")
        unit = tokens[start:cursor.i]
        try:
            used = next((t for t in unit if t.text in macros or t.text == "#"), None)
            if used:
                raise Problem(f"line {used.line}: expand macro or directive {used.text!r} before translation")
            yield _Parser(unit, language).definition(name.line)
        except Problem as exc:
            yield Function.blocked(name.text, name.line, str(exc))
        except RecursionError:
            yield Function.blocked(name.text, name.line, "function nesting is too deep")


def parse(source: str, path: str) -> list[Function]:
    language = "c" if Path(path).suffix in (".c", ".h") else "cpp"
    require(not re.search(r"\\\r?\n", source), "line splices require preprocessing")
    tokens, macros = _directives(lex(source, language))
    functions = list(_definitions(tokens, language, macros))
    counts = Counter(fn.name for fn in functions)
    return [fn if counts[fn.name] == 1 else
            Function.blocked(fn.name, fn.line, "overloads and duplicate definitions need a manual port")
            for fn in functions]
