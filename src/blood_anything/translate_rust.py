"""Read scalar Rust functions and borrowed byte slices without running Rust."""
from __future__ import annotations

import ast

from .core import Problem
from .translate_tokens import ASSIGN, Cursor, Token, lex
from .translation import Function


_NARROW = {"i8": (-128, 127), "u8": (0, 255), "i16": (-32768, 32767), "u16": (0, 65535)}
_SCALARS = {"i32", "u32", "i64", "u64", "f64", "bool"}
_INERT = {"allow", "warn", "deny", "forbid", "inline", "cold", "doc", "must_use", "deprecated"}


def parse(source: str, path: str) -> list[Function]:
    functions = _items(Cursor(lex(source, "rust"), "rust"))
    narrow = {fn.name for fn in functions if fn.result in _NARROW}
    if narrow:
        for fn in functions:
            if fn.result in _NARROW:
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
           blocked: str = "") -> list[Function]:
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
        if kind == "fn":
            if len(header) < 2 or not header[1].text.isidentifier():
                raise c.error("Rust function requires an identifier")
            line = header[0].line
            names = (*module, header[1].text)
            name = "__".join(names)
            try:
                if reason:
                    raise Problem(reason)
                if body is None:
                    raise Problem("Rust declaration has no function body")
                fn = _Rust(body, module).function(name, line, header[2:])
            except RecursionError:
                fn = Function.blocked(name, line, "Rust function nesting is too deep")
            except Problem as exc:
                fn = Function.blocked(name, line, str(exc))
            fn.public = visible and public
            if module:
                fn.origin = "::".join(names)
            result.append(fn)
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
        if c.peek().startswith("'"):
            c.take()
        if c.peek() != "[" or [t.text for t in c.group("[", "]")] != ["u8"]:
            raise c.error("only read-only &[u8] references are supported")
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
    def __init__(self, tokens: list[Token], module: tuple[str, ...]):
        super().__init__(tokens, "rust")
        self.module = module
        self.scopes = [{}]
        self.used = set()
        self.reserved = {t.text for t in tokens}
        self.loop_depth = 0
        self.narrow_literals = []

    def function(self, name: str, line: int, signature: list[Token]) -> Function:
        sig = Cursor(signature, "rust")
        if sig.accept("<"):
            if not sig.peek().startswith("'"):
                raise sig.error("generic Rust functions are unsupported")
            sig.take()
            sig.take(">")
        sig.take("(")
        params = []
        while sig.peek() != ")":
            mutable = sig.accept("mut")
            local = sig.identifier()
            if local in self.used or local == "_":
                raise sig.error("expected a distinct named Rust parameter")
            sig.take(":")
            kind = _type(sig)
            params.append((local, kind))
            self._bind(local, mutable)
            if not sig.accept(","):
                break
        sig.take(")")
        if not sig.accept("->"):
            raise sig.error("Rust function must return a scalar")
        result = sig.take() if sig.peek() in _NARROW else _type(sig)
        if sig.peek() or result == "bytes":
            raise sig.error("unsupported Rust return type or signature")
        body = self._statements()
        if self.peek():
            raise self.error("unexpected closing brace")
        self._finish(body, True)
        if result in _NARROW:
            for node in ast.walk(ast.Module(body, [])):
                if isinstance(node, ast.Return):
                    _check_narrow(node.value, result)
        if any(n.kind for n in self.narrow_literals):
            raise self.error("narrow Rust literals are only supported as direct return values")
        return Function(name, params, result, body, line)

    def _bind(self, local: str, mutable: bool, reference: bool = False) -> str:
        # Name the new binding only after reading its initializer. Rust permits
        # e.g. let x = x + 1, including inside a branch where x must not escape.
        name = local
        if name in self.used or name == "_":
            n = 1
            while f"{local}_{n}" in self.used or f"{local}_{n}" in self.reserved:
                n += 1
            name = f"{local}_{n}"
        self.scopes[-1][local] = (name, mutable, reference)
        self.used.add(name)
        return name

    def _lookup(self, name: str) -> tuple[str, bool, bool]:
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

    def _loop(self) -> ast.stmt:
        kind = self.take()
        binding = None
        if kind == "for":
            copied = self.accept("&")
            local = self.identifier()
            self.take("in")
            if self.peek(1) == "." and self.peek(2) in {"iter", "into_iter"}:
                name, _, _ = self._lookup(self.identifier())
                items = ast.Name(name, ast.Load())
                self.take(".")
                self.take()
                self.take("(")
                self.take(")")
                if self.accept("."):
                    if self.take() not in {"copied", "cloned"} or copied:
                        raise self.error("expected .copied() on a borrowed byte iterator")
                    self.take("(")
                    self.take(")")
                    copied = True
            else:
                items = self.expr()
            if self.peek() in {"..", "..="}:
                if copied:
                    raise self.error("cannot destructure a range index by reference")
                op = "range_inclusive" if self.take() == "..=" else "range"
                items = _call(op, items, self.expr())
                copied = True
            elif not isinstance(items, ast.Name):
                raise self.error("expected a Rust range or byte slice")
            self.scopes.append({})
            binding = ast.Name(self._bind(local, False, not copied), ast.Store())
        else:
            test = self.expr() if kind == "while" else ast.Constant(True)
        self.loop_depth += 1
        body = self.block()
        self.loop_depth -= 1
        self._finish(body, False)
        if binding is not None:
            self.scopes.pop()
            return ast.For(binding, items, body, [])
        return ast.While(test, body, [])

    def statement(self) -> list[ast.stmt]:
        if self.accept(";"):
            return []
        if self.accept("let"):
            mutable = self.accept("mut")
            local = self.identifier()
            kind = _type(self) if self.accept(":") else None
            self.take("=")
            value = self.expr()
            self.take(";")
            target = ast.Name(self._bind(local, mutable), ast.Store())
            if kind:
                return [ast.AnnAssign(target, ast.Name(kind, ast.Load()), value, 1)]
            return [ast.Assign([target], value)]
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
            value = self.expr()
            self.end()
            return [ast.Return(value)]
        if self.peek(1) == "=" or self.peek(1) in ASSIGN:
            name, mutable, _ = self._lookup(self.identifier())
            if not mutable:
                raise self.error(f"cannot update immutable Rust binding {name!r}")
            target = ast.Name(name, ast.Store())
            op = self.take()
            value = self.expr()
            self.end()
            if op == "=":
                return [ast.Assign([target], value)]
            return [ast.AugAssign(target, ASSIGN[op](), value)]
        value = self.expr()
        if self.peek() not in {"", "}"}:
            raise self.error("expected a Rust tail value or return statement")
        return [ast.Expr(value)]

    def _callee(self, path: list[str]) -> ast.Name:
        if path[:-1] in (["std", "cmp"], ["core", "cmp"]) and path[-1] in {"min", "max"}:
            return _builtin(path[-1])
        if len(path) == 2 and path[0] in _SCALARS and path[1] == "from":
            return _builtin(path[0])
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
            raise self.error("expected a Rust function path")
        return ast.Name("__".join((*prefix, *path)), ast.Load())

    def primary(self) -> ast.expr:
        token = self.peek()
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
        if self.peek() in {"match", "unsafe", "async", "let", "move"}:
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
        if self.accept("*"):
            name, _, reference = self._lookup(self.identifier())
            if not reference:
                raise self.error("only borrowed byte iteration supports dereferencing")
            return ast.Name(name, ast.Load())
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
            if len(path) != 1:
                raise self.error("only calls are supported for Rust paths")
            name, _, reference = self._lookup(path[0])
            if reference:
                raise self.error("borrowed byte requires *byte or a for &byte pattern")
            return ast.Name(name, ast.Load())
        return super().primary()

    def cast(self, value: ast.expr) -> ast.expr:
        self.take("as")
        kind = _type(self)
        if kind in {"bytes", "bool"}:
            raise self.error(f"unsupported Rust cast to {kind}")
        return _call(kind, value)

    def postfix(self, value: ast.expr) -> ast.expr:
        value = super().postfix(value)
        while self.accept("."):
            method = self.identifier()
            self.take("(")
            if method in {"len", "abs"}:
                value = _call(method, value)
            elif method == "is_empty":
                value = ast.Compare(_call("len", value), [ast.Eq()], [ast.Constant(0)])
            elif method in {"min", "max"}:
                value = _call(method, value, self.expr())
                self.accept(",")
            else:
                raise self.error(f"unsupported Rust method {method!r}")
            self.take(")")
        return value
