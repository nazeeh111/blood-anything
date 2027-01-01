"""Insert test-only observation into a copy of a translated Rust source."""
from __future__ import annotations

from .core import require
from .translate_rust import _items, parse
from .translate_tagged import TAGGED
from .translate_tokens import Cursor, lex


def _probe(fn, header, spec, marker):
    narrow = getattr(fn, "rust_narrow", {})
    kinds = [narrow.get(name, kind) for name, kind in fn.params]
    require(spec["params"] == kinds and spec["result"] == TAGGED.get(fn.result, fn.result),
            f"Rust signature changed for {fn.name}")
    # A macro may bind a type name that the source scanner cannot resolve.
    # Make rustc check the actual argument types, including usize vs u64.
    declared = [b.text for a, b in zip(header, header[1:]) if a.text == ":"]
    types, args = [], []
    for (name, _), kind, raw in zip(fn.params, kinds, declared, strict=True):
        require(kind in {"i32", "i64", "u8", "u32", "u64", "bool", "bytes", "utf8"},
                f"unsupported Rust test input {kind} in {fn.name}")
        scalar = raw if raw in {"usize", "isize"} else kind
        types.append({"utf8": "&::std::primitive::str", "bytes": "&[::std::primitive::u8]"}.get(
            kind, f"::std::primitive::{scalar}"))
        # Debug renders these primitives as JSON. Pass UTF-8 as bytes so
        # quotes, control characters and non-ASCII text have no escape rules.
        args.append(f"::std::primitive::str::as_bytes({name})" if kind == "utf8" else name)
    fmt = ",".join(["{:?}"] * len(args))
    operands = "".join(f", {arg}" for arg in args)
    # A direct locked write avoids libtest's per-test output capture. An I/O
    # failure must fail the process, even inside a #[should_panic] test.
    return (' { use ::std::io::Write as _; '
            f'let _: fn({", ".join(types)}) -> _ = self::{fn.name}; '
            '::std::writeln!(::std::io::stderr().lock(), '
            f'"{marker}{fn.name} [{fmt}]"{operands}).unwrap_or_else(|_| ::std::process::exit(74)); }}; ')


def instrument(source: str, exports: dict, marker: str) -> str:
    """Record the bound arguments once per invocation, before the original body."""
    require(marker.isascii() and marker.isalnum(), "expected an alphanumeric Rust trace marker")
    require(exports, "no Rust exports to observe")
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
        parts.extend((source[last:pos], _probe(fn, item.header, spec, marker)))
        seen.add(fn.name)
        last = pos
    require(seen == exports.keys(), "missing Rust test function in source")
    return "".join([*parts, source[last:]])
