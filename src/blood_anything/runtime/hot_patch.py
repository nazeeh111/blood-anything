"""Run one trusted script with a verified function body replaced in memory."""
import ast
import builtins
import hashlib
from importlib.machinery import PathFinder, SourceFileLoader
import json
import os
from pathlib import Path
import sys
from types import ModuleType


def sha(data):
    return hashlib.sha256(data).hexdigest()


def patched(path, data, name, symbol, arity):
    # Keep Python's argument binding, annotations, docstring and __module__.
    # No trace hook, bytecode cache, re-import of the script or Python fallback.
    tree = ast.parse(data, filename=str(path))
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if len(funcs) != 1 or symbol.encode() in data:
        raise ValueError("ambiguous Python binding")
    function, = funcs
    args = function.args
    params = args.posonlyargs + args.args
    if (len(params) != arity or args.defaults or args.kwonlyargs or args.kwarg or args.vararg
            or function.decorator_list):
        raise ValueError("unexpected Python signature")
    call = ast.Call(ast.Name(symbol, ast.Load()), [ast.Name(p.arg, ast.Load()) for p in params], [])
    doc = function.body[:1] if ast.get_docstring(function) is not None else []
    function.body = [*doc, ast.copy_location(ast.Return(call), function.body[-1])]
    return compile(ast.fix_missing_locations(tree), str(path), "exec", dont_inherit=True)


class Sources:
    """Patch on the exact import path, including 'from sibling import func'."""

    def __init__(self, files):
        self.files = files

    def find_spec(self, fullname, path, target=None):
        if fullname in self.files:
            spec = PathFinder.find_spec(fullname, path)
            file = self.files[fullname][0]
            if spec and isinstance(spec.loader, SourceFileLoader) and Path(spec.origin).resolve() == file:
                spec.loader = self
                return spec

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        _, code, bindings = self.files[module.__name__]
        vars(module).update(bindings)
        exec(code, vars(module))


def main():
    if os.getenv("BA_TARGET") != "native" or os.getenv("BA_MODE") != "blood":
        raise ValueError("expected a verified native Blood build")
    build = Path(os.environ["BA_BUILD"]).resolve()
    spec_path, pin, entry = Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]).resolve()
    caller = spec_path.with_name("call.py")
    data, raw, adapter, manifest = (p.read_bytes() for p in (entry, spec_path, caller, build / "abi.json"))
    if sha("".join(map(sha, (data, raw, adapter, manifest))).encode()) != pin:
        raise ValueError("script, caller or build changed, verify again")
    abi, spec = json.loads(manifest), json.loads(raw)
    call = ModuleType("_ba_caller")
    call.__file__ = str(caller)
    exec(compile(adapter, str(caller), "exec"), vars(call))
    source, src = call.checked(spec, "source")
    source = source.resolve()
    bridge = build / "native.py"
    native = bridge.read_bytes()
    if sha(native) != abi["artifacts"]["native.py"]:
        raise ValueError("native bridge changed, verify again")
    bridge = call.module(bridge, native)
    (fn,) = spec["functions"].values()
    params = fn["params"]
    target = call.native_call(params, bridge.exports[fn["symbol"]])
    calls = attempts = 0

    def invoke(*args):
        nonlocal attempts, calls
        attempts += 1
        for kind, value in zip(params, args, strict=True):
            if kind == "str":
                call.text(value)
            elif kind == "bytes":
                if type(value) is not bytes:
                    raise TypeError("expected immutable bytes")
            else:
                call.scalar(kind, value)
        result = target(*args)
        calls += 1
        return result

    symbol = "__blood_anything_" + pin[:16]
    code = patched(source, src, fn["origin"], symbol, len(params))
    files = {source.stem: (source, code, {symbol: invoke})}
    for relative, expected in spec.get("imports", {}).items():
        file = (caller.parent / relative).resolve()
        content = file.read_bytes()
        if sha(content) != expected:
            raise ValueError(f"{file.name} changed, verify again")
        files[file.stem] = file, compile(content, str(file), "exec"), {}
    sys.meta_path.insert(sys.meta_path.index(PathFinder), Sources(files))
    sys.argv = sys.argv[3:]
    sys.orig_argv = [sys.orig_argv[0], *sys.argv]
    if not sys.flags.safe_path:
        sys.path[0] = str(entry.parent)
    app = sys.modules["__main__"] = ModuleType("__main__")
    app.__file__ = os.path.join(os.getcwd(), sys.argv[0])
    app.__loader__ = SourceFileLoader("__main__", app.__file__)
    app.__builtins__ = builtins
    app.__cached__ = None
    if entry == source:
        vars(app)[symbol] = invoke
    else:
        code = compile(data, app.__file__, "exec")

    def verify_calls():
        if not calls or calls != attempts or bridge._receipt["traps"]:
            raise SystemExit("expected successful Blood calls without errors or fallback")
        if "BA_EXPECT_CALLS" in os.environ and str(calls) != os.environ["BA_EXPECT_CALLS"]:
            raise SystemExit(f"unexpected Blood call count: {calls}")

    try:
        exec(code, vars(app))
    except SystemExit:
        verify_calls()
        raise
    verify_calls()


if __name__ == "__main__":
    main()
