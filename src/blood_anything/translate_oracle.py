"""Compile the original file and typed C entry points for explicit verification."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import tomllib

from .bindings import SCALARS
from .core import LIMIT, Problem, digest, executable, file_hash, key, mkdir, require
from .process import checked
from .translate_tokens import lex
from .translate_tagged import TAGGED


_NAME = r"[A-Za-z_][A-Za-z_0-9]*"
# Consume comments without backtracking into a commented-out package clause.
_GO_SPACE = r"(?:\s|//[^\n]*|/\*[\s\S]*?\*/)*+"
_GO_PACKAGE = re.compile(rf"\A{_GO_SPACE}package\b{_GO_SPACE}({_NAME})\b")
_HEADERS = "#include <stdint.h>\n#include <stddef.h>\n#include <stdbool.h>\n"


def _names(i, origin):
    # An original function can itself be named a0 or n0.
    return tuple(s + "_" if s == origin else s for s in (f"a{i}", f"n{i}"))


def _c(symbol, origin, params, result, cpp):
    decl, args = [], []
    for i, kind in enumerate(params):
        arg, size = _names(i, origin)
        if kind == "bytes":
            decl.extend([f"const uint8_t *{arg}", f"size_t {size}"])
            args.extend([arg, size])
        else:
            decl.append(f"{SCALARS[kind][0]} {arg}")
            args.append(arg)
    prefix = 'extern "C" ' if cpp else ""
    return (f"{prefix}{SCALARS[result][0]} {symbol}({', '.join(decl) or 'void'}) {{\n"
            f"    return {origin}({', '.join(args)});\n}}\n")


def _rust(symbol, origin, params, result, edition):
    decl, args = [], []
    for i, kind in enumerate(params):
        if kind in ("bytes", "utf8"):
            decl.extend([f"a{i}: *const u8", f"n{i}: usize"])
            # Rust slices require a non-null pointer even when empty.
            lib = "std" if edition == "2015" else "core"
            value = (f"if n{i} == 0 {{ &[] }} else {{ unsafe {{ "
                     f"::{lib}::slice::from_raw_parts(a{i}, n{i}) }} }}")
            if kind == "utf8":
                value = f'::{lib}::str::from_utf8({value}).expect("invalid UTF-8 oracle input")'
            args.append(value)
        else:
            decl.append(f"a{i}: {kind}")
            # The native front end maps isize/usize to i64/u64.
            args.append(f"a{i} as _" if kind in {"i64", "u64"} else f"a{i}")
    # A Rust i8/i16 (or u8/u16) result widens losslessly to its wire type.
    cast = ".into()" if result in {"i32", "u32"} else ""
    if result in {"i64", "u64"}:
        cast = f" as {result}"
    # For a package the wrapper lives beside its function in the original module.
    scope = "self" if edition else "crate"
    attr = "unsafe(no_mangle)" if edition == "2024" else "no_mangle"
    call = f"{scope}::{origin}({', '.join(args)})"
    if result == "option_i32":
        result = "i64"
        call = f"match {call} {{ Some(v) => v as i64, None => 2147483648i64 }}"
    elif result == "result_i32":
        result = "i64"
        decl.extend(["error: *mut u8", "capacity: usize"])
        call = f"""match {call} {{
        Ok(v) => v as i64,
        Err(message) => {{
            let bytes = message.as_bytes();
            if bytes.len() > capacity || error.is_null() {{ return -2147483649i64; }}
            unsafe {{ ::core::ptr::copy_nonoverlapping(bytes.as_ptr(), error, bytes.len()); }}
            2147483648i64 + bytes.len() as i64
        }}
    }}"""
    return (f'#[{attr}]\npub extern "C" fn {symbol}({", ".join(decl)}) -> {result} {{\n'
            f"    {call}{cast}\n}}\n")


def _go(symbol, origin, params, result):
    decl, args = [], []
    for i, kind in enumerate(params):
        arg, size = _names(i, origin)
        if kind in ("bytes", "utf8"):
            decl.extend([f"{arg} *C.uint8_t", f"{size} C.size_t"])
            value = f"unsafe.Slice((*byte)(unsafe.Pointer({arg})), int({size}))"
            if kind == "utf8":
                value = f"string({value})"
        else:
            decl.append(f"{arg} {SCALARS[kind][3]}")
            value = f"{SCALARS[kind][2]}({arg})"
        # Go int and int64 share the wire type but are distinct parameter types.
        args.append(f"reflect.ValueOf({value}).Convert(fn.Type().In({i}))")
    getter = {"i32": "Int", "i64": "Int", "u32": "Uint", "u64": "Uint",
              "f64": "Float", "bool": "Bool"}[result]
    ret = SCALARS[result][3]
    return (f"//export {symbol}\nfunc {symbol}({', '.join(decl)}) {ret} {{\n"
            f"    fn := reflect.ValueOf({origin})\n"
            f"    result := fn.Call([]reflect.Value{{{', '.join(args)}}})[0]\n"
            f"    return {ret}(result.{getter}())\n}}\n")


def _units(source: bytes, language: str, functions: dict[str, dict], *, edition=None) -> dict[str, bytes]:
    """Render standalone translation units without invoking any source tool."""
    require(language in {"c", "cpp", "rust", "go"}, f"no native oracle for {language}")
    require(functions, "no functions selected for verification")
    path = rf"{_NAME}(?:::{_NAME})*" if language in {"rust", "cpp"} else _NAME
    wrappers, seen = [], set()
    sequences = {"bytes", "utf8"} if language in ("rust", "go") else {"bytes"}
    for name, spec in functions.items():
        origin = spec.get("origin") or name
        symbol = "oracle_" + spec["symbol"]
        params, result = spec["params"], spec["result"]
        require(re.fullmatch(path, origin) and re.fullmatch(_NAME, symbol),
                f"invalid native name for {name!r}")
        require(symbol not in seen, f"duplicate oracle symbol {symbol}")
        seen.add(symbol)
        require((result in SCALARS or language == "rust" and result in TAGGED.values())
                and all(t in SCALARS or t in sequences or language == "rust" and t == "u8"
                        for t in params),
                f"unsupported native signature for {name!r}")
        if language == "rust":
            wrappers.append(_rust(symbol, origin, params, result, edition))
        elif language == "go":
            wrappers.append(_go(symbol, origin, params, result))
        else:
            wrappers.append(_c(symbol, origin, params, result, language == "cpp"))
    body = "\n".join(wrappers)
    if language == "go":
        # c-shared needs a main package. Rewrite only the declaration in our copy.
        text = source.decode("utf-8")
        package = _GO_PACKAGE.match(text)
        require(package, "expected a Go package declaration")
        text = text[:package.start(1)] + "main" + text[package.end(1):]
        tokens = lex(text, "go")
        main = any(a.text == "func" and b.text == "main" for a, b in zip(tokens, tokens[1:]))
        imports = f'package main\n/*\n{_HEADERS}*/\nimport "C"\nimport "reflect"\n'
        if any(t in sequences for spec in functions.values() for t in spec["params"]):
            imports += 'import "unsafe"\n'
        if not main:
            body += "\nfunc main() {}\n"
        return {"source.go": text.encode(), "caller.go": (imports + "\n" + body).encode()}
    if language == "rust":
        return {"caller.rs": source + b"\n" + body.encode()}
    return {"caller." + language: source + b"\n" + (_HEADERS + body).encode()}


def _manifest(path: Path, base: Path) -> Path | None:
    for parent in path.parents:
        if not parent.is_relative_to(base):
            break
        manifest = parent / "Cargo.toml"
        require(not manifest.is_symlink(), f"refusing symlink {manifest}")
        if manifest.is_file():
            return manifest
    return None


def _config(data):
    try:
        config = tomllib.loads(data.decode())
    except ValueError as exc:
        raise Problem(f"invalid Cargo.toml: {exc}") from exc
    for key in ("package", "workspace", "features"):
        require(isinstance(config.get(key, {}), dict), f"invalid Cargo {key} table")
    require(isinstance(config.get("workspace", {}).get("package", {}), dict),
            "invalid workspace.package table")
    return config


def _root(config, directory, files, source):
    lib = config.get("lib", {})
    require(isinstance(lib, dict) and isinstance(lib.get("path", ""), str),
            "invalid Cargo library path")
    root = directory / lib.get("path", "src/lib.rs")
    main = directory / "src/main.rs"
    require(root.is_relative_to(directory) and ".." not in root.parts,
            "Cargo library path escapes the package")
    if main in files and (source == main or root not in files and "lib" not in config):
        return main
    return root


class _Workspace(dict):
    """Keep the exact source map used by callers, plus a transient rustc build order."""

    def __init__(self, base, order):
        super().__init__()
        self.order = tuple(order)
        for crate in self.order:
            require(crate.root.is_relative_to(base) and crate.manifest == crate.root / "Cargo.toml"
                    and crate.manifest in crate.files and crate.lib in crate.files,
                    "missing Cargo package manifest or crate root")
            for path, sha in crate.files.items():
                require(path.is_relative_to(base) and self.get(path, sha) == sha,
                        f"conflicting Rust workspace input {path}")
                self[path] = sha

    def check_build_scripts(self):
        # build.rs can appear without changing a single manifest or selected module.
        for crate in self.order:
            build = crate.root / "build.rs"
            if build.exists() or build.is_symlink():
                config = _config(_rust_snapshot(crate.manifest, self[crate.manifest]))
                require(config["package"].get("build") is False, "Cargo build scripts are unsupported")


def crate_sources(base: Path, source: Path, records: list[dict], *, graph=None) -> dict[Path, str] | None:
    """Select the nearest package from the already-discovered Rust sources only."""
    base, source = base.absolute(), source.absolute()
    manifest = _manifest(source, base)
    if manifest is None:
        return None
    folder = manifest.parent
    files = {}
    for rec in records:
        path = base / rec["path"]
        if (rec["language"] == "rust" and path.is_relative_to(folder)
                and _manifest(path, folder) == manifest):
            files[path] = rec["sha256"]
    require(source in files, f"missing Rust source record for {source}")
    data = manifest.read_bytes()
    config = _config(data)
    root = _root(config, folder, files, source)
    if root not in files or not source.is_relative_to(root.parent):
        return None  # A loose source file, example or separate integration test.
    lib = config.get("lib", {})
    build = folder / "build.rs"
    if (any(config.get(k) for k in ("dependencies", "build-dependencies", "build_dependencies", "target",
                                   "patch", "replace"))
            or config.get("package", {}).get("build") or lib.get("proc-macro") or lib.get("proc_macro")
            or lib.get("crate-type") or build.exists() or build.is_symlink()):
        if graph is None:
            from .cargo_graph import cargo_graph
            graph = cargo_graph(base, records)
        package = _Workspace(base, graph.order(source))
        require(package.order and package.order[-1].lib == root and package.get(manifest) == digest(data)
                and all(package.get(path) == sha for path, sha in files.items()),
                "Cargo dependency graph changed or does not cover the requested crate")
        return package
    files[manifest] = digest(data)
    if config.get("package", {}).get("edition") == {"workspace": True} and "workspace" not in config:
        workspace = _manifest(folder, base)
        require(workspace, "inherited Rust edition requires the workspace Cargo.toml")
        files[workspace] = file_hash(workspace)
    return files


def _rust_snapshot(path, sha):
    require(".." not in path.parts and not any(p.lower().startswith(".env") for p in path.parts)
            and not path.is_symlink() and path.resolve() == path and path.is_file(),
            f"invalid Rust package input {path}")
    data = path.read_bytes()
    require(digest(data) == sha, f"{path} changed since translation")
    return data


def _crate_units(source, hashes, functions):
    """Mirror hashed package inputs, without running Cargo or its build scripts."""
    manifests = sorted((p for p in hashes if p.name == "Cargo.toml" and p.parent in source.parents),
                       key=lambda p: len(p.parts))
    require(manifests and source in hashes, "expected Cargo.toml and selected Rust source")
    directory = manifests[-1].parent
    snapshots = {}
    for path, sha in hashes.items():
        require(path in manifests or path.suffix == ".rs" and path.is_relative_to(directory),
                f"unexpected Rust package input {path}")
        snapshots[path] = _rust_snapshot(path, sha)
    config = _config(snapshots[manifests[-1]])
    root = _root(config, directory, hashes, source)
    require(root in hashes, f"missing Rust crate root {root}")
    edition = config.get("package", {}).get("edition", "2015")
    if edition == {"workspace": True}:
        workspace = _config(snapshots[manifests[0]]).get("workspace", {})
        edition = workspace.get("package", {}).get("edition")
    require(edition in ("2015", "2018", "2021", "2024"), f"unsupported Rust edition {edition!r}")
    require(not config.get("features", {}).get("default"),
            "default Cargo features need a project-specific build")
    snapshots[source] = _units(snapshots[source], "rust", functions, edition=edition)["caller.rs"]
    units = {p.relative_to(directory).as_posix(): data for p, data in snapshots.items()
             if p.suffix == ".rs"}
    return units, root.relative_to(directory).as_posix(), edition


def _workspace_units(source, package, functions):
    """Prepare all inputs before compiling. Only the selected crate gets C entry points."""
    require(source in package.order[-1].files and
            package == {p: sha for c in package.order for p, sha in c.files.items()},
            "unexpected Rust workspace input")
    package.check_build_scripts()
    units, jobs, built = {}, [], {}
    for path, sha in package.items():
        if path.name == "Cargo.toml":
            _rust_snapshot(path, sha)
    for i, crate in enumerate(package.order):
        require(re.fullmatch(_NAME, crate.name) and crate.root not in built,
                "invalid or repeated Rust crate")
        final = i == len(package.order) - 1
        directory = Path(f"crate-{i}")
        for path, sha in crate.files.items():
            if path.name == "Cargo.toml":
                continue
            require(path.suffix == ".rs" and path.is_relative_to(crate.root),
                    f"unexpected Rust crate input {path}")
            data = _rust_snapshot(path, sha)
            _local_rust(path, data)
            if final and path == source:
                data = _units(data, "rust", functions, edition=crate.edition)["caller.rs"]
            units[(directory / path.relative_to(crate.root)).as_posix()] = data
        entry = (directory / crate.lib.relative_to(crate.root)).as_posix()
        require(entry in units, "missing Rust crate root")
        kind = "cdylib" if final else "rlib"
        cmd = ["rustc", f"--edition={crate.edition}", "--crate-name", crate.name,
               f"--crate-type={kind}", "-C", "opt-level=3", "-C", "overflow-checks=yes",
               "-C", f"metadata=ba{i}", "-L", "dependency=deps"]
        for alias, dep in sorted(crate.deps.items()):
            require(dep in built and re.fullmatch(_NAME, alias) and alias not in {"core", "std"},
                    f"unresolved or shadowing Cargo dependency {alias}")
            cmd.extend(["--extern", f"{alias}={built[dep]}"])
        cmd.append(entry)
        if not final:
            built[crate.root] = f"deps/lib{crate.name}-{i}.rlib"
            cmd.extend(["-o", built[crate.root]])
        jobs.append(cmd)
    return units, jobs


def _local_rust(path, data):
    """A path-only oracle cannot account for additional compile-time inputs."""
    macros = {"include", "include_bytes", "include_str", "env", "option_env"}
    tokens = lex(data.decode("utf-8-sig"), "rust")
    for i, (token, following) in enumerate(zip(tokens, tokens[1:])):
        macro = token.text in macros and following.text in {"!", "as"}
        attribute = token.text == "path" and following.text == "=" and i and tokens[i - 1].text in {"[", ",", "#"}
        if macro or attribute:
            raise Problem(f"{path.name}:{token.line}: untracked Rust compile-time input {token.text}")


def _rust_compiler(work):
    # rustup proxies may select a different toolchain without changing their own bytes.
    rustc = executable(["rustc"], work)
    return [str(rustc), file_hash(rustc), checked(["rustc", "--version", "--verbose"], work)]


def _dependencies(work, package, commands, cache):
    """Reuse only exact rlibs within this verification. Never cache the oracle itself."""
    (work / "deps").mkdir()
    compiler = _rust_compiler(work) if cache is not None and commands else None
    used = sum(len(data) for _, data in cache.values()) if cache is not None else 0
    inputs, saved = {}, {}
    for crate, command in zip(package.order[:-1], commands, strict=True):
        target = work / command[-1]
        if cache is not None:
            fingerprint = key([compiler, command, {str(p): sha for p, sha in crate.files.items()},
                               {alias: inputs[root] for alias, root in crate.deps.items()}])
            inputs[crate.root] = fingerprint
            if fingerprint in cache:
                sha, data = cache[fingerprint]
                require(digest(data) == sha, "cached Rust dependency changed")
                with target.open("xb") as handle:
                    handle.write(data)
                continue
        checked(command, work, timeout=1800)
        require(target.is_file() and not target.is_symlink(), "rustc produced no dependency library")
        if cache is not None and len(cache) + len(saved) < 256 and target.stat().st_size <= LIMIT - used:
            data = target.read_bytes()
            saved[fingerprint] = digest(data), data
            used += len(data)
    return saved


def _header_hashes(depfile: Path, entry: str) -> dict[Path, str]:
    """Read one compiler-produced Make rule. Never run make or a shell."""
    try:
        raw = depfile.read_bytes().decode().removesuffix("\n").replace("\\\n", " ")
    except (OSError, UnicodeError) as exc:
        raise Problem(f"cannot read C/C++ compiler dependencies: {exc}") from exc
    require(raw.startswith("oracle: ") and raw.isprintable(),
            "invalid C/C++ dependency rule, check header paths for control characters")
    work = depfile.parent
    headers = {}
    seen_entry = False
    for word in re.split(r"(?<!\\) +", raw.removeprefix("oracle: ").strip(" ")):
        # Clang/GCC escape spaces and # with a backslash, and $ by doubling.
        require(re.fullmatch(r"(?:\\[ #]|\$\$|[^\\ $#])+", word),
                "unsupported escape in C/C++ dependency path")
        name = word.replace(r"\ ", " ").replace(r"\#", "#").replace("$$", "$")
        if name == entry:
            seen_entry = True
            continue
        path = work / name
        # Apple Clang inserts SDK metadata before the unit, even with -MM.
        if (sys.platform == "darwin" and not seen_entry and path.name == "SDKSettings.json"
                and path.parent.suffix == ".sdk" and path.parent.parent.name == "SDKs"):
            continue
        require(not any(s.lower().startswith(".env") for s in path.parts),
                "refusing a private .env C/C++ dependency")
        try:
            header = path.resolve(strict=True)
            require(header == Path(os.path.abspath(path)) and not header.is_relative_to(work)
                    and header.is_file(), f"expected a regular, non-symlink local header: {path}")
            headers[header] = file_hash(header)
        except (OSError, RuntimeError) as exc:
            raise Problem(f"cannot track C/C++ header {path}: {exc}") from exc
    require(seen_entry, "C/C++ dependency output omitted the translation unit")
    return headers


def compile_oracle(source: Path, out: Path, language: str, functions: dict[str, dict], *,
                   rust_crate: dict[Path, str] | None = None,
                   rust_cache: dict[str, tuple[str, bytes]] | None = None,
                   dependencies: dict[Path, str] | None = None) -> Path:
    """Build from one snapshot. Publish only a complete library, without replacement."""
    require(dependencies is None or isinstance(dependencies, dict) and not dependencies,
            "expected an empty dependency map")
    headers = {}
    jobs, saved = [], {}
    if rust_crate is not None:
        require(language == "rust", "crate inputs require a Rust source")
        hashes = rust_crate
        if isinstance(hashes, _Workspace):
            units, jobs = _workspace_units(source.absolute(), hashes, functions)
        else:
            units, entry, edition = _crate_units(source.absolute(), hashes, functions)
    else:
        require(not any(p.lower().startswith(".env") for p in (*source.parts, *source.resolve().parts)),
                "refusing a private .env source")
        snapshot = source.read_bytes()
        if language in {"c", "cpp"}:
            require(not re.search(rb'(?im)^\s*#\s*(?:include(?:_next)?|import|define)\b[^\r\n]*["</]\.env',
                                  snapshot.replace(b"\\\n", b"")),
                    "refusing a private .env C/C++ dependency")
        hashes = {source: digest(snapshot)}
        units = _units(snapshot, language, functions)
        entry, edition = "caller.rs", "2021"
    extension = "dylib" if sys.platform == "darwin" else "so"
    library = mkdir(out) / f"original.{extension}"
    require(not library.exists() and not library.is_symlink(), f"{library} already exists")
    with TemporaryDirectory(dir=out, prefix=".oracle-") as temp:
        work = Path(temp).resolve()
        for filename, data in units.items():
            (work / filename).parent.mkdir(parents=True, exist_ok=True)
            (work / filename).write_bytes(data)
        if language == "go":
            cmd = ["go", "build", "-trimpath", "-buildmode=c-shared", "-o", library.name,
                   "source.go", "caller.go"]
        elif jobs:
            saved = _dependencies(work, hashes, jobs[:-1], rust_cache)
            cmd = [*jobs[-1], "-o", library.name]
        elif language == "rust":
            cmd = ["rustc", f"--edition={edition}", "--crate-type=cdylib", "-C", "opt-level=3",
                   "-C", "overflow-checks=yes", "./" + entry, "-o", library.name]
        else:
            cpp = language == "cpp"
            cc = os.environ.get("CXX", "c++") if cpp else os.environ.get("CC", "cc")
            entry = "caller." + language
            common = [cc, "-std=c++17" if cpp else "-std=c11", "-O3", "-fPIC",
                      "-iquote", str(source.resolve().parent), "-MT", "oracle", entry]
            # Compare a preflight against the actual compile, including nested includes.
            try:
                checked([*common, "-MM", "-MF", "before.d"], work, timeout=1800)
            except Problem as exc:
                if ".env" in str(exc).lower():
                    raise Problem("refusing a private .env C/C++ dependency") from None
                raise
            headers = _header_hashes(work / "before.d", entry)
            cmd = [*common, "-MMD", "-MF", "after.d",
                   "-dynamiclib" if sys.platform == "darwin" else "-shared", "-o", library.name]
        checked(cmd, work, env={**os.environ, "CGO_ENABLED": "1", "GOTOOLCHAIN": "local",
                                "GOWORK": "off", "GOPROXY": "off"}, timeout=1800)
        built = work / library.name
        require(built.is_file() and not built.is_symlink(), "compiler produced no original library")
        if language in {"c", "cpp"}:
            require(_header_hashes(work / "after.d", entry) == headers,
                    "C/C++ header dependencies changed during compilation")
            headers.pop(source.resolve(), None)
        if isinstance(hashes, _Workspace):
            hashes.check_build_scripts()
        for path, sha in hashes.items():
            require((rust_crate is None or path.absolute() == path.resolve()) and file_hash(path) == sha,
                    f"original changed during compilation: {path}")
        try:
            os.link(built, library)
        except FileExistsError as exc:
            raise Problem(f"{library} already exists, kept its contents") from exc
    if rust_cache is not None:
        rust_cache.update(saved)
    if dependencies is not None:
        dependencies.update(headers)
    return library
