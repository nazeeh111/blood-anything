"""Shared lexical and expression grammar for the C-style front ends.

Leave unsupported tokens in the stream. A scanner can still find the end of
the enclosing function and report refusals independently of its neighbours.
"""
from __future__ import annotations

import ast
from bisect import bisect_left
from dataclasses import dataclass
import math
import re

from .core import Problem


@dataclass(frozen=True, slots=True)
class Token:
    text: str
    line: int


_JS = {"javascript", "typescript"}
_C = {"c", "cpp"}
_PARENS = _C | _JS
_ASI = _JS | {"go"}
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_NAME = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*")
_JS_NAME = re.compile(r"[a-zA-Z_$][a-zA-Z_$0-9]*")
_TOKEN = re.compile(
    r"\s+|//[^\n]*|/\*|"
    r"0[xXbBoO]\w+|(?:\d[\d_]*(?:\.(?![.a-zA-Z_])[\d_]*)?|\.\d[\d_]*)"
    r"(?:[Ee][+-]?[\d_]+)?\w*|[\w$]+|"
    r">>>=|===|!==|>>>|<<=|>>=|&\^=|\.\.[.=]|\*\*=|&&=|\|\|=|\?\?=|"
    r"==|!=|<=|>=|<<|>>|&&|\|\||\+\+|--|->|=>|::|:=|\.\.|\*\*|&\^|\?\.|\?\?|"
    r"[-+*/%&^|]=|."
)
_RUST_RAW = re.compile(r'b?r(#*)"')
_CPP_RAW = re.compile(r'R"([^\s()\\]{0,16})\(')
_COMMENT = re.compile(r"/\*|\*/")
_REGEX = re.compile(r"/(?:\\[^\n]|\[(?:\\[^\n]|[^\]\\\n])*\]|[^/\\[\n])+/[a-z]*")
_BEFORE_REGEX = {"", "=", "return", "(", "[", "{", ",", ":", "?", "=>", ";", "!", "&&", "||"}


def _comment_end(source, pos, language, line):
    if language != "rust":
        end = source.find("*/", pos)
        if end < 0:
            raise Problem(f"line {line}: unclosed block comment")
        return end + 2
    depth = 1
    for match in _COMMENT.finditer(source, pos):
        if match[0] == "*/":
            depth -= 1
            if not depth:
                return match.end()
        else:
            depth += 1
    raise Problem(f"line {line}: unclosed block comment")


def _quote_end(source, pos, quote, language, line):
    if quote == "'" and language == "rust" and (name := _NAME.match(source, pos)):
        if not source.startswith("'", name.end()):  # Lifetime or loop label.
            return name.end()
    while pos < len(source):
        if source[pos] == quote:
            return pos + 1
        if source[pos] == "\\" and not (language == "go" and quote == "`"):
            pos += 1
        elif source[pos] == "\n" and language != "rust" and quote != "`":
            break
        pos += 1
    raise Problem(f"line {line}: unclosed quoted literal")


def _template_end(source, pos, line):
    """Skip a JS template, including nested templates in interpolations."""
    # A zero depth denotes literal text, a positive one counts expression braces.
    depths = [0]
    previous = ""
    while pos < len(source):
        if not depths[-1]:
            if source.startswith("`", pos):
                depths.pop()
                if not depths:
                    return pos + 1
                previous = "`"
            elif source.startswith("${", pos):
                depths[-1] = 1
                previous = "{"
                pos += 1
            elif source[pos] == "\\":
                pos += 1
            pos += 1
            continue
        match = _TOKEN.match(source, pos)
        text, pos = match[0], match.end()
        if text.isspace() or text.startswith("//"):
            continue
        if text == "/*":
            pos = _comment_end(source, pos, "javascript", line)
            continue
        if text == "`":
            depths.append(0)
        elif text in {"'", '"'}:
            pos = _quote_end(source, pos, text, "javascript", line)
        elif text == "/" and previous in _BEFORE_REGEX and (literal := _REGEX.match(source, pos - 1)):
            pos = literal.end()
        elif text == "{":
            depths[-1] += 1
        elif text == "}":
            depths[-1] -= 1
        previous = text
    raise Problem(f"line {line}: unclosed template literal")


def lex(source: str, language: str, *, offsets: list[int] | None = None) -> list[Token]:
    """Optionally append token positions in the original, unnormalized string."""
    if offsets is not None:
        crlf = [m.start() - i for i, m in enumerate(re.finditer("\r\n", source))]
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    if language in _JS:
        source = source.replace("\u2028", "\n").replace("\u2029", "\n")
    tokens = []
    pos, line = 0, 1
    while pos < len(source):
        match = _TOKEN.match(source, pos)
        text, end = match[0], match.end()
        skip = text.isspace() or text.startswith("//") or text == "/*"
        if text == "/*":
            end = _comment_end(source, end, language, line)
        elif language in _C and text.startswith("//"):
            # C line splicing precedes comment removal.
            while end < len(source) and source[end - 1] == "\\":
                end = source.find("\n", end + 1)
                if end < 0:
                    end = len(source)
        elif language in _C and text[0].isdigit() and source.startswith("'", end):
            # Keep apostrophe-separated literals together, even when unsupported.
            while source.startswith("'", end) and (digits := _TOKEN.match(source, end + 1)):
                if not digits[0].isalnum():
                    break
                end = digits.end()
        elif (language == "rust" and text in {"r", "br"} and
              (raw := _RUST_RAW.match(source, pos))) or (
              language == "cpp" and text == "R" and (raw := _CPP_RAW.match(source, pos))):
            close = '"' + raw[1] if language == "rust" else ")" + raw[1] + '"'
            stop = source.find(close, raw.end())
            if stop < 0:
                raise Problem(f"line {line}: unclosed raw literal")
            end = stop + len(close)
        elif text == "`" and language in _JS:
            end = _template_end(source, end, line)
        elif text in {"'", '"', "`"}:
            end = _quote_end(source, end, text, language, line)
        elif text == "/" and language in _JS and (not tokens or tokens[-1].text in _BEFORE_REGEX):
            if literal := _REGEX.match(source, pos):
                end = literal.end()
        if not skip:
            if offsets is not None:
                offsets.append(pos + bisect_left(crlf, pos))
            tokens.append(Token(source[pos:end], line))
        line += source.count("\n", pos, end)
        pos = end
    return tokens


_BINARY = {"+": ast.Add, "-": ast.Sub, "*": ast.Mult, "/": ast.Div, "%": ast.Mod,
           "&": ast.BitAnd, "|": ast.BitOr, "^": ast.BitXor, "<<": ast.LShift, ">>": ast.RShift}
ASSIGN = {op + "=": build for op, build in _BINARY.items()}
_COMPARE = {"==": ast.Eq, "===": ast.Eq, "!=": ast.NotEq, "!==": ast.NotEq,
            ">": ast.Gt, ">=": ast.GtE, "<": ast.Lt, "<=": ast.LtE}
_UNARY = {"-": ast.USub, "+": ast.UAdd, "~": ast.Invert, "!": ast.Not}


def _precedence(*groups):
    return {op: rank for rank, group in enumerate(groups, 1) for op in group.split()}


_C_PREC = _precedence("||", "&&", "|", "^", "&", "== !=", "< <= > >=", "<< >>", "+ -", "* / %")
_JS_PREC = {**_C_PREC, "===": _C_PREC["=="], "!==": _C_PREC["!="]}
_RUST_PREC = _precedence("||", "&&", "== != < <= > >=", "|", "^", "&", "<< >>", "+ -", "* / %", "as")
_GO_PREC = _precedence("||", "&&", "== != < <= > >=", "+ - | ^", "* / % << >> & &^")
_C_SUFFIX = {"u": "u32", "ll": "i64", "ull": "u64", "llu": "u64"}


def _number(text, language):
    kind = None
    if language == "rust" and (suffix := re.search(r"_?([iu](?:32|64|size)|f64)$", text)):
        if suffix[1] != "f64" or not text.startswith("0x"):
            kind, text = suffix[1].replace("size", "64"), text[:suffix.start()]
    elif language in _C and (suffix := re.search(r"(?i)(ull|llu|ll|u)$", text)):
        kind, text = _C_SUFFIX[suffix[1].lower()], text[:suffix.start()]
    if len(text) > 128 or not text.isascii() or (language in _C and "_" in text):
        raise ValueError
    if language in _C:
        text = text.replace("'", "")
    if text.lower().startswith(("0x", "0b", "0o")):
        if kind == "f64" or (text.lower().startswith("0o") and language in _C):
            raise ValueError
        value = int(text, 0)
    elif "." in text or "e" in text.lower() or kind == "f64":
        value = float(text)
        if kind not in {None, "f64"} or not math.isfinite(value):
            raise ValueError
    elif len(text) > 1 and text.startswith("0") and language != "rust":
        if language in _JS:
            raise ValueError
        value = int(text, 8)
    else:
        value = int(text)
    return ast.Constant(value=value, kind=kind)


class Cursor:
    def __init__(self, tokens: list[Token], language: str):
        self.tokens, self.language, self.i = tokens, language, 0
        self.prec = (_GO_PREC if language == "go" else _RUST_PREC if language == "rust"
                     else _JS_PREC if language in _JS else _C_PREC)

    def peek(self, offset=0) -> str:
        pos = self.i + offset
        return self.tokens[pos].text if 0 <= pos < len(self.tokens) else ""

    def error(self, message) -> Problem:
        line = self.tokens[min(self.i, len(self.tokens) - 1)].line if self.tokens else 1
        return Problem(f"line {line}: {message}")

    def take(self, expected=None) -> str:
        text = self.peek()
        if not text or (expected is not None and expected != text):
            found = repr(text[:40]) if text else "end of input"
            need = repr(expected) if expected is not None else "a token"
            raise self.error(f"expected {need}, found {found}")
        self.i += 1
        return text

    def accept(self, text) -> bool:
        if text and self.peek() == text:
            self.i += 1
            return True
        return False

    def identifier(self) -> str:
        pattern = _JS_NAME if self.language in _JS else _NAME
        if not pattern.fullmatch(self.peek()):
            raise self.error(f"expected an identifier, found {self.peek()[:40]!r}")
        return self.take()

    def group(self, opener="{", closer="}") -> list[Token]:
        self.take(opener)
        start, pending = self.i, [closer]
        while pending:
            text = self.peek()
            if text == pending[-1]:
                pending.pop()
            elif not text or text in _PAIRS.values():
                raise self.error(f"expected {pending[-1]!r} to close group")
            elif text == opener:
                pending.append(closer)
            elif text in _PAIRS:
                pending.append(_PAIRS[text])
            self.take()
        return self.tokens[start:self.i - 1]

    def newline(self) -> bool:
        return (0 < self.i < len(self.tokens) and
                self.tokens[self.i].line > self.tokens[self.i - 1].line)

    def end(self):
        if self.accept(";"):
            return
        if self.language not in _C and self.peek() in {"", "}"}:
            return
        if self.language in _ASI and self.newline():
            return
        raise self.error("expected end of statement (';')")

    def primary(self) -> ast.expr:
        text = self.peek()
        if self.accept("("):
            value = self._enclosed()
            self.take(")")
            return value
        if self.language == "go" and self.accept("^"):
            return ast.UnaryOp(ast.Invert(), self.expr(100))
        if text in _UNARY:
            if (text == "~" and self.language in {"rust", "go"}) or (
                    text == "+" and self.language == "rust"):
                raise self.error(f"unsupported unary operator {text!r}")
            self.take()
            return ast.UnaryOp(_UNARY[text](), self.expr(100))
        if text in {"true", "false"}:
            return ast.Constant(self.take() == "true")
        if text[:1].isdigit() or text.startswith(".") and text[1:2].isdigit():
            try:
                value = _number(text, self.language)
            except ValueError as exc:
                raise self.error(f"unsupported number {text[:40]!r}") from exc
            self.take()
            return value
        name = self.identifier()
        if (self.language in _JS and name == "Math" and self.accept(".")) or (
                self.language == "cpp" and name == "std" and self.accept("::")):
            name = self.identifier()
            if name not in {"min", "max", "abs"} or self.peek() != "(":
                raise self.error(f"unsupported library member {name!r}")
        return ast.Name(name, ast.Load())

    def _enclosed(self) -> ast.expr:
        value = self.expr()
        if self.language == "go" and self.newline():
            raise self.error("unexpected newline before delimiter in Go expression")
        return value

    def postfix(self, value: ast.expr) -> ast.expr:
        while not (self.language == "go" and self.newline()):
            if isinstance(value, ast.Name) and self.peek(-1) != ")" and self.accept("("):
                args = []
                if not self.accept(")"):
                    while True:
                        args.append(self._enclosed())
                        if self.accept(")"):
                            break
                        self.take(",")
                        if self.language not in _C and self.accept(")"):
                            break
                value = ast.Call(value, args, [])
            elif self.accept("["):
                index = self._enclosed()
                self.take("]")
                value = ast.Subscript(value, index, ast.Load())
            elif self.language in _JS and self.accept("."):
                self.take("length")
                value = ast.Call(ast.Name("len", ast.Load()), [value], [])
            elif self.language == "cpp" and self.accept("."):
                self.take("size")
                self.take("(")
                self.take(")")
                value = ast.Call(ast.Name("len", ast.Load()), [value], [])
            else:
                break
        return value

    def cast(self, value: ast.expr) -> ast.expr:
        raise self.error("unsupported cast")

    def expr(self, min_prec=0) -> ast.expr:
        try:
            return self._expression(min_prec)
        except RecursionError as exc:
            raise self.error("expression nesting is too deep") from exc

    def _expression(self, min_prec) -> ast.expr:
        left = self.postfix(self.primary())
        compared = False
        while (prec := self.prec.get(self.peek(), -1)) >= min_prec:
            if self.language == "go" and self.newline():
                break
            if self.peek() == "as":
                left = self.cast(left)
                continue
            op = self.take()
            right = self.expr(prec + 1)
            if op in _COMPARE:
                if compared and self.language == "rust":
                    raise self.error("chained comparisons require parentheses")
                left = ast.Compare(left, [_COMPARE[op]()], [right])
                compared = True
            elif op in {"&&", "||"}:
                left = ast.BoolOp(ast.And() if op == "&&" else ast.Or(), [left, right])
            elif op == "&^":
                left = ast.BinOp(left, ast.BitAnd(), ast.UnaryOp(ast.Invert(), right))
            else:
                left = ast.BinOp(left, _BINARY[op](), right)
        if min_prec == 0 and self.language in _PARENS and self.accept("?"):
            yes = self.expr()
            self.take(":")
            left = ast.IfExp(left, yes, self.expr())
        return left

    def block(self) -> list[ast.stmt]:
        self.take("{")
        body = []
        try:
            while not self.accept("}"):
                if not self.peek():
                    raise self.error("unclosed block")
                body.extend(self.statement())
        except RecursionError as exc:
            raise self.error("statement nesting is too deep") from exc
        return body

    def body(self) -> list[ast.stmt]:
        if self.language in _PARENS and self.peek() != "{":
            return self.statement()
        if self.language == "go" and self.newline():
            raise self.error("expected '{' after condition on the same line")
        return self.block()

    def statement(self) -> list[ast.stmt]:
        keyword = self.peek()
        if keyword in {"if", "while"} and not (keyword == "while" and self.language == "go"):
            self.take()
            if self.language in _PARENS:
                self.take("(")
                test = self.expr()
                self.take(")")
            else:
                test = self.expr()
            body = self.body()
            if keyword == "while":
                return [ast.While(test, body, [])]
            other = []
            if not (self.language == "go" and self.newline()) and self.accept("else"):
                if self.peek() == "if":
                    other = self.statement()
                else:
                    other = self.body()
            if self.language == "go":
                self.end()
            return [ast.If(test, body, other)]
        if self.accept("return"):
            if self.language in _ASI and self.newline():
                raise self.error("line break after return leaves no value")
            node = ast.Return(self.expr())
        elif keyword in {"break", "continue"}:
            self.take()
            node = ast.Break() if keyword == "break" else ast.Continue()
        else:
            prefix = self.take() if keyword in {"++", "--"} and self.language in _PARENS else None
            target = ast.Name(self.identifier(), ast.Store())
            if not prefix and self.language in _ASI and self.newline():
                if self.peek() in {"++", "--"} or self.language == "go":
                    raise self.error("unexpected line break before assignment")
            op = prefix or self.take()
            if op == "=":
                node = ast.Assign([target], self.expr())
            elif op in ASSIGN:
                node = ast.AugAssign(target, ASSIGN[op](), self.expr())
            elif op == "&^=" and self.language == "go":
                node = ast.AugAssign(target, ast.BitAnd(), ast.UnaryOp(ast.Invert(), self.expr()))
            elif op in {"++", "--"} and self.language != "rust":
                node = ast.AugAssign(target, ast.Add() if op == "++" else ast.Sub(), ast.Constant(1))
            else:
                raise self.error(f"unsupported statement starting with {keyword[:40]!r}")
        self.end()
        return [node]
