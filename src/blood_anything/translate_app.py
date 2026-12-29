"""Recognize a Python line-oriented command without executing the source."""
from __future__ import annotations

import ast
import re

from .core import Problem, require
from .translate_emit import emit
from .translate_py import parse


_EXPECTED = "expected print(function(...)) with one input() or int(input()) per argument"
_RESERVED = {"__name__", "input", "int", "str", "print"}


def _input(node):
    match node:
        case ast.Call(ast.Name("int"), [ast.Call(ast.Name("input"), [], [])], []):
            return "i32"
        case ast.Call(ast.Name("input"), [], []):
            return "str"
        case _:
            raise Problem(_EXPECTED)


def _command(body, names):
    match body:
        case [ast.If(ast.Compare(ast.Name("__name__"), [ast.Eq()], [ast.Constant("__main__")]), run, [])]:
            body = run
    require(body, _EXPECTED)
    match body[-1]:
        case ast.Expr(ast.Call(ast.Name("print"), [ast.Call(ast.Name(target), args, [])], [])):
            pass
        case _:
            raise Problem(_EXPECTED)
    inputs = {}
    for stmt in body[:-1]:
        match stmt:
            case ast.Assign([ast.Name(name)], value) | ast.AnnAssign(ast.Name(name), ast.Name(), value):
                require(name not in names and name not in _RESERVED and name not in inputs,
                        f"input shadows {name!r}")
                kind = _input(value)
                if isinstance(stmt, ast.AnnAssign):
                    require(stmt.annotation.id == ("str" if kind == "str" else "int"),
                            f"input for {name} conflicts with its annotation")
                inputs[name] = kind
            case _:
                raise Problem(_EXPECTED)
    assigned = args[:len(inputs)]
    require(all(isinstance(arg, ast.Name) for arg in assigned)
            and [arg.id for arg in assigned] == list(inputs), "pass every input in read order")
    return target, [*inputs.values(), *(_input(arg) for arg in args[len(inputs):])]


def parse_app(source: str) -> tuple[str, list[str]]:
    """Infer the entry signature from the input expressions and validate every body."""
    try:
        module = ast.parse(source.removeprefix("\ufeff"))
    except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
        raise Problem(f"invalid Python command: {exc}") from exc
    body = module.body[1:] if ast.get_docstring(module) is not None else module.body
    match body:
        case [ast.ImportFrom("__future__", [ast.alias("annotations", None)], 0), *rest]:
            body = rest
    definitions = [stmt.name for stmt in body if isinstance(stmt, ast.FunctionDef)]
    require(all(isinstance(stmt, ast.FunctionDef) for stmt in body[:len(definitions)]),
            "define pure functions before the command, without other module statements")
    target, params = _command(body[len(definitions):], definitions)
    require(target in definitions, f"define {target!r} in this file")
    functions = parse(source, "<app>", hints={target: params})
    symbols = {fn.name: fn for fn in functions}
    names = {name: "port_" + name for name in symbols}
    for fn in functions:
        require(fn.name not in _RESERVED, f"line {fn.line}: shadowed {fn.name!r}")
        require(not fn.reason, f"{fn.name}: {fn.reason}")
        emit(fn, symbols, names, "python")
    fn = symbols[target]
    require([t for _, t in fn.params] == params and fn.result in ("i32", "bool"),
            f"{target} must match the input lines and return int or bool")
    return target, params


_TEXT = r"""// Piped Python input() removes LF only. Preserve CR, NUL and spaces.
// Stop at the last requested line even when the pipe is still open.
priv fn ba_input_lines(count: u64) -> Vec<str> needs { std.sys.Stdio }
    fails { std.sys.IoError, std.io.TooLong, std.Malformed } {
    let data = std.bytes.Bytes.new()
    let lines = Vec.with_capacity<str>(count)
    let start = 0u64
    let scan = 0u64
    while lines.len() < count {
        let end = std.bytes.find_byte(data.view_of(), scan, data.len(), '\n')
        if end - start > std.io.DEFAULT_MAX_LINE_BYTES {
            fail std.io.TooLong { max: std.io.DEFAULT_MAX_LINE_BYTES }
        }
        if end == data.len() {
            scan = end
            if std.sys.Stdio.read_in(mut data)? > 0 { continue }
            if start == end || lines.len() + 1 < count { fail std.Malformed { at: end } }
        }
        lines.push(data.to_str_range(start, end)?)
        start = end + 1
        scan = start
    }
    lines
}

// The function indexes Unicode code points, including combining characters.
priv fn ba_codepoints(text: str) -> Vec<u8> {
    let bytes = Vec.with_capacity<u8>(text.len() * 4u64)
    for point in text.chars() { bytes.push_u32_le(point) }
    bytes
}

"""


def main_function(target_name: str, params: list[str], result: str) -> str:
    """Emit an explicit line reader only if the original consumes stdin."""
    require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target_name), "invalid Blood function name")
    require(len(params) <= 256 and all(t in ("str", "i32") for t in params),
            "expected at most 256 text or signed decimal inputs")
    require(result in ("i32", "bool"), "expected an integer or boolean command result")
    arity = len(params)
    text = "str" in params
    errors = "std.sys.IoError"
    lines = []
    if arity:
        errors += ", std.io.TooLong, std.Malformed"
        if "i32" in params:
            errors += ", std.Overflow"
        lines.append(f"let lines = ba_input_lines({arity})?" if text else
                     "let reader = std.io.StdinLineReader.new(std.io.Options.default())")
    arguments = []
    for i, kind in enumerate(params):
        suffix = str(i) if arity > 1 else ""
        if kind == "str":
            lines.append(f"let value{suffix} = ba_codepoints(lines[{i}])")
            arguments.append(f"value{suffix}.view_of()")
        else:
            line = f"lines[{i}]" if text else f"line{suffix}"
            if not text:
                lines.append(f'let {line} = reader.next_line()? ?? ""')
            lines.append(f"let value{suffix} = std.num.parse_i32({line}.trim())?")
            arguments.append(f"value{suffix}")
    lines.append(f'let answer = {target_name}({", ".join(arguments)})')
    if result == "bool":
        lines.append('std.sys.Stdio.write_out(if answer { "True\\n" } else { "False\\n" })?')
    else:
        lines.append('std.sys.Stdio.write_out("$answer\\n")?')
    body = "\n        ".join(lines)
    inputs = ", ".join(params) if text else f"{arity} signed decimal integers"
    output = "True or False" if result == "bool" else "one decimal integer"
    helper = _TEXT if text else ""
    return f'''{helper}// Input lines: {inputs}. Output: {output}.
pub fn main() fails {{ {errors} }} {{
    provide {{ std.sys.Host }} {{
        {body}
    }}
}}'''
