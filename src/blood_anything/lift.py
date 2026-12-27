"""Conservative automatic migration for a bounded pure integer-expression subset."""
from __future__ import annotations

import ast
import itertools
from pathlib import Path
import re

from .core import Problem, atomic, mkdir, require, save, within
from .session import Session
from .compiled import LANG, compile_original, extract_compiled

BINARY = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def expression(node, names, bounds):
    """Return Blood source and a conservative interval for every intermediate."""
    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id], bounds
    if isinstance(node, ast.Constant) and type(node.value) is int and abs(node.value) < 2**31:
        return str(node.value), (node.value, node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        arg, (lo, hi) = expression(node.operand, names, bounds)
        text, limits = f"(-{arg})", (-hi, -lo)
    elif isinstance(node, ast.BinOp) and type(node.op) in BINARY:
        left, xs = expression(node.left, names, bounds)
        right, ys = expression(node.right, names, bounds)
        op = BINARY[type(node.op)]
        values = [{"+": x + y, "-": x - y, "*": x * y}[op]
                  for x, y in itertools.product(xs, ys)]
        text, limits = f"({left} {op} {right})", (min(values), max(values))
    else:
        raise Problem("automatic lift accepts integer literals, parameters, unary minus and + - * only")
    require(-2**31 <= limits[0] and limits[1] < 2**31,
            "an intermediate may overflow i32, narrow --min/--max or port manually")
    return text, limits


def extract(path, name):
    code = path.read_text()
    if path.suffix == ".py":
        module = ast.parse(code)
        functions = [fn for fn in module.body if isinstance(fn, ast.FunctionDef) and fn.name == name]
        require(len(functions) == 1, "expected one top-level function definition")
        fn = functions[0]
        args = fn.args
        require(not (fn.decorator_list or args.defaults or args.vararg or args.kwarg or
                     args.kwonlyargs or args.posonlyargs), "decorators and complex parameters need a manual port")
        body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
        require(len(body) == 1 and isinstance(body[0], ast.Return), "expected a single return expression")
        return [arg.arg for arg in args.args], body[0].value
    if path.suffix in LANG:
        return extract_compiled(code, path.suffix, name)
    require(path.suffix in (".ts", ".mts", ".js", ".mjs"),
            "lift supports bounded Python, JavaScript, TypeScript, C, C++, Rust or Go expressions")
    # Deliberately an entire, single-function module instead of a partial JS parser.
    match = re.fullmatch(r"\s*export\s+function\s+" + re.escape(name) +
                         r"\s*\(([^)]*)\)\s*(?::\s*number\s*)?\{\s*return[ \t]+"
                         r"([A-Za-z0-9_ ()*+\-]+);?\s*\}\s*;?\s*", code)
    require(match, "expected a single named ESM function returning a one-line integer expression")
    params = [re.sub(r"\s*:\s*number$", "", a.strip()) for a in match[1].split(",")]
    require(all(IDENT.fullmatch(x) for x in params), "use simple number parameters")
    text = match[2]
    require(not re.search(r"--|\+\+|\*\*|\d_\d", text), "operator outside integer subset")
    return params, ast.parse(text.strip(), mode="eval").body


def lift(root, source, name, out, low, high, target=None):
    require(IDENT.fullmatch(name), "expected a named function")
    require(-2**31 <= low < high < 2**31, "use a nonempty signed 32-bit range")
    require(re.fullmatch(r"[a-zA-Z][\w-]*", out), "--out must be a new local directory name")
    path = within(root, source)
    output, manifest = root / out, root / (out + ".json")
    require(not output.exists() and not manifest.exists(), f"{out} already exists, choose a new --out name")
    try:
        params, node = extract(path, name)
    except SyntaxError as exc:
        raise Problem(f"unsupported expression in {source}: {exc.msg}") from exc
    require(1 <= len(params) <= 6 and len(set(params)) == len(params), "expected one to six distinct parameters")
    names = {p: f"x{i}" for i, p in enumerate(params)}
    body, _ = expression(node, names, (low, high))
    domain = {"type": "tuple", "items": [{"type": "int", "min": low, "max": high} for _ in params]}
    cases = [[low] * len(params), [high] * len(params),
             [low if i % 2 == 0 else high for i in range(len(params))]]
    if high - low > 1:
        cases.append([(low + high) // 2] * len(params))
    if low <= 0 <= high:
        cases.append([0] * len(params))
    cases = [list(v) for v in dict.fromkeys(tuple(v) for v in cases)]
    amount = min(12, (high - low + 1)**len(params) - len(cases))
    pkg = mkdir(output / "port")
    atomic(pkg / "package.blood",
           b'Package { name: "lifted", caps: [], ffi: Ffi { symbols: ["evaluate"] } }\n', new=True)
    args = ", ".join(f"{p}: i32" for p in names.values())
    checks = "\n".join(f"    assert({p} >= {low} && {p} <= {high})" for p in names.values())
    code = (f"/// {name} with positional inputs in [{low}, {high}].\n"
            f'@export("evaluate")\npub fn evaluate({args}) -> i32 {{\n{checks}\n    {body}\n}}\n')
    atomic(pkg / "port.blood", code.encode(), new=True)
    py = path.suffix == ".py" or path.suffix in LANG
    runtime = "python3" if py else "node"
    adapter = out + ("/call.py" if py else "/call.mjs")
    def adapter_bytes(template):
        return (template.replace("@COUNT@", str(len(params))).replace("@LOW@", str(low))
                .replace("@HIGH@", str(high)).encode())

    code = COMPILED if path.suffix in LANG else PYTHON if py else JS
    atomic(root / adapter, adapter_bytes(code), new=True)
    original = [runtime, adapter, "original", source, name]
    if path.suffix in LANG:
        checksums = compile_original(root, path, name, len(params), out)
        original = [runtime, adapter, "original", source, *checksums]
    target = target or ("native" if py else "wasm")
    adapters = {}
    if target in ("native", "both"):
        adapters["native"] = [runtime, adapter, "blood"]
    if target in ("wasm", "both"):
        if py:
            atomic(output / "call.mjs", adapter_bytes(JS), new=True)
        adapters["wasm"] = ["node", out + "/call.mjs", "blood"]
    plan = dict(version=1, original=original, sources=[source], protocol="json", domain=domain, cases=cases,
                fresh=amount, seed=17, regressions=out + "/regressions", timeout=60,
                port=dict(kind="library", dir=out + "/port", entry="lifted",
                          node=not py and "native" in adapters, adapters=adapters, calls=1))
    save(manifest, plan, new=True)
    session = Session.from_path(manifest)
    recorded = session.record()
    assertions = []
    for values, observed in zip(recorded["cases"], recorded["observed"]):
        expected = observed["stdout"]
        require(type(expected) is int and -2**31 <= expected < 2**31,
                "expected the original to return an i32 on each recorded input")
        arguments = ", ".join(str(v) for v in values)
        assertions.append(f"    assert(evaluate({arguments}) == {expected})")
    tests = 'test "the recorded caller examples agree" {\n' + "\n".join(assertions) + "\n}\n"
    atomic(pkg / "port_tests.blood", tests.encode(), new=True)
    return manifest


PYTHON = '''import importlib.util
import json
import os
import sys
from pathlib import Path

args = json.load(sys.stdin)
if (not isinstance(args, list) or len(args) != @COUNT@ or
        any(type(v) is not int or not @LOW@ <= v <= @HIGH@ for v in args)):
    raise ValueError("request outside the signed integer contract")
if sys.argv[1] == "original":
    path = Path(sys.argv[2]).resolve()
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("source", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    call = getattr(module, sys.argv[3])
else:
    sys.path.insert(0, os.environ["BA_BUILD"])
    from native import exports
    call = exports["evaluate"]
print(json.dumps(call(*args), allow_nan=False))
'''

JS = '''import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { join } from "node:path";

const args = JSON.parse(readFileSync(0, "utf8"));
if (!Array.isArray(args) || args.length !== @COUNT@ ||
    !args.every(v => Number.isInteger(v) && !Object.is(v, -0) && v >= @LOW@ && v <= @HIGH@))
  throw RangeError("request outside the signed integer contract");
const call = process.argv[2] === "original"
  ? (await import(pathToFileURL(process.argv[3])))[process.argv[4]]
  : (await import(pathToFileURL(join(process.env.BA_BUILD, "bridge.mjs")))).default.evaluate;
const value = call(...args);
if (!Number.isSafeInteger(value) || Object.is(value, -0)) throw Error("outside signed integer contract");
console.log(JSON.stringify(value));
'''


COMPILED = '''import ctypes
import hashlib
import json
import os
import sys
from pathlib import Path

args = json.load(sys.stdin)
if (not isinstance(args, list) or len(args) != @COUNT@ or
        any(type(v) is not int or not @LOW@ <= v <= @HIGH@ for v in args)):
    raise ValueError("request outside the signed integer contract")
if sys.argv[1] == "original":
    source, library, src_sha, lib_sha = sys.argv[2:]
    for name, expected in [(source, src_sha), (library, lib_sha)]:
        if hashlib.sha256(Path(name).read_bytes()).hexdigest() != expected:
            raise ValueError("original has changed, lift again in a new directory")
    oracle = ctypes.CDLL(str(Path(library).resolve()))
    call = oracle.ba_lift_oracle
    call.argtypes = [ctypes.c_int32] * int(arity)
    call.restype = ctypes.c_int32
else:
    sys.path.insert(0, os.environ["BA_BUILD"])
    from native import exports
    call = exports["evaluate"]
print(json.dumps(call(*args)))
'''
