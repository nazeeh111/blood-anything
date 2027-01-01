"""Type-check the common AST and render Blood without running source code."""
from __future__ import annotations

import ast
import math
import re
from textwrap import indent
from typing import NamedTuple

from .core import Problem, require
from .translation import Function, Value
from .translate_vectors import vector_statement
from .translate_text import TEXT_RESULTS, text_operation
from .translate_tagged import TAGGED, rust_call

INT = {"i32", "u32", "i64", "u64"}
NUMBER = INT | {"f64"}
SCALAR = NUMBER | {"bool"}
SLICES = {"bytes", "str", "utf8", "utf16"}
TYPES = {**{t: t for t in SCALAR}, **dict.fromkeys(SLICES, "[u8]")}
C = {"c", "cpp"}
DYNAMIC = {"python", "javascript", "typescript"}
BINARY = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.FloorDiv: "/",
          ast.Mod: "%", ast.LShift: "<<", ast.RShift: ">>", ast.BitOr: "|",
          ast.BitAnd: "&", ast.BitXor: "^"}
COMPARE = {ast.Lt: "<", ast.LtE: "<=", ast.Eq: "==", ast.NotEq: "!=",
           ast.Gt: ">", ast.GtE: ">="}
WRAPPING = {ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul"}


def block(lines):
    return "{\n" + indent("\n".join(lines), "    ") + "\n}" if lines else "{}"


def integer(value, kind):
    width = int(kind[1:])
    low = -(1 << (width - 1)) if kind.startswith("i") else 0
    require(low <= value < low + (1 << width), f"integer literal outside {kind} range")
    if value == low < 0:
        return f"std.{kind}.MIN"
    return f"{value}{kind}"


def literal_int(node):
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        n = literal_int(node.operand)
        if n is not None:
            return -n if isinstance(node.op, ast.USub) else n
    return None


class BodyInfo(NamedTuple):
    calls: set[str]
    written: set[str]
    result_locals: set[str]


def analyze_body(fn, language):
    """Read each tree once for dependency selection, parameter writes and Rust return hints."""
    calls, written, names, copies = set(), set(), set(), {}
    infer = language == "rust" and fn.result in INT
    for stmt in fn.body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Store):
                    written.add(node.id)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and not getattr(node.func, "builtin", False):
                    calls.add(node.func.id)
            elif infer and isinstance(node, ast.Return) and isinstance(node.value, ast.Name):
                names.add(node.value.id)
            elif (infer and isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                  and isinstance(node.value, ast.Name)):
                a, b = node.targets[0].id, node.value.id
                copies.setdefault(a, set()).add(b)
                copies.setdefault(b, set()).add(a)
    # Follow copies between bindings whose integer type is fixed by a return.
    pending = list(names)
    while pending:
        for name in copies.get(pending.pop(), ()):
            if name not in names:
                names.add(name)
                pending.append(name)
    return BodyInfo(calls, written, names)


def convert(value, kind):
    """An explicit numeric cast, or the conversion chosen by a source rule."""
    code, source = value
    if source == kind:
        return value
    require(source in SCALAR and kind in SCALAR, f"cannot convert {source} to {kind}")
    if kind == "bool":
        zero = "0.0" if source == "f64" else "0"
        return Value(f"({code} != {zero})", kind)
    if source == "bool":
        one, zero = ("1.0", "0.0") if kind == "f64" else (f"1{kind}", f"0{kind}")
        return Value(f"(if {code} {{ {one} }} else {{ {zero} }})", kind)
    return Value(f"({code}).to_{kind}()", kind)


class Emitter:
    def __init__(self, fn, symbols, names, language, *, reserved=None, info=None):
        self.fn, self.symbols, self.names, self.lang = fn, symbols, names, language
        self.default = "i64" if language == "go" else "i32"
        info = info or analyze_body(fn, language)
        self.written, self.result_locals = info.written, info.result_locals
        # All bodies in a module share the immutable set of exported names.
        self.reserved = frozenset(names.values()) if reserved is None else reserved
        self.used = set()
        self.hints = {}
        self.env = {}            # names definitely initialized on this path
        self.storage = {}        # Python locals first assigned in a branch
        self.prelude = []
        self.positions = set()  # immutable enumeration indices
        self.vectors = {}  # declaration depth of non-escaping Python integer lists
        self.loops = self.depth = 0

    def fresh(self, stem):
        base = stem if stem.isascii() and stem.isidentifier() else re.sub("[^a-zA-Z0-9_]", "_", stem)
        name, n = base, 1
        while name in self.used or name in self.reserved:
            n += 1
            name = f"{base}_{n}"
        self.used.add(name)
        return name

    def target(self, name):
        target = self.names.get(name)
        require(target and re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", target),
                f"missing or invalid target name for {name!r}")
        return target

    def render(self):
        fn = self.fn
        require(not fn.reason, fn.reason)
        if fn.result == "strings" and self.lang in ("javascript", "typescript"):
            from .translate_filters import emit_filter
            return emit_filter(self)
        require(fn.result in SCALAR or self.lang == "rust" and fn.result in TAGGED,
                f"expected a scalar return type, got {fn.result!r}")
        params = []
        for name, kind in fn.params:
            require(kind in TYPES, f"unsupported parameter type {kind!r}")
            require(name not in self.env, f"duplicate parameter {name!r}")
            var = self.fresh("v_" + name)
            arg = var
            if name in self.written:
                require(kind not in SLICES, f"{kind} parameter {name!r} is read-only")
                arg = self.fresh("arg_" + name)
                self.prelude.append(f"let {var} = {arg}")
            params.append(f"{arg}: {TYPES[kind]}")
            self.env[name] = Value(var, kind)
            if self.lang == "rust" and getattr(fn, "rust_narrow", {}).get(name) == "u8":
                self.prelude.append(f"assert({var} <= 255u32)")
            elif kind == "str":
                self.prelude += [f"// {var} contains Python code points in UTF-32LE.",
                                 f"assert({var}.len() % 4 == 0)"]
            elif kind == "utf16":
                self.prelude += [f"// {var} contains JavaScript code units in UTF-16LE.",
                                 f"assert({var}.len() % 2 == 0)"]
            elif kind == "utf8":
                self.prelude.append(f"// {var} must contain valid UTF-8.")
        body, stopped = self.statements(fn.body)
        require(stopped, "a value must be returned on every path")
        signature = f"pub fn {self.target(fn.name)}({', '.join(params)}) -> {fn.result}"
        return f"{signature} {block(self.prelude + body)}"

    def hint(self, node):
        """Find an anchor for unsuffixed literals, even on the left of an operator."""
        if isinstance(node, ast.Name) and node.id in self.env:
            return self.env[node.id].kind
        if isinstance(node, ast.Constant):
            return node.kind or {float: "f64", bool: "bool", str: "char"}.get(type(node.value))
        if self.lang == "python" and isinstance(node, ast.Subscript):
            return {"list": "i32", "str": "char"}.get(self.hint(node.value))
        if isinstance(node, (ast.Compare, ast.BoolOp)):
            return "bool"
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not) and self.lang != "rust":
                return "bool"
            return self.hint(node.operand)
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Div) and self.lang in DYNAMIC:
                return "f64"
            if isinstance(node.op, (ast.LShift, ast.RShift)):
                return self.hint(node.left)
            if self.lang != "rust":
                return self.common([node.left, node.right], adding=isinstance(node.op, ast.Add))
            # Rust bindings are unique after lowering. Shared subexpressions
            # retain their type within a statement, including inlined generics.
            if node not in self.hints:
                self.hints[node] = self.common([node.left, node.right], adding=isinstance(node.op, ast.Add))
            return self.hints[node]
        if isinstance(node, ast.IfExp):
            return self.common([node.body, node.orelse])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name == "unsigned_abs" and self.lang == "rust" and getattr(node.func, "builtin", False):
                return node.rust_result
            if getattr(node.func, "builtin", False) and name in TEXT_RESULTS:
                return TEXT_RESULTS[name]
            if name in self.symbols and not getattr(node.func, "builtin", False):
                return self.symbols[name].result
            if name in SCALAR:
                return name
            if name == "ord" and self.lang == "python":
                return "i32"
            if name in ("abs", "min", "max"):
                return self.common(node.args)
            if name in ("len", "__utf8_count") and self.lang == "rust":
                return "u64"
        return None

    def common(self, nodes, expected=None, *, adding=False):
        hints = {self.hint(n) for n in nodes} - {None}
        if self.lang == "python" and adding and "bool" in hints:
            hints.remove("bool")
            if not hints:
                return self.default
        if len(hints) == 1:
            return hints.pop()
        if not hints:
            return expected if expected in NUMBER else None
        if hints <= NUMBER and "f64" in hints and self.lang in DYNAMIC | C:
            return "f64"
        if self.lang in C and hints <= SCALAR:
            return next(t for t in ("f64", "u64", "i64", "u32", "i32") if t in hints)
        raise Problem(f"incompatible operand types {', '.join(sorted(hints))}, add a cast")

    def expr(self, node, expected=None):
        value = self.value(node, expected)
        if not expected or value.kind == expected:
            return value
        if self.lang in C or (self.lang in DYNAMIC and expected == "f64" and value.kind in INT):
            return convert(value, expected)
        raise Problem(f"expected {expected}, got {value.kind}, add an explicit conversion")

    def value(self, node, expected):
        if isinstance(node, ast.Name):
            require(node.id in self.env, f"unknown or possibly uninitialized local {node.id!r}")
            return self.env[node.id]
        if isinstance(node, ast.Constant):
            if self.lang == "python" and isinstance(node.value, str) and len(node.value) == 1:
                return Value(integer(ord(node.value), "i32"), "char")
            if type(node.value) is bool:
                return Value(str(node.value).lower(), "bool")
            if type(node.value) in (int, float):
                kind = node.kind or ("f64" if type(node.value) is float else
                                     expected if expected in NUMBER else self.default)
                require(kind in NUMBER, f"unsupported literal type {kind!r}")
                if kind == "f64":
                    require(math.isfinite(node.value), "expected a finite float literal")
                    return Value(repr(float(node.value)), kind)
                require(type(node.value) is int, "expected an integer literal")
                return Value(integer(node.value, kind), kind)
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not) and self.lang != "rust":
                return Value(f"(!{self.condition(node.operand)})", "bool")
            if isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
                n = literal_int(node)
                kind = node.operand.kind or expected or self.default
                if n is not None and kind in ("i32", "i64"):
                    return Value(integer(n, kind), kind)
            value = self.expr(node.operand, self.hint(node.operand) or expected)
            code, kind = value
            if isinstance(node.op, ast.Not) and kind == "bool":
                return Value(f"(!{code})", kind)
            if isinstance(node.op, (ast.Invert, ast.Not)) and kind in INT:
                return Value(f"(~{code})", kind)
            if isinstance(node.op, ast.UAdd) and kind in NUMBER:
                return value
            if isinstance(node.op, ast.USub) and kind in NUMBER:
                if self.wrap(kind):
                    return Value(f"({code}).wrapping_neg()", kind)
                require(not kind.startswith("u"), "cannot negate an unsigned value")
                return Value(f"(-{code})", kind)
        if isinstance(node, ast.BinOp):
            return self.binary(node, expected)
        if isinstance(node, ast.Compare):
            return Value(self.compare(node), "bool")
        if isinstance(node, ast.BoolOp):
            return Value(self.logical(node, test=self.lang not in DYNAMIC), "bool")
        if isinstance(node, ast.IfExp):
            kind = self.common([node.body, node.orelse], expected) or self.default
            yes, no = (self.expr(side, kind).code for side in (node.body, node.orelse))
            require(kind in SCALAR, "conditional expressions must return scalar values")
            return Value(f"(if {self.condition(node.test)} {{ {yes} }} else {{ {no} }})", kind)
        if isinstance(node, ast.Call):
            return self.call(node, expected)
        if isinstance(node, ast.Subscript):
            data, seq = self.expr(node.value)
            require(seq in SLICES or seq == "list", "expected a byte or text sequence or a local list")
            offset = self.offset(node.slice, self.length(data, seq))
            if seq == "str":
                return self.character(data, offset)
            if seq == "utf16":
                return Value(f"std.bytes.load_u16_le({data}, {offset} * 2u64).to_i32()", "i32")
            if seq == "list":
                return Value(f"{data}[{offset}]", "i32")
            kind = expected if expected in NUMBER else self.default
            return Value(f"{data}[{offset}].to_{kind}()", kind)
        raise Problem(f"unsupported expression {type(node).__name__}")

    @staticmethod
    def length(data, kind):
        width = {"str": 4, "utf16": 2}.get(kind)
        return f"({data}.len() / {width}u64)" if width else f"{data}.len()"

    @staticmethod
    def character(data, index):
        return Value(f"std.bytes.load_u32_le({data}, {index} * 4u64).to_i32()", "char")

    def nonnegative(self, node):
        if isinstance(node, ast.Name):
            return node.id in self.env and self.env[node.id].code in self.positions
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.nonnegative(node.left) and self.nonnegative(node.right)
        n = literal_int(node)
        return n is not None and n >= 0

    def offset(self, node, length):
        index = self.expr(node)
        require(index.kind in INT, "index must be an integer")
        if self.lang == "python" and index.kind.startswith("i") and not self.nonnegative(node):
            # Negative indices count from the end. Evaluate dynamic expressions once.
            if literal_int(node) == -1:
                return f"({length} - 1u64)"
            ix = self.fresh("index")
            body = block([f"let {ix} = {convert(index, 'i64').code}",
                          f"if {ix} < 0 {{ ({length}.to_i64() + {ix}).to_u64() }} "
                          f"else {{ {ix}.to_u64() }}"])
            return f"({body})"
        return convert(index, "u64").code

    def condition(self, node):
        if isinstance(node, ast.BoolOp):
            return self.logical(node, test=True)
        value = self.expr(node)
        if value.kind in ("bytes", "str", "list") and self.lang == "python":
            return f"({value.code}.len() != 0)"
        require(value.kind == "bool" or self.lang in C | DYNAMIC, "expected a boolean condition")
        return convert(value, "bool").code

    def logical(self, node, test):
        require(isinstance(node.op, (ast.And, ast.Or)), "unsupported logical operator")
        op = " && " if isinstance(node.op, ast.And) else " || "
        args = [self.condition(n) if test else self.expr(n, "bool").code for n in node.values]
        return "(" + op.join(args) + ")"

    def compare(self, node):
        args = [node.left, *node.comparators]
        kind = self.common(args) or self.default
        require(kind in SCALAR or kind == "char", "comparison of whole sequences is unsupported")
        values = [self.expr(n, kind).code for n in args]
        ops = []
        for op in node.ops:
            require(type(op) in COMPARE, f"unsupported comparison {type(op).__name__}")
            require(kind != "bool" or isinstance(op, (ast.Eq, ast.NotEq)),
                    "ordered boolean comparisons are unsupported")
            ops.append(COMPARE[type(op)])
        # Chained comparisons short-circuit and evaluate each middle term once.
        first = self.fresh("left") if len(ops) > 1 else values[0]
        terms = [first, *(self.fresh("middle") for _ in values[1:-1]), values[-1]]
        test = f"({terms[-2]} {ops[-1]} {terms[-1]})"
        for i in reversed(range(len(ops) - 1)):
            left = f"({terms[i]} {ops[i]} {terms[i + 1]})"
            start = [f"let {first} = {values[0]}"] if i == 0 else []
            body = block([*start, f"let {terms[i + 1]} = {values[i + 1]}", f"{left} && {test}"])
            test = f"({body})"
        return test

    def wrap(self, kind):
        return kind in INT and (self.lang in {"go", "bash"} or (self.lang in C and kind.startswith("u")))

    def binary(self, node, expected):
        op = type(node.op)
        require(op in BINARY, f"unsupported operator {op.__name__}")
        if op in (ast.LShift, ast.RShift):
            return self.shift(node, expected)
        kind = self.common([node.left, node.right], expected, adding=op is ast.Add) or self.default
        if op is ast.Div and self.lang in DYNAMIC:
            kind = "f64"
        require(kind in NUMBER, f"expected numbers for {BINARY[op]}")
        wrapping = self.lang == "rust" and getattr(node, "rust_wrapping", False)
        require(not wrapping or kind in INT, "Rust wrapping arithmetic requires integers")
        if kind == "f64":
            require(op in (ast.Add, ast.Sub, ast.Mult, ast.Div), "expected integer operands")
        # Python promotes comparison results to integers when adding.
        a, b = (convert(self.expr(n), kind).code
                if self.lang == "python" and op is ast.Add and self.hint(n) == "bool"
                else self.expr(n, kind).code for n in (node.left, node.right))
        if (self.wrap(kind) or wrapping) and op in WRAPPING:
            return Value(f"({a}).wrapping_{WRAPPING[op]}({b})", kind)
        if kind in ("i32", "i64") and op in (ast.Div, ast.Mod, ast.FloorDiv):
            return self.division(node, a, b, kind)
        return Value(f"({a} {BINARY[op]} {b})", kind)

    def division(self, node, a, b, kind):
        op = type(node.op)
        floor = op is ast.FloorDiv or (self.lang in {"python", "ruby"} and op is ast.Mod)

        def normal(x, y):
            if not floor:
                return f"({x} {BINARY[op]} {y})"
            method = "rem_floor" if op is ast.Mod else "div_floor"
            x, y = (convert(Value(v, kind), "i64").code for v in (x, y))
            return convert(Value(f"std.i64.{method}({x}, {y})", "i64"), kind).code

        # Blood traps on signed MIN / -1 and MIN % -1. Go and Bash wrap the quotient.
        # Keep i32 floor division checked even though the std operation is i64.
        guard = (self.wrap(kind) or (kind == "i32" and op is ast.FloorDiv)
                 or (kind == "i64" and floor and op is ast.Mod))
        if not guard or literal_int(node.right) not in (None, -1):
            return Value(normal(a, b), kind)
        x, y = self.fresh("dividend"), self.fresh("divisor")
        special = f"{x}.wrapping_neg()" if self.wrap(kind) else f"-{x}"
        if op is ast.Mod:
            special = f"0{kind}"
        body = block([f"let {x} = {a}", f"let {y} = {b}",
                      f"if {y} == -1 {{ {special} }} else {{ {normal(x, y)} }}"])
        return Value(f"({body})", kind)

    def shift(self, node, expected):
        kind = self.hint(node.left) or (expected if expected in INT else self.default)
        left = self.expr(node.left, kind)
        right = self.expr(node.right, self.hint(node.right) or kind)
        require(kind in INT and right.kind in INT, "shift operands must be integers")
        op = BINARY[type(node.op)]
        count = convert(right, kind).code
        width = int(kind[1:])
        steps = literal_int(node.right)
        if steps is not None and self.lang not in ("javascript", "typescript"):
            require(steps >= 0 and (steps < width or self.lang == "go"),
                    f"shift count outside {kind} width, use a wider integer type")
            n = literal_int(node.left)
            if self.lang == "python" and op == "<<" and n is not None:
                integer(n << steps, kind)
        if self.lang in ("javascript", "typescript"):
            require(kind == "i32", "JavaScript shifts require a signed 32-bit operand")
            count = f"({count} & 31)"
        if self.lang == "rust" and steps is None and int(right.kind[1:]) > width:
            # Rust checks the full count. Narrowing first would accept e.g. 2**32.
            x, y = self.fresh("word"), self.fresh("shift")
            count = convert(Value(y, right.kind), kind).code
            guard = f"{y} < {width}" if right.kind.startswith("u") else f"{y} >= 0 && {y} < {width}"
            body = block([f"let {x} = {left.code}", f"let {y} = {right.code}",
                          f"assert({guard})", f"{x} {op} {count}"])
            return Value(f"({body})", kind)
        if self.lang == "go":
            # Shifting beyond the width is defined in Go. Check before narrowing.
            x, y = self.fresh("word"), self.fresh("shift")
            count = convert(Value(y, right.kind), kind).code
            fill = f"{x} >> {width - 1}" if op == ">>" and kind.startswith("i") else f"0{kind}"
            body = block([f"let {x} = {left.code}", f"let {y} = {right.code}",
                          f"if {y} >= {width} {{ {fill} }} else {{ {x} {op} {count} }}"])
            return Value(f"({body})", kind)
        return Value(f"({left.code} {op} {count})", kind)

    def call(self, node, expected):
        require(isinstance(node.func, ast.Name) and not node.keywords,
                "only direct calls with positional arguments are supported")
        name, args = node.func.id, node.args
        builtin = getattr(node.func, "builtin", False)
        require(builtin or name not in self.env, f"local {name!r} shadows a function")
        if builtin and self.lang == "rust" and name.startswith("__variant_"):
            return rust_call(self, name.removeprefix("__variant_"), args)
        if builtin and name in TEXT_RESULTS:
            return text_operation(self, name, args)
        if name in self.symbols and not builtin:
            callee = self.symbols[name]
            require(not callee.reason, f"cannot call {name!r}: {callee.reason}")
            require(callee.result != "strings", "call a string filter as a top-level function")
            require(len(args) == len(callee.params), f"wrong argument count for {name!r}")
            values = [self.expr(n, kind).code for n, (_, kind) in zip(args, callee.params)]
            return Value(f"{self.target(name)}({', '.join(values)})", callee.result)
        if self.lang in {"rust", "javascript", "typescript"} and name in ("len", "abs", "min", "max"):
            require(builtin, f"unknown helper {name!r}")
        if name in SCALAR and len(args) == 1:
            if name == "bool":
                return Value(self.condition(args[0]), "bool")
            return convert(self.expr(args[0]), name)
        if name == "ord" and builtin and self.lang == "python" and len(args) == 1:
            return Value(self.expr(args[0], "char").code, "i32")
        if name == "__utf8_count" and builtin and len(args) == 1:
            data = self.expr(args[0], "utf8").code
            kind = "u64" if self.lang == "rust" else "i64"
            count, byte = self.fresh("scalars"), self.fresh("byte")
            # The bridge accepts Unicode strings only. Each non-continuation
            # byte then starts exactly one Unicode scalar.
            step = block([f"if ({byte} & 192u8) != 128u8 {{ {count} += 1 }}"])
            body = block([f"let {count} = 0{kind}", f"for {byte} in {data} {step}", count])
            return Value(f"({body})", kind)
        if name == "len" and len(args) == 1:
            data, seq = self.expr(args[0])
            require(seq in SLICES or seq == "list", "len expects a sequence")
            kind = expected if expected in INT else self.hint(node) or self.default
            return convert(Value(self.length(data, seq), "u64"), kind)
        if name == "unsigned_abs" and builtin and self.lang == "rust":
            kind = node.rust_result
            signed = "i" + kind[1:]
            arg = self.expr(args[0], signed)
            x = self.fresh("signed_value")
            # Evaluate the receiver once. At MIN only the unsigned result
            # can hold the magnitude, so add the last unit after conversion.
            negative = f"(-({x} + 1)).to_{kind}() + 1"
            body = block([f"let {x} = {arg.code}",
                          f"if {x} < 0 {{ {negative} }} else {{ {x}.to_{kind}() }}"])
            return Value(f"({body})", kind)
        if name == "abs" and len(args) == 1:
            kind = self.hint(args[0]) or expected or self.default
            require(kind in NUMBER, "abs expects a number")
            arg = self.expr(args[0], kind)
            return arg if kind.startswith("u") else Value(f"({arg.code}).abs()", kind)
        if name in ("min", "max") and len(args) >= 2:
            kind = self.common(args, expected) or self.default
            require(kind in NUMBER, f"{name} expects numbers")
            code = self.expr(args[0], kind).code
            for arg in args[1:]:
                code = f"std.num.{name}({code}, {self.expr(arg, kind).code})"
            return Value(code, kind)
        raise Problem(f"unknown helper or unsupported arguments to {name!r}")

    def store(self, name, value, declare=False):
        require(value.kind in SCALAR or value.kind == "char" or self.lang == "rust" and value.kind in TAGGED,
                "only scalar locals can be assigned")
        if name in self.env and not declare:
            var = self.env[name]
            require(var.kind == value.kind, f"cannot change the type of {name!r}")
            return f"{var.code} = {value.code}"
        if self.lang in {"python", "ruby"} and self.depth and not declare:
            # Blood has lexical blocks. Share storage across Python branches,
            # but expose the local only on paths where it was assigned.
            if name not in self.storage:
                var = Value(self.fresh("v_" + name), value.kind)
                initial = {"bool": "false", "f64": "0.0"}.get(var.kind, "0")
                self.prelude.append(f"let {var.code}: {'i32' if var.kind == 'char' else var.kind} = {initial}")
                self.storage[name] = var
            var = self.storage[name]
            require(var.kind == value.kind, f"inconsistent types for {name!r} across branches")
            self.env[name] = var
            return f"{var.code} = {value.code}"
        var = Value(self.fresh("v_" + name), value.kind)
        self.env[name] = var
        return f"let {var.code}: {'i32' if var.kind == 'char' else var.kind} = {value.code}"

    def assignment(self, node):
        if isinstance(node, ast.AnnAssign):
            require(isinstance(node.target, ast.Name) and isinstance(node.annotation, ast.Name)
                    and node.annotation.id in SCALAR and node.value is not None,
                    "expected an initialized, scalar local declaration")
            value = self.expr(node.value, node.annotation.id)
            return [self.store(node.target.id, value, declare=self.lang != "python")]
        if isinstance(node, ast.AugAssign):
            require(isinstance(node.target, ast.Name), "only simple locals can be updated")
            old = self.expr(node.target)
            value = self.expr(ast.BinOp(node.target, node.op, node.value), old.kind)
            return [self.store(node.target.id, value)]
        targets, rhs = node.targets, [node.value]
        paired = len(targets) == 1 and isinstance(targets[0], ast.Tuple)
        if paired:
            targets = targets[0].elts
            require(isinstance(node.value, ast.Tuple) and len(node.value.elts) == len(targets),
                    "expected matching names and values for simultaneous assignment")
            rhs = node.value.elts
        require(targets and all(isinstance(n, ast.Name) for n in targets),
                "only simple locals can be assigned, byte inputs are read-only")
        lines, values = [], []
        declare = getattr(node, "declare", False)
        for target, item in zip(targets, rhs):
            old = None if declare else self.env.get(target.id)
            expected = old.kind if old else None
            if not old and target.id in self.result_locals:
                expected = self.fn.result
            value = self.expr(item, expected)
            if len(targets) > 1:
                temp = self.fresh("next_" + target.id)
                lines.append(f"let {temp} = {value.code}")
                value = Value(temp, value.kind)
            values.append(value)
        if not paired:
            values *= len(targets)
        return lines + [self.store(t.id, v, declare) for t, v in zip(targets, values)]

    def statements(self, nodes):
        lines = []
        for node in nodes:
            try:
                part, stopped = self.statement(node)
            except Problem as exc:
                line = getattr(node, "lineno", None)
                if line and not str(exc).startswith("line "):
                    raise Problem(f"line {line}: {exc}") from exc
                raise
            lines.extend(part)
            if stopped:
                return lines, True
        return lines, False

    def branch(self, nodes):
        outer = self.env
        self.env = outer.copy()
        self.depth += 1
        code, stopped = self.statements(nodes)
        self.depth -= 1
        after, self.env = self.env, outer
        return block(code), stopped, after

    def statement(self, node):
        self.hints.clear()
        if self.lang == "python" and (vector := vector_statement(self, node)) is not None:
            return vector, False
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            return self.assignment(node), False
        if isinstance(node, ast.Return):
            require(node.value is not None, "bare return has no scalar value")
            return ["return " + self.expr(node.value, self.fn.result).code], True
        if isinstance(node, (ast.Break, ast.Continue)):
            require(self.loops, "break or continue outside a loop")
            return ["break" if isinstance(node, ast.Break) else "continue"], True
        if isinstance(node, ast.Pass):
            return [], False
        if isinstance(node, ast.If):
            test = self.condition(node.test)
            yes, left_stops, left = self.branch(node.body)
            no, right_stops, right = self.branch(node.orelse)
            if self.lang in {"python", "ruby"}:
                reachable = [env for stops, env in ((left_stops, left), (right_stops, right))
                             if not stops]
                if reachable:
                    for name, var in reachable[0].items():
                        if all(env.get(name) == var for env in reachable):
                            self.env[name] = var
            suffix = f" else {no}" if node.orelse else ""
            return [f"if {test} {yes}{suffix}"], left_stops and right_stops
        if isinstance(node, (ast.For, ast.While)):
            require(not node.orelse, "loop else clauses are unsupported")
            outer = self.env
            self.env = outer.copy()
            self.depth += 1
            self.loops += 1
            prefix, setup = [], []
            if isinstance(node, ast.While):
                header = f"while {self.condition(node.test)}"
            else:
                prefix, header, setup = self.for_header(node)
            body, _ = self.statements(node.body)
            self.loops -= 1
            self.depth -= 1
            self.env = outer
            return prefix + [f"{header} {block(setup + body)}"], False
        raise Problem(f"unsupported statement {type(node).__name__}")

    def for_header(self, node):
        if self.lang == "python" and (isinstance(node.target, ast.Tuple) or
                                      isinstance(node.iter, ast.Name) and self.hint(node.iter) == "str"):
            if isinstance(node.target, ast.Tuple):
                position, element = node.target.elts
                source = node.iter.args[0]
            else:
                position, element, source = None, node.target, node.iter
            data, seq = self.expr(source)
            require(seq in ("str", "bytes"), "enumerate requires str or bytes")
            index = self.fresh("position")
            offset = f"{index}.to_u64()"
            item = (self.character(data, offset) if seq == "str"
                    else Value(f"{data}[{offset}].to_i32()", "i32"))
            setup = []
            if position:
                # A fresh, immutable index is already the Blood loop binding.
                mutable = any(isinstance(n, ast.Name) and n.id == position.id and isinstance(n.ctx, ast.Store)
                              for stmt in node.body for n in ast.walk(stmt))
                if not mutable and position.id not in self.env:
                    self.env[position.id] = Value(index, "i32")
                    self.positions.add(index)
                else:
                    setup.append(self.store(position.id, Value(index, "i32"), position.id not in self.env))
            setup.append(self.store(element.id, item, element.id not in self.env))
            return [], f"for {index} in 0i32..{self.length(data, seq)}.to_i32()", setup
        require(isinstance(node.target, ast.Name), "expected a simple loop variable")
        name, source = node.target.id, node.iter
        declare = self.lang != "python" or name not in self.env
        if isinstance(source, ast.Name):
            data, kind = self.expr(source)
            require(kind == "bytes" or (kind == "utf8" and self.lang == "rust"),
                    "expected bytes for byte iteration")
            item = self.fresh("byte")
            value = Value(f"{item}.to_{self.default}()", self.default)
            return [], f"for {item} in {data}", [self.store(name, value, declare)]
        require(isinstance(source, ast.Call) and isinstance(source.func, ast.Name)
                and source.func.id in ("range", "range_inclusive")
                and 1 <= len(source.args) <= 3 and not source.keywords,
                "expected a byte sequence or range loop")
        require(getattr(source.func, "builtin", False)
                or (source.func.id not in self.symbols and source.func.id not in self.env),
                "range is shadowed by a helper or local")
        args = source.args
        start, end = (ast.Constant(0), args[0]) if len(args) == 1 else args[:2]
        step = literal_int(args[2]) if len(args) == 3 else 1
        require(step is not None and step != 0, "range step must be a nonzero integer literal")
        kind = self.common([start, end]) or self.default
        require(kind in INT, "range bounds must be integers")
        a, b = self.expr(start, kind).code, self.expr(end, kind).code
        inclusive = source.func.id == "range_inclusive"
        if step == 1:
            bounds = a + ("..=" if inclusive else "..") + b
            if name not in self.env and not any(isinstance(n, ast.Name) and n.id == name
                                                and isinstance(n.ctx, ast.Store)
                                                for s in node.body for n in ast.walk(s)):
                item = self.fresh("v_" + name)
                self.env[name] = Value(item, kind)
                return [], f"for {item} in {bounds}", []
            item = self.fresh("item")
            return [], f"for {item} in {bounds}", [self.store(name, Value(item, kind), declare)]
        # Advance the private cursor before the body so continue still steps.
        # A final step beyond the type's edge ends the loop without overflow.
        cursor, bound, more = (self.fresh(s) for s in ("cursor", "bound", "more"))
        cmp = ("<" if step > 0 else ">") + ("=" if inclusive else "")
        sign, edge = ("+", "MAX") if step > 0 else ("-", "MIN")
        limit = "-" if step > 0 else "+"
        amount = integer(abs(step), kind)
        prefix = [f"let {cursor} = {a}", f"let {bound} = {b}", f"let {more} = true"]
        setup = [self.store(name, Value(cursor, kind), declare),
                 f"if {cursor} {cmp[0]}= std.{kind}.{edge} {limit} {amount} "
                 f"{{ {cursor} = {cursor} {sign} {amount} }} else {{ {more} = false }}"]
        return prefix, f"while {more} && {cursor} {cmp} {bound}", setup


def emit(fn: Function, symbols: dict[str, Function], names: dict[str, str], language: str, *,
         reserved=None, info: BodyInfo | None = None) -> str:
    """Render one complete function or give the caller a reason for declining it."""
    try:
        return Emitter(fn, symbols, names, language, reserved=reserved, info=info).render()
    except (RecursionError, OverflowError) as exc:
        raise Problem("expression is too deep or a literal is out of range") from exc
