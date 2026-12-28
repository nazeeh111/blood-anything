"""Emit a Blood command for a scalar entry point with positional arguments."""
from __future__ import annotations

import re

from .core import require

_UTF16 = """// JavaScript indexes UTF-16 code units. The translated function takes their LE bytes.
priv fn ba_argv_utf16le(text: str) -> Vec<u8> {
    let units = std.utf16.utf8_to_utf16(text)
    let bytes: Vec<u8> = Vec.with_capacity(units.len() * 2u64)
    for unit in units {
        bytes.push_u16_le(unit)
    }
    bytes
}

"""


def main_function(symbol: str, params: list[str], result: str) -> str:
    """Bridge a supported Node command, preserving missing-argument defaults."""
    require(isinstance(symbol, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", symbol)
            and symbol not in ("main", "ba_argv_utf16le"), "invalid Blood entry symbol")
    require(isinstance(params, list) and len(params) <= 256 and all(t in ("utf16", "i32") for t in params),
            "expected at most 256 text or signed decimal arguments")
    require(result in ("i32", "bool"), "expected an integer or boolean command result")

    errors = "std.sys.IoError"
    lines = []
    if params:
        errors += ", std.Malformed, std.json.Bad"
        if "i32" in params:
            errors += ", std.Overflow"
        lines += [
            "let args: Vec<str> = if std.os.target() is .Wasm {",
            "    // The WASI launcher passes arguments as one JSON array on stdin.",
            "    let input = std.bytes.Bytes.new()",
            "    while std.sys.Stdio.read_in(mut input)? > 0 {}",
            "    std.json.decode(input.to_str()?)?",
            "} else { std.os.args() }",
        ]
    values = []
    for i, kind in enumerate(params):
        present = f"args.len() > {i}"
        if kind == "utf16":
            target_type = "Vec<u8>"
            read, default = f"ba_argv_utf16le(args[{i}])", "[]"
            values.append(f"value{i}.view_of()")
        else:
            target_type = "i32"
            present += f" && !args[{i}].is_empty()"
            read, default = f"std.num.parse_i32(args[{i}])?", "0"
            values.append(f"value{i}")
        lines.append(f"let value{i}: {target_type} = if {present} {{ {read} }} else {{ {default} }}")
    lines.append(f'let answer: {result} = {symbol}({", ".join(values)})')
    lines.append('std.sys.Stdio.write_out("$answer\\n")?')
    body = "\n        ".join(lines)
    helper = _UTF16 if "utf16" in params else ""
    return f"""{helper}pub fn main() fails {{ {errors} }} {{
    provide {{ std.sys.Host }} {{
        {body}
    }}
}}"""
