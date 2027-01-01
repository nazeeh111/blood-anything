"""Build real Blood releases. Parse the compiler's C header, never guess a layout."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile

from .core import (ROOT, atomic, blood_sources, executable, file_hash,
                   load, mkdir, require, save, state, within)
from .process import checked
from .bindings import typed

TYPES = {"int32_t": "i32", "uint32_t": "u32", "double": "f64",
         "uint64_t": "u64", "int64_t": "i64", "bool": "bool"}
EXT = "dylib" if sys.platform == "darwin" else "so"


def read_abi(header):
    exports = {}
    for raw in header.splitlines():
        line = raw.strip()
        if not line.startswith("extern ") or line.startswith('extern "C"'):
            continue
        match = re.fullmatch(r"extern (.+?)\s*\b(\w+)\(([^()]*)\);", line)
        require(match, f"unsupported C declaration: {line}")
        result, name, params = match.groups()
        if name in {"blood_thread_enter", "blood_thread_leave", "blood_last_trap_code",
                    "blood_last_trap_msg", "blood_cdylib_last_trap"}:
            continue
        require(result in TYPES, f"{name}: unsupported C return type {result}")
        require(name not in {"__proto__", "constructor", "then", "prototype"},
                f"ambiguous export name {name}")
        args = []
        parts = [] if params in ("", "void") else [x.strip() for x in params.split(",")]
        while parts:
            arg = parts.pop(0)
            if found := re.fullmatch(r"(const )?uint8_t\s*\*(\w+)_ptr", arg):
                require(parts and parts.pop(0) == f"size_t {found[2]}_len",
                        f"{name}: expected a pointer/length pair")
                args.append("bytes" if found[1] else "mut_bytes")
            else:
                field = arg.split()
                require(len(field) == 2 and field[0] in TYPES and field[1].isidentifier(),
                        f"{name}: unsupported C argument {arg}")
                args.append(TYPES[field[0]])
        exports[name] = {"args": args, "result": TYPES[result]}
    require(exports, "no supported @export declarations in the compiler header")
    require(not any(f"ba_{name}" in exports for name in exports),
            "an export conflicts with another export's checked C wrapper")
    return exports


_selection = ContextVar("blood_cli_selection", default=None)


@contextmanager
def compiler_session(*, refresh=True, trial=None):
    """Resolve once per CLI call, only if it actually needs the default compiler."""
    with ExitStack() as cleanup:
        token = _selection.set({"refresh": refresh, "cleanup": cleanup, "stores": {}, "trial": trial})
        try:
            yield
        finally:
            _selection.reset(token)


def bind_trial(*inputs):
    """Bind an automatic upgrade to the work about to run, before compiler selection."""
    context = _selection.get()
    if context and (trial := context.get("trial")) and trial.event is None:
        trial.bind(*inputs)


def _compiler_env(db, workspace=None):
    context = _selection.get()
    if context and context.get("managed"):
        env = {k: v for k, v in os.environ.items()
               if k not in {"BLOOD_DB", "BLOOD_STD_STORE", "BLOOD_CACHE_DIR"}}
        env["BLOOD_TOOLCHAIN"] = "local"
        if db is None and workspace is not None:
            # A release may change the store format. Share check/lint/build
            # within this invocation but leave the user's existing stores alone.
            stores = context["stores"]
            workspace = workspace.resolve()
            if workspace not in stores:
                temp = context["cleanup"].enter_context(tempfile.TemporaryDirectory(prefix="ba-store-"))
                stores[workspace] = Path(temp) / "store"
            db = stores[workspace]
        if db is not None:
            env["BLOOD_DB"] = str(db)
        return env
    return {**os.environ, "BLOOD_DB": str(db)} if db is not None else None


def compiler_info(compiler="blood", cwd=None, *, db=None):
    context = _selection.get()
    if compiler == "blood" and context is not None:
        if "managed" not in context:
            from .toolchains import selected
            context["managed"] = selected(refresh=context["refresh"], trial=context["trial"])
        compiler = str(context["managed"] or compiler)
    path = executable([compiler], cwd or Path.cwd())
    version = checked([str(path), "--version"], cwd or Path.cwd(), timeout=15, env=_compiler_env(db))
    require(re.match(r"blood \d+\.\d+\.\d+", version), "expected the anomalyco Blood compiler")
    return path, dict(version=version, sha256=file_hash(path))


def _node_addon(out, exports):
    """Emit a checked Node-API binding, keeping the runtime trap query on the same thread."""
    node = executable(["node"], out).resolve()
    inc = Path(os.getenv("NODE_INCLUDE", node.parent.parent / "include" / "node"))
    require((inc / "node_api.h").is_file(), "missing node_api.h, set NODE_INCLUDE")
    signatures, source, init = [], [], []
    names = {v: k for k, v in TYPES.items()}
    napi = dict(i32="int32", u32="uint32", bool="int32", f64="double",
                i64="bigint_int64", u64="bigint_uint64")
    for index, (fn, spec) in enumerate(exports.items()):
        wrapper = f"ba_wrap_{index}"
        signatures.append(f"    __typeof__(&{fn}) fn{index};")
        n = len(spec["args"])
        source += [f"static napi_value {wrapper}(napi_env env, napi_callback_info info) {{",
                   f"  size_t argc = {n+1}; napi_value args[{n+1}], result;",
                   "  void *data;",
                   "  CHECK(napi_get_cb_info(env, info, &argc, args, NULL, &data));",
                   "  const struct ba_library *lib = data;",
                   f'  if (argc != {n}) {{ napi_throw_type_error(env, NULL, "argument count"); return NULL; }}']
        call = []
        for i, k in enumerate(spec["args"]):
            if k.endswith("bytes"):
                source += [f"  size_t len{i}; void *p{i}; napi_typedarray_type type{i};",
                           f"  CHECK(napi_get_typedarray_info(env, args[{i}], &type{i}, &len{i}, &p{i}, NULL, NULL));",
                           f'  if (type{i} != napi_uint8_array && type{i} != napi_uint8_clamped_array) {{ napi_throw_type_error(env, NULL, "expected bytes"); return NULL; }}']
                call += [f"p{i}", f"len{i}"]
            else:
                ctype = "int32_t" if k == "bool" else names[k]
                extra = ""
                if k.endswith("64") and k != "f64":
                    source.append(f"  bool exact{i};")
                    extra = f", &exact{i}"
                source += [f"  {ctype} v{i};",
                           f"  CHECK(napi_get_value_{napi[k]}(env, args[{i}], &v{i}{extra}));"]
                call.append(f"v{i}")
        kind = spec["result"]
        source += [f"  {names[kind]} value = lib->fn{index}({', '.join(call)});",
                   '  if (lib->trap()) { napi_throw_error(env, "BLOOD_TRAP", lib->message()); return NULL; }',
                   f"  CHECK(napi_create_{napi[kind]}(env, value, &result));",
                   "  return result;", "}"]
        init += [f'    BIND(fn{index}, "{fn}");',
                 f'    CHECK(napi_create_function(env, "{fn}", NAPI_AUTO_LENGTH, {wrapper}, lib, &f));',
                 f'    CHECK(napi_set_named_property(env, result, "{fn}", f));']
    addon = (ROOT / "runtime/addon.c").read_text()
    for section, lines in (("signatures", signatures), ("callbacks", source), ("exports", init)):
        addon = addon.replace(f"/* {section} */", "\n".join(lines))
    atomic(out / "addon.c", addon.encode())
    flags = ["-shared", "-fPIC", "-ldl"]
    if sys.platform == "darwin":
        checked(["install_name_tool", "-id", "@loader_path/libport.dylib", "libport.dylib"], out)
        checked(["codesign", "--force", "--sign", "-", "libport.dylib"], out)
        flags = ["-bundle", "-undefined", "dynamic_lookup"]
    checked([os.getenv("CC", "cc"), "-O2", *flags, "-I", str(inc), "addon.c",
             "-o", "addon.node"], out)


def _argv_json(config):
    return bool(config.get("node_args") or config.get("python_args"))


def build(root, config, *, compiler="blood", destination=None, db=None):
    kind = config.get("kind")
    require(kind in ("app", "library"), "port.kind must be app or library")
    folder = within(root, config["dir"])
    entry = config.get("entry")
    require(isinstance(entry, str) and re.fullmatch(r"[a-zA-Z_][\w.-]*", entry),
            "port.entry must be a Blood package or entry point")
    native_js = config.get("node", False)
    require(type(native_js) is bool, "port.node must be a boolean")
    targets = list(config.get("targets", ["native"]) if kind == "app" else config.get("adapters", {"native": []}))
    require(targets and set(targets) <= {"native", "wasm"}, "expected native and/or wasm adapters")
    if kind == "app":
        require(targets in (["native"], ["native", "wasm"]), "app targets must be native or native and wasm")
    before = blood_sources(folder)
    exe, tool = compiler_info(compiler, root, db=db)
    env = _compiler_env(db, folder)
    if destination is None:
        builds = mkdir(state(root) / "builds")
        out = Path(tempfile.mkdtemp(prefix="port-", dir=builds))
    else:
        out = destination.absolute()
        require(not out.exists(), f"refusing to overwrite {out}")
        mkdir(out)
    warnings = []
    for command in ("check", "lint"):
        result = checked([str(exe), command], folder, env=env)
        if result and not result.startswith("ok:"):
            warnings.append(result[:800])
    cmd = [str(exe), "build", entry, "--release"]
    # Older Apple Clang versions build native binaries but lack a wasm32 backend.
    wasm_env = (env or os.environ).copy()
    if compiler_for_wasm := wasm_env.get("BA_WASM_CC"):
        wasm_env["BLOOD_CC"] = compiler_for_wasm
    abi = {"version": 1, "compiler": tool, "sources": before, "entry": entry,
           "machine": platform.machine(), "os": sys.platform, "diagnostics": warnings}
    if kind == "app":
        checked([*cmd, "-o", str(out / "app")], folder, env=env)
        abi["native"] = {"file": "app", "sha256": file_hash(out / "app")}
        if "wasm" in targets:
            checked([*cmd, "--target", "wasm32-wasip1", "-o", str(out / "app.wasm")],
                    folder, timeout=900, env=wasm_env)
            abi["wasm"] = {"file": "app.wasm", "sha256": file_hash(out / "app.wasm")}
            launcher = (ROOT / "runtime" / "wasi.mjs").read_text()
            if _argv_json(config):
                marker = "const argvAsStdin = false;"
                require(launcher.count(marker) == 1, "missing WASI argument transport")
                launcher = launcher.replace(marker, "const argvAsStdin = true;")
                abi["wasm"]["stdin"] = "argv-json"
            (out / "wasi.mjs").write_text(launcher)
    else:
        lib = f"libport.{EXT}"
        header = out / "port.h"
        checked([*cmd, "--emit", "cdylib", "--emit-header", str(header), "-o", str(out / lib)], folder, env=env)
        exports = abi["exports"] = read_abi(header.read_text())
        if "wasm" in targets:
            checked([*cmd, "--target", "wasm32-unknown-unknown", "--emit", "cdylib",
                     "-o", str(out / "port.wasm")], folder, timeout=600, env=wasm_env)
            abi["wasm"] = {"file": "port.wasm", "sha256": file_hash(out / "port.wasm")}
        if native_js:
            _node_addon(out, exports)
        abi["native"] = {"file": lib, "sha256": file_hash(out / lib)}
        typed(out, exports)
        for name in ("native.py", "bridge.mjs", "web.mjs"):
            shutil.copyfile(ROOT / "runtime" / name, out / name)
    require(before == blood_sources(folder), "Blood sources changed during build")
    abi["artifacts"] = {file.relative_to(out).as_posix(): file_hash(file) for file in sorted(out.rglob("*"))
                        if file.is_file() and not any(part.startswith(".") for part in file.relative_to(out).parts)}
    save(out / "abi.json", abi)
    return out, abi


def check_build(out, abi):
    require(load(out / "abi.json") == abi, "build metadata changed")
    for name, sha in abi["artifacts"].items():
        require(file_hash(within(out, name)) == sha, f"artifact {name} changed after build")


def application(out, target):
    if target == "wasm":
        return ["node", "--disable-warning=ExperimentalWarning", str(out / "wasi.mjs")]
    return [str(out / "app")]


def targets(root, config, *, compiler="blood", shared=None, db=None):
    if config["kind"] == "command":
        return {"command": (config["command"], {}, None)}, None, None
    if shared is None:
        out, abi = build(root, config, compiler=compiler, db=db)
    else:
        out, abi = shared
        app = config["kind"] == "app"
        requested = config.get("targets", ["native"]) if app else config["adapters"]
        require(config["kind"] in ("app", "library") and out.is_relative_to(root)
                and app == ("exports" not in abi)
                and all(name in abi for name in requested)
                and (not app or "wasm" not in requested or
                     _argv_json(config) == (abi["wasm"].get("stdin") == "argv-json"))
                and abi["entry"] == config["entry"]
                and abi["sources"] == blood_sources(within(root, config["dir"]))
                and abi["compiler"] == compiler_info(compiler, root, db=db)[1], "shared package changed")
        check_build(out, abi)
    if config["kind"] == "app":
        return {name: (application(out, name), {}, None)
                for name in config.get("targets", ["native"])}, out, abi
    runners = {}
    for name, cmd in config["adapters"].items():
        env = dict(BA_BUILD=str(out), BA_TARGET=name, BA_MODE="blood")
        runners[name] = (cmd, env, abi[name]["sha256"])
    return runners, out, abi
