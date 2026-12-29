"""Operations over the bridge's Python UTF-32LE and JavaScript UTF-16LE text."""
from __future__ import annotations

import ast
import re
from textwrap import indent

from .core import require
from .translation import Value

_BYTES = {"__text_equal": "eq", "__text_starts": "starts_with", "__text_ends": "ends_with"}
TEXT_PREDICATES = frozenset(_BYTES) | {"__text_includes"}
TEXT_RESULTS = {**dict.fromkeys(TEXT_PREDICATES, "bool"),
                "__text_find": "i32", "__text_count": "i32", "__text_words": "i32"}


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


def text_call(name, *args):
    func = ast.Name(name, ast.Load())
    func.builtin = True
    return ast.Call(func, list(args), [])


def _operand(e, node):
    python = e.lang == "python"
    if isinstance(node, ast.Name):
        data = e.expr(node, "str" if python else "utf16").code
        return data, f"{data}.len()"
    require(isinstance(node, ast.Constant) and isinstance(node.value, str), "expected a string literal")
    raw = node.value.encode("utf-32-le" if python else "utf-16-le", "surrogatepass")
    # Each byte is escaped independently. Source quotes and backslashes never
    # enter the generated Blood program as syntax.
    literal = 'b"' + "".join(f"\\x{byte:02x}" for byte in raw) + '"'
    return literal, f"{len(raw)}u64"


def text_operation(e, name, args):
    python = e.lang == "python"
    require(len(args) == (1 if name == "__text_words" else 2), "wrong argument count for text operation")
    require(python or (e.lang in {"javascript", "typescript"} and name in TEXT_PREDICATES
                       and isinstance(args[0], ast.Name)
                       and isinstance(args[1], ast.Constant)), "expected a string parameter and literal")
    data, length = _operand(e, args[0])
    if name == "__text_words":
        return _words(e, data, length)
    needle, size = _operand(e, args[1])
    if name in _BYTES:
        return Value(f"std.bytes.{_BYTES[name]}({data}, {needle})", "bool")
    # Only aligned matches count. Empty patterns match at every boundary,
    # including the end. Nonempty count matches consume the entire pattern.
    stride = "4u64" if python else "2u64"
    at = e.fresh("offset")
    if name == "__text_count":
        result, initial = e.fresh("matches"), "0i32"
        matched = f"{result} += 1i32\n{at} += std.num.max({size}, {stride})\ncontinue"
    elif name == "__text_find":
        result, initial = e.fresh("index"), "-1i32"
        matched = f"{result} = ({at} / 4u64).to_i32()\nbreak"
    else:
        if size == "0u64":
            return Value("true", "bool")
        result, initial = e.fresh("found"), "false"
        matched = f"{result} = true\nbreak"
    return Value(f"""({{
    let {at} = 0u64
    let {result} = {initial}
    while {at} + {size} <= {length} {{
        if std.bytes.starts_with({data}[{at}..{length}], {needle}) {{
{indent(matched, "            ")}
        }}
        {at} += {stride}
    }}
    {result}
}})""", TEXT_RESULTS[name])


# Python str.isspace includes U+001C..U+001F as well as Unicode White_Space.
_SPACE = ((9, 13), (28, 32), (133, 133), (160, 160), (5760, 5760), (8192, 8202),
          (8232, 8233), (8239, 8239), (8287, 8287), (12288, 12288))


def _words(e, data, length):
    """Count the starts of non-whitespace runs without allocating split strings."""
    at, char, gap, space, count = map(e.fresh, ("offset", "point", "gap", "space", "words"))
    test = " ||\n            ".join(
        f"{char} == {lo}u32" if lo == hi else f"({char} >= {lo}u32 && {char} <= {hi}u32)"
        for lo, hi in _SPACE)
    return Value(f"""({{
    let {count} = 0i32
    let {gap} = true
    let {at} = 0u64
    while {at} < {length} {{
        let {char} = std.bytes.load_u32_le({data}, {at})
        let {space} = {test}
        if {gap} && !{space} {{ {count} += 1i32 }}
        {gap} = {space}
        {at} += 4u64
    }}
    {count}
}})""", "i32")
