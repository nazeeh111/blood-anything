"""Recognize an integer command without executing the source."""
from __future__ import annotations

import ast
import re

from .core import Problem, require
from .translate_emit import emit
from .translate_py import parse


_EXPECTED = "expected print(function(...)) with one int(input()) per argument"
_RESERVED = {"__name__", "input", "int", "print"}


def _input(node):
    match node:
        case ast.Call(ast.Name("int"), [ast.Call(ast.Name("input"), [], [])], []):
            return True
        case _:
            return False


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
    inputs = []
    for stmt in body[:-1]:
        match stmt:
            case ast.Assign([ast.Name(name)], value) | ast.AnnAssign(ast.Name(name), ast.Name("int"), value):
                require(name not in names and name not in _RESERVED and name not in inputs,
                        f"input shadows {name!r}")
                require(_input(value), _EXPECTED)
                inputs.append(name)
            case _:
                raise Problem(_EXPECTED)
    if inputs:
        require(all(isinstance(arg, ast.Name) for arg in args)
                and [arg.id for arg in args] == inputs, "pass every input in read order")
    else:
        require(all(map(_input, args)), _EXPECTED)
    return target, len(args)


def parse_app(source: str) -> str:
    """Return the source function called by a supported Python command."""
    source = source.removeprefix("\ufeff")
    functions = parse(source, "<app>")
    module = ast.parse(source)
    body = module.body[1:] if ast.get_docstring(module) is not None else module.body
    match body:
        case [ast.ImportFrom("__future__", [ast.alias("annotations", None)], 0), *rest]:
            body = rest
    symbols = {fn.name: fn for fn in functions}
    names = {name: "port_" + name for name in symbols}
    for fn in functions:
        require(fn.name not in _RESERVED, f"line {fn.line}: shadowed {fn.name!r}")
        require(not fn.reason, f"{fn.name}: {fn.reason}")
        emit(fn, symbols, names, "python")
    require(all(isinstance(stmt, ast.FunctionDef) for stmt in body[:len(functions)]),
            "define pure functions before the command, without other module statements")
    target, arity = _command(body[len(functions):], names)
    require(target in symbols, f"define {target!r} in this file")
    fn = symbols[target]
    require([t for _, t in fn.params] == ["i32"] * arity and fn.result == "i32",
            f"{target} must take {arity} i32 arguments and return i32")
    return target


def main_function(target_name: str, arity: int = 1) -> str:
    """Emit an explicit line reader only if the original consumes stdin."""
    require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target_name), "invalid Blood function name")
    require(0 <= arity <= 256, "command entry has too many parameters")
    errors = "std.sys.IoError"
    lines = []
    if arity:
        errors += ", std.io.TooLong, std.Malformed, std.Overflow"
        lines.append("let reader = std.io.StdinLineReader.new(std.io.Options.default())")
    arguments = []
    for i in range(arity):
        suffix = str(i) if arity > 1 else ""
        lines.append(f'let line{suffix} = reader.next_line()? ?? ""')
        lines.append(f"let value{suffix} = std.num.parse_i32(line{suffix}.trim())?")
        arguments.append(f"value{suffix}")
    lines.append(f'let answer = {target_name}({", ".join(arguments)})')
    lines.append('std.sys.Stdio.write_out("$answer\\n")?')
    body = "\n        ".join(lines)
    return f'''// Input lines: {arity} signed decimal integers. Output: one decimal integer.
pub fn main() fails {{ {errors} }} {{
    provide {{ std.sys.Host }} {{
        {body}
    }}
}}'''
