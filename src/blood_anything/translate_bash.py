"""A static frontend for pure Bash functions that print a decimal integer.

Accept only complete declaration-only files. Never treat text inside shell
commands, here documents or quotes as an independent function definition.
"""
from __future__ import annotations

import ast
import re

from .core import Problem, require
from .translate_tokens import Cursor, Token
from .translation import Function


_NAME = r"[A-Za-z_][A-Za-z_0-9]*"
_HEADER = re.compile(rf"(function[ \t]+)?({_NAME})([ \t]*\([ \t]*\))?[ \t]*(?:\n[ \t]*)?\{{(?=[ \t\n])")
_SPACE = re.compile(r"[ \t\n]+")
_STATEMENT = re.compile(r"[^;\n]*")
_RESERVED = set("if then else elif fi case esac for select while until do done in function time coproc "
                "echo printf builtin local exit declare".split())
_BASH = re.compile(r"#![ \t]*(?:/(?:usr/)?bin/bash|/usr/bin/env[ \t]+bash)[ \t]*")
_PRINT = re.compile(r"""(?:echo|printf[ \t]+(?:'%[dis]\\n'|"%[dis]\\n"))[ \t]+(.+)""")
_PARAM = rf"\$(?:[1-9]|{_NAME}|\{{(?:[1-9][0-9]*|{_NAME})\}})"
_DECIMAL = r"(?:0|[1-9][0-9]{0,18})"
_TOKEN = re.compile(rf"{_PARAM}|{_NAME}|[0-9]+|<<|>>|<=|>=|==|!=|&&|\|\||\+\+|--|.")
_LOCAL = re.compile(r"([a-z][A-Za-z0-9_]*)=(.+)")


def _integer(n):
    return ast.Constant(n, "i64")


def _test(node):
    if (isinstance(node, ast.IfExp) and isinstance(node.body, ast.Constant)
            and isinstance(node.orelse, ast.Constant) and (node.body.value, node.orelse.value) == (1, 0)):
        return node.test
    return ast.Compare(node, [ast.NotEq()], [_integer(0)])


class _Integers(ast.NodeTransformer):
    """Keep predicates Boolean in tests and turn them into 0 or 1 in arithmetic."""

    def visit_IfExp(self, node):
        self.generic_visit(node)
        node.test = _test(node.test)
        return node

    def visit_Compare(self, node):
        return ast.IfExp(self.generic_visit(node), _integer(1), _integer(0))

    def visit_BoolOp(self, node):
        node.values = [_test(self.visit(term)) for term in node.values]
        return ast.IfExp(node, _integer(1), _integer(0))

    def visit_UnaryOp(self, node):
        self.generic_visit(node)
        if isinstance(node.op, ast.Not):
            return ast.IfExp(_test(node.operand), _integer(0), _integer(1))
        return node


class _Arithmetic(Cursor):
    """Bash arithmetic shares C precedence. Comparisons return integers."""

    def __init__(self, text, line, fn, names):
        tokens = []
        for match in _TOKEN.finditer(text):
            if match[0] in (" ", "\t"):
                continue
            # x-$1 can become x--3, which Bash parses as a postfix decrement.
            if tokens and re.fullmatch(_NAME, tokens[-1].text) and text.startswith("-$", match.start()):
                raise Problem(f"line {line}: separate subtraction and variable expansion with a space")
            require(len(tokens) < 256, f"line {line}: expected at most 256 arithmetic tokens")
            tokens.append(Token(match[0], line))
        require(tokens, f"line {line}: expected a Bash arithmetic expression")
        super().__init__(tokens, "c")
        self.fn, self.names = fn, names

    def primary(self):
        if self.peek() in ("(", "~", "-", "+", "!"):
            return super().primary()
        text = self.take()
        if re.fullmatch(_DECIMAL, text):
            return _integer(int(text))
        if re.fullmatch(_PARAM, text):
            text = text[1:].strip("{}")
            if text.isdecimal():
                require(len(text) <= 3 and int(text) <= 256, "expected positional argument 1..256")
                while len(self.fn.params) < int(text):
                    self.fn.params.append((f"arg{len(self.fn.params) + 1}", "i64"))
                return ast.Name(f"arg{text}", ast.Load())
        require(text in self.names, f"line {self.tokens[0].line}: expected a local or positional integer")
        return ast.Name("local_" + text, ast.Load())

    def postfix(self, value):
        return value  # No calls or array expansion.


def _value(word, line, fn, names):
    if word.startswith('"') and word.endswith('"'):
        word = word[1:-1]
    if word.startswith("$((") and word.endswith("))"):
        text = word[3:-2]
    else:
        require(re.fullmatch(_PARAM, word) or re.fullmatch(_DECIMAL, word),
                f"line {line}: expected an integer, parameter or arithmetic expansion")
        text = word
    cursor = _Arithmetic(text, line, fn, names)
    expr = cursor.expr()
    require(not cursor.peek(), f"line {line}: unsupported Bash arithmetic")
    for node in ast.walk(expr):
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.LShift, ast.RShift)):
            require(isinstance(node.right, ast.Constant) and 0 <= node.right.value < 64,
                    f"line {line}: expected a constant shift count in 0..63")
    return _Integers().visit(expr)


def _command(fn, names, command, line):
    require(not fn.body or not isinstance(fn.body[-1], ast.Return), f"line {line}: expected one final print")
    if output := _PRINT.fullmatch(command):
        fn.body.append(ast.Return(_value(output[1], line, fn, names), lineno=line))
        return

    local = re.match(r"local[ \t]+(?:-i[ \t]+)?", command)
    words = command[local.end():] if local else command
    # Bash expands all the words of a local command before assignment.
    assignments = [words] if "$((" in words else re.split(r"[ \t]+", words)
    require(local or len(assignments) == 1, f"line {line}: use one assignment per command")
    pending = set()
    for word in assignments:
        match = _LOCAL.fullmatch(word)
        require(match and bool(local) == (match[1] not in names) and match[1] not in pending,
                f"line {line}: expected an initialized lowercase local or a final echo/printf")
        target = ast.Name("local_" + match[1], ast.Store())
        fn.body.append(ast.Assign([target], _value(match[2], line, fn, names), lineno=line))
        pending.add(match[1])
    names.update(pending)


def parse(source: str, path: str) -> list[Function]:
    require("\0" not in source and "\r" not in source, "Bash requires LF text without NUL bytes")
    if path.endswith(".sh") or source.startswith("#!"):
        require(_BASH.fullmatch(source.partition("\n")[0]), "expected a Bash shebang, e.g. #!/usr/bin/env bash")
    # In the accepted grammar '#' cannot occur inside any word.
    source = re.sub(r"(^|[ \t;])#[^\n]*", r"\1", source, flags=re.M)
    functions, seen = [], set()
    pos, line = 0, 1
    fn = None
    while pos < len(source):
        if space := _SPACE.match(source, pos):
            line += space[0].count("\n")
            pos = space.end()
            continue
        if fn is None:
            header = _HEADER.match(source, pos)
            require(header and (header[3] or header[1] and source[header.end(2)] in " \t\n"),
                    f"line {line}: expected only Bash function definitions")
            name = header[2]
            require(name not in seen and name not in _RESERVED, f"line {line}: duplicate or reserved function name")
            fn, names = Function(name, [], "i64", [], line), set()
            seen.add(name)
            line += header[0].count("\n")
            pos = header.end()
            continue
        statement = _STATEMENT.match(source, pos)
        command = statement[0].rstrip(" \t")
        if command == "}":
            require(fn.body and isinstance(fn.body[-1], ast.Return), f"line {line}: missing echo or printf")
            functions.append(fn)
            fn = None
        else:
            _command(fn, names, command, line)
            require(statement.end() < len(source), f"line {line}: missing closing brace")
        pos = statement.end()
        if source.startswith(";", pos):
            pos += 1
    require(fn is None, "missing closing brace")
    return functions
