"""JavaScript literal predicates over the bridge's little-endian UTF-16 bytes."""
from __future__ import annotations

import ast
import re

from .core import require
from .translation import Value

_BYTES = {"__text_equal": "eq", "__text_starts": "starts_with", "__text_ends": "ends_with"}
TEXT_PREDICATES = frozenset(_BYTES) | {"__text_includes"}


_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0",
            '"': '"', "'": "'", "\\": "\\", "/": "/"}
_ESCAPE = re.compile(r"\\(x[\da-fA-F]{2}|u[\da-fA-F]{4}|u\{[\da-fA-F]{1,6}\}|.)", re.ASCII)


def _unescape(match):
    code = match[1]
    if code in _ESCAPES:
        if code == "0" and match.end() < len(match.string):
            require(match.string[match.end()] not in "0123456789", "octal string escapes are unsupported")
        return _ESCAPES[code]
    require(len(code) > 1, "unsupported JavaScript string escape")
    value = int(code[1:].strip("{}"), 16)
    require(value <= 0x10ffff, "Unicode escape outside the code point range")
    return chr(value)


def string_literal(token):
    require(token.startswith(("'", '"')) and token[-1] == token[0] and "\n" not in token and "\r" not in token,
            "expected a single-line quoted JavaScript string literal")
    return ast.Constant(_ESCAPE.sub(_unescape, token[1:-1]))


def text_call(name, parameter, literal):
    func = ast.Name(name, ast.Load())
    func.builtin = True
    return ast.Call(func, [parameter, literal], [])


def text_predicate(e, name, args):
    require(e.lang in {"javascript", "typescript"} and name in TEXT_PREDICATES
            and len(args) == 2 and isinstance(args[0], ast.Name)
            and isinstance(args[1], ast.Constant) and isinstance(args[1].value, str),
            "expected a string parameter and literal")
    data = e.expr(args[0], "utf16").code
    raw = args[1].value.encode("utf-16-le", "surrogatepass")
    # Each byte is escaped independently. Source quotes and backslashes never
    # enter the generated Blood program as syntax.
    literal = 'b"' + "".join(f"\\x{byte:02x}" for byte in raw) + '"'
    if name in _BYTES:
        return Value(f"std.bytes.{_BYTES[name]}({data}, {literal})", "bool")
    if not raw:
        return Value("true", "bool")
    # A byte search can match across two code units at an odd address.
    at, found = e.fresh("offset"), e.fresh("found")
    return Value(f"""({{
    let {at} = 0u64
    let {found} = false
    while {at} + {len(raw)}u64 <= {data}.len() {{
        if std.bytes.starts_with({data}[{at}..{data}.len()], {literal}) {{
            {found} = true
            break
        }}
        {at} += 2u64
    }}
    {found}
}})""", "bool")
