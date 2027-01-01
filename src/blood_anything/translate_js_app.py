"""Recognize a pure Node command and lower only its argv/stdout boundary."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .core import require
from .translate_js import _JS, parse
from .translate_links import _relative
from .translate_text import string_literal
from .translate_tokens import Cursor, _number, lex

ENTRY = "ba_command_entry"
_RESERVED = {
    "console", "process", "String", "Number", "Math", "arguments", "eval", "undefined",
    "NaN", "Infinity", "async", "await", "break", "case", "catch", "class",
    "const", "continue", "debugger", "default", "delete", "do", "else", "enum",
    "export", "extends", "false", "finally", "for", "function", "if", "implements",
    "import", "in", "instanceof", "interface", "let", "new", "null", "package",
    "private", "protected", "public", "return", "static", "super", "switch", "this",
    "throw", "true", "try", "typeof", "var", "void", "while", "with",
    "yield",
}
_TRIVIA = re.compile(r"(?:\s+|//[^\n]*|/\*.*?\*/)*", re.DOTALL)


@dataclass(frozen=True)
class Command:
    source: str
    params: list[str]
    name: str = ENTRY


class _Command(Cursor):
    def expect(self, words):
        for word in words.split():
            self.take(word)

    def bind(self, names, name):
        if name in names or name in _RESERVED:
            raise self.error(f"duplicate or reserved command binding {name!r}")
        names.add(name)
        return name

    def arrow(self, names, constants):
        """Consume exactly one synchronous arrow. Leave subsequent statements visible."""
        parser = _JS(self.tokens, self.language, names, constants)
        parser.i = self.i
        grouped = parser.accept("(")
        while not grouped or parser.peek() != ")":
            name = self.bind(parser.parameters, parser.identifier())
            parser.declare(name, True)
            if not grouped:
                break
            parser.annotation()
            if not parser.accept(","):
                break
        if grouped:
            parser.take(")")
            parser.annotation()
        if parser.newline():
            raise parser.error("line break before arrow")
        parser.take("=>")
        # Reuse the expression grammar for ASI. Scanning to the next ';'
        # can swallow a top-level effect following a semicolon-free arrow.
        if parser.peek() == "{":
            parser.block()
        else:
            parser.expr()
        parser.end()
        self.i = parser.i

    def declarations(self, path, *, module=False):
        names, constants = set(), {}
        while self.peek() in {"import", "export", "function", "const", ";"}:
            if not module and self.peek() == "const" and not (
                    self.peek(2) == "=" and (self.peek(3) == "(" or self.peek(4) == "=>")):
                break  # The remaining const declarations must match the exact argv grammar.
            if self.accept(";"):
                continue
            if self.accept("import"):
                self.take("{")
                while True:
                    name = self.identifier()
                    self.bind(names, self.identifier() if self.accept("as") else name)
                    if not self.accept(",") or self.peek() == "}":
                        break
                self.expect("} from")
                if not _relative(path, self.take()):
                    raise self.error("expected a named import from a local JS or TS file")
                self.end()
            else:
                self.accept("export")
                if self.accept("const"):
                    name = self.bind(names, self.identifier())
                    annotated = module and self.language == "typescript" and self.accept(":")
                    if annotated:
                        self.take("number")
                    self.take("=")
                    if not annotated and (self.peek() == "(" or self.peek(1) == "=>"):
                        self.arrow(names, constants)
                        continue
                    if not module:
                        raise self.error("expected a named arrow helper")
                    value = self.take()
                    try:
                        constants[name] = _number(value, self.language).value
                    except ValueError:
                        raise self.error("expected a numeric literal constant") from None
                    self.end()
                    continue
                self.take("function")
                self.bind(names, self.identifier())
                self.group("(", ")")
                if self.language == "typescript" and self.accept(":"):
                    self.identifier()
                self.group()
        return names

    def destructure(self, names, alias):
        # Node prepends the executable and script paths. An unsliced
        # destructuring declaration must skip exactly those two slots.
        full = self.accept(",")
        if full:
            self.take(",")
        args = {}
        while True:
            name = self.bind(names, self.identifier())
            self.take("=")
            if string_literal(self.take()).value != "":
                raise self.error("use an empty string as the argv default")
            args[name] = "utf16"
            if not self.accept(",") or self.peek() == "]":
                break
        self.expect("] =")
        if full:
            self.expect("process . argv")
        elif alias:
            self.take(alias)
        else:
            self.expect("process . argv . slice ( 2 )")
        self.end()
        return args

    def arguments(self, names):
        args, alias = {}, None
        while self.accept("const"):
            if not args and self.accept("["):
                args = self.destructure(names, alias)
                continue
            name = self.bind(names, self.identifier())
            annotation = self.identifier() if self.language == "typescript" and self.accept(":") else None
            if annotation == "string" and self.accept("["):
                self.take("]")
                annotation = "string[]"
            self.take("=")
            number = self.accept("Number")
            if number:
                self.take("(")
            if alias and self.accept(alias):
                index = len(args)
            else:
                self.expect("process . argv")
                if not args and not alias and not number and self.accept("."):
                    if annotation and annotation != "string[]":
                        raise self.error("expected string[] for the argv slice")
                    self.expect("slice ( 2 )")
                    self.end()
                    alias = name
                    continue
                index = 2 + len(args)
            if annotation and annotation != ("number" if number else "string"):
                raise self.error("argument annotation does not match argv conversion")
            self.take("[")
            self.take(str(index))
            self.take("]")
            # The only falsy argv string is empty. Both allowed defaults
            # yield the same result for an empty or absent argument.
            if not self.accept("||"):
                self.take("??")
            if number:
                if self.take() not in {"0", "'0'", '"0"'}:
                    raise self.error("use zero as the numeric argv default")
                self.take(")")
            elif string_literal(self.take()).value != "":
                raise self.error("use an empty string as the argv default")
            args[name] = "i32" if number else "utf16"
            self.end()
        require(len(args) <= 256, "command entry has too many parameters")
        return args

    def output(self):
        log = self.accept("console")
        if log:
            self.expect(". log")
        else:
            self.expect("process . stdout . write ( String")
        expression = self.group("(", ")")
        if not log:
            self.take("+")
            if string_literal(self.take()).value != "\n":
                raise self.error("expected a single newline after the answer")
            self.take(")")
        self.end()
        while self.accept(";"):
            pass
        if self.peek():
            raise self.error("unexpected statements after command output")
        return " ".join(t.text for t in expression)


def _prefix(source, tokens):
    """Keep original comments, literals and line numbers in dependency declarations."""
    offset = 0
    for token in tokens:
        offset = _TRIVIA.match(source, offset).end()
        require(source.startswith(token.text, offset), "cannot isolate command declarations")
        offset += len(token.text)
    return source[:_TRIVIA.match(source, offset).end()]


def _cursor(source, path):
    language = "typescript" if Path(path).suffix in {".mts", ".ts", ".cts"} else "javascript"
    source = source.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    source = source.replace("\u2028", "\n").replace("\u2029", "\n")
    if source.startswith("#!"):
        source = "\n" + source.partition("\n")[2]
    c = _Command(lex(source, language), language)
    require(all(token.text != ENTRY for token in c.tokens), f"{ENTRY} is reserved for the command")
    return c, source


def validate_helper(source: str, path: str) -> None:
    """Refuse top-level execution. The frontend checks each selected function body."""
    c, _ = _cursor(source, path)
    c.declarations(str(path), module=True)
    if c.peek():
        raise c.error("expected only named imports, literal constants and named helpers")


def parse_command(source: str, path: str) -> Command:
    """Return a synthetic function for scalar lowering. Never import or run the module."""
    path = str(path)
    c, source = _cursor(source, path)
    helpers = c.declarations(path)
    prefix = _prefix(source, c.tokens[:c.i])
    args = c.arguments(helpers.copy())
    if not c.peek():
        raise c.error("expected console.log or process.stdout.write")
    line = c.tokens[c.i].line
    expression = c.output()
    params = list(args.values())
    entry = f"export function {ENTRY}({', '.join(args)}) {{ return ({expression}); }}\n"
    # Validate syntax using the regular frontend. The graph pass supplies real
    # helper signatures when it lowers the complete module.
    fn, = parse(entry, path, imported=dict.fromkeys(helpers, "i32"), hints={ENTRY: params})
    require(not fn.reason, f"line {line}: {fn.reason}")
    return Command(prefix + "\n" * (line - 1 - prefix.count("\n")) + entry, params)


def specialize(sources, parsed, links, entry, order):
    """Resolve the static argument types passed through named local calls."""
    from collections import deque
    import ast
    from .translate_links import _javascript
    from .translate_types import _infer
    from .translation import Function

    positions = {}
    for path, functions in parsed.items():
        scope = _javascript(path, sources[path])
        for alias, ref in scope.bindings.items():
            require(not ref or ref[0] == path or alias in links.get(path, {}),
                    f"unresolved import {alias!r} in {path}")
        for index, fn in enumerate(functions):
            positions[path, fn.name] = index

    def function(ref):
        return parsed[ref[0]][positions[ref]]

    pending = deque([(entry, ENTRY)])
    seen = {}
    hints = {path: {} for path in parsed}
    hints[entry][ENTRY] = [t for _, t in function((entry, ENTRY)).params]
    while pending:
        ref = pending.popleft()
        if ref not in positions:
            continue
        path, name = ref
        fn = function(ref)
        scope = dict(links.get(path, {}))
        scope.update({local.name: (path, local.name) for local in parsed[path]})
        results = {alias: function(key).result for alias, key in scope.items() if key in positions}
        for stmt in fn.body:
            for call in ast.walk(stmt):
                if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                        or getattr(call.func, "builtin", False)):
                    continue
                target = scope.get(call.func.id)
                if target not in positions or function(target).reason:
                    continue
                kinds = [_infer(Function(name, fn.params, "", [ast.Return(arg)], fn.line), results)
                         for arg in call.args]
                if not all(kinds):
                    continue  # A local of unknown type must pass the emitter's ordinary checks.
                kinds = ["i32" if t == "int" else t for t in kinds]
                if target in seen:
                    require(seen[target] == kinds, f"incompatible calls to {target[1]}")
                    continue
                seen[target] = kinds
                if kinds != [t for _, t in function(target).params]:
                    other, symbol = target
                    imported = {alias: function(key).result for alias, key in links.get(other, {}).items()
                                if key in positions}
                    hints[other][symbol] = kinds
                    parsed[other] = parse(sources[other], other, imported=imported, hints=hints[other])
                pending.append(target)

    # A specialized helper may itself return a different type. Recompute the
    # callers in dependency order so their results and the main wrapper agree.
    for path in order:
        imported = {alias: function(key).result for alias, key in links.get(path, {}).items() if key in positions}
        parsed[path] = parse(sources[path], path, imported=imported, hints=hints[path])


def sample_args(params, count, seed, low, high):
    """Build argument vectors, including absent fields and multi-unit strings."""
    from .translate_cases import cases

    batch, = cases({ENTRY: {"params": params}}, count, seed, low, high)
    # Missing Number arguments default to zero. Reserve one explicit probe.
    rows = [[]] if count > 1 and ("i32" not in params or low <= 0 <= high) else []
    seen = {()} if rows else set()
    for row in batch["inputs"]:
        # OS arguments cannot contain NUL. Substitute a visible code point
        # and deduplicate without disturbing the order of the boundary cases.
        args = tuple(str(value).replace("\0", "␀") for value in row)
        if args not in seen and len(rows) < count:
            rows.append(list(args))
            seen.add(args)
    return rows


def check_args(params, rows):
    """Restrict Number() to inputs also accepted by the generated decimal parser."""
    require(isinstance(rows, list) and rows, "expected JSONL argument arrays")
    for index, row in enumerate(rows, 1):
        require(isinstance(row, list) and all(isinstance(s, str) and "\0" not in s for s in row),
                f"row {index} expects an array of strings without NUL")
        for kind, value in zip(params, row):
            if kind == "i32" and value:
                require(re.fullmatch(r"[+-]?[0-9]{1,10}", value) and -2**31 <= int(value) < 2**31,
                        f"row {index} expects signed decimal i32 arguments")
                require(not re.fullmatch("-0+", value),
                        f"row {index} contains negative zero, which an i32 cannot preserve")
