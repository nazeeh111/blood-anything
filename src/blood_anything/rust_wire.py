"""Generate matching Rust and Blood commands for a lowered Rust model.

One line per call: zero-based dispatch ID, then decimal words separated by
spaces. Records are flattened in declaration order, enums use their Rust
discriminants, slices start with a length, and floats use their IEEE bits.
Each output line names the operation, return type or variant, and any
mutated receiver. Both commands decode the input before invoking user code.
"""
from __future__ import annotations

import random
import struct
from textwrap import indent

from .core import Problem, require
from .rust_model import Model, blood_field

_INTS = {f"{sign}{width}" for sign in "iu" for width in (8, 16, 32, 64)}
_FLOATS = {"f32": ">f", "f64": ">d"}


def _methods(model):
    methods = [f for f in model.functions if f.code and not f.reason]
    require(methods, "no lowered Rust functions to exercise")
    require(len({f.name for f in methods}) == len(methods), "duplicate Rust operation")
    return methods


def _element(kind):
    if kind == "bytes":
        return "u8"
    if kind.startswith("&[") and kind.endswith("]"):
        return kind[2:-1]
    return None


def _words(model, kind, value):
    if kind in model.records:
        fields = model.records[kind]
        if model.is_tuple(kind) and isinstance(value, (list, tuple)):
            value = model.positions(kind, value)
        require(isinstance(value, dict) and value.keys() == fields.keys(),
                f"{kind} requires exactly these fields: {', '.join(fields)}")
        for name, field in fields.items():
            yield from _words(model, field, value[name])
    elif kind in model.enums:
        variants = model.enums[kind]
        if isinstance(value, str):
            value = variants.get(value)
        require(type(value) is int and value in variants.values(), f"invalid {kind} variant")
        yield str(value)
    elif element := _element(kind):
        require(isinstance(value, (list, tuple, bytes)), f"expected a slice of {element}")
        yield str(len(value))
        for item in value:
            yield from _words(model, element, item)
    elif kind == "bool":
        require(type(value) is bool, "expected bool")
        yield str(int(value))
    elif kind in _FLOATS:
        require(type(value) in (int, float), f"expected {kind}")
        try:
            bits = struct.pack(_FLOATS[kind], value)
        except (OverflowError, struct.error) as exc:
            raise Problem(f"value outside {kind} range") from exc
        yield str(int.from_bytes(bits, "big"))
    else:
        require(kind in _INTS, f"unsupported Rust input {kind}")
        width = int(kind[1:])
        low = -(1 << (width - 1)) if kind.startswith("i") else 0
        require(type(value) is int and low <= value < low + (1 << width),
                f"expected an integer in the {kind} range")
        yield str(value)


def _line(model, index, fn, args):
    require(isinstance(args, (tuple, list)) and len(args) == len(fn.params),
            f"{fn.name} expects {len(fn.params)} arguments")
    words = [str(index)]
    for (_, kind), value in zip(fn.params, args):
        words.extend(_words(model, kind, value))
    return " ".join(words) + "\n"


def encode(model: Model, name: str, args) -> str:
    """Pass the receiver first, named records as dicts, tuple structs as arrays and enums by name or value."""
    for index, fn in enumerate(_methods(model)):
        if fn.name == name:
            return _line(model, index, fn, args)
    raise Problem(f"unknown or unsupported Rust operation {name!r}")


def _sample(model, kind, row, lane, rng):
    if kind in model.records:
        return {key: _sample(model, t, row, lane + i, rng)
                for i, (key, t) in enumerate(model.records[kind].items())}
    if kind in model.enums:
        variants = list(model.enums[kind])
        return variants[row] if row < len(variants) else rng.choice(variants)
    if element := _element(kind):
        length = (0, 1, 3, 2, 8)[row] if row < 5 else rng.randrange(16)
        return [_sample(model, element, row + j, lane + j, rng) for j in range(length)]
    if kind == "bool":
        return bool(row) if row < 2 else bool(rng.getrandbits(1))
    if row == 0:
        return 0
    if kind in _FLOATS:
        edges = (0.0, -0.0, 1.0, -0.5, 2.25, -3.75)
        return edges[(row + lane) % len(edges)] if row < len(edges) else rng.randint(-128, 128) / 8
    if kind == "u8":
        edges = (0, 1, 255, 127, 128, 32, 65, 97, 48, 10)
        return edges[(row + lane) % len(edges)] if row < len(edges) else rng.randrange(256)
    # An integer can control a loop or collection size. Keep automatic calls
    # bounded. Explicit calls via encode() accept the entire source domain.
    edges = (0, 1, -1, 2, -3, 7, 16)
    n = edges[(row + lane) % len(edges)] if row < len(edges) else rng.randint(-31, 31)
    return abs(n) if kind.startswith("u") else n


def probes(model: Model, count: int = 12, seed: int = 0) -> dict[str, list[str]]:
    """Generate up to count distinct calls per operation in dispatch order."""
    require(type(count) is int and count > 0, "expected a positive Rust probe count")
    result = {}
    for index, fn in enumerate(_methods(model)):
        rng = random.Random(f"{seed}:{fn.name}")
        calls = {}
        for row in range(count if fn.params else 1):
            args, lane = [], 0
            for _, kind in fn.params:
                args.append(_sample(model, kind, row, lane, rng))
                lane += len(model.records[kind]) if kind in model.records else 1
            calls[_line(model, index, fn, args)] = None
        result[fn.name] = list(calls)
    return result


def _block(lines):
    return "{\n" + indent("\n".join(lines), "    ") + "\n}"


_BAD = "fail std.Malformed { at: cursor }"


def _read(model, kind, rust):
    """Emit a single value expression, consuming exactly its own input words."""
    if kind in model.records:
        if rust and model.is_tuple(kind):
            return f"{kind}(" + ", ".join(_read(model, t, rust) for t in model.records[kind].values()) + ")"
        fields = [f"{blood_field(f)}: {_read(model, t, rust)}," for f, t in model.records[kind].items()]
        return f"{kind} " + _block(fields)
    if kind in model.enums or kind == "bool":
        variants = ({"false": 0, "true": 1} if kind == "bool" else model.enums[kind])
        prefix = "" if kind == "bool" else kind + ("::" if rust else ".")
        arms = [f"{number} => {prefix}{label}," for label, number in variants.items()]
        arms.append("_ => return None," if rust else f"_ => {{ {_BAD} }},")
        return f"match {_read(model, 'i64', rust)} " + _block(arms)
    if kind in _FLOATS:
        bits = _read(model, "u" + kind[1:], rust)
        target = f"{kind}::from_bits" if rust else f"std.{kind}.from_bits"
        return f"{target}({bits})"
    require(kind in _INTS, f"unsupported Rust input {kind}")
    if rust:
        return f"tokens.next()?.parse::<{kind}>().ok()?"
    return f"std.num.parse_{kind}(ba_token(tokens, mut cursor)?)?"


def _arguments(model, fn, rust):
    lines, args = [], []
    end = ";" if rust else ""
    for i, (_, kind) in enumerate(fn.params):
        name = f"arg{i}"
        if element := _element(kind):
            size = f"size{i}"
            lines.append(f"let {size} = {_read(model, 'u64', rust)}{end}")
            if rust:
                lines += [f"if {size} > line.len() as u64 {{ return None; }}",
                          f"let mut {name} = ::std::vec::Vec::<{element}>::new();",
                          f"for _ in 0..{size} {{ {name}.push({_read(model, element, rust)}); }}"]
            else:
                lines += [f"if {size} > tokens.len() {{ {_BAD} }}",
                          f"let {name} = Vec.with_capacity<{element}>({size})",
                          f"while {name}.len() < {size} {{ {name}.push({_read(model, element, rust)}) }}"]
            args.append(f"&{name}" if rust else f"{name}.view_of()")
        else:
            mutable = i == 0 and fn.receiver == "&mut self"
            decl = "mut " if mutable and rust else ""
            lines.append(f"let {decl}{name} = {_read(model, kind, rust)}{end}")
            # The scalar translator represents checked byte parameters as u32.
            if rust and kind in {"u64", "i64"} and getattr(fn, "scalar", False):
                # usize/isize use the 64-bit carrier in standalone Rust modules.
                name += " as _"
            if not rust and kind == "u8":
                name += ".to_u32()"
            args.append(("mut " if mutable and not rust else "") + name)
    lines.append("if tokens.next().is_some() { return None; }" if rust
                 else f"if cursor != tokens.len() {{ {_BAD} }}")
    return lines, args


def _push(text, rust):
    return f'out.push_str("{text}");' if rust else f'out.push("{text}")'


def _observe(model, kind, value, rust):
    """Serialize return values and post-call receivers with their type tags."""
    if kind in model.records:
        lines = [_push(" " + kind, rust)]
        for field, t in model.records[kind].items():
            lines.append(_push(f" {field}=", rust))
            key = field if rust else blood_field(field)
            lines.extend(_observe(model, t, f"{value}.{key}", rust))
        return lines
    if kind in model.enums:
        prefix = kind + "::" if rust else "."
        arms = [f"{prefix}{v} => {{ {_push(' ' + kind + '.' + v, rust)} }},"
                for v in model.enums[kind]]
        return [f"match {value} " + _block(arms)]
    if kind.startswith(("Option<", "Result<")) and kind.endswith(">"):
        parts = kind.split("<", 1)[1][:-1].split(",")
        if kind.startswith("Option<") and len(parts) == 1:
            variants = [("Some", parts[0]), ("None", None)]
        elif kind.startswith("Result<") and len(parts) == 2:
            variants = [("Ok", parts[0]), ("Err", parts[1])]
        else:
            raise Problem(f"unsupported Rust result {kind}")
        arms = []
        for label, payload in variants:
            pattern = ("" if rust else ".") + label
            body = [_push(" " + label, rust)]
            if payload:
                pattern += "(item)"
                body += _observe(model, payload.strip(), "item", rust)
            arms.append(f"{pattern} => {_block(body)},")
        return [f"match {value} " + _block(arms)]
    if kind == "()":
        return [_push(" ()", rust)]
    require(kind in _INTS or kind in _FLOATS or kind == "bool", f"unsupported Rust result {kind}")
    lines = [_push(f" {kind} ", rust)]
    if kind == "bool":
        lines.append(f'if {value} {{ {_push("1", rust)} }} else {{ {_push("0", rust)} }}')
    else:
        number = value + (".to_bits()" if kind in _FLOATS else "")
        if rust:
            lines.append(f"out.push_str(&{number}.to_string());")
        else:
            width = "i64" if kind.startswith("i") else "u64"
            if kind != width and kind != "f64":
                number += f".to_{width}()"
            lines.append(f"std.text.push_{width}(mut out, {number})")
    return lines


def _arm(model, index, fn, rust):
    lines, args = _arguments(model, fn, rust)
    target = "port_" + fn.name
    if rust:
        owner = fn.owner or (fn.params[0][1] if fn.receiver else "")
        method = fn.name.removeprefix(owner + "__") if owner else fn.name
        if fn.receiver:
            target = args.pop(0) + "." + method
        else:
            target = "crate::" + (f"{owner}::{method}" if owner else getattr(fn, "origin", "") or fn.name)
    call = f"{target}({', '.join(args)})"
    lines.append(("" if fn.result == "()" else "let result = ") + call + (";" if rust else ""))
    lines.append(_push(fn.name, rust))
    lines.extend(_observe(model, fn.result, "result", rust))
    if fn.receiver == "&mut self":
        lines.append(_push(" self", rust))
        lines.extend(_observe(model, fn.params[0][1], "arg0", rust))
    return f"{index} => {_block(lines)},"


def _dispatch(model, rust):
    arms = [_arm(model, i, fn, rust) for i, fn in enumerate(_methods(model))]
    arms.append("_ => return None," if rust else f"_ => {{ {_BAD} }},")
    return f"match {_read(model, 'u64', rust)} " + _block(arms)


def rust_program(model: Model, source: str) -> str:
    """Append a stdio harness in the same Rust crate, preserving the source."""
    dispatch = indent(_dispatch(model, True), "    ")
    return source + f"""

fn ba_observe(line: &str) -> ::std::option::Option<::std::string::String> {{
    let mut tokens = line.split(' ');
    let mut out = ::std::string::String::new();
{dispatch}
    Some(out)
}}

fn main() {{
    for line in ::std::io::stdin().lines() {{
        let ::std::option::Option::Some(out) = line.ok().and_then(|s| ba_observe(&s))
            else {{ ::std::process::exit(2) }};
        ::std::println!("{{}}", out);
    }}
}}
"""


def blood_program(model: Model) -> str:
    """Emit editable definitions followed by a native/WASI stdio harness."""
    methods = _methods(model)
    definitions = "\n\n".join([model.declarations, *(f.code for f in methods)]).strip()
    return definitions + "\n\n" + blood_dispatch(model)


def blood_dispatch(model: Model) -> str:
    """Keep the wire adapter separate from editable method definitions."""
    dispatch = indent(_dispatch(model, False), "    ")
    return f"""// One call per line. Decimal operation ID, followed by space-separated words.
// Records use declaration order. Slices start with a length. Floats use IEEE bits.
priv fn ba_token(tokens: [str], mut cursor: u64) -> str fails {{ std.Malformed }} {{
    if cursor >= tokens.len() {{ {_BAD} }}
    let token = tokens[cursor].clone()
    cursor += 1
    token
}}

priv fn ba_observe(line: str) -> str fails {{ std.Malformed, std.Overflow }} {{
    let tokens = line.split(" ")
    let cursor = 0u64
    let out = ""
{dispatch}
    out
}}

pub fn main() fails {{ std.sys.IoError, std.Malformed, std.Overflow }} {{
    provide {{ std.sys.Host }} {{
        let data = std.sys.Stdio.read_all_bytes(std.u64.MAX)?.to_str()?
        for line in data.lines() {{
            let answer = ba_observe(line)?
            std.sys.Stdio.write_out("$answer\\n")?
        }}
    }}
}}
"""
