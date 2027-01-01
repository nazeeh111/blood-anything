"""Lower concrete Rust data types and their inherent methods to editable Blood.

Collect signatures before checking bodies. Record expressions extend the shared
scalar AST, so integer widths, overflow and casts follow the Rust front end.
"""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass, field
from itertools import pairwise

from .core import Problem, require
from .rust_bindings import shadowed_types
from .translate_emit import INT, NUMBER, SCALAR, Emitter, block
from .translate_rust import _INERT, _LIMITS, _WRAPPING, _call, _literal
from .translate_tokens import ASSIGN, Cursor, Token, lex
from .translation import Function, Value

_SLICE, _OPTION, _RESULT = "&[i64]", "Option<i64>", "Result<i64,i64>"
_TAGS = {"None": _OPTION, "Some": _OPTION, "Ok": _RESULT, "Err": _RESULT}
_DERIVES = {"Copy", "Clone", "PartialEq", "Eq", "Debug", "Hash", "PartialOrd", "Ord", "Default"}


@dataclass
class Method:
    name: str
    params: list[tuple[str, str]]
    receiver: str
    result: str
    line: int
    code: str = ""
    reason: str = ""
    owner: str = ""
    calls: set[str] = field(default_factory=set)
    origin: str = ""
    scalar: bool = False
    mutable_params: set[str] = field(default_factory=set)


@dataclass
class Model:
    records: dict[str, dict[str, str]] = field(default_factory=dict)
    enums: dict[str, dict[str, int]] = field(default_factory=dict)
    functions: list[Method] = field(default_factory=list)
    declarations: str = ""

    def is_tuple(self, kind):
        # Tuple fields have decimal names in Rust. Identifiers cannot be numeric.
        return "0" in self.records.get(kind, {})

    def positions(self, kind, values):
        """Use the same field order and arity for constructors and external calls."""
        fields = self.records[kind]
        require(len(values) == len(fields),
                f"wrong field count for {kind} (expected {len(fields)}, got {len(values)})")
        return dict(zip(fields, values))


def blood_field(name):
    """Keep the Rust spelling in the model and give positional fields Blood identifiers."""
    return f"field{name}" if name.isdecimal() else name


@dataclass
class _Item:
    owner: str
    head: list[Token]
    body: list[Token] | None
    reason: str


def _items(c: Cursor, owner="", blocked=""):
    """Keep each item isolated, including a refused method between valid ones."""
    while c.peek():
        reason = blocked
        while c.accept("#"):
            inner = c.accept("!")
            attr = c.group("[", "]")
            name = attr[0].text if attr else ""
            if name == "derive" and all(t.text in _DERIVES | {"(", ")", ","} for t in attr[1:]):
                continue
            if name not in _INERT:
                reason = f"unsupported Rust attribute #[{name}]"
                if inner:
                    blocked = reason
        if c.accept("pub") and c.peek() == "(":
            c.group("(", ")")
        while c.peek() in {"unsafe", "extern", "async"} or c.peek() == "const" and c.peek(1) == "fn":
            reason = f"unsupported Rust {c.take()} item"
            if c.peek().startswith('"'):
                c.take()
        start = c.i
        while c.peek() and c.peek() not in {"{", ";"}:
            if c.peek() in {"(", "["}:
                c.group(c.peek(), {"(": ")", "[": "]"}[c.peek()])
            else:
                c.take()
        head = c.tokens[start:c.i]
        if not head and not c.peek():
            break
        body = None if c.accept(";") else c.group()
        if len(head) < 2 and not (head and head[0].text == "use"):
            continue
        if not owner and head[0].text == "impl" and body is not None:
            if len(head) != 2:
                reason = "only inherent impl blocks on concrete local types are supported"
            yield from _items(Cursor(body, "rust"), head[-1].text, reason)
        else:
            yield _Item(owner, head, body, reason)


def _declare(item: _Item, model: Model, types):
    kind, name = (t.text for t in item.head[:2])
    require(not item.reason, item.reason)
    require(name.isascii() and name.isidentifier() and name not in SCALAR | {"Self", "Option", "Result", "bytes"},
            f"unsupported Rust type name {name}")
    positional = kind == "struct" and item.body is None
    if positional:
        header = Cursor(item.head[2:], "rust")
        body = header.group("(", ")")
        require(body and not header.peek(), f"expected a nonempty concrete tuple struct {name}")
    else:
        require(len(item.head) == 2 and item.body, f"expected a nonempty concrete {kind} {name}")
        body = item.body
    c = Cursor(body, "rust")
    fields, variants = {}, {}
    tag = 0
    while c.peek():
        if kind == "struct":
            if c.accept("pub") and c.peek() == "(":
                c.group("(", ")")
            if positional:
                key = str(len(fields))
            else:
                key = c.identifier()
                c.take(":")
            field_type = c.identifier()
            require(key not in fields and (field_type in SCALAR or field_type in types),
                    f"unsupported field {name}.{key}: {field_type}")
            fields[key] = field_type
        else:
            key = c.identifier()
            if c.accept("="):
                tag = _literal(c, "i64")
            require(key not in variants and tag not in variants.values() and tag < 1 << 63,
                    f"duplicate or out-of-range discriminant for {name}::{key}")
            variants[key] = tag
            tag += 1
        if c.peek():
            c.take(",")
    if kind == "struct":
        model.records[name] = fields
        return f"@derive(Copy)\npub struct {name} " + block([f"{blood_field(k)}: {v}" for k, v in fields.items()])
    model.enums[name] = variants
    return f"@derive(Copy, Eq)\npub enum {name} " + block(list(variants))


def _resolve_fields(model, declarations):
    # Wire encoders flatten values recursively. Admit forward references
    # only after their fields resolve, with a bound on the expanded shape.
    costs = dict.fromkeys(SCALAR | model.enums.keys(), 1)
    for _ in range(16):
        ready = {}
        for name, fields in model.records.items():
            if name not in costs and all(t in costs for t in fields.values()):
                size = sum(costs[t] for t in fields.values())
                if size <= 256:
                    ready[name] = size
        if not ready:
            break
        costs.update(ready)
    model.records = {n: fs for n, fs in model.records.items() if n in costs}
    model.declarations = "\n\n".join(code for name, code in declarations.items() if name in costs)


def _type(c, owner, model):
    if c.accept("&"):
        c.take("[")
        c.take("i64")
        c.take("]")
        return _SLICE
    if c.accept("("):
        c.take(")")
        return "()"
    name = owner if c.accept("Self") else c.identifier()
    if name in {"Option", "Result"}:
        c.take("<")
        c.take("i64")
        if name == "Result":
            c.take(",")
            c.take("i64")
        c.accept(",")
        c.take(">")
        return _OPTION if name == "Option" else _RESULT
    require(name in SCALAR or name in model.records or name in model.enums, f"unsupported Rust type {name}")
    return name


def _signature(item, fn, model):
    owner = item.owner
    if owner:
        require(owner in model.records or owner in model.enums, f"unsupported Rust impl type {owner}")
    c = Cursor(item.head[2:], "rust")
    c.take("(")
    while c.peek() != ")":
        mutable = c.accept("mut")
        if owner and not fn.params and (c.peek() == "self" or not mutable and c.peek() == "&"):
            if c.accept("&"):
                prefix = "&mut " if c.accept("mut") else "&"
            else:
                prefix = "mut " if mutable else ""
            fn.receiver = prefix + c.take("self")
            fn.params.append(("self", owner))
        else:
            key = c.identifier()
            require(key not in {"self", "mut", "_"} and key not in dict(fn.params),
                    f"expected a distinct named parameter, got {key}")
            c.take(":")
            kind = _type(c, owner, model)
            require(kind not in {"()", _OPTION, _RESULT}, f"unsupported Rust parameter {kind}")
            fn.params.append((key, kind))
        if mutable:
            name, kind = fn.params[-1]
            require(kind != _SLICE, "mutable slice bindings are unsupported")
            fn.mutable_params.add(name)
        if not c.accept(","):
            break
    c.take(")")
    fn.result = _type(c, owner, model) if c.accept("->") else "()"
    require(not c.peek() and fn.result != _SLICE, "unsupported Rust method signature")


@dataclass
class _Path(ast.expr):
    owner: str
    member: str


@dataclass
class _Record(ast.expr):
    kind: str
    fields: dict[str, ast.expr]
    base: str = ""
    deref: bool = False


@dataclass
class _Match(ast.expr):
    subject: ast.expr
    arms: list[tuple[_Path | None, ast.expr]]


@dataclass
class _Temporary(ast.expr):
    value: Value


def _receiver_alias(node):
    if isinstance(node, _Match):
        return any(_receiver_alias(expr) for _, expr in node.arms)
    return isinstance(node, ast.Name) and node.id == "self"


class _Body(Cursor):
    """Use the common precedence parser for each Rust expression."""

    def __init__(self, item, model):
        super().__init__(item.body, "rust")
        self.model, self.owner = model, item.owner

    def path(self):
        owner = self.owner if self.accept("Self") else self.identifier()
        self.take("::")
        return _Path(owner, self.identifier())

    def primary(self):
        if self.accept("*"):
            return ast.Starred(ast.Name(self.identifier(), ast.Load()), ast.Load())
        if self.accept("match"):
            subject = self.expr()
            self.take("{")
            arms = []
            while not self.accept("}"):
                pattern = None if self.accept("_") else self.path()
                self.take("=>")
                braced = self.accept("{")
                arms.append((pattern, self.expr()))
                if braced:
                    self.take("}")
                if not self.accept(",") and not braced and self.peek() != "}":
                    raise self.error("expected ',' between match arms")
            return _Match(subject, arms)
        if self.peek(1) == "::" and self.peek().isidentifier():
            path = self.path()
            if path.owner in INT and path.member in {"MIN", "MAX"}:
                return ast.Constant(_LIMITS[path.owner][path.member == "MAX"], kind=path.owner)
            return path
        if self.peek(1) == "{" and (self.peek() == "Self" or self.peek() in self.model.records):
            kind = self.owner if self.accept("Self") else self.identifier()
            self.take("{")
            fields = {}
            while not self.accept("}"):
                if self.accept(".."):
                    deref = self.accept("*")
                    base = self.identifier()
                    if not self.accept("}"):
                        raise self.error("expected a named Rust update base as the final field")
                    return _Record(kind, fields, base, deref)
                key = self.take() if self.peek().isdecimal() else self.identifier()
                require(key not in fields, f"duplicate field {kind}.{key}")
                require(not key.isdecimal() or self.peek() == ":", "tuple fields need an explicit value")
                fields[key] = self.expr() if self.accept(":") else ast.Name(key, ast.Load())
                if self.peek() != "}":
                    self.take(",")
            return _Record(kind, fields)
        return super().primary()

    def postfix(self, value):
        while True:
            if self.peek().startswith(".") and self.peek()[1:].isdecimal():
                # The shared lexer keeps a leading decimal point with the digits.
                value = ast.Attribute(value, self.take()[1:], ast.Load())
            elif self.accept("."):
                field = self.take() if self.peek().isdecimal() else self.identifier()
                value = ast.Attribute(value, field, ast.Load())
            elif self.accept("("):
                args = []
                while not self.accept(")"):
                    args.append(self.expr())
                    if self.peek() != ")":
                        self.take(",")
                value = ast.Call(value, args, [])
            else:
                return value

    def cast(self, value):
        self.take("as")
        target = self.identifier()
        require(target in NUMBER, f"unsupported Rust cast to {target}")
        return _call(target, value)

    def statement(self):
        line = self.tokens[self.i].line
        if self.accept("let"):
            mutable = self.accept("mut")
            var = ast.Name(self.identifier(), ast.Store())
            kind = _type(self, self.owner, self.model) if self.accept(":") else ""
            self.take("=")
            node = ast.AnnAssign(var, ast.Name(kind, ast.Load()), self.expr(), 1)
            node.mutable = mutable
            self.take(";")
        elif self.accept("for"):
            copied = self.accept("&")
            var = ast.Name(self.identifier(), ast.Store())
            self.take("in")
            node = ast.For(var, self.expr(), self.block(), [])
            node.copied = copied
        elif self.peek() in {"if", "while", "break", "continue"}:
            node, = super().statement()
        elif self.accept("return"):
            node = ast.Return(self.expr() if self.peek() not in {";", "}", ""} else None)
            self.end()
        else:
            lhs = self.expr()
            if self.peek() in ASSIGN or self.peek() == "=":
                op = self.take()
                rhs = self.expr()
                node = ast.Assign([lhs], rhs) if op == "=" else ast.AugAssign(lhs, ASSIGN[op](), rhs)
                self.end()
            elif self.accept(";"):
                node = ast.Expr(lhs)
            elif self.peek() in {"", "}"}:
                node = ast.Expr(lhs)
                node.tail = True
            else:
                raise self.error("expected a statement or final Rust expression")
        node.lineno = line
        return [node]

    def parse(self):
        body = []
        while self.peek():
            body.extend(self.statement())
        self._finish(body)
        return body

    def _finish(self, body):
        # A trailing call in a loop or intermediate branch returns to that
        # block's caller. Only the final path of a function returns its value.
        if not body:
            return
        last = body[-1]
        if isinstance(last, ast.Expr) and getattr(last, "tail", False):
            body[-1] = ast.copy_location(ast.Return(last.value), last)
        elif isinstance(last, ast.If) and last.orelse:
            self._finish(last.body)
            self._finish(last.orelse)


class _Emit(Emitter):
    def __init__(self, fn, body, model, symbols, names, shadowed):
        scalar = Function(fn.name, fn.params, fn.result, body, fn.line)
        # Shared targets all start with port_. Local v_ bindings and compiler
        # temporaries never need a per-function copy of this whole namespace.
        super().__init__(scalar, symbols, {}, "rust")
        self.names = names
        self.model, self.receiver, self.shadowed = model, fn.receiver, shadowed
        self.owner = fn.owner
        self.mutable_params = fn.mutable_params
        self.mutable, self.calls = set(), set()
        # A name reused in a different scope may denote a narrower integer
        # than the binding returned by this function.
        bound = {n for n, _ in fn.params}
        for node in ast.walk(ast.Module(body, [])):
            if isinstance(node, (ast.AnnAssign, ast.For)):
                name = node.target.id
                if name in bound:
                    self.result_locals.discard(name)
                bound.add(name)

    def render(self):
        params = []
        for name, kind in self.fn.params:
            var = self.fresh("v_" + name)
            self.env[name] = Value(var, kind)
            if name == "self" and self.receiver == "&mut self":
                self.mutable.add(var)
                var = "mut " + var
            elif name in self.mutable_params:
                # Rust `mut self` consumes a value. Only `&mut self` writes back
                # to the caller, so mutations here apply to a private local.
                self.mutable.add(var)
                arg = self.fresh("arg_" + name)
                self.prelude.append(f"let {var}: {kind} = {arg}")
                var = arg
            params.append(f"{var}: {kind.removeprefix('&')}")
        body, stopped = self.statements(self.fn.body)
        require(stopped or self.fn.result == "()", "a value must be returned on every path")
        result = "" if self.fn.result == "()" else f" -> {self.fn.result}"
        return f"pub fn {self.target(self.fn.name)}({', '.join(params)}){result} {block(self.prelude + body)}"

    def hint(self, node):
        if isinstance(node, (_Record, _Path, _Temporary, ast.Attribute, ast.Starred, ast.Call)):
            return self.value(node, None).kind
        if isinstance(node, _Match):
            return self.common([v for _, v in node.arms])
        return super().hint(node)

    def value(self, node, expected):
        if isinstance(node, _Temporary):
            return node.value
        if isinstance(node, ast.Name) and node.id == "None":
            return self.tag("None", [])
        if isinstance(node, ast.Starred):
            return Value(self.expr(node.value, "&i64").code, "i64")
        if isinstance(node, ast.Attribute):
            var, kind = self.expr(node.value)
            scalar = self.model.records.get(kind, {}).get(node.attr)
            require(scalar, f"unknown Rust field {kind}.{node.attr}")
            return Value(f"{var}.{blood_field(node.attr)}", scalar)
        if isinstance(node, _Path):
            require(node.member in self.model.enums.get(node.owner, {}),
                    f"unknown enum variant {node.owner}::{node.member}")
            return Value(f"{node.owner}.{node.member}", node.owner)
        if isinstance(node, _Record):
            fields = self.model.records.get(node.kind)
            require(fields and node.fields.keys() <= fields.keys()
                    and (node.base or len(fields) == len(node.fields)),
                    f"expected all declared fields of {node.kind} exactly once")
            # Keep source evaluation order even when the declaration order differs.
            values = [f"{blood_field(k)}: {self.expr(v, fields[k]).code}" for k, v in node.fields.items()]
            if node.base:
                base = self.env.get(node.base)
                require(base and base.kind == node.kind and base.code not in self.mutable,
                        f"expected an immutable {node.kind} binding for the Rust update base")
                inherited = [k for k in fields if k not in node.fields]
                # A borrowed receiver can supply Copy fields without moving the record.
                borrowed = node.base == "self" and self.receiver == "&self"
                require(node.deref == borrowed and (not borrowed or all(fields[k] in SCALAR for k in inherited)),
                        "borrowed Rust updates require ..*self and inherited scalar fields")
                values.extend(f"{blood_field(k)}: {base.code}.{blood_field(k)}" for k in inherited)
            return Value(f"{node.kind} {{ {', '.join(values)} }}", node.kind)
        if isinstance(node, _Match):
            source, enum = self.expr(node.subject)
            require(enum in self.model.enums, "expected a local fieldless enum in match")
            pending = set(self.model.enums[enum])
            result = self.hint(node) or expected or self.default
            arms = []
            for pat, expr in node.arms:
                if pat is None:
                    require(pending, "unreachable Rust wildcard")
                    pending.clear()
                    pattern = "_"
                else:
                    require(pat.owner == enum and pat.member in pending,
                            f"unknown or repeated {enum} variant {pat.member}")
                    pending.remove(pat.member)
                    pattern = "." + pat.member
                arms.append(f"{pattern} => {self.expr(expr, result).code},")
            require(not pending, f"incomplete Rust match on {enum}")
            return Value(f"(match {source} {block(arms)})", result)
        if isinstance(node, ast.Call):
            # Member chains may be visited by the common numeric hint pass.
            if not hasattr(node, "resolved"):
                node.resolved = self.call(node, expected)
            return node.resolved
        return super().value(node, expected)

    def tag(self, name, args):
        require(name not in self.shadowed and name not in self.env, f"shadowed Rust variant {name}")
        require(len(args) == (0 if name == "None" else 1), f"wrong argument count for {name}")
        payload = f"({self.expr(args[0], 'i64').code})" if args else ""
        return Value(f".{name}{payload}", _TAGS[name])

    def place(self, node):
        require(isinstance(node, ast.Name) and self.expr(node).code in self.mutable,
                "expected a mutable Rust binding or &mut self")

    def call(self, node, expected):
        target, args = node.func, node.args
        receiver, owner = None, ""
        if isinstance(target, ast.Attribute):
            receiver = self.expr(target.value)
            if receiver.kind == _OPTION and target.attr == "unwrap_or":
                require(len(args) == 1, "unwrap_or needs one default")
                default = self.expr(args[0], "i64")
                return Value(f"{receiver.code}.unwrap_or({default.code})", "i64")
            if receiver.kind in INT and target.attr in _WRAPPING:
                require(len(args) == 1, f"{target.attr} needs one operand")
                arg = self.expr(args[0], receiver.kind)
                return Value(f"({receiver.code}).{target.attr}({arg.code})", receiver.kind)
            owner = receiver.kind
            name = owner + "__" + target.attr
        elif isinstance(target, _Path):
            owner = target.owner
            name = owner + "__" + target.member
        else:
            require(isinstance(target, ast.Name), "expected a direct Rust function call")
            if getattr(target, "builtin", False):
                return super().call(node, expected)
            name = target.id
            if name in _TAGS:
                return self.tag(name, args)
            require(name not in self.env, f"local {name} shadows a function")
            kind = self.owner if name == "Self" else name
            if self.model.is_tuple(kind):
                require(kind not in self.symbols, f"ambiguous Rust constructor {kind}")
                return self.value(_Record(kind, self.model.positions(kind, args)), expected)
        fn = self.symbols.get(name)
        require(fn and fn.owner == owner, f"unknown Rust function or method {name}")
        require(bool(fn.receiver) == bool(receiver), f"invalid receiver for {name}")
        params = fn.params[1:] if receiver else fn.params
        require(len(args) == len(params), f"wrong argument count for {name}")
        values = [self.expr(n, t).code for n, (_, t) in zip(args, params)]
        if receiver:
            mutable = fn.receiver == "&mut self"
            if mutable:
                self.place(target.value)
            values.insert(0, ("mut " if mutable else "") + receiver.code)
        self.calls.add(name)
        return Value(f"{self.target(name)}({', '.join(values)})", fn.result)

    def assignment(self, node):
        require(not (self.receiver.startswith("&") and _receiver_alias(node.value)),
                "cannot copy a borrowed Rust receiver into an alias")
        if isinstance(node, ast.AnnAssign):
            name = node.target.id
            require(name not in {"_", "self"}, f"unsupported Rust binding {name}")
            expected = node.annotation.id or None
            if not expected and name in self.result_locals and not self.hint(node.value):
                expected = self.fn.result
            value = self.expr(node.value, expected)
            require(value.kind not in {"()", "&i64", _SLICE}, "expected a value local")
            var = self.fresh("v_" + name)
            self.env[name] = Value(var, value.kind)
            if node.mutable:
                self.mutable.add(var)
            return [f"let {var}: {value.kind} = {value.code}"]
        compound = isinstance(node, ast.AugAssign)
        lhs = node.target if compound else node.targets[0]
        self.place(lhs.value if isinstance(lhs, ast.Attribute) else lhs)
        old = self.expr(lhs)
        rhs, lines = node.value, []
        if compound:
            # Rust primitive compound assignment evaluates the right operand
            # before reading the place. A call can update that same field.
            if isinstance(lhs, ast.Attribute) and not isinstance(rhs, (ast.Constant, ast.Name, ast.Starred)):
                kind = self.hint(rhs) if isinstance(node.op, (ast.LShift, ast.RShift)) else None
                value = self.expr(rhs, kind or old.kind)
                temp = self.fresh("rhs")
                lines.append(f"let {temp}: {value.kind} = {value.code}")
                rhs = _Temporary(Value(temp, value.kind))
            rhs = ast.BinOp(lhs, node.op, rhs)
        return [*lines, f"{old.code} = {self.expr(rhs, old.kind).code}"]

    def statement(self, node):
        if isinstance(node, ast.Expr):
            return [self.expr(node.value, "()").code], False
        if isinstance(node, ast.Return) and self.fn.result == "()":
            lines = [self.expr(node.value, "()").code] if node.value is not None else []
            return lines + ["return"], True
        return super().statement(node)

    def for_header(self, node):
        # A Blood slice loop already yields values. Track the Rust borrow
        # depth separately so only borrowed items allow an explicit *.
        source, copied = node.iter, node.copied
        if isinstance(source, ast.Call) and isinstance(source.func, ast.Attribute):
            if source.func.attr in {"copied", "cloned"}:
                require(not source.args and not copied,
                        "copied() and cloned() yield values, use a plain loop binding")
                require("." + source.func.attr not in self.shadowed, "ambiguous Rust iterator adapter")
                source, copied = source.func.value, True
            require(isinstance(source, ast.Call) and isinstance(source.func, ast.Attribute)
                    and source.func.attr in {"iter", "into_iter"} and not source.args,
                    "expected an immutable slice iterator, optionally followed by copied() or cloned()")
            require("." + source.func.attr not in self.shadowed, "ambiguous Rust slice iterator")
            source = source.func.value
        source = self.expr(source, _SLICE)
        var = self.fresh("v_" + node.target.id)
        self.env[node.target.id] = Value(var, "i64" if copied else "&i64")
        return [], f"for {var} in {source.code}", []


def _drop_types(tokens, types):
    """A nested impl still installs a destructor for the whole Rust program."""
    targets, scopes, start = set(), [], None
    for i, token in enumerate(tokens):
        text = token.text
        if text == "impl":
            start = i
        elif text == "{":
            head = [t.text for t in tokens[start:i]] if start is not None else []
            owners = ()
            if "for" in head:
                # An unresolved type alias may name any local type.
                owners = types.intersection(head[head.index("for") + 1:]) or types
                if "Drop" in head:
                    targets.update(owners)
            scopes.append(owners)
            start = None
        elif text in {"}", ";"}:
            if text == "}" and scopes:
                scopes.pop()
            start = None
        elif scopes and text in {"drop", "!"}:
            # A renamed trait or a macro can also define the drop method.
            targets.update(scopes[-1])
    return targets


def _check_types(item, blocked):
    if not blocked:
        return
    if item.owner in blocked:
        raise Problem(blocked[item.owner])
    for token in item.head + (item.body or []):
        if token.text in blocked:
            raise Problem(blocked[token.text])


def _callers(roots, dependencies):
    """Visit transitive callers once, recording which dependency reached each."""
    pending = deque(roots)
    if not pending:
        return
    seen = set(pending)
    reverse = {}
    for name, deps in dependencies:
        for dep in deps:
            reverse.setdefault(dep, []).append(name)
    while pending:
        dep = pending.popleft()
        for name in reverse.get(dep, ()):
            if name not in seen:
                seen.add(name)
                pending.append(name)
                yield name, dep


def lower_records(source: str, path: str, *, scalars: list[Function] | None = None, tokens=None) -> Model:
    """Return the record-related part of a Rust module, with local refusals."""
    tokens = lex(source, "rust") if tokens is None else tokens
    items = list(_items(Cursor(tokens, "rust")))
    model = Model()
    declarations, shadowed = {}, set()
    # A local extension trait can bind a method on a reference before
    # autoderef reaches the slice. Include traits in nested modules.
    if any(t.text == "trait" for t in tokens):
        shadowed.update("." + name.text for prev, name in pairwise(tokens)
                        if prev.text == "fn" and name.text in {"iter", "into_iter", "copied", "cloned"})
    types = {i.head[1].text for i in items if not i.owner and i.head[0].text in {"struct", "enum"}}
    blocked = {name: f"shadowed Rust type {name}" for i in items if not i.owner
               for name in shadowed_types(i.head, i.body)}
    for name in _drop_types(tokens, types):
        blocked[name] = f"cannot copy Rust type {name} with a possible Drop implementation"
    seen = set()
    for item in items:
        kind = item.head[0].text
        if kind == "use":
            imports = {t.text for t in item.head + (item.body or [])}
            shadowed.update(_TAGS if "*" in imports else imports)
            continue
        name = item.head[1].text
        if not item.owner:
            shadowed.add(name)
        if kind in {"struct", "enum"} and not item.owner:
            require(name not in seen, f"ambiguous Rust type {name}")
            seen.add(name)
            try:
                _check_types(item, blocked)
                declarations[name] = _declare(item, model, types)
            except Problem:
                # Signatures and literals using this type will be refused locally.
                continue
    _resolve_fields(model, declarations)
    selected, pending = set(), []
    for item in items:
        if item.head[0].text != "fn":
            continue
        name = (item.owner + "__" if item.owner else "") + item.head[1].text
        tokens = item.head[2:] + (item.body or [])
        text = "".join(t.text for t in item.head[2:])
        if (item.owner or any(t.text in types for t in tokens)
                or any(kind in text for kind in (_OPTION, _RESULT, _SLICE))):
            selected.add(name)
        calls = {a.text for a, b in pairwise(tokens) if b.text == "("}
        pending.append((name, item, calls))
    # A public scalar entry may call an associated constructor indirectly.
    for name, _ in _callers(selected, ((n, calls) for n, _, calls in pending)):
        selected.add(name)
    # Only use successful, local scalar helpers. A widened byte signature
    # or a borrowed string would require additional boundary conversions.
    helpers = {f.name: f for f in scalars or () if not f.reason and not f.origin}
    symbols = {}
    jobs = []
    for name, item, _ in pending:
        if name not in selected:
            helper = helpers.get(name)
            if (helper and item.head[-1].text == helper.result and helper.result in SCALAR
                    and all(t in SCALAR for _, t in helper.params) and not getattr(helper, "rust_narrow", None)):
                symbols[name] = Method(name, helper.params, "", helper.result, helper.line)
            continue
        fn = Method(name, [], "", "", item.head[0].line, owner=item.owner)
        model.functions.append(fn)
        if name in symbols:
            fn.reason = symbols[name].reason = f"ambiguous Rust function {name}"
            continue
        symbols[name] = fn
        try:
            require(not item.reason, item.reason)
            require(item.body is not None, "Rust declaration has no function body")
            _check_types(item, blocked)
            _signature(item, fn, model)
            jobs.append((fn, item))
        except Problem as exc:
            fn.reason = str(exc)
    dependencies = {}
    names = {name: "port_" + name for name in symbols}
    for fn, item in jobs:
        if fn.reason:
            continue
        try:
            emitter = _Emit(fn, _Body(item, model).parse(), model, symbols, names, shadowed)
            fn.code = emitter.render()
            fn.calls = emitter.calls
            dependencies[fn.name] = fn.calls
        except Problem as exc:
            fn.reason = str(exc)
        except RecursionError:
            fn.reason = "Rust expression nesting is too deep"
    refused = (name for name, fn in symbols.items() if fn.reason)
    for name, dep in _callers(refused, dependencies.items()):
        symbols[name].code = ""
        symbols[name].reason = f"unsupported Rust dependency {dep}"
    return model
