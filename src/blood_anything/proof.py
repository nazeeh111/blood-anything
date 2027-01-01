"""A read-only equivalence check for integer Python and editable Blood.

Both readers consume the *current* definitions. Neither runs the source, uses the
translator's expression rewrites, or assumes that an edited file still behaves
like the generated one. The theorem concerns the two function bodies alone.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from .core import Problem, blood_sources, digest, file_hash, key, load, require
from .proof_regions import MAX, MIN, regions
from .status import _path
from .translate_py import _check_encoding

_MAX_REGIONS = 128
_SCOPE = ("Return values of the listed Python and Blood function bodies for all "
          "integer arguments in the inclusive domain. Excludes module execution, "
          "compilation, ABI and runtime behavior.")


class _Inconclusive(Problem):
    """A valid obligation which this method could not discharge."""


class _Stale(Problem):
    """The original no longer matches this translation."""


# A malformed draft or input must return a non-proof, even when only one
# function in a multi-function report is affected.
_INVALID = (Problem, OSError, ValueError, TypeError, KeyError, AttributeError,
            SyntaxError, RecursionError, OverflowError)


# Sparse integer polynomials. The monomial ('x', 'x', 'y') means x*x*y.
# Zero coefficients never survive normalization, so equality is structural.
Polynomial = dict[tuple[str, ...], int]


def _add(out, term, coefficient):
    total = out.get(term, 0) + coefficient
    if total:
        out[term] = total
    else:
        out.pop(term, None)


def _combine(a, b, sign):
    out = a.copy()
    for term, coefficient in b.items():
        _add(out, term, sign * coefficient)
    return out


def _multiply(a, b):
    if len(a) * len(b) > 16384:
        raise _Inconclusive("polynomial product exceeds the expansion limit")
    out = {}
    for s, x in a.items():
        for t, y in b.items():
            if len(s) + len(t) > 64:
                raise _Inconclusive("polynomial degree exceeds 64")
            _add(out, tuple(sorted(s + t)), x * y)
    return out


def _substitute(poly, name, value):
    out = {}
    for term, count in poly.items():
        rest = tuple(v for v in term if v != name)
        _add(out, rest, count * value ** (len(term) - len(rest)))
    return out


def _witness(a, b, names, bounds):
    """Specialize one variable at a time, pruning identically zero branches.

    A nonzero coefficient of degree d in that variable has at most d roots.
    Use bounded backtracking for narrower domains. Only a concrete mismatch
    counts. A failed search never establishes equality.
    """
    attempts = 0

    def find(index, difference):
        nonlocal attempts
        if index == len(names):
            return []
        name = names[index]
        low, high = bounds[name]
        degree = max(term.count(name) for term in difference)
        for value in range(low, min(high, low + degree) + 1):
            attempts += 1
            if attempts > 4096:
                raise _Inconclusive("counterexample search limit reached")
            reduced = _substitute(difference, name, value)
            if reduced:
                tail = find(index + 1, reduced)
                if tail is not None:
                    return [value, *tail]
        return None

    inputs = find(0, _combine(a, b, -1))
    if inputs is None:
        raise _Inconclusive("normal forms differ but no in-domain witness was found")
    for name, value in zip(names, inputs, strict=True):
        a, b = _substitute(a, name, value), _substitute(b, name, value)
    return {"inputs": inputs, "python": a.get((), 0), "blood": b.get((), 0)}


@dataclass
class _Value:
    polynomial: Polynomial
    low: int
    high: int


class _Arithmetic:
    def __init__(self, bounds, parameters):
        self.env = {p: _Value({(n,): 1}, *bounds[n])
                    for n, p in zip(bounds, parameters, strict=True)}
        self.bounds = bounds
        self.operations = 0

    def checked(self, poly, low, high):
        # Independent interval arithmetic forgets that the two x's in x-x
        # denote the same input. An affine polynomial has exact box extrema.
        # Each operand already passed its own intermediate overflow check.
        if all(len(term) <= 1 for term in poly):
            low = high = poly.get((), 0)
            for term, coefficient in poly.items():
                if term:
                    a, b = self.bounds[term[0]]
                    low += coefficient * (a if coefficient > 0 else b)
                    high += coefficient * (b if coefficient > 0 else a)
        if low < MIN or high > MAX:
            raise _Inconclusive(f"cannot rule out i32 overflow, interval [{low}, {high}]")
        if len(poly) > 1024:
            raise _Inconclusive("polynomial exceeds 1024 terms")
        if any(c.bit_length() > 4096 for c in poly.values()):
            raise _Inconclusive("polynomial coefficient exceeds the expansion limit")
        return _Value(poly, low, high)

    def expr(self, node):
        if isinstance(node, ast.Name):
            require(node.id in self.env, f"unknown local {node.id!r}")
            return self.env[node.id]
        if isinstance(node, ast.Constant) and type(node.value) is int:
            n = node.value
            return self.checked({(): n} if n else {}, n, n)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            negative = isinstance(node.op, ast.USub)
            if (negative and isinstance(node.operand, ast.Constant)
                    and type(node.operand.value) is int and node.operand.value == -MIN):
                return _Value({(): MIN}, MIN, MIN)
            x = self.expr(node.operand)
            self.operations += 1
            if not negative:
                return x
            return self.checked(_combine({}, x.polynomial, -1), -x.high, -x.low)
        if isinstance(node, ast.BinOp):
            require(isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)),
                    f"unsupported operator {type(node.op).__name__}")
            x, y = self.expr(node.left), self.expr(node.right)
            a, b = x.polynomial, y.polynomial
            self.operations += 1
            if isinstance(node.op, ast.Add):
                return self.checked(_combine(a, b, 1), x.low + y.low, x.high + y.high)
            if isinstance(node.op, ast.Sub):
                return self.checked(_combine(a, b, -1), x.low - y.high, x.high - y.low)
            corners = [i * j for i in (x.low, x.high) for j in (y.low, y.high)]
            return self.checked(_multiply(a, b), min(corners), max(corners))
        raise Problem(f"unsupported expression {type(node).__name__}")


def _annotation(node):
    if node is None:
        return
    name = node.id if isinstance(node, ast.Name) else getattr(node, "value", None)
    require(isinstance(node, (ast.Name, ast.Constant)) and name in ("int", "i32"),
            "expected int or i32 annotations")


def _signature(fn):
    args = fn.args
    require(not (fn.decorator_list or getattr(fn, "type_params", None) or args.defaults
                 or args.kwonlyargs or args.vararg or args.kwarg or fn.type_comment),
            "expected a plain Python function with positional parameters")
    positional = args.posonlyargs + args.args
    for arg in positional:
        _annotation(arg.annotation)
    _annotation(fn.returns)
    names = [arg.arg for arg in positional]
    written = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    parameters = [("arg_" if name in written else "v_") + name for name in names]
    return names, parameters, fn.body[1:] if ast.get_docstring(fn) is not None else fn.body


def _python(body, arithmetic):
    require(body and isinstance(body[-1], ast.Return), "expected a final Python return")
    for stmt in body[:-1]:
        if isinstance(stmt, ast.Assign):
            targets, expr = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            _annotation(stmt.annotation)
            targets, expr = [stmt.target], stmt.value
        elif isinstance(stmt, ast.AugAssign):
            targets = [stmt.target]
            expr = ast.BinOp(stmt.target, stmt.op, stmt.value)
        else:
            raise Problem(f"unsupported Python statement {type(stmt).__name__}")
        if len(targets) == 1 and isinstance(targets[0], ast.Tuple):
            targets = targets[0].elts
            require(isinstance(expr, ast.Tuple) and len(expr.elts) == len(targets),
                    "expected matching tuples")
            values = [arithmetic.expr(item) for item in expr.elts]
        else:
            values = [arithmetic.expr(expr)] * len(targets)
        require(all(isinstance(t, ast.Name) for t in targets), "expected simple local names")
        for target, value in zip(targets, values, strict=True):
            arithmetic.env[target.id] = value
    return arithmetic.expr(body[-1].value)


# Parse a closed Blood grammar. In particular, no token is discarded by a
# findall, and line breaks never turn a suffix into an ignored statement.
_LOCAL = r"(?:arg|v|next)_[A-Za-z_][A-Za-z_0-9]*"
_TOKEN = re.compile(rf"{_LOCAL}|(?:0|[1-9][0-9]*)i32|std\.i32\.MIN|[-+*()]")
_STORE = re.compile(rf"(?:let[ \t]+({_LOCAL})(?:[ \t]*:[ \t]*i32)?|({_LOCAL}))[ \t]*=[ \t]*(.+)")


def _expression(text):
    pos = 0

    def parse(precedence=0):
        nonlocal pos
        while pos < len(text) and text[pos] in " \t":
            pos += 1
        token = _TOKEN.match(text, pos)
        require(token, "expected a Blood i32 operand")
        pos = token.end()
        word = token.group()
        if word == "(":
            node = parse()
            require(text.startswith(")", pos), "missing closing parenthesis")
            pos += 1
        elif word == "-":
            node = ast.UnaryOp(ast.USub(), parse(3))
        elif word == "std.i32.MIN":
            node = ast.Constant(MIN)
        elif word[0].isdigit():
            require(len(word) <= 13 and int(word[:-3]) <= MAX, "invalid i32 literal")
            node = ast.Constant(int(word[:-3]))
        else:
            require(re.fullmatch(_LOCAL, word), "invalid Blood operand")
            node = ast.Name(word, ast.Load())
        while True:
            while pos < len(text) and text[pos] in " \t":
                pos += 1
            if pos == len(text) or text[pos] == ")":
                return node
            op = text[pos]
            require(op in "+-*", "unsupported Blood operator or trailing tokens")
            level = 2 if op == "*" else 1
            if level < precedence:
                return node
            pos += 1
            node = ast.BinOp(node, {"+": ast.Add, "-": ast.Sub, "*": ast.Mult}[op](),
                             parse(level + 1))

    require("--" not in text and "/*" not in text, "unsupported Blood token")
    result = parse()
    require(pos == len(text), "unexpected trailing Blood tokens")
    return result


def _definitions(text):
    lines = []
    for line in text.replace("\r\n", "\n").split("\n"):
        require(all(c == "\t" or " " <= c <= "~" for c in line), "unsupported Blood character")
        line = line.strip()
        if line and not line.startswith("//"):
            require('/*' not in line and '*/' not in line, "unexpected Blood comment")
            lines.append(line)
    definitions = {}
    i = 0
    while i < len(lines):
        export = re.fullmatch(r'@export\("([A-Za-z_0-9]+)"\)', lines[i])
        if export:
            i += 1
        header = i < len(lines) and re.fullmatch(
            r"pub fn ([A-Za-z_0-9]+)\(([^{}\"]*)\) -> ([A-Za-z0-9_]+) \{", lines[i])
        require(header, "unexpected Blood declaration or signature")
        symbol, parameters, result = header.groups()
        require(symbol not in definitions, f"duplicate Blood function {symbol}")
        require(not export or export[1] == symbol, "unexpected Blood export name")
        i += 1
        body = []
        depth = 1
        while i < len(lines):
            line = lines[i]
            # Keep unrelated functions distinct. Only the selected body
            # has to satisfy the proof grammar.
            require(not any(c in line for c in '"\'') and "//" not in line,
                    "unsupported Blood quote or inline comment")
            for char in line:
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    require(depth or line == "}", "unexpected trailing Blood syntax")
            if not depth:
                break
            body.append(line)
            i += 1
        require(i < len(lines), "missing closing Blood brace")
        definitions[symbol] = (export and export[1], parameters, result, body)
        i += 1
    return definitions


def _blood(body, parameters, arithmetic):
    require(body and body[-1].startswith("return "), "expected a final Blood return")
    for line in body[:-1]:
        store = _STORE.fullmatch(line)
        require(store, "expected a local assignment before the final Blood return")
        new, old, text = store.groups()
        if new:
            require(new not in arithmetic.env, "duplicate Blood binding")
        else:
            require(old in arithmetic.env and old not in parameters, "invalid Blood assignment")
        arithmetic.env[new or old] = arithmetic.expr(_expression(text))
    return arithmetic.expr(_expression(body[-1][7:].strip()))


def _evidence(value, operations):
    items = sorted(value.polynomial.items())
    evidence = {"result_interval": [value.low, value.high], "checked_operations": operations,
                "terms": len(items), "normal_form": [{"coefficient": c, "factors": list(t)}
                                                     for t, c in items[:16]]}
    if len(items) > 16:
        evidence.update(omitted_terms=len(items) - 16, normal_form_sha256=key(items))
    return evidence


def _region(evidence, box, parameters, source, candidate):
    """Check two local blocks or the two return expressions selected by a region."""
    names = list(box)
    py, blood = _Arithmetic(box, names), _Arithmetic(box, parameters)
    original = py.expr(source) if isinstance(source, ast.expr) else _python(source, py)
    evidence["python"] = _evidence(original, py.operations)
    port = blood.expr(candidate) if isinstance(candidate, ast.expr) else _blood(candidate, parameters, blood)
    evidence["blood"] = _evidence(port, blood.operations)
    a, b = original.polynomial, port.polynomial
    if a == b:
        return None
    # A threshold can isolate one value. Only specialize after checking
    # every intermediate on the whole region, including that endpoint.
    for variable, (lo, hi) in box.items():
        if lo == hi:
            a, b = _substitute(a, variable, lo), _substitute(b, variable, lo)
    return _witness(a, b, names, box) if a != b else None


def _compare(row, fn, hints, module, definitions, low, high):
    name, symbol = row["name"], row["symbol"]
    matches = [fn for fn in module.body if isinstance(fn, ast.FunctionDef) and fn.name == name]
    require(len(matches) == 1 and matches[0].lineno == row["line"],
            "original Python definition is missing or ambiguous")
    names, parameters, block = _signature(matches[0])
    row["parameters"] = names
    # Ordinary scalar drafts omit the signature. Example-driven drafts
    # record it, and editing Blood cannot change the original call domain.
    if name in hints or "params" in fn or "result" in fn:
        expected_types = ["i32"] * len(names)
        require(fn.get("params") == expected_types and fn.get("result") == "i32"
                and hints.get(name, expected_types) == expected_types,
                "proof requires a recorded i32 signature matching the Python parameters")
    require(symbol in definitions, f"missing Blood function {symbol}")
    export, args, result, body = definitions[symbol]
    expected = ", ".join(f"{parameter}: i32" for parameter in parameters)
    require(export == symbol and result == "i32" and args == expected,
            "Blood export or i32 signature does not match the Python function")
    bounds = dict.fromkeys(names, (low, high))
    guarded = (any(isinstance(n, (ast.If, ast.IfExp)) for n in ast.walk(matches[0]))
               or any(line.startswith("if ") or "(if " in line for line in body))
    if guarded:
        pieces = list(islice(regions(block, body, parameters, bounds, _expression), _MAX_REGIONS + 1))
        if len(pieces) > _MAX_REGIONS:
            raise _Inconclusive(f"guard partition exceeds {_MAX_REGIONS} regions")
        require(pieces, "empty guard partition")
        row.update(region_count=len(pieces), regions=[])
    else:
        pieces = [(bounds, block, body)]

    pending = None
    for box, source, candidate in pieces:
        evidence = row
        if guarded:
            evidence = dict(bounds={name: list(pair) for name, pair in box.items()})
            row["regions"].append(evidence)
        try:
            example = _region(evidence, box, parameters, source, candidate)
        except _Inconclusive as exc:
            # A hard region need not hide a concrete mismatch in a later one.
            evidence["reason"] = str(exc)
            pending = pending or str(exc)
            continue
        if example is not None:
            row.update(status="counterexample", counterexample=example,
                       reason="return values differ on an in-domain input")
            return
    if pending:
        raise _Inconclusive(pending)
    row.update(status="proved")


def _check_exports(draft):
    """Bind the export inventory to the package, including older draft formats."""
    from .sync import _baseline

    _baseline(draft)
    exports = [fn for record in draft["files"] for fn in record["functions"] if fn.get("exported")]
    require(type(draft["exports"]) is int and exports and len(exports) == draft["exports"],
            "missing or inconsistent exports")
    symbols = [fn.get("wire_symbol", fn["symbol"]) for fn in exports]
    require(len(set(symbols)) == len(symbols) and all(
        fn["status"] == "emitted" and fn["exported"] is True and re.fullmatch("[a-zA-Z_0-9]+", symbol)
        for fn, symbol in zip(exports, symbols)), "invalid or duplicate export")
    names = ", ".join(f'"{symbol}"' for symbol in symbols)
    package = 'Package { name: "translated", caps: [], ffi: Ffi { symbols: [' + names + '] } }\n'
    require(digest(package.encode()) == draft["sources"]["package.blood"],
            "export list disagrees with the translated package")


def _check(out, report, function, low, high):
    require(not out.is_symlink(), "refusing a symlinked translation")
    out = out.resolve()
    manifest = _path(out, "translation.json")
    draft = load(manifest)
    require(draft["version"] == 1 and draft.get("kind", "library") == "library",
            "expected a library translation")
    _check_exports(draft)
    hints = draft.get("hints", {})
    require(isinstance(hints, dict), "invalid translation hints")
    source_root = draft["source_root"]
    require(isinstance(source_root, str) and source_root and not Path(source_root).is_absolute(),
            "expected a relative source root")
    base = _path(out, source_root)
    require(base.is_dir() and not base.is_relative_to(out), "invalid source directory")
    files = draft["files"]
    primary = draft.get("selection", {}).get("primary")
    candidates = []
    for record in files:
        relative = Path(record["path"])
        require(not relative.is_absolute() and ".." not in relative.parts
                and relative.as_posix() == record["path"], "expected a canonical relative source path")
        path = _path(base, record["path"], inside=True)
        if not path.is_file() or digest(data := path.read_bytes()) != record["sha256"]:
            raise _Stale(f"original changed since translation: {record['path']}")
        for fn in record["functions"]:
            if fn.get("exported") and (function is None or fn["name"] == function):
                candidates.append((record, fn, data))
    require(candidates, "no matching exported function")
    require(function is None or len(candidates) == 1, "ambiguous function name")
    port = _path(out, "port")
    sources = blood_sources(port)
    require(sources.keys() == draft["sources"].keys() and
            sources["package.blood"] == draft["sources"]["package.blood"],
            "the Blood package or set of source files changed")
    report["blood_sources"] = sources
    modules = {}
    for record, fn, data in candidates:
        row = {"name": fn["name"], "source": record["path"], "symbol": fn["symbol"],
               "line": fn["line"], "source_sha256": record["sha256"]}
        report["functions"].append(row)
        try:
            require(record["language"] == "python", "only Python originals are supported")
            output = record["output"]
            stem = re.sub("[^a-zA-Z0-9_]", "_", Path(record["path"]).stem)[:42]
            default = len(files) == 1 if primary is None else record["path"] == primary
            prefix = "port" if default else "m_" + stem + "_" + key(record["path"])[:10]
            require(output == prefix + ".blood" and fn["symbol"] == prefix + "_" + fn["name"]
                    and "wire_symbol" not in fn,
                    "unexpected Blood symbol or file")
            if output not in modules:
                raw = _path(port, output, inside=True).read_bytes()
                require(digest(raw) == sources[output], "Blood file changed during proof")
                text = data.decode("utf-8")
                _check_encoding(text, row["source"])
                module = ast.parse(text.removeprefix("\ufeff"), type_comments=True)
                compile(module, row["source"], "exec", dont_inherit=True)
                modules[output] = module, _definitions(raw.decode("utf-8"))
            _compare(row, fn, hints, *modules[output], low, high)
        except _Inconclusive as exc:
            row.update(status="inconclusive", reason=str(exc))
        except _INVALID as exc:
            row.update(status="unsupported", reason=str(exc))
    try:
        base = _path(out, source_root)
        unchanged = (key(load(_path(out, "translation.json"))) == key(draft)
                     and blood_sources(_path(out, "port")) == sources and all(
                         file_hash(_path(base, rec["path"], inside=True)) == rec["sha256"] for rec in files))
    except _INVALID as exc:
        raise _Stale("could not recheck translation or source after proof") from exc
    if not unchanged:
        raise _Stale("translation or source changed during proof")
    for status in ("counterexample", "unsupported", "inconclusive"):
        for row in report["functions"]:
            if row["status"] == status:
                report.update(status=status, reason=row["reason"])
                if status == "counterexample" and draft["exports"] == 1:
                    report["case"] = dict(function=row["name"], inputs=[row["counterexample"]["inputs"]])
                    pending = draft.get("pending", {})
                    if (not draft.get("missing") and not any("plan" in rec for rec in files)
                            and isinstance(pending, dict) and pending.keys() <= {"target"}
                            and pending.get("target", "native") in ("native", "wasm", "both")):
                        report["replay_target"] = pending.get("target", "native")
                return
    require(function is not None or not (draft.get("partial") or draft.get("missing")
            or draft.get("blocked") or draft.get("unreadable")),
            "partial translation. Select one exported function with --function")
    report.update(status="proved")


def prove(out: Path, *, low=-16, high=16, function=None):
    """Prove a bounded integer identity or report why no theorem was established."""
    require(type(low) is int and type(high) is int and MIN <= low <= high <= MAX,
            "expected --min <= --max, both signed i32 integers")
    report = {"version": 1, "scope": _SCOPE, "domain": {"min": low, "max": high}, "functions": [],
              "method": "integer polynomial identity and conservative i32 interval checks per region"}
    try:
        _check(Path(out), report, function, low, high)
    except _Stale as exc:
        # Discard any in-progress verdicts so consumers never display a proof
        # or a witness for a snapshot that changed underneath the checker.
        report.update(status="stale", reason=str(exc), functions=[])
    except _INVALID as exc:
        report.update(status="unsupported", reason=str(exc))
    return report
