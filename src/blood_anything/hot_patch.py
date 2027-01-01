"""Wire a verified export into a trusted Python or Node script without editing its source."""
from __future__ import annotations

import ast
import builtins
from copy import copy
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import cache_from_source
import marshal
import os
from pathlib import Path
import re
import sys

from .core import IGNORE, ROOT, Problem, argv, digest, executable, file_hash, load, require, within
from .session import PLAN, Session
from .translate_py import _check_encoding, _literal, dependencies

def _local(root, path):
    path = root / path
    resolved = path.resolve()
    require(resolved.is_relative_to(root) and str(resolved) == os.path.abspath(path)
            and not any(p.startswith(".env") for p in resolved.relative_to(root).parts),
            f"expected a project path without symlinks: {path}")
    return resolved


# Automatic benchmarking repeats the entire script, including main() and any
# imported caller code. Accept a narrow computation/stdio subset. This is a
# preflight for trusted workloads, never an isolation boundary for untrusted code.
_CALLS = frozenset("""
    abs all any bool bytes chr dict divmod enumerate filter float input int len list
    map max min ord pow print range reversed round sorted str sum tuple zip
""".split())
_METHODS = frozenset("""
    append count endswith extend find isalpha isdigit isspace join lower lstrip
    pop replace rstrip sort split startswith strip upper
""".split())
_MATH = frozenset("""
    acos asin atan atan2 ceil comb copysign cos degrees dist exp fabs factorial
    floor fmod frexp fsum gcd hypot isclose isfinite isqrt lcm log log10 log2
    perm pow prod radians remainder sin sqrt tan trunc
""".split())
_LIBRARIES = {"sys": (set(), {"argv"}), "math": (_MATH, {"e", "pi", "tau"}),
              "__future__": (set(), {"annotations"}),
              "collections.abc": (set(), {"Callable", "Iterable", "Iterator", "Sequence", "Mapping"})}
_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Import, ast.ImportFrom, ast.alias,
    ast.Assign, ast.AnnAssign, ast.AugAssign, ast.If, ast.For, ast.While, ast.Break, ast.Continue,
    ast.Pass, ast.Return, ast.Expr, ast.Constant, ast.Name, ast.Load, ast.Store, ast.Tuple, ast.List, ast.Dict,
    ast.Subscript, ast.Slice, ast.BinOp, ast.BoolOp, ast.UnaryOp, ast.Compare, ast.IfExp,
    ast.Call, ast.Attribute, ast.keyword, ast.ListComp, ast.GeneratorExp, ast.comprehension,
    ast.FormattedValue, ast.JoinedStr, ast.operator, ast.boolop, ast.unaryop, ast.cmpop,
)


def _script(root, command):
    argv(command)
    require(len(command) >= 2 and re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(command[0]).name)
            and not command[1].startswith("-") and command[1].endswith(".py"),
            "automatic replay requires python3 script.py [args...]")
    script = _local(root, command[1])
    require(script.is_file(), "Python workload script is missing")
    return script


def _screen(path, tree, imports, libraries):
    """Allow direct calls to known functions. Disallow dynamic call targets and object access."""
    nodes = list(ast.walk(tree))
    called = {n.func for n in nodes if isinstance(n, ast.Call)}
    objects = {n.value for n in nodes if isinstance(n, ast.Attribute)}
    defined = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    annotations = {n.annotation for n in nodes if isinstance(n, (ast.arg, ast.AnnAssign))}
    annotations.update(n.returns for n in tree.body if isinstance(n, ast.FunctionDef))
    bound = {n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    bound.update(n.arg for n in nodes if isinstance(n, ast.arg))
    functions = _CALLS | defined
    modules = {}
    for alias, (name, member) in imports.items():
        methods, values = libraries[name]
        if not member:
            modules[alias] = (methods, values)
        elif member in methods:
            functions = functions | {alias}
        else:
            require(member in values, f"{path.name}: unsupported import {name}.{member} for automatic replay")
    require(not (imports.keys() & (defined | bound) or defined & bound),
            f"{path.name}: ambiguous function or import binding")
    allowed = (bound | functions | imports.keys() | {"__name__"}) - (vars(builtins).keys() - _CALLS)
    for node in nodes:
        ok = isinstance(node, _NODES)
        detail = "a with block" if isinstance(node, ast.With) else type(node).__name__.lower()
        if isinstance(node, ast.FunctionDef):
            ok = node in tree.body and not node.decorator_list and not getattr(node, "type_params", None)
        elif isinstance(node, ast.Name):
            detail = node.id
            ok = node.id in allowed and (node.id not in modules or node in objects)
            if node in annotations and node.id in {"i32", "u32", "i64", "u64", "f64"}:
                ok = True
            if node.id.startswith("__"):
                ok = node.id == "__name__" and isinstance(node.ctx, ast.Load)
        elif isinstance(node, ast.Call):
            detail = "call to " + node.func.id if isinstance(node.func, ast.Name) else "dynamic call"
            ok = (isinstance(node.func, ast.Name) and node.func.id in functions and node.func.id not in bound
                  or isinstance(node.func, ast.Attribute))
            if isinstance(node.func, ast.Name) and node.func.id in {"map", "filter"}:
                ok = ok and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id in functions
            ok = ok and all(kw.arg not in (None, "file") for kw in node.keywords)
        elif isinstance(node, ast.Dict):
            ok = all(key is not None for key in node.keys)
        elif isinstance(node, ast.Attribute):
            detail = f"attribute .{node.attr}"
            owner = node.value.id if isinstance(node.value, ast.Name) else None
            methods, values = modules.get(owner, (_METHODS, set()))
            ok = isinstance(node.ctx, ast.Load) and node.attr in (methods if node in called else values)
        require(ok, f"{path.name}:{getattr(node, 'lineno', 1)}: cannot automatically replay {detail}. "
                    "Use pure computation, sys.argv, input() and print().")


def _watch_cache(root, source, tracked, absent):
    """Python can execute a timestamp cache after a same-size source edit."""
    folder = source.parent / "__pycache__"
    require(sys.pycache_prefix is None and not folder.is_symlink(),
            "custom or linked Python cache paths need a manual integration")
    if not folder.exists():
        absent.add(folder)
        return
    require(folder.is_dir(), "expected a regular Python cache directory")
    for level in (0, 1, 2):
        cache = Path(cache_from_source(str(source), optimization=str(level or "")))
        require(not cache.is_symlink(), f"linked Python cache at {cache.name}")
        if not cache.exists():
            absent.add(cache)
            continue
        # Compare bytes of newly compiled trusted source. Never unmarshal cache data.
        code = compile(source.read_bytes(), str(source), "exec", dont_inherit=True, optimize=level)
        # Match py_compile's shared root reference even on Python 3.14,
        # where a bare local can be passed as a borrowed reference.
        expected = marshal.dumps((code,)[0])
        require(cache.is_file() and cache.stat().st_size == 16 + len(expected)
                and cache.read_bytes()[16:] == expected,
                f"stale or incompatible Python cache {cache.relative_to(root)}. Review before replay.")
        if tracked is not None:
            tracked.add(cache)


def _main_guard(node):
    match node:
        case ast.If(ast.Compare(ast.Name("__name__"), [ast.Eq()], [ast.Constant("__main__")]), _, []):
            return True
    return False


def _import_view(path, tree, wanted):
    """Keep every import-time expression, even on an unused definition.

    A named import can only reach other functions through a reference. Include
    all references, even aliases or callbacks. A whole-module import exposes
    every body. _screen rejects dynamic access and module namespace changes.
    """
    visible = ast.Module(body=[], type_ignores=[])
    pending = {}
    for node in tree.body:
        if _main_guard(node):
            continue
        if isinstance(node, ast.FunctionDef):
            require(node.name not in pending and not node.name.startswith("__"),
                    f"{path.name}:{node.lineno}: ambiguous function or module hook")
            head = copy(node)
            head.body = []
            pending[node.name] = head, node.body
            node = head
        visible.body.append(node)
    names = list(pending if wanted is None else sorted(wanted))
    names.extend(n.id for n in ast.walk(visible) if isinstance(n, ast.Name))
    while names:
        pair = pending.pop(names.pop(), None)
        if pair is not None:
            head, body = pair
            head.body = body
            names.extend(n.id for n in ast.walk(head) if isinstance(n, ast.Name))
    return visible


def _read_tree(root, path, count):
    relative = path.relative_to(root)
    require(path.is_file() and path.stat().st_size <= 1_000_000 and count < 2000
            and not any(p.startswith(".") or p in IGNORE for p in relative.parts),
            f"untracked Python workload file: {relative}")
    try:
        text = path.read_text(encoding="utf-8")
        _check_encoding(text, path.name)
        tree = ast.parse(text.removeprefix("\ufeff"), filename=path.name)
        compile(tree, path.name, "exec", dont_inherit=True)
        return tree
    except (OSError, SyntaxError, ValueError, OverflowError, RecursionError) as exc:
        raise Problem(f"invalid Python in {path.name}: {exc}") from exc


def python_import_absences(root, command, *, tracked=None):
    """Inspect the script and local caller graph. Pin import resolution for launch."""
    root = Path(root).resolve()
    script = _script(root, command)
    todo, wanted, parsed = {script: None}, {script: None}, {}
    files, libraries, absent, siblings = {}, dict(_LIBRARIES), set(), set()
    while todo:
        path, _ = todo.popitem()
        if path not in parsed:
            tree = parsed[path] = _read_tree(root, path, len(parsed))
            if path.stem not in _LIBRARIES:
                names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
                libraries[path.stem] = names, set()
        tree = parsed[path] if path == script else _import_view(path, parsed[path], wanted[path])
        imports = {}
        files[path] = tree, imports
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for item in node.names:
                direct = isinstance(node, ast.Import)
                name, member = (item.name, None) if direct else (node.module, item.name)
                alias = item.asname or item.name
                reason = f"{path.name}:{node.lineno}: unsupported Python import {name!r} for automatic replay"
                require(name and (name.isidentifier() or not direct and name in _LIBRARIES)
                        and not getattr(node, "level", 0) and alias.isidentifier() and not alias.startswith("__")
                        and (alias not in imports or imports[alias] == (name, member)), reason)
                imports[alias] = name, member
                base = name.partition(".")[0]
                local = path.with_name(base + ".py")
                absent.update(path.with_name(base + ext) for ext in ("", ".pyc", *EXTENSION_SUFFIXES))
                if name in _LIBRARIES:
                    absent.add(local)
                    continue
                require(name not in sys.stdlib_module_names and local.is_file(), reason)
                local = _local(root, local)
                siblings.add(local)
                # A later import can add a new entry point to an already seen module.
                old = wanted.get(local, set())
                if old is not None and member not in old:
                    wanted[local] = None if direct else old | {member}
                    todo[local] = None
    if siblings:
        # A different Python can select different extension modules. With
        # safe-path mode the script directory may not be searched at all.
        require(not os.environ.get("PYTHONSAFEPATH") and not os.environ.get("PYTHONPYCACHEPREFIX")
                and not sys.flags.safe_path and sys.pycache_prefix is None,
                "sibling commands require the default Python path and cache settings")
        require(executable(command, root).samefile(sys.executable),
                "sibling modules require the same Python interpreter for automatic replay")
    for path in sorted(siblings):
        _watch_cache(root, path, tracked, absent)
    for path in sorted(absent):
        require(not path.exists() and not path.is_symlink(),
                f"ambiguous Python import at {path.relative_to(root)}")
    for path, (tree, imports) in files.items():
        _screen(path, tree, imports, libraries)
    if tracked is not None:
        tracked.update(files)
    return absent


def preflight_python_workload(root, command):
    """Reject unsupported effects before profiling or repeating a trusted Python command."""
    python_import_absences(root, command)


def _import_safe(path, siblings):
    """Conservative preflight for the extra imports during function replay."""
    tree = ast.parse(path.read_bytes(), filename=str(path))
    for node in tree.body:
        message = f"{path.name}:{node.lineno}: guard top-level work with if __name__ == '__main__'"
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            require(isinstance(node.value, ast.Constant) or _literal(node.value) is not None, message)
            if isinstance(node, ast.AnnAssign):
                require(isinstance(node.annotation, (ast.Constant, ast.Name)), message)
                targets = [node.target]
            else:
                targets = node.targets
            require(all(isinstance(n, ast.Name) and not n.id.startswith("__") for n in targets), message)
            continue
        if _main_guard(node):
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
            require(all(name in _LIBRARIES or name in siblings for name in names)
                    and all(a.name != "*" and not (a.asname or a.name).startswith("__")
                            for a in node.names), f"{path.name}:{node.lineno}: unsupported module import")
            continue
        require(isinstance(node, ast.FunctionDef) and not node.decorator_list
                and not getattr(node, "type_params", None) and not node.name.startswith("__"), message)
        args = node.args
        params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        types = [node.returns, *(arg.annotation for arg in params if arg)]
        require(all(t is None or isinstance(t, (ast.Name, ast.Constant)) for t in types)
                and all(d is None or isinstance(d, ast.Constant) for d in [*args.defaults, *args.kw_defaults]),
                message)


def _node_binding(root, command, base, source, report, fn):
    from .hot_js import preflight_node_workload, replaceable
    from .translate_links import js_dependencies

    driver = _local(root, command[1])
    files = preflight_node_workload(root, command)
    require(source != driver and source in files and source.suffix in {".mjs", ".mts"},
            "select a function in an imported ES module")
    require((fn["name"], fn["line"]) in replaceable(source),
            "automatic Node integration requires one named function declaration")
    imports = js_dependencies(base, source, report["files"])
    require(all(files.get(p) == sha for p, sha in imports.items()), "Node dependency graph changed")
    return driver, source, imports, fn


def preflight(root, command, draft):
    """Reject unsafe extra imports before running verify_draft on a trusted script."""
    root = Path(root).resolve()
    draft = _local(root, draft)
    report = load(_local(root, draft / "translation.json"))
    require(isinstance(report, dict) and report.get("version") == 1 and report.get("files")
            and isinstance(report.get("source_root"), str), "expected a translation draft")
    exports = [(r, fn) for r in report["files"] for fn in r["functions"] if fn.get("exported")]
    require(report.get("kind", "library") == "library" and len(exports) == 1, "expected one library export")
    record, fn = exports[0]
    base = _local(root, draft / report["source_root"])
    source = _local(root, base / record["path"])
    if Path(command[0]).name == "node":
        require(record["language"] in ("javascript", "typescript"), "expected a JavaScript or TypeScript draft")
        return _node_binding(root, command, base, source, report, fn)
    require(record["language"] == "python", "expected a Python library export")
    script = _script(root, command)
    require(source.parent == script.parent and source.suffix == ".py"
            and (source == script or source.stem.isidentifier() and source.stem != "__init__"),
            "expected a function in the Python script or an imported sibling")
    imports = dependencies(source, {base / r["path"]: r["sha256"] for r in report["files"]})
    siblings = {p.stem for p in imports}
    for path in (source, *imports):
        try:
            _import_safe(_local(root, path), siblings)
        except (SyntaxError, ValueError) as exc:
            raise Problem(f"invalid Python in {path.name}: {exc}") from exc
    return script, source, imports, fn


def library_port(root, command, draft, *, read_only=False):
    """Return a Session port for the real workload. Reuse the audited shared build."""
    root = Path(root).resolve()
    draft = _local(root, draft)
    script, source, imports, fn = preflight(root, command, draft)
    plan = _local(root, draft / PLAN)
    session = Session.from_path(plan, read_only=True)
    evidence = session.audit()
    node = Path(command[0]).name == "node"
    program, ext = ("node", "mjs") if node else ("python3", "py")
    caller = f"caller/call.{ext}"
    require(session.port["kind"] == "library" and session.port["dir"] == "port"
            and bool(session.port.get("node")) == node
            and session.port["adapters"].get("native") == [program, caller, "blood"]
            and "native" in evidence["targets"] and session.sources == ["caller/spec.json"]
            and session.original[:3] == [program, caller, "original"]
            and [_local(root, draft / name) for name in session.original[3:]] == [source, *sorted(imports)],
            f"expected a verified native {program} translation")
    path = _local(root, draft / "caller/spec.json")
    adapter = _local(root, draft / caller)
    spec = load(path)
    languages = {"javascript", "typescript"} if node else {"python"}
    require(spec["language"] in languages and set(spec["functions"]) == {fn["name"]}
            and _local(root, path.parent / spec["source"]) == source
            and spec["source_sha256"] == file_hash(source)
            and {_local(root, path.parent / n): h for n, h in spec.get("imports", {}).items()} == imports
            and file_hash(adapter) == file_hash(ROOT / "runtime" / adapter.name),
            "caller changed, retranslate and verify")
    export = spec["functions"][fn["name"]]
    abi = evidence["build"]
    if node:
        require(set(export["params"]) <= {"i32", "u32", "bool", "utf16"}
                and export["result"] in {"i32", "u32", "bool"} and "addon.node" in abi["artifacts"],
                "Node integration requires a native integer or boolean function with supported parameters")
    args = ["bytes" if t in ("str", "utf16") else t for t in export["params"]]
    require(export["origin"] == fn["name"] and export["symbol"] == fn["symbol"]
            and abi["exports"].get(fn["symbol"]) == {"args": args, "result": export["result"]}
            and any(row["input"]["function"] == fn["name"] and row["expected"]["exit"] == 0
                    for row in evidence["observations"]), "expected a tested native function")
    manifest = _local(root, within(draft, evidence["directory"]) / "abi.json")
    tracked = {script, source, *imports, path, adapter, plan, draft / "translation.json"}
    if node:
        from .hot_js import preflight_node_workload, workload_spec
        absent = set()
        files = preflight_node_workload(root, command, absent=absent)
        path = workload_spec(path, spec, source, script, files, absent, read_only=read_only)
        tracked.update(files)
        tracked.add(path)
    pin = digest("".join(file_hash(p) for p in (script, path, adapter, manifest)).encode())
    runner = [command[0], str(ROOT / f"runtime/hot_patch.{ext}"), str(path.relative_to(root)), pin, *command[1:]]
    port = dict(kind="library", dir=str((draft / "port").relative_to(root)), entry=session.port["entry"],
                sources=sorted(str(p.relative_to(root)) for p in tracked), adapters={"native": runner})
    if node:
        port["node"] = True
    return port
