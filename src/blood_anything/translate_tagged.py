"""Rust Option/Result expressions and their scalar C boundary.

Within Blood, use normal variants and matches. Only exported functions have
a second, ABI-friendly entry point, with a disjoint range for missing values.
"""
from __future__ import annotations

import ast
import json

from .core import Problem, require
from .translation import Value

OPTION = "Option<i32>"
RESULT = "Result<i32, str>"
TAGGED = {OPTION: "option_i32", RESULT: "result_i32"}
TESTS = {"is_ok": RESULT, "is_err": RESULT, "is_some": OPTION, "is_none": OPTION}


def tagged_return(cursor):
    """Read exactly the public result types supported by the two adapters."""
    which = cursor.take()
    cursor.take("<")
    cursor.take("i32")
    if which == "Result":
        for token in (",", "&", "'static", "str"):
            cursor.take(token)
    cursor.accept(",")
    cursor.take(">")
    return RESULT if which == "Result" else OPTION


def error_message(token):
    # Accept the common single-line string literal subset shared with JSON.
    # Reject escapes with Rust-specific rules rather than guessing their value.
    require(token.startswith('"') and all(c not in token for c in ("\n", "\r")), "expected a literal error string")
    try:
        value = json.loads(token)
        size = len(value.encode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise Problem("unsupported Rust error literal") from exc
    require(size <= 4096 and not any(ord(c) < 32 and c not in "\n\r\t" for c in value),
            "error text must fit 4096 UTF-8 bytes without control characters")
    return ast.Constant(value)


def _quote(node):
    require(isinstance(node, ast.Constant) and isinstance(node.value, str), "expected literal error")
    return json.dumps(node.value, ensure_ascii=False).replace("$", "$$")


def rust_call(e, name, args):
    """Render type-checked variants. Evaluate each fallible input once."""
    if name == "None":
        return Value("Option.None", OPTION)
    if name in ("Some", "Ok"):
        kind, prefix = (OPTION, "Option") if name == "Some" else (RESULT, "Result")
        return Value(f"{prefix}.{name}({e.expr(args[0], 'i32').code})", kind)
    if name == "Err":
        return Value(f"Result.Err({_quote(args[0])})", RESULT)
    if name == "ok_or":
        value = e.expr(args[0], OPTION)
        return Value(f"{value.code}.ok_or({_quote(args[1])})", RESULT)
    if name in TESTS:
        value = e.expr(args[0], TESTS[name])
        return Value(f"{value.code}.{name}()", "bool")
    value = e.expr(args[0])
    require(value.kind in TAGGED, f"expected Option or Result for {name}")
    if name == "unwrap_or":
        default = e.expr(args[1], "i32")
        return Value(f"{value.code}.unwrap_or({default.code})", "i32")
    require(name == "try" and value.kind == e.fn.result, "propagate errors only between like Rust results")
    arm = e.fresh("value")
    if value.kind == OPTION:
        branches = f".Some({arm}) => {arm}, .None => {{ return .None }}"
    else:
        err = e.fresh("reason")
        branches = f".Ok({arm}) => {arm}, .Err({err}) => {{ return .Err({err}) }}"
    return Value(f"(match {value.code} {{ {branches} }})", "i32")


def wrapper(fn, implementation, symbol, types):
    """i32 values fit in i64, so 2^31 + length can encode an error or None."""
    inputs = [f"arg{i}: {types[t]}" for i, (_, t) in enumerate(fn.params)]
    call = f"{implementation}({', '.join(f'arg{i}' for i in range(len(inputs)))})"
    if fn.result == OPTION:
        arms = """.Some(value) => value.to_i64(),
        .None => 2147483648i64,"""
    else:
        inputs.append("mut error: [u8]")
        arms = """.Ok(value) => value.to_i64(),
        .Err(message) => {
            assert(message.len <= error.len())
            for i in 0..message.len { error[i] = message.byte(i) }
            2147483648i64 + message.len.to_i64()
        },"""
    return f"""// ABI: signed i32 payload, or 2^31 plus the error length (zero for None).
@export("{symbol}")
pub fn {symbol}({', '.join(inputs)}) -> i64 {{
    match {call} {{
        {arms}
    }}
}}"""
