"""Insert test-only observation into a copy of a translated Rust source."""
from __future__ import annotations

from .core import require
from .translate_rust import _items, parse
from .translate_tagged import TAGGED
from .translate_tokens import Cursor, lex


def _probe(fn, header, spec, marker, mode):
    narrow = getattr(fn, "rust_narrow", {})
    kinds = [narrow.get(name, kind) for name, kind in fn.params]
    require(spec["params"] == kinds and spec["result"] == TAGGED.get(fn.result, fn.result),
            f"Rust signature changed for {fn.name}")
    # A macro may bind a type name that the source scanner cannot resolve.
    # Make rustc check the actual argument types, including usize vs u64.
    declared = [b.text for a, b in zip(header, header[1:]) if a.text == ":"]
    types, args, invoke = [], [], []
    for (name, _), kind, raw in zip(fn.params, kinds, declared, strict=True):
        require(kind in {"i32", "i64", "u8", "u32", "u64", "bool", "bytes", "utf8"},
                f"unsupported Rust test input {kind} in {fn.name}")
        scalar = raw if raw in {"usize", "isize"} else kind
        types.append({"utf8": "&::std::primitive::str", "bytes": "&[::std::primitive::u8]"}.get(
            kind, f"::std::primitive::{scalar}"))
        # Debug renders these primitives as JSON. Pass UTF-8 as bytes so
        # quotes, control characters and non-ASCII text have no escape rules.
        args.append(f"::std::primitive::str::as_bytes({name})" if kind == "utf8" else name)
        invoke.append(f"({args[-1]} as ::std::primitive::{kind})" if raw in {"usize", "isize"} else
                      f"::std::primitive::u32::from({name})" if kind == "u8" else args[-1])
    fmt = ",".join(["{:?}"] * len(args))
    operands = "".join(f", {arg}" for arg in args)
    # A direct locked write avoids libtest's per-test output capture. An I/O
    # failure must fail the process, even inside a #[should_panic] test.
    def write(line, values=""):
        return ('{ use ::std::io::Write as _; ::std::writeln!(::std::io::stderr().lock(), '
                f'"{line}"{values}).unwrap_or_else(|_| ::std::process::exit(74)); }}')

    check = f'let _: fn({", ".join(types)}) -> _ = self::{fn.name}; '
    line = f"{marker}{fn.name} [{fmt}]"
    if mode == "capture":
        return f" {write(line, operands)}; {check}"
    ident = f"__ba_{marker.lower()}"
    if mode == "nested":
        # A guard also marks exits through return, ? and unwinding. Keep the
        # original function body and the tests themselves byte-for-byte.
        close = write(marker + "-" + fn.name)
        guard = f"{marker}Guard"
        require(all(name != guard for name, _ in fn.params), "ambiguous Rust trace guard name")
        return (f" {check}let {ident} = {{ struct {guard}; impl ::std::ops::Drop for {guard} {{"
                f" fn drop(&mut self) {{ {close}; }} }} {write(line, operands)}; {guard} }}; ")
    result = header[-1].text
    require(result in {"i32", "u32", "i64", "u64", "isize", "usize", "u8", "u16", "i8", "i16", "bool"},
            f"unsupported Rust bridge result in {fn.name}")
    value = f"{ident}_result"
    symbol = spec["symbol"]
    require(symbol.isascii() and symbol.isidentifier(), "invalid Rust bridge symbol")
    # A trap or narrowing error must not count as an expected Rust panic.
    call = f'crate::{ident}::call_{symbol}({", ".join(invoke)}).unwrap_or_else(|_| ::std::process::exit(75))'
    log = write(line + " {:?}", operands + ", " + value)
    return (f" {check}let {value} = ::std::primitive::{result}::try_from({call})"
            f".unwrap_or_else(|_| ::std::process::exit(76)); {log}; {value} ")


def instrument(source: str, exports: dict, marker: str, *, mode="capture") -> str:
    """Record the bound arguments once per invocation, before the original body."""
    require(marker.isascii() and marker.isalnum(), "expected an alphanumeric Rust trace marker")
    require(exports, "no Rust exports to observe")
    require(mode in {"capture", "nested", "native"} and f"__ba_{marker.lower()}" not in source,
            "ambiguous Rust probe identifier")
    offsets = []
    tokens = lex(source, "rust", offsets=offsets)
    items = _items(Cursor(tokens, "rust"))
    functions = parse(source, "tests.rs", items=items)
    # Equal tokens can occur on the same line. Match the exact object the
    # declaration reader retained, including across comments and attributes.
    starts = {id(token): i for i, token in enumerate(tokens) if token.text == "fn"}
    declarations = (item for item in items if item.header[0].text == "fn")
    seen, parts, last = set(), [], 0
    for item, fn in zip(declarations, functions, strict=True):
        if fn.name not in exports:
            continue
        spec = exports[fn.name]
        require(not item.module and fn.name.isascii() and spec["origin"] == fn.name,
                f"Rust tests require a top-level function: {fn.name}")
        require(fn.name not in seen, f"ambiguous Rust test function {fn.name}")
        require(not fn.reason, f"cannot observe {fn.name}: {fn.reason}")
        start = starts[id(item.header[0])]
        require(not start or tokens[start - 1].text != "const", f"cannot observe const fn {fn.name}")
        brace = start + len(item.header)
        require(brace < len(tokens) and tokens[brace].text == "{", f"missing Rust body for {fn.name}")
        pos = offsets[brace] + 1
        parts.extend((source[last:pos], _probe(fn, item.header, spec, marker, mode)))
        seen.add(fn.name)
        last = pos
        if mode == "native":
            end = brace + 1 + len(item.body)
            require(tokens[end].text == "}", "missing Rust body end")
            last = offsets[end]
            parts.append("\n" * source[pos:last].count("\n"))
    require(seen == exports.keys(), "missing Rust test function in source")
    parts.append(source[last:])
    if mode == "native":
        parts.append(f'\n#[path = "bridge.rs"] mod __ba_{marker.lower()};\n')
    return "".join(parts)
