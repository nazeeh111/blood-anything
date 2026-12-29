"""Specialize pure, single-parameter Rust generics at concrete integer call sites.

Keep the declaration blocked as a standalone API. Inline its expression in the
caller, where the ordinary emitter checks each operation at the selected width.
Arguments must already be values so this cannot repeat or elide a computation.
"""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
from copy import deepcopy

from .core import Problem, require
from .translate_emit import emit, integer
from .translate_tokens import Cursor, Token

_WIDTHS = {"i32", "u32", "i64", "u64"}
_OPS = {"+": "Add", "-": "Sub", "*": "Mul", "/": "Div", "%": "Rem",
        "&": "BitAnd", "|": "BitOr", "^": "BitXor"}
_TRAITS = {**dict.fromkeys(_OPS.values(), "ops"), "Copy": "marker", "Clone": "clone",
           **dict.fromkeys(("Eq", "PartialEq", "Ord", "PartialOrd"), "cmp")}


def _bounds(c, parameter, hidden, imports):
    traits = set()
    while True:
        path = [c.identifier()]
        while c.accept("::"):
            path.append(c.identifier())
        name = path[-1]
        module = _TRAITS.get(name)
        if len(path) == 1:
            known = name not in hidden and (module != "ops" or
                                             name in imports and imports[name] not in hidden)
        else:
            known = (path[0] in {"std", "core"} and path[0] not in hidden
                     and path[1:] == [module, name])
        require(module and known, f"unsupported or shadowed Rust bound {name}")
        if module == "ops":
            for word in ("<", "Output", "=", parameter):
                c.take(word)
            c.accept(",")
            c.take(">")
        traits.add(name)
        if not c.accept("+"):
            break
    return traits


def _signature(item, hidden, imports):
    # Only within this type signature can '>>' close two adjacent type arguments.
    c = Cursor([t for token in item.header[2:] for t in (
        (Token(">", token.line),) * 2 if token.text == ">>" else (token,))], "rust")
    c.take("<")
    parameter = c.identifier()
    require(parameter not in _WIDTHS | {"const", "bool", "_"}, "expected one named type parameter")
    traits = _bounds(c, parameter, hidden, imports) if c.accept(":") else set()
    c.accept(",")
    c.take(">")
    c.take("(")
    names = {}
    while c.peek() != ")":
        name = c.identifier()
        require(name not in names and name != "_", "expected distinct generic parameters")
        names[name] = None
        c.take(":")
        c.take(parameter)
        if not c.accept(","):
            break
    c.take(")")
    c.take("->")
    result = c.take()
    if c.accept("where"):
        c.take(parameter)
        c.take(":")
        traits |= _bounds(c, parameter, hidden, imports)
        c.accept(",")
    require(names and result in (parameter, "bool") and not c.peek(), "expected a homogeneous integer generic")
    if "Ord" in traits:
        traits.update(("PartialOrd", "Eq"))
    if traits & {"PartialOrd", "Eq"}:
        traits.add("PartialEq")
    return list(names), traits, result == "bool"


def _expression(body):
    if body and isinstance(body[0], ast.If) and not body[0].orelse and len(body) > 1:
        return ast.IfExp(body[0].test, _expression(body[0].body), _expression(body[1:]))
    if len(body) == 1:
        stmt = body[0]
        if isinstance(stmt, ast.Return) and stmt.value is not None:
            return stmt.value
        if isinstance(stmt, ast.If):
            return ast.IfExp(stmt.test, _expression(stmt.body), _expression(stmt.orelse))
    raise Problem("generic body must return a single expression or a complete if/else")


def _template(base, item, hidden, imports, kind):
    names, traits, boolean = _signature(item, hidden, imports)
    allowed = {"if", "else", "return", "true", "false", "{", "}", "(", ")", ";", ",", "&&", "||", *names}
    if "Ord" in traits:
        allowed.update((".", "max", "min"))
    operators = {**_OPS, "==": "PartialEq", "!=": "PartialEq",
                 **dict.fromkeys(("<", ">", "<=", ">="), "PartialOrd")}
    for token in item.body:
        op = token.text
        if op not in allowed:
            require(op in operators and operators[op] in traits, f"unsupported generic operation {op!r} or bound")
    line = item.header[0].line
    signature = ["("]
    for name in names:
        signature.extend([name, ":", kind, ","])
    signature.extend([")", "->", "bool" if boolean else kind])
    parser = base(item.body, item.module, {}, {}, set())
    function = parser.function(item.header[1].text, line, [Token(word, line) for word in signature])
    expr = _expression(function.body)
    # Calling a parameter or a hidden helper is outside this primitive subset.
    for node in ast.walk(expr):
        if isinstance(node, ast.Call):
            require(getattr(node.func, "builtin", False) and node.func.id in {"min", "max"},
                    "generic calls require scalar expressions")
    emit(function, {}, {function.name: "generic"}, "rust")
    return names, expr


def _argument(parser, value):
    if isinstance(value, ast.Name):
        kind = parser._kind(value)
        require(kind in _WIDTHS and not getattr(value, "rust_ref", False),
                "generic arguments need full-width integer values")
        return kind
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub):
        value = value.operand
    require(isinstance(value, ast.Constant) and type(value.value) is int and value.kind in _WIDTHS | {None},
            "bind computed generic arguments to typed locals first")
    return value.kind


class _Bind(ast.NodeTransformer):
    def __init__(self, args):
        self.args = args

    def visit_Name(self, node):
        return node if getattr(node, "builtin", False) else self.args[node.id]


def generic_parser(base, items):
    """Return a Rust parser specialized to declarations in this source selection."""
    generics = {(i.module, i.header[1].text): i for i in items if i.header[0].text == "fn"
                and len(i.header) > 3 and i.header[2].text == "<" and not i.header[3].text.startswith("'")}
    if not generics:
        return base
    hidden, imports = defaultdict(set), defaultdict(dict)
    counts = Counter()
    for item in items:
        module = item.module
        words = [t.text for t in item.header]
        if words[0] == "use":
            words.extend(t.text for t in item.body or [])
            if (len(words) == 6 and words[1] in {"std", "core"} and words[2:5] == ["::", "ops", "::"]
                    and _TRAITS.get(words[-1]) == "ops"):
                imports[module][words[-1]] = words[1]
            else:
                hidden[module].update(words)
        else:
            counts[module, words[1]] += 1
            hidden[module].add(words[1])

    cache = {}

    class Concrete(base):
        expanded = 0

        def function(self, name, line, signature):
            if len(signature) > 1 and signature[0].text == "<" and not signature[1].text.startswith("'"):
                raise Problem("select a concrete caller of a Rust generic")
            return super().function(name, line, signature)

        def primary(self):
            key = self.module, self.peek()
            if key not in generics or self.peek(1) not in ("(", "::"):
                return super().primary()
            item, name = generics[key], self.take()
            scope = hidden[self.module]
            require(not item.reason and item.body and counts[key] == 1 and "*" not in scope
                    and not any(name in s for s in self.scopes), f"ambiguous or unsupported Rust generic {name}")
            explicit = None
            if self.accept("::"):
                self.take("<")
                explicit = self.identifier()
                require(explicit in _WIDTHS, "expected a concrete i32, u32, i64 or u64")
                self.accept(",")
                self.take(">")
            self.take("(")
            args = []
            while self.peek() != ")":
                args.append(self.expr())
                if not self.accept(","):
                    break
            self.take(")")
            kinds = {explicit, *(_argument(self, arg) for arg in args)} - {None}
            require(len(kinds) == 1, f"ambiguous or conflicting Rust integer widths in {name}")
            kind, = kinds
            # Bound expansion from many invocations of a large helper.
            self.expanded += len(item.body)
            require(self.expanded <= 32768, "generic expansion too large for one caller")
            if (key, kind) not in cache:
                cache[key, kind] = _template(base, item, scope, imports[self.module], kind)
            names, expression = cache[key, kind]
            require(len(args) == len(names), f"wrong argument count for {name}")
            for value in args:
                if not isinstance(value, ast.Name):
                    literal = value if isinstance(value, ast.Constant) else value.operand
                    require(literal is value or kind.startswith("i"), "cannot negate unsigned generic argument")
                    integer(literal.value if value is literal else -literal.value, kind)
                    literal.kind = kind
            return _Bind(dict(zip(names, args))).visit(deepcopy(expression))

    return Concrete
