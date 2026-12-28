"""Read pure top-level Ruby methods without loading Ruby or the source file."""
from __future__ import annotations

import ast
import re
from collections import Counter

from .core import Problem, require
from .translate_tokens import ASSIGN, Cursor, Token
from .translate_types import resolve_results
from .translation import Function

# Ruby comments, statement boundaries and identifier suffixes differ from C.
# Keep unsupported operators visible. In particular, // never starts a comment.
_TOKEN = re.compile(
    r"""[ \t]+|#[^\n]*|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|"""
    r"[a-zA-Z_]\w*(?:[?!](?!=))?|0[xXbBoO]\w+|\d[\d_]*(?:\.[\d_]+)?(?:[Ee][+-]?\d+)?|"
    r"==|!=|<=|>=|&&|\|\||[-+*/%]=|<<|>>|\*\*|.", re.ASCII
)
_RESERVED = {
    "alias", "and", "begin", "break", "case", "class", "def", "defined", "do", "else", "elsif", "end",
    "ensure", "false", "for", "if", "in", "module", "next", "nil", "not", "or", "redo", "rescue",
    "retry", "return", "self", "super", "then", "true", "undef", "unless", "until", "when", "while",
    "yield", "__FILE__", "__LINE__", "__ENCODING__",
}
_STOP = {"else", "elsif", "end"}


def _definitions(source):
    """Balance block terminators so a rejected sibling cannot become a helper."""
    depth, part = 0, []
    for line, text in enumerate(source.removeprefix("\ufeff").replace("\r\n", "\n").split("\n"), 1):
        require(not re.match(r"=(?:begin|end)\b", text), f"line {line}: unsupported block comment")
        for match in _TOKEN.finditer(text + ";"):
            word = match[0]
            if word.startswith("#"):
                word = ";"
            if word[0] in " \t" or (word == ";" and (not part or part[-1].text == ";")):
                continue
            require(word not in {'"', "'", "\r", "\\", "<<", "\x00"} and "#{" not in word,
                    f"line {line}: unsupported literal or continuation")
            if not depth:
                require(word == "def", f"line {line}: expected a top-level method")
            if word in {"def", "class", "module", "case", "begin", "do", "for"} or (
                    word in {"if", "unless", "while", "until"} and part[-1].text in {";", "else", "then", "="}):
                depth += 1
            part.append(Token(word, line))
            if word == "end":
                depth -= 1
                if not depth:
                    yield part
                    part = []
    require(not depth, "missing end for Ruby method or block")


def _tail(body):
    """Only the last expression of a method or its final branches is returned."""
    require(body, "empty return path can produce nil")
    last = body[-1]
    if isinstance(last, ast.If):
        _tail(last.body)
        _tail(last.orelse)
    elif isinstance(last, ast.Expr):
        body[-1] = ast.copy_location(ast.Return(last.value), last)
    elif isinstance(last, (ast.Assign, ast.AugAssign)):
        target = last.targets[0] if isinstance(last, ast.Assign) else last.target
        body.append(ast.copy_location(ast.Return(ast.Name(target.id, ast.Load())), last))


class _Ruby(Cursor):
    def identifier(self):
        word = self.peek()
        if not re.fullmatch(r"[a-z_][a-zA-Z_0-9]*", word) or word in _RESERVED:
            raise self.error(f"expected a plain Ruby identifier, found {word[:40]!r}")
        return self.take()

    def postfix(self, value):
        node = super().postfix(value)
        if isinstance(node, ast.Subscript):
            raise self.error("indexing is unsupported")
        while self.accept("."):
            method = self.take()
            if method == "abs":
                name = ast.Name("abs", ast.Load())
                name.builtin = True
                node = ast.Call(name, [node], [])
            elif method in {"even?", "odd?"}:
                parity = ast.BinOp(node, ast.Mod(), ast.Constant(2))
                node = ast.Compare(parity, [ast.Eq()], [ast.Constant(int(method == "odd?"))])
            elif method in {"positive?", "negative?", "zero?"}:
                op = {"positive?": ast.Gt, "negative?": ast.Lt, "zero?": ast.Eq}[method]
                node = ast.Compare(node, [op()], [ast.Constant(0)])
            else:
                raise self.error(f"unsupported method {method!r}")
        return node

    def _expression(self, min_prec):
        value = super()._expression(min_prec)
        if not min_prec and self.accept("?"):
            yes = self.expr()
            self.take(":")
            return ast.IfExp(value, yes, self.expr())
        return value

    def conditional(self):
        keyword, test = self.take(), self.expr()
        if keyword == "unless":
            test = ast.UnaryOp(ast.Not(), test)
        if not self.accept("then"):
            self.take(";")
        yes = self.block()
        if keyword != "unless" and self.peek() == "elsif":
            no = [self.conditional()]
        else:
            no = self.block() if self.accept("else") else []
        return ast.If(test, yes, no)

    def statement(self):
        if self.peek() in {"if", "unless"}:
            stmt = self.conditional()
            self.take("end")
            return stmt
        if self.accept("return"):
            stmt = ast.Return(self.expr())
        elif self.peek(1) == "=" or self.peek(1) in ASSIGN:
            target = ast.Name(self.identifier(), ast.Store())
            op = self.take()
            value = self.expr()
            stmt = ast.Assign([target], value) if op == "=" else ast.AugAssign(target, ASSIGN[op](), value)
        else:
            stmt = ast.Expr(self.expr())
        if self.peek() in {"if", "unless"}:
            keyword, test = self.take(), self.expr()
            if keyword == "unless":
                test = ast.UnaryOp(ast.Not(), test)
            stmt = ast.If(test, [stmt], [])
        return stmt

    def block(self):
        body = []
        self.accept(";")
        while self.peek() and self.peek() not in _STOP:
            line = self.tokens[self.i].line
            stmt = self.statement()
            stmt.lineno = line
            body.append(stmt)
            if self.peek() not in _STOP:
                self.take(";")
        return body

    def function(self, name, hints):
        line = self.tokens[0].line
        params = []
        self.take("(")
        if not self.accept(")"):
            while True:
                param = self.identifier()
                if len(params) == 256:
                    raise self.error("expected at most 256 parameters")
                if param in params:
                    raise self.error("duplicate parameter")
                params.append(param)
                if self.accept(")"):
                    break
                self.take(",")
        kinds = hints.get(name, ["i32"] * len(params))
        require(isinstance(kinds, list) and len(kinds) == len(params) and
                all(k in ("bool", "i32", "f64") for k in kinds), f"{name} needs {len(params)} scalar arguments")
        self.take(";")
        body = self.block()
        self.take("end")
        if self.peek():
            raise self.error("unexpected tokens after method")
        _tail(body)
        for node in ast.walk(ast.Module(body, [])):
            if isinstance(node, ast.Expr):
                raise Problem("only a final expression can be used as an implicit return")
            if isinstance(node, (ast.BinOp, ast.AugAssign)) and isinstance(node.op, ast.Div):
                # Only lower integer division. The emitter refuses floating operands.
                node.op = ast.FloorDiv()
        return Function(name, list(zip(params, kinds)), "", body, line)


def parse(source: str, path: str, *, hints: dict[str, list[str]] | None = None) -> list[Function]:
    """Read top-level def methods, with optional examples for argument types."""
    require(hints is None or isinstance(hints, dict), "expected a mapping of function names to input types")
    functions = []
    for tokens in _definitions(source):
        cursor = _Ruby(tokens, "ruby")
        cursor.prec = {op: rank for op, rank in cursor.prec.items() if op not in {"|", "^", "&", "<<", ">>"}}
        cursor.take("def")
        name = cursor.peek()
        try:
            cursor.identifier()
            fn = cursor.function(name, hints or {})
        except (Problem, RecursionError) as exc:
            fn = Function.blocked(name, tokens[0].line, str(exc))
        functions.append(fn)
    names = Counter(fn.name for fn in functions)
    for fn in functions:
        if names[fn.name] > 1:
            fn.reason = "duplicate method definition"
        for stmt in fn.body:
            for node in ast.walk(stmt):
                if isinstance(node, ast.Call) and not getattr(node.func, "builtin", False) and node.func.id not in names:
                    fn.reason = f"unknown Ruby method {node.func.id!r}"
    resolve_results(functions)
    return functions
