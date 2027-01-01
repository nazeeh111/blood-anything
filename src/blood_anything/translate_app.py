"""Recognize Python stdin and positional commands without executing the source."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys

from .core import Problem, require
from .translate_emit import emit
from .translate_py import parse


_EXPECTED = "expected print(function(...)) with one input() or int(input()) per argument"
_POSITIONAL = "expected print(function(...)) with ordered argv slots starting at 1"
_RESERVED = {"__name__", "__annotations__", "input", "int", "str", "print"}


def _input(node, binding, index):
    kind = "str"
    match node:
        case ast.Call(ast.Name("int"), [value], []):
            kind, node = "i32", value
    match node:
        case ast.Call(ast.Name("input"), [], []) if not binding:
            return kind
        case ast.Subscript(ast.Attribute(ast.Name("sys"), "argv"), ast.Constant(slot)) if binding == "sys":
            pass
        case ast.Subscript(ast.Name("argv"), ast.Constant(slot)) if binding == "argv":
            pass
        case _:
            raise Problem(_POSITIONAL if binding else _EXPECTED)
    require(type(slot) is int and slot == index, f"expected argv[{index}] in positional order")
    return kind


def _command(body, names, binding):
    expected = _POSITIONAL if binding else _EXPECTED
    match body:
        case [ast.If(ast.Compare(ast.Name("__name__"), [ast.Eq()], [ast.Constant("__main__")]), run, [])]:
            body = run
    require(body, expected)
    match body[-1]:
        case ast.Expr(ast.Call(ast.Name("print"), [ast.Call(ast.Name(target), args, [])], [])):
            pass
        case _:
            raise Problem(expected)
    if binding:
        require(1 <= len(args) <= 256, "expected 1..256 required positional arguments")
    inputs = {}
    for stmt in body[:-1]:
        match stmt:
            case ast.Assign([ast.Name(name)], value) | ast.AnnAssign(ast.Name(name), ast.Name(), value):
                require(name != binding and name not in names and name not in _RESERVED and name not in inputs,
                        f"input shadows {name!r}")
                kind = _input(value, binding, len(inputs) + 1)
                if isinstance(stmt, ast.AnnAssign):
                    require(stmt.annotation.id == ("str" if kind == "str" else "int"),
                            f"input for {name} conflicts with its annotation")
                inputs[name] = kind
            case _:
                raise Problem(expected)
    assigned = args[:len(inputs)]
    require(all(isinstance(arg, ast.Name) for arg in assigned)
            and [arg.id for arg in assigned] == list(inputs), "pass every input in read order")
    params = list(inputs.values())
    for arg in args[len(inputs):]:
        params.append(_input(arg, binding, len(params) + 1))
    return target, params


def parse_app(source: str) -> tuple[str, list[str]]:
    """Keep the stdin-only interface for line-oriented callers."""
    target, params, positional = parse_command(source)
    require(not positional, "expected a Python stdin command")
    return target, params


def parse_command(source: str) -> tuple[str, list[str], bool]:
    """Inline callers have no filesystem from which to resolve a sibling."""
    target, params, positional, _ = parse_program(source)
    return target, params, positional


def sibling(script: Path, module: str, interpreter="python3") -> Path:
    """Recheck local resolution without importing either source file."""
    from .hot_patch import _import_safe, python_import_absences

    require(isinstance(module, str) and module.isidentifier() and not module.startswith("__")
            and module not in sys.stdlib_module_names, "expected one named local Python module")
    require(not script.is_symlink() and script.suffix == ".py" and not script.name.startswith("."),
            "expected a local Python script")
    script = script.resolve()
    source = script.with_name(module + ".py")
    require(source != script and source.is_file() and not source.is_symlink(),
            f"expected a distinct, regular sibling {source.name}")
    tracked = set()
    python_import_absences(script.parent, [interpreter, str(script)], tracked=tracked)
    require({p for p in tracked if p.suffix == ".py"} == {script, source},
            "the command must import one sibling without further local imports")
    _import_safe(source, set())
    return source


def parse_program(source: str, script: Path | None = None) -> tuple[str, list[str], bool, Path | None]:
    """Resolve a call to an in-file definition or a named sibling export."""
    try:
        module = ast.parse(source.removeprefix("\ufeff"))
    except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
        raise Problem(f"invalid Python command: {exc}") from exc
    body = module.body[1:] if ast.get_docstring(module) is not None else module.body
    match body:
        case [ast.ImportFrom("__future__", [ast.alias("annotations", None)], 0), *rest]:
            body = rest
    binding = imported = None
    while body and isinstance(body[0], (ast.Import, ast.ImportFrom)):
        node, *body = body
        match node:
            case ast.Import([ast.alias("sys", None)]) if not binding:
                binding = "sys"
            case ast.ImportFrom("sys", [ast.alias("argv", None)], 0) if not binding:
                binding = "argv"
            case ast.ImportFrom(name, [ast.alias(member, alias)], 0) if imported is None and script:
                require(name and member.isidentifier(), "expected a named sibling function")
                imported = name, member, alias or member
            case _:
                raise Problem("expected sys arguments or one explicit sibling import")
    if imported is not None:
        name, member, alias = imported
        require(alias not in {"sys", "argv"} and alias not in _RESERVED and not alias.startswith("__"),
                "ambiguous imported command name")
        target, params = _command(body, [alias], binding)
        require(target == alias, "print the selected sibling function directly")
        return member, params, binding is not None, sibling(script, name)
    definitions = [stmt.name for stmt in body if isinstance(stmt, ast.FunctionDef)]
    require(all(isinstance(stmt, ast.FunctionDef) for stmt in body[:len(definitions)]),
            "define pure functions before the command, without other module statements")
    target, params = _command(body[len(definitions):], definitions, binding)
    require(target in definitions, f"define {target!r} in this file")
    functions = parse(source, "<app>", hints={target: params})
    symbols = {fn.name: fn for fn in functions}
    names = {name: "port_" + name for name in symbols}
    for fn in functions:
        require(fn.name != binding and fn.name not in _RESERVED, f"line {fn.line}: shadowed {fn.name!r}")
        require(not fn.reason, f"{fn.name}: {fn.reason}")
        emit(fn, symbols, names, "python")
    fn = symbols[target]
    require([t for _, t in fn.params] == params and fn.result in ("i32", "bool"),
            f"{target} must match the command inputs and return int or bool")
    return target, params, binding is not None, None


def check_args(params, rows):
    """Only accept required slots with a lossless Python and Blood interpretation."""
    from .process import payload

    require(isinstance(params, list) and 1 <= len(params) <= 256
            and all(t in ("str", "i32") for t in params), "invalid Python argv signature")
    require(isinstance(rows, list) and rows, "expected JSONL argument arrays")
    for index, row in enumerate(rows, 1):
        try:
            payload(row, "argv")
        except Problem as exc:
            raise Problem(f"row {index}: {exc}") from exc
        require(len(row) >= len(params), f"row {index} requires at least {len(params)} positional arguments")
        for slot, (kind, value) in enumerate(zip(params, row), 1):
            if kind == "i32":
                require(re.fullmatch(r"[+-]?[0-9]{1,10}", value) and -2**31 <= int(value) < 2**31,
                        f"row {index} argv[{slot}] expects a signed decimal i32")


def sample_args(params, count, seed, low, high):
    """Generate required argv slots using the ordinary scalar and Unicode probes."""
    from .translate_cases import cases

    batch, = cases({"main": {"params": params}}, count, seed, low, high)
    # Python can receive empty strings and newlines, but an OS argument cannot carry NUL.
    rows = [[str(value).replace("\0", "␀") for value in row] for row in batch["inputs"]]
    check_args(params, rows)
    return rows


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

"""

CODEPOINTS = r"""// The function indexes Unicode code points, including combining characters.
priv fn ba_codepoints(text: str) -> Vec<u8> {
    let bytes = Vec.with_capacity<u8>(text.len() * 4u64)
    for point in text.chars() { bytes.push_u32_le(point) }
    bytes
}

"""

_TEXT += CODEPOINTS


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
