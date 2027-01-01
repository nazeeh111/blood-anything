"""Read scalar Rust functions and borrowed string or byte slices without running Rust."""
from __future__ import annotations

import ast
from typing import NamedTuple

from .core import Problem
from .translate_tagged import TESTS, error_message, tagged_return
from .translate_tokens import ASSIGN, Cursor, Token, lex
from .translation import Function

_NARROW = {"i8": (-128, 127), "u8": (0, 255), "i16": (-32768, 32767), "u16": (0, 65535)}
_INT = {"i32", "u32", "i64", "u64"}
_SCALARS = _INT | {"f64", "bool"}
_WRAPPING = {"wrapping_add": ast.Add, "wrapping_sub": ast.Sub, "wrapping_mul": ast.Mult}
_VARIANTS = {"Some", "None", "Ok", "Err"}
_INERT = {"allow", "warn", "deny", "forbid", "inline", "cold", "doc", "must_use", "deprecated"}
_LIMITS = {**_NARROW, **{f"i{n}": (-(1 << (n - 1)), (1 << (n - 1)) - 1) for n in (32, 64)},
           **{f"u{n}": (0, (1 << n) - 1) for n in (32, 64)}}


class _Item(NamedTuple):
    module: tuple[str, ...]
    header: list[Token]
    body: list[Token] | None
    public: bool
    reason: str


def _variant_bindings(item: _Item) -> set[str]:
    """Names that may hide prelude constructors, even in unsupported items."""
    if item.header[0].text == "use":
        # The last name of each import path is the binding, including after
        # 'as'. _items splits off the outer braces of a grouped import.
        tokens = [t.text for t in item.header[1:] + (item.body or [])]
        if "*" in tokens:
            return _VARIANTS  # No export information for glob imports.
        return {name for name, end in zip(tokens, tokens[1:] + [","])
                if name in _VARIANTS and end in {",", "}"}}
    return _VARIANTS & {item.header[1].text}


def parse(source: str, path: str, *, tokens=None, imported=None, items=None) -> list[Function]:
    from .rust_bindings import shadowed_types
    if items is None:
        items = _items(Cursor(lex(source, "rust") if tokens is None else tokens, "rust"))
    parser_type = _Rust
    if any(i.header[0].text == "fn" and len(i.header) > 2 and i.header[2].text == "<" for i in items):
        from .rust_generics import generic_parser
        parser_type = generic_parser(_Rust, items)
    # Rust allows forward references. Keep module paths distinct and decline
    # ambiguous or conditional definitions, even if one has a literal value.
    constants = {}
    shadowed, aliases = {}, {}
    for item in items:
        aliases.setdefault(item.module, set()).update(shadowed_types(item.header, item.body))
        shadowed.setdefault(item.module, set()).update(_variant_bindings(item))
    # Bindings are module-scoped regardless of source order. A consumer
    # sees just the constant name and cannot detect a shadowed width.
    for item in items:
        if item.header[0].text == "const" and item.header[1].text != "_":
            key = (*item.module, item.header[1].text)
            hidden = any(t.text in aliases[item.module] for t in item.header[3:])
            constants[key] = None if key in constants or hidden else _constant(item)
    results = {"__".join((*i.module, i.header[1].text)): i.header[-1].text.replace("size", "64")
               for i in items if i.header[0].text == "fn" and i.header[-2].text == "->"}
    if imported:
        results.update(imported)
    functions = []
    for module, header, body, public, reason in items:
        if header[0].text != "fn":
            continue
        line = header[0].line
        names = (*module, header[1].text)
        name = "__".join(names)
        try:
            if reason:
                raise Problem(reason)
            if body is None:
                raise Problem("Rust declaration has no function body")
            hidden = aliases[module].intersection(t.text for t in header[2:] + body)
            parser = parser_type(body, module, constants, results, shadowed[module])
            fn = parser.function(name, line, header[2:])
            if hidden:
                raise Problem(f"Rust type binding may shadow {min(hidden)}")
        except RecursionError:
            fn = Function.blocked(name, line, "Rust function nesting is too deep")
        except Problem as exc:
            fn = Function.blocked(name, line, str(exc))
        fn.public = public
        if module:
            fn.origin = "::".join(names)
        functions.append(fn)
    # Byte iteration variables have an i32 carrier in the common emitter.
    # Widen them at a typed call boundary without changing byte expressions
    # elsewhere (e.g. comparisons with a byte literal).
    signatures = {fn.name: fn for fn in functions if getattr(fn, "rust_narrow", None)}
    if signatures:
        for fn in functions:
            for call in ast.walk(ast.Module(fn.body, [])):
                if not isinstance(call, ast.Call) or getattr(call.func, "builtin", False):
                    continue
                callee = signatures.get(call.func.id)
                if callee:
                    for i, ((name, kind), value) in enumerate(zip(callee.params, call.args)):
                        if name in callee.rust_narrow and getattr(value, "rust_byte", False):
                            call.args[i] = _call(kind, value)
    narrow = {fn.name for fn in functions if fn.result in _NARROW}
    if narrow:
        for fn in functions:
            if fn.result in _NARROW:
                fn.rust_narrow_result = fn.result
                fn.result = fn.result[0] + "32"
            # Widening a result is lossless. Using the widened value for
            # narrow arithmetic (e.g. !byte()) could change its meaning.
            for parent in ast.walk(ast.Module(fn.body, [])):
                if (isinstance(parent, ast.Call) and getattr(parent.func, "builtin", False)
                        and parent.func.id in _SCALARS) or isinstance(parent, ast.Compare):
                    continue
                if any(isinstance(n, ast.Call) and not getattr(n.func, "builtin", False)
                       and n.func.id in narrow for n in ast.iter_child_nodes(parent)):
                    fn.reason = "explicitly widen a narrow Rust helper result before computing with it"
                    fn.params, fn.result, fn.body = [], "", []
                    break
    return functions


def _items(c: Cursor, module: tuple[str, ...] = (), visible: bool = True,
           blocked: str = "") -> list[_Item]:
    """Isolate each item before parsing its signature, so a refusal stays local."""
    result = []
    while c.peek():
        reason = blocked
        while c.accept("#"):
            inner = c.accept("!")
            attr = c.group("[", "]")
            if attr and attr[0].text not in _INERT:
                reason = f"unsupported Rust attribute #[{attr[0].text}]"
                if inner:
                    blocked = reason
        if not c.peek():
            break
        foreign = False
        public = c.accept("pub")
        if public and c.peek() == "(":
            c.group("(", ")")
            public = False
        while c.peek() in {"const", "async", "unsafe", "extern"}:
            if c.peek() == "const" and c.peek(2) in {":", "#"}:
                break
            modifier = c.take()
            if modifier != "const":
                reason = f"unsupported Rust {modifier} item"
            if modifier == "extern":
                foreign = True
                if c.peek().startswith('"'):
                    c.take()
        kind = c.peek()
        start = c.i
        # A signature may contain tuple types, arrays, function pointers or
        # attributes. Braces and semicolons in these groups do not end an item.
        while c.peek() and c.peek() not in {"{", ";"}:
            if c.peek() == "(":
                c.group("(", ")")
            elif c.peek() == "[":
                c.group("[", "]")
            elif c.peek() == "}":
                raise c.error("unexpected } in Rust module")
            else:
                c.take()
        header = c.tokens[start:c.i]
        body = None if c.accept(";") else c.group()
        if kind in {"mod", "trait"} and len(header) >= 2:
            result.append(_Item(module, header, body, visible and public, reason))
        if kind in {"fn", "const", "struct", "static", "type", "union", "enum"}:
            # Keep the declared name available for shadow checks even when
            # the item itself cannot be translated.
            if kind == "static" and len(header) > 1 and header[1].text == "mut":
                del header[1]
            if [t.text for t in header[1:3]] == ["r", "#"]:
                del header[1:3]
                reason = "unsupported Rust raw identifier"
            if len(header) < 2 or not header[1].text.isidentifier():
                raise c.error(f"Rust {kind} requires an identifier")
            result.append(_Item(module, header, body, visible and public, reason))
        elif kind == "use" or (foreign and kind == "crate" and len(header) >= 2):
            if body is not None:
                c.take(";")
            result.append(_Item(module, header, body, visible and public, reason))
        elif foreign and not header and body is not None:
            result.extend(_items(Cursor(body, "rust"), module, visible, reason))
        elif body is not None and kind in {"mod", "trait", "impl"}:
            if len(header) < 2:
                raise c.error(f"Rust {kind} requires a name")
            if kind != "mod":
                reason = f"unsupported Rust {kind} method"
            child = header[-1 if kind == "impl" else 1].text
            result.extend(_items(Cursor(body, "rust"), (*module, child), visible and public, reason))
    return result


def _byte_literal(c: Cursor) -> int:
    c.take("b")
    text = c.take()[1:-1]
    escapes = {r"\0": 0, r"\t": 9, r"\n": 10, r"\r": 13, r"\\": 92, r"\'": 39, r'\"': 34}
    if text in escapes:
        return escapes[text]
    if len(text) == 1 and " " <= text <= "~" and text not in {"'", "\\"}:
        return ord(text)
    if len(text) == 4 and text.startswith("\\x") and all(t in "0123456789abcdefABCDEF" for t in text[2:]):
        return int(text[-2:], 16)
    raise c.error("invalid Rust byte literal")


def _literal(c: Cursor, kind: str) -> int | bool:
    if kind == "u8" and c.peek() == "b" and c.peek(1).startswith("'"):
        return _byte_literal(c)
    if kind == "bool" and c.peek() in {"true", "false"}:
        return c.take() == "true"
    negative = c.accept("-")
    if kind not in _LIMITS or not c.peek()[:1].isdigit() or negative and kind.startswith("u"):
        raise c.error(f"expected a {kind} literal")
    token = c.tokens[c.i]
    c.take()
    text = token.text.removesuffix(kind).rstrip("_") if kind in _NARROW else token.text
    literal = Cursor([Token(text, token.line)], "rust").primary()
    if type(literal.value) is not int or literal.kind not in (None, kind):
        raise c.error(f"expected a {kind} literal")
    n = -literal.value if negative else literal.value
    low, high = _LIMITS[kind]
    if not low <= n <= high:
        raise c.error(f"integer literal outside {kind} range")
    return n


def _constant(item: _Item) -> tuple[str, int | bool] | None:
    if item.reason or item.body is not None:
        return None
    c = Cursor(item.header[3:], "rust")
    try:
        kind = c.take() if c.peek() in _NARROW else _type(c)
        c.take("=")
        value = _literal(c, kind)
        return None if c.peek() else (kind, value)
    except Problem:
        return None


def _check_narrow(value: ast.expr, kind: str) -> None:
    """Allow only results with a provable value in the original Rust width."""
    if isinstance(value, ast.IfExp):
        _check_narrow(value.body, kind)
        _check_narrow(value.orelse, kind)
        return
    if kind == "u8" and isinstance(value, ast.Subscript):
        return  # The emitter only accepts a subscript of a borrowed byte slice.
    negative = isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub)
    literal = value.operand if negative else value
    if (isinstance(literal, ast.Constant) and type(literal.value) is int
            and literal.kind in (None, kind)):
        n = -literal.value if negative else literal.value
        low, high = _NARROW[kind]
        if low <= n <= high:
            literal.kind = None  # Emit the checked value at the public width.
            return
    raise Problem(f"cannot prove Rust result fits {kind} without narrowing")


def _type(c: Cursor) -> str:
    if c.accept("&"):
        lifetime = c.take() if c.peek().startswith("'") else ""
        if c.accept("str"):
            if lifetime == "'static":
                raise c.error("a borrowed input cannot provide a static Rust string")
            return "utf8"
        if c.peek() != "[" or [t.text for t in c.group("[", "]")] != ["u8"]:
            raise c.error("only read-only &[u8] and &str references are supported")
        return "bytes"
    kind = c.identifier()
    if kind in {"usize", "isize"}:
        return kind[0] + "64"  # Native Rust input uses 64-bit pointer widths.
    if kind not in _SCALARS:
        raise c.error(f"unsupported Rust type {kind}")
    return kind


def _builtin(name: str) -> ast.Name:
    # A method or cast cannot refer to a same-named free function.
    node = ast.Name(name, ast.Load())
    node.builtin = True
    return node


def _call(name: str, *args: ast.expr) -> ast.Call:
    return ast.Call(_builtin(name), list(args), [])


class _Rust(Cursor):
    def __init__(self, tokens: list[Token], module: tuple[str, ...], constants, results, shadowed):
        super().__init__(tokens, "rust")
        self.module = module
        self.constants = constants
        self.results = results
        self.shadowed = shadowed
        self.types = {}
        self.inferred = {}
        self.byte_views = {}
        self.rhs_start = None
        self.scopes = [{}]
        self.used = set()
        self.reserved = {t.text for t in tokens}
        self.loop_depth = 0
        self.narrow_literals = []
        self.has_reference_read = False

    def function(self, name: str, line: int, signature: list[Token]) -> Function:
        sig = Cursor(signature, "rust")
        if sig.accept("<"):
            if not sig.peek().startswith("'"):
                raise sig.error("generic Rust functions are unsupported")
            sig.take()
            sig.take(">")
        sig.take("(")
        params = []
        narrow = {}
        while sig.peek() != ")":
            mutable = sig.accept("mut")
            local = sig.identifier()
            if local in self.used or local == "_":
                raise sig.error("expected a distinct named Rust parameter")
            sig.take(":")
            kind = sig.take() if sig.peek() == "u8" else _type(sig)
            if kind == "u8":
                narrow[local] = kind
            params.append((local, "u32" if kind == "u8" else kind))
            self.types[self._bind(local, mutable)] = kind
            if not sig.accept(","):
                break
        sig.take(")")
        if not sig.accept("->"):
            raise sig.error("Rust function must return a scalar")
        if sig.peek() in {"Option", "Result"}:
            result = tagged_return(sig)
        else:
            result = sig.take() if sig.peek() in _NARROW else _type(sig)
        if sig.peek() or result in {"bytes", "utf8"}:
            raise sig.error("unsupported Rust return type or signature")
        body = self._statements()
        if self.peek():
            raise self.error("unexpected closing brace")
        self._finish(body, True)
        # Byte reads widen to i32 in the emitter. A comparison still works,
        # but e.g. !byte must remain an eight-bit operation.
        for node in ast.walk(ast.Module(body, [])):
            # Rust implements arithmetic for shared integer references, but
            # passing one as a value or casting it requires an explicit '*'.
            if self.has_reference_read and not isinstance(node, (ast.BinOp, ast.UnaryOp)) and any(
                    getattr(child, "rust_ref", False) for child in ast.iter_child_nodes(node)):
                raise self.error("dereference the Rust filter item before using it as a value")
            # Comparisons and &, |, ^ on bytes give the same answer at either width.
            if isinstance(node, ast.Compare) or (isinstance(node, ast.BinOp)
                    and isinstance(node.op, (ast.BitAnd, ast.BitOr, ast.BitXor))):
                pair = (node.left, node.comparators[0] if isinstance(node, ast.Compare) else node.right)
                if any(self._kind(side) == "u8" for side in pair):
                    for side in pair:
                        if isinstance(side, ast.Constant):
                            _check_narrow(side, "u8")
                    continue
            if isinstance(node, (ast.BinOp, ast.UnaryOp)) and self._kind(node) in _NARROW:
                raise self.error("explicitly widen narrow Rust values before arithmetic")
        if result in _NARROW:
            for node in ast.walk(ast.Module(body, [])):
                if isinstance(node, ast.Return):
                    if result == "u8" and isinstance(node.value, ast.Name) and self._kind(node.value) == "u8":
                        if node.value.id not in narrow:
                            node.value = _call("u32", node.value)
                    else:
                        _check_narrow(node.value, result)
        if any(n.kind for n in self.narrow_literals):
            raise self.error("use narrow literals in return values, byte comparisons or byte masks")
        fn = Function(name, params, result, body, line)
        if narrow:
            fn.rust_narrow = narrow
        return fn

    def _fresh(self, stem: str) -> str:
        n = 1
        while f"{stem}_{n}" in self.used or f"{stem}_{n}" in self.reserved:
            n += 1
        name = f"{stem}_{n}"
        self.used.add(name)
        return name

    def _bind(self, local: str, mutable: bool, reference: int = 0) -> str:
        # Name the new binding only after reading its initializer. Rust permits
        # e.g. let x = x + 1, including inside a branch where x must not escape.
        if local != "_" and (*self.module, local) in self.constants:
            raise self.error(f"Rust binding conflicts with constant {local}")
        name = local
        if name in self.used or name == "_":
            name = self._fresh(local)
        else:
            self.used.add(name)
        self.scopes[-1][local] = (name, mutable, reference)
        return name

    def _lookup(self, name: str) -> tuple[str, bool, int]:
        for scope in reversed(self.scopes):
            if name in scope and name != "_":
                return scope[name]
        raise self.error(f"unknown Rust binding {name!r}")

    def _statements(self) -> list[ast.stmt]:
        body = []
        while self.peek() not in {"", "}"}:
            body.extend(self.statement())
        return body

    def block(self) -> list[ast.stmt]:
        self.take("{")
        self.scopes.append({})
        body = self._statements()
        self.scopes.pop()
        self.take("}")
        return body or [ast.Pass()]

    def _finish(self, body: list[ast.stmt], tail: bool) -> None:
        """Promote a value only on the final path of a function body."""
        for i, node in enumerate(body):
            final = tail and i == len(body) - 1
            if isinstance(node, ast.Expr):
                if not final:
                    raise self.error("discarded Rust value expression")
                body[i] = ast.Return(node.value)
            elif isinstance(node, ast.If):
                self._finish(node.body, final)
                self._finish(node.orelse, final)

    def _if(self) -> ast.If:
        self.take("if")
        condition = self.expr()
        then = self.block()
        other = []
        if self.accept("else"):
            other = [self._if()] if self.peek() == "if" else self.block()
        return ast.If(condition, then, other)

    def _starts_iterator(self) -> bool:
        if self.peek(1) != ".":
            return False
        if self.peek(2) == "as_bytes" and self.peek(5) == ".":
            return self.peek(6) in {"iter", "into_iter"}
        return self.peek(2) in {"iter", "into_iter", "bytes"}

    def _byte_iterator(self) -> tuple[str, int]:
        """Resolve the byte source and borrow depth of one iterator item."""
        source, _, _ = self._lookup(self.identifier())
        kind = self.types.get(source)
        self.take(".")
        if kind == "utf8" and self.accept("as_bytes"):
            self.take("(")
            self.take(")")
            self.take(".")
            kind = "bytes"
        method = self.identifier()
        if kind == "utf8" and method == "bytes":
            refs = 0
        elif kind == "bytes" and method in {"iter", "into_iter"}:
            refs = 1
        else:
            raise self.error("use .bytes() on a string or .iter() on a byte slice")
        self.take("(")
        self.take(")")
        return self.byte_views.get(source, source), refs

    def _loop_iterator(self, destructure: bool, indexed: bool) -> tuple[ast.Name, bool]:
        name, refs = self._byte_iterator()
        if self.peek() == "." and self.peek(1) in {"copied", "cloned"}:
            if not refs:
                raise self.error(".copied() and .cloned() require borrowed byte items")
            self.take(".")
            self.take()
            self.take("(")
            self.take(")")
            refs = 0
        if destructure and not refs:
            raise self.error("cannot match a byte value with a reference pattern")
        if indexed:
            self.take(".")
            self.take("enumerate")
            self.take("(")
            self.take(")")
        elif self.peek() == "." and self.peek(1) == "enumerate":
            raise self.error("use an (index, byte) pattern with .enumerate()")
        return ast.Name(name, ast.Load()), destructure or not refs

    def _loop(self) -> ast.stmt:
        kind = self.take()
        binding = index = None
        if kind == "for":
            if self.accept("("):
                index = self.identifier()
                self.take(",")
            copied = self.accept("&")
            local = self.identifier()
            if index is not None:
                self.accept(",")
                self.take(")")
                if index == local and local != "_":
                    raise self.error("enumerate requires distinct Rust index and byte bindings")
            self.take("in")
            if self._starts_iterator():
                items, copied = self._loop_iterator(copied, index is not None)
            else:
                if index is not None:
                    raise self.error("use .enumerate() on a byte iterator")
                items = self.expr()
                if self._kind(items) == "utf8":
                    raise self.error("use .bytes() to iterate over a Rust string")
            if self.peek() in {"..", "..="}:
                if index is not None or copied:
                    raise self.error("use one value binding for a Rust range")
                op = "range_inclusive" if self.take() == "..=" else "range"
                items = _call(op, items, self.expr())
                copied = True
            elif not isinstance(items, ast.Name):
                raise self.error("expected a Rust range or byte slice")
            self.scopes.append({})
            if index == "_":
                index = None  # No position needed, keep the direct byte loop.
            if index is not None:
                index = self._bind(index, False)
                self.types[index] = "u64"
            binding = ast.Name(self._bind(local, False, not copied), ast.Store())
            self.types[binding.id] = ("u8" if isinstance(items, ast.Name) else
                                      self._kind(items.args[0]) or self._kind(items.args[1]) or "i32")
        else:
            test = self.expr() if kind == "while" else ast.Constant(True)
        self.loop_depth += 1
        body = self.block()
        self.loop_depth -= 1
        self._finish(body, False)
        if binding is not None:
            self.scopes.pop()
            if index is not None:
                # Both iterators count bytes, including UTF-8 continuation bytes.
                # The range advances the usize index even after a continue.
                if local != "_":
                    item = ast.Subscript(items, self._read(index), ast.Load())
                    body.insert(0, ast.Assign([binding], item))
                binding = ast.Name(index, ast.Store())
                items = _call("range", _call("len", items))
            return ast.For(binding, items, body, [])
        return ast.While(test, body, [])

    def _rhs(self, setup: list[ast.stmt]) -> ast.expr:
        # Hoist a leading reduction or match only. A nested expression might
        # be short-circuited or depend on a previous operation.
        self.rhs_start, self.rhs_setup = self.i, setup
        return self.expr()

    def statement(self) -> list[ast.stmt]:
        self.inferred.clear()
        setup = []
        if self.accept(";"):
            return []
        if self.accept("let"):
            mutable = self.accept("mut")
            local = self.identifier()
            kind = _type(self) if self.accept(":") else None
            self.take("=")
            value = self._rhs(setup)
            self.take(";")
            target = ast.Name(self._bind(local, mutable), ast.Store())
            if getattr(value, "rust_bytes", False):
                if mutable or kind not in {None, "bytes"}:
                    raise self.error("borrow the UTF-8 bytes as an immutable &[u8]")
                # A shared view aliases the parameter for the entire borrow.
                self.byte_views[target.id] = value.id
                self.types[target.id] = "bytes"
                return setup
            self.types[target.id] = kind or self._kind(value)
            if kind:
                return [*setup, ast.AnnAssign(target, ast.Name(kind, ast.Load()), value, 1)]
            return [*setup, ast.Assign([target], value)]
        if self.peek() in {"if", "{"}:
            body = [self._if()] if self.peek() == "if" else self.block()
            if self.accept(";"):
                self._finish(body, False)
            return body
        if self.peek() in {"while", "loop", "for"}:
            return [self._loop()]
        if self.peek() in {"break", "continue"}:
            if not self.loop_depth:
                raise self.error("loop control outside a Rust loop")
            node = ast.Break() if self.take() == "break" else ast.Continue()
            self.end()
            return [node]
        if self.accept("return"):
            value = self._rhs(setup)
            self.end()
            return [*setup, ast.Return(value)]
        if self.peek(1) == "=" or self.peek(1) in ASSIGN:
            name, mutable, _ = self._lookup(self.identifier())
            if not mutable:
                raise self.error(f"cannot update immutable Rust binding {name!r}")
            if self.types.get(name) == "utf8":
                raise self.error("string inputs are read-only")
            if self.types.get(name) in _NARROW:
                raise self.error("explicitly widen a narrow Rust binding before updating it")
            target = ast.Name(name, ast.Store())
            op = self.take()
            value = self._rhs(setup)
            self.end()
            if op == "=":
                return [*setup, ast.Assign([target], value)]
            return [*setup, ast.AugAssign(target, ASSIGN[op](), value)]
        value = self._rhs(setup)
        if self.peek() not in {"", "}"}:
            raise self.error("expected a Rust tail value or return statement")
        return [*setup, ast.Expr(value)]

    def _callee(self, path: list[str]) -> ast.Name:
        if path[:-1] in (["std", "cmp"], ["core", "cmp"]) and path[-1] in {"min", "max"}:
            return _builtin(path[-1])
        if len(path) == 2 and path[0] in _SCALARS | {"usize", "isize"} and path[1] == "from":
            return _builtin(path[0].replace("size", "64"))
        return ast.Name("__".join(self._path(path)), ast.Load())

    def _path(self, path: list[str]) -> tuple[str, ...]:
        prefix = self.module
        if path[0] == "crate":
            prefix = ()
            path.pop(0)
        elif path[0] == "self":
            path.pop(0)
        else:
            while path and path[0] == "super":
                if not prefix:
                    raise self.error("Rust path escapes the current module tree")
                prefix = prefix[:-1]
                path.pop(0)
        if not path:
            raise self.error("expected a Rust path")
        return (*prefix, *path)

    def _kind(self, node: ast.expr) -> str | None:
        """Find a match subject's type. The emitter still checks all operands."""
        if isinstance(node, ast.Name):
            if getattr(node, "rust_bytes", False):
                return "bytes"
            return self.types.get(node.id)
        if isinstance(node, ast.Constant):
            if type(node.value) is float:
                return "f64"
            return "bool" if type(node.value) is bool else node.kind
        if isinstance(node, (ast.Compare, ast.BoolOp)):
            return "bool"
        if isinstance(node, ast.UnaryOp):
            return self._kind(node.operand)
        if isinstance(node, ast.BinOp):
            if node not in self.inferred:
                self.inferred[node] = self._kind(node.left) or self._kind(node.right)
            return self.inferred[node]
        if isinstance(node, ast.IfExp):
            return self._kind(node.body) or self._kind(node.orelse)
        if isinstance(node, ast.Subscript):
            return "u8"
        if isinstance(node, ast.Call):
            name = node.func.id
            if not getattr(node.func, "builtin", False):
                return self.results.get(name)
            if name == "unsigned_abs":
                return node.rust_result
            if name in {"__variant_try", "__variant_unwrap_or"}:
                return "i32"
            if name in {"len", "__utf8_count"}:
                return "u64"
            if name in _SCALARS:
                return name
            if node.args:
                return self._kind(node.args[0])
        return None

    def _bound(self, kind: str) -> int | bool:
        if (not self.peek().isidentifier() or self.peek() in {"true", "false"}
                or self.peek() == "b" and self.peek(1).startswith("'")):
            return _literal(self, kind)
        path = [self.identifier()]
        while self.accept("::"):
            path.append(self.identifier())
        const = self.constants.get(self._path(path))
        if not const or const[0] != kind:
            raise self.error(f"expected a literal or known {kind} constant in Rust match")
        return const[1]

    def _pattern(self, subject: ast.Name, kind: str) -> ast.expr:
        lower = None if self.peek() in {"..", "..="} else self._bound(kind)
        if self.peek() not in {"..", "..="}:
            return ast.Compare(subject, [ast.Eq()], [ast.Constant(lower)])
        inclusive = self.take() == "..="
        if kind == "bool":
            raise self.error("boolean Rust match ranges are unsupported")
        tests = []
        if lower is not None:
            tests.append(ast.Compare(subject, [ast.GtE()], [ast.Constant(lower)]))
        if inclusive or lower is None or self.peek() not in {"|", "=>"}:
            upper = self._bound(kind)
            if lower is not None and (lower > upper or lower == upper and not inclusive):
                raise self.error("empty Rust match range")
            tests.append(ast.Compare(subject, [ast.LtE() if inclusive else ast.Lt()], [ast.Constant(upper)]))
        return tests[0] if len(tests) == 1 else ast.BoolOp(ast.And(), tests)

    def _match(self) -> ast.expr:
        setup = self.rhs_setup if self.i == self.rhs_start else None
        self.take("match")
        subject = self.expr()
        kind = self._kind(subject)
        if kind != "bool" and kind not in _LIMITS:
            raise self.error("Rust match requires a known integer or boolean subject type")
        if not isinstance(subject, ast.Name):
            if setup is None:
                raise self.error("bind this nested Rust match subject to a local first")
            name = self._bind("_", False)
            setup.append(ast.Assign([ast.Name(name, ast.Store())], subject))
            subject = ast.Name(name, ast.Load())
        self.take("{")
        arms = []
        booleans = set()
        while not self.accept("}"):
            if arms and arms[-1][0] is None:
                raise self.error("Rust match wildcard must be last")
            self.accept("|")
            test = None
            if not self.accept("_"):
                patterns = [self._pattern(subject, kind)]
                while self.accept("|"):
                    patterns.append(self._pattern(subject, kind))
                if kind == "bool":
                    booleans.update(p.comparators[0].value for p in patterns)
                test = patterns[0] if len(patterns) == 1 else ast.BoolOp(ast.Or(), patterns)
            if self.peek() == "if":
                raise self.error("unsupported Rust match guard")
            self.take("=>")
            braced = self.accept("{")
            value = self.expr()
            if braced:
                self.take("}")
            arms.append((test, value))
            if not self.accept(",") and not braced and self.peek() != "}":
                raise self.error("expected ',' between Rust match arms")
        if not arms or (arms[-1][0] is not None and len(booleans) != 2):
            raise self.error("Rust match requires a final wildcard or both boolean values")
        _, result = arms.pop()
        for test, value in reversed(arms):
            result = ast.IfExp(test, value, result)
        return result

    def _closure(self, item: str, refs: int, total: str | None = None) -> ast.expr:
        """Bind exactly the references the iterator passes to this callback."""
        self.take("|")
        scope = {}
        if total:
            scope[self.identifier()] = (total, False, 0)
            self.take(",")
        if self.peek() in {"&", "&&"}:
            refs -= len(self.take())
        name = self.identifier()
        if refs < 0 or name in scope:
            raise self.error("invalid Rust iterator closure parameter")
        scope[name] = (item, False, refs)
        if any((*self.module, key) in self.constants for key in scope):
            raise self.error("Rust iterator closure requires a binding, not a constant")
        self.take("|")
        self.scopes.append(scope)
        braced = self.accept("{")
        value = self.expr()
        if braced:
            self.take("}")
        self.scopes.pop()
        self.accept(",")
        self.take(")")
        return value

    def _starts_range(self) -> bool:
        """Look through one pair of parentheses without consuming the bounds."""
        probe = Cursor(self.tokens, "rust")
        probe.i = self.i
        tokens = probe.group("(", ")")
        return probe.peek() == "." and any(t.text in {"..", "..="} for t in tokens)

    def _reduction(self) -> ast.expr:
        """Fuse a byte or integer range pipeline at its original statement."""
        setup = self.rhs_setup
        if self.accept("("):
            start = self.expr()
            if self.peek() not in {"..", "..="}:
                raise self.error("expected a Rust range")
            op = "range_inclusive" if self.take() == "..=" else "range"
            end = self.expr()
            self.take(")")
            item_kind = self._kind(start) or self._kind(end) or "i32"
            if item_kind not in _INT or self._kind(end) not in (None, item_kind):
                raise self.error("Rust range requires matching full-width integer bounds")
            source, refs = _call(op, start, end), 0
        else:
            name, refs = self._byte_iterator()
            source, item_kind = ast.Name(name, ast.Load()), "u8"
        self.take(".")
        binding = item = self._fresh("item")
        self.types[binding] = item_kind
        body = []
        mapped = None
        while self.peek() in {"copied", "cloned", "filter", "map"}:
            method = self.take()
            self.take("(")
            if method == "map":
                if not refs and self.peek() in _SCALARS | {"usize", "isize"}:
                    item_kind = _type(self)
                    self.take("::")
                    self.take("from")
                    self.take(")")
                    value = _call(item_kind, ast.Name(item, ast.Load()))
                else:
                    value = self._closure(item, refs)
                    item_kind = self._kind(value)
                if item_kind not in _INT:
                    raise self.error("Rust map requires a full-width integer result")
                refs = 0
                if self.peek(1) == "sum":
                    mapped = value
                else:
                    # Evaluate each map once, including when a later filter
                    # discards its value or uses the mapped item twice.
                    item = self._fresh("mapped")
                    self.types[item] = item_kind
                    body.append(ast.Assign([ast.Name(item, ast.Store())], value))
            elif method == "filter":
                predicate = self._closure(item, refs + 1)
                body.append(ast.If(ast.UnaryOp(ast.Not(), predicate), [ast.Continue()], []))
            else:
                if not refs:
                    raise self.error("expected a borrowed byte before copying")
                refs = 0
                self.take(")")
            self.take(".")

        total = self._fresh("total")
        write = ast.Name(total, ast.Store())
        read = ast.Name(total, ast.Load())
        method = self.identifier()
        if method == "sum":
            value, kind = mapped or ast.Name(item, ast.Load()), item_kind
            if self.accept("::"):
                self.take("<")
                if _type(self) != kind:
                    raise self.error("Rust sum type differs from mapped item")
                self.take(">")
            self.take("(")
            self.take(")")
            initial = ast.Constant(0)
            body.append(ast.AugAssign(write, ast.Add(), value))
        elif method == "fold":
            self.take("(")
            initial = self.expr()
            self.take(",")
            self.types[total] = self._kind(initial)
            value = self._closure(item, refs, total)
            kind = self.types[total] or self._kind(value)
            body.append(ast.Assign([write], value))
        elif method == "count":
            self.take("(")
            self.take(")")
            if not body and isinstance(source, ast.Name):
                return _call("len", source)
            initial, kind = ast.Constant(0), "u64"
            body.append(ast.AugAssign(write, ast.Add(), ast.Constant(1)))
        elif method in {"any", "all"}:
            self.take("(")
            predicate = self._closure(item, refs)
            stop = method == "any"
            test = predicate if stop else ast.UnaryOp(ast.Not(), predicate)
            initial, kind = ast.Constant(not stop), "bool"
            body.append(ast.If(test, [ast.Assign([write], ast.Constant(stop)), ast.Break()], []))
        else:
            raise self.error("expected sum, fold, count, any or all")

        if method not in {"any", "all"} and kind not in _INT:
            raise self.error("Rust reduction requires a known full-width integer, widen the byte first")
        self.types[total] = kind
        setup.append(ast.AnnAssign(write, ast.Name(kind, ast.Load()), initial, 1))
        setup.append(ast.For(ast.Name(binding, ast.Store()), source, body, []))
        return read

    def primary(self) -> ast.expr:
        token = self.peek()
        if token in _VARIANTS:
            if token in self.shadowed or any(token in scope for scope in self.scopes):
                raise self.error(f"shadowed Rust variant {token}")
            self.take()
            if token == "None":
                return _call("__variant_None")
            self.take("(")
            arg = error_message(self.take()) if token == "Err" else self.expr()
            self.accept(",")
            self.take(")")
            return _call("__variant_" + token, arg)
        if self.i == self.rhs_start and ((token.isidentifier() and self._starts_iterator())
                                         or (token == "(" and self._starts_range())):
            return self._reduction()
        if token == "b" and self.peek(1).startswith("'"):
            literal = ast.Constant(_byte_literal(self), kind="u8")
            self.narrow_literals.append(literal)
            return literal
        if token[:1].isdigit() and token.endswith(tuple(_NARROW)):
            kind = next(k for k in _NARROW if token.endswith(k))
            digits = token.removesuffix(kind).rstrip("_")
            literal = Cursor([Token(digits, self.tokens[self.i].line)], "rust").primary()
            if type(literal.value) is not int or literal.kind is not None:
                raise self.error("expected a narrow Rust integer literal")
            self.take()
            literal.kind = kind
            self.narrow_literals.append(literal)
            return literal
        if self.peek() == "match":
            return self._match()
        if self.peek() in {"unsafe", "async", "let", "move"}:
            raise self.error(f"unsupported Rust {self.peek()} expression")
        if self.peek() == "if":
            branch = self._if()

            def value(arm):
                if len(arm) == 1:
                    if isinstance(arm[0], ast.Expr):
                        return arm[0].value
                    if isinstance(arm[0], ast.If):
                        return ast.IfExp(arm[0].test, value(arm[0].body), value(arm[0].orelse))
                raise self.error("Rust if expression requires two simple value arms")

            return value([branch])
        if self.peek() in {"*", "**"}:
            depth = len(self.take())
            name, _, reference = self._lookup(self.identifier())
            if depth != reference:
                raise self.error("dereference the borrowed byte exactly once per reference")
            return self._read(name)
        if self.peek().isidentifier() and self.peek() not in {"true", "false"}:
            path = [self.identifier()]
            while self.accept("::"):
                path.append(self.identifier())
            if self.peek() == "!":
                raise self.error(f"unsupported Rust macro {'::'.join(path)}!")
            if self.peek() == "(":
                if len(path) == 1 and any(path[0] in scope for scope in self.scopes):
                    raise self.error("cannot call a local Rust binding")
                return self._callee(path)
            if len(path) == 2 and path[0] in {"i32", "i64"} and path[1] in {"MIN", "MAX"}:
                low, high = _LIMITS[path[0]]
                return ast.Constant(low if path[1] == "MIN" else high, kind=path[0])
            key = self._path(path.copy())
            if key in self.constants:
                const = self.constants[key]
                if not const:
                    raise self.error(f"unsupported Rust constant {'::'.join(path)}")
                kind, value = const
                literal = ast.Constant(value, kind=None if kind == "bool" else kind)
                if kind in _NARROW:
                    self.narrow_literals.append(literal)
                return literal
            if len(path) != 1:
                raise self.error("expected a known Rust constant or function call")
            name, _, reference = self._lookup(path[0])
            # Integer operands implement arithmetic through one shared
            # reference. In particular, filter passes &Item to its predicate.
            if reference == 1 and self.types.get(name) in _INT:
                value = self._read(name)
                self.has_reference_read = value.rust_ref = True
                return value
            if reference:
                raise self.error("borrowed byte requires *byte or a for &byte pattern")
            if name in self.byte_views:
                view = ast.Name(self.byte_views[name], ast.Load())
                view.rust_bytes = True
                return view
            return self._read(name)
        return super().primary()

    def _read(self, name: str) -> ast.Name:
        node = ast.Name(name, ast.Load())
        if self.types.get(name) == "u8":
            node.rust_byte = True
        return node

    def cast(self, value: ast.expr) -> ast.expr:
        self.take("as")
        kind = _type(self)
        if kind in {"bytes", "utf8", "bool"}:
            raise self.error(f"unsupported Rust cast to {kind}")
        if isinstance(value, ast.Constant) and value.kind in _NARROW:
            _check_narrow(value, value.kind)
        return _call(kind, value)

    def postfix(self, value: ast.expr) -> ast.expr:
        if self.peek() == "[" and self._kind(value) == "utf8":
            raise self.error("use .as_bytes() before indexing a Rust string")
        value = super().postfix(value)
        while self.accept("."):
            method = self.identifier()
            self.take("(")
            if method in {"as_bytes", "chars"}:
                if not isinstance(value, ast.Name) or self._kind(value) != "utf8":
                    raise self.error(f".{method}() requires a Rust string parameter")
                self.take(")")
                if method == "as_bytes":
                    value.rust_bytes = True
                    value = super().postfix(value)
                    continue
                self.take(".")
                self.take("count")
                self.take("(")
                value = _call("__utf8_count", value)
            elif method in TESTS:
                value = _call("__variant_" + method, value)
            elif method in {"ok_or", "unwrap_or"}:
                arg = error_message(self.take()) if method == "ok_or" else self.expr()
                self.accept(",")
                value = _call("__variant_" + method, value, arg)
            elif method in {"len", "abs"}:
                value = _call(method, value)
            elif method == "unsigned_abs":
                kind = self._kind(value)
                if kind not in {"i32", "i64"}:
                    raise self.error("unsigned_abs requires a known i32 or i64 receiver")
                value = _call(method, value)
                value.rust_result = "u" + kind[1:]
            elif method == "is_empty":
                value = ast.Compare(_call("len", value), [ast.Eq()], [ast.Constant(0)])
            elif method in {"min", "max"}:
                value = _call(method, value, self.expr())
                self.accept(",")
            elif method in _WRAPPING:
                if self._kind(value) not in _INT:
                    raise self.error("Rust wrapping arithmetic requires a known full-width integer")
                value = ast.BinOp(value, _WRAPPING[method](), self.expr())
                value.rust_wrapping = True
                self.accept(",")
            else:
                raise self.error(f"unsupported Rust method {method!r}")
            self.take(")")
        if self.accept("?"):
            value = _call("__variant_try", value)
        return value
