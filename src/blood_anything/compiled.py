"""Original C, C++, Go and Rust oracles for bounded single-function lifting."""
from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .core import file_hash, mkdir, require, state
from .process import checked

LANG = {".c": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".rs": "rust", ".go": "go"}
VALUE = r"([a-zA-Z0-9_ ()*+\-]+)"
SIGNATURE = {
    "c": r"(?:#include\s+<stdint.h>\s*)?(?:static\s+)?(?:int|int32_t)\s+NAME\s*\(([^()]*)\)\s*",
    "cpp": r'(?:(?:#include\s+<(?:stdint.h|cstdint)>)\s*)?(?:extern\s+"C"\s+)?(?:int|int32_t|std::int32_t)\s+NAME\s*\(([^()]*)\)\s*',
    "rust": r"(?:pub\s+)?fn\s+NAME\s*\(([^()]*)\)\s*->\s*i32\s*",
    "go": r"package\s+main\s+func\s+NAME\s*\(([^()]*)\)\s*int32\s*",
}
PARAM = {
    "c": r"(?:int|int32_t)\s+(\w+)",
    "cpp": r"(?:int|int32_t|std::int32_t)\s+(\w+)",
    "rust": r"(\w+)\s*:\s*i32",
    "go": r"(\w+)\s+int32",
}


def extract_compiled(code, suffix, name):
    lang = LANG[suffix]
    start = SIGNATURE[lang].replace("NAME", re.escape(name))
    returns = r"(?:return\s+)?" if lang == "rust" else r"return[ \t]+"
    match = re.fullmatch(start + r"\{\s*" + returns + VALUE + r";?\s*\}", code.strip())
    require(match, "expected one integer function in a source file, see docs/workflow.md")
    params = []
    for arg in match[1].split(","):
        field = re.fullmatch(PARAM[lang], arg.strip())
        require(field and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", field[1]),
                "use individually typed int, int32_t, i32 or int32 parameters")
        params.append(field[1])
    require(not re.search(r"--|\+\+|\*\*|\d_\d|\b0[0-9]", match[2]),
            "unsupported operator or literal")
    return params, ast.parse(match[2].strip(), mode="eval").body


def compile_original(root, path, name, count, out):
    lang = LANG[path.suffix]
    source = path.read_bytes()
    sha = file_hash(path)
    require(source == path.read_bytes(), "source changed during setup")
    variables = [f"arg{i}" for i in range(count)]
    names = ", ".join(variables)
    extension = "dylib" if sys.platform == "darwin" else "so"
    directory = mkdir(mkdir(state(root) / "oracles") / out)
    lib = directory / f"source.{extension}"
    require(not lib.exists(), f"{lib} already exists. Choose a new output name.")
    with TemporaryDirectory(prefix="ba-original-") as temp:
        work = Path(temp)
        if lang in ("c", "cpp"):
            decl = ", ".join("int32_t " + v for v in variables)
            prefix = 'extern "C" ' if lang == "cpp" else ""
            body = (f'\n#include <stdint.h>\n{prefix}int32_t ba_lift_oracle({decl}) '
                    f'{{ return {name}({names}); }}\n')
            unit = "caller." + lang
            (work / unit).write_bytes(source + body.encode())
            cc = os.environ.get("CXX", "c++") if lang == "cpp" else os.environ.get("CC", "cc")
            command = [cc, "-O3", "-fPIC", "-dynamiclib" if sys.platform == "darwin" else "-shared",
                       unit, "-o", str(lib)]
        elif lang == "rust":
            decl = ", ".join(v + ": i32" for v in variables)
            body = (f'\n#[no_mangle]\npub extern "C" fn ba_lift_oracle({decl}) -> i32 '
                    f'{{ {name}({names}) }}\n')
            (work / "caller.rs").write_bytes(source + body.encode())
            command = ["rustc", "--edition=2021", "--crate-type=cdylib", "-C", "opt-level=3",
                       "-C", "overflow-checks=yes", "caller.rs", "-o", str(lib)]
        else:
            (work / "source.go").write_bytes(source)
            decl = ", ".join(v + " C.int32_t" for v in variables)
            cast = ", ".join(f"int32({v})" for v in variables)
            (work / "caller.go").write_text(
                'package main\n// #include <stdint.h>\nimport "C"\n\n//export ba_lift_oracle\n'
                f'func ba_lift_oracle({decl}) C.int32_t {{return C.int32_t({name}({cast}))}}\n'
                'func main() {}\n')
            command = ["go", "build", "-trimpath", "-buildmode=c-shared", "-o", str(lib),
                       "source.go", "caller.go"]
        checked(command, work, env={**os.environ, "CGO_ENABLED": "1", "GOTOOLCHAIN": "local",
                                    "GOWORK": "off", "GOPROXY": "off"}, timeout=1800)
    require(file_hash(path) == sha and lib.is_file(), "original changed during compilation")
    return [str(lib.relative_to(root)), sha, file_hash(lib)]
