"""Run one batch against the recorded source, its compiled oracle, or Blood."""
from decimal import Decimal
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys
from threading import RLock

HERE = Path(__file__).resolve().parent
SAFE = 2**53 - 1
BOUNDS = {"u8": (0, 255), "i32": (-2**31, 2**31 - 1), "u32": (0, 2**32 - 1),
          "i64": (-SAFE, SAFE), "u64": (0, SAFE)}
ENCODINGS = {"str": "utf-32-le", "utf16": "utf-16-le", "utf8": "utf-8"}


def decimal(text):
    value = float(text)
    if not math.isfinite(value) or Decimal(repr(value)) != Decimal(text):
        raise ValueError("number cannot round-trip through binary64")
    return value


def scalar(kind, value):
    if kind == "bool":
        if type(value) is bool:
            return value
    elif kind == "f64":
        if type(value) in (int, float) and abs(value) <= SAFE:
            return float(value)
    elif kind in BOUNDS:
        low, high = BOUNDS[kind]
        if type(value) is int and low <= value <= high:
            return value
    raise ValueError(f"expected a lossless JSON {kind}")


def text(value):
    if type(value) is not str:
        raise TypeError("expected a Unicode string")
    if re.search(r"[\ud800-\udfff]", value):
        raise ValueError("expected a Unicode string without surrogates")
    return value


def native_call(params, call):
    """Pass code points, UTF-16 units or UTF-8 bytes without a BOM or terminator."""
    if not any(kind in ENCODINGS for kind in params):
        return call

    def invoke(*args):
        return call(*(arg.encode(ENCODINGS[kind]) if kind in ENCODINGS else arg
                      for kind, arg in zip(params, args, strict=True)))

    return invoke


def arguments(params, row):
    if not isinstance(row, list) or len(row) != len(params):
        raise ValueError(f"expected a row of {len(params)} arguments")
    args = []
    for kind, value in zip(params, row):
        if kind in ENCODINGS:
            args.append(text(value))
        elif kind == "strings":
            if not isinstance(value, list):
                raise TypeError("expected an array of strings")
            args.append([text(item) for item in value])
        elif kind != "bytes":
            args.append(scalar(kind, value))
        elif isinstance(value, list) and all(type(b) is int and 0 <= b <= 255 for b in value):
            args.append(bytes(value))
        else:
            raise ValueError("expected an array of bytes")
    return args


def result(kind, value):
    value = scalar(kind, value)
    if kind == "f64" and value.is_integer() and (value or math.copysign(1, value) > 0):
        return int(value)
    return value


def checked(spec, key):
    path = HERE / spec[key]
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != spec[key + "_sha256"]:
        raise ValueError(f"original {key} changed, translate again")
    return path, data


class _Sources:
    """Resolve sibling imports on demand, bypassing stale timestamp-based .pyc files."""

    def __init__(self, files):
        self.files = files

    def find_spec(self, fullname, path, target=None):
        if fullname in self.files:
            return importlib.util.spec_from_file_location(fullname, self.files[fullname][0], loader=self)

    def create_module(self, spec):
        return None  # Use the standard module object.

    def exec_module(self, loaded):
        path, data = self.files[loaded.__name__]
        exec(compile(data, str(path), "exec", dont_inherit=True), vars(loaded))


_load_lock = RLock()


def module(path, data, imports=None):
    path = path.resolve()
    files = {"_ba_module": (path, data)}
    for sibling, sha in (imports or {}).items():
        sibling = sibling.resolve()
        if (sibling.parent != path.parent or sibling.suffix != ".py" or sibling == path
                or not sibling.stem.isidentifier() or sibling.stem in files):
            raise ValueError(f"expected a Python sibling import: {sibling.name}")
        raw = sibling.read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError(f"original import {sibling.name} changed, translate again")
        files[sibling.stem] = (sibling, raw)
    # Resolve the same names as a fresh adapter, then restore the host application.
    finder = _Sources(files)
    with _load_lock:
        saved = {name: sys.modules.pop(name) for name in files if name in sys.modules}
        previous = sys.path, sys.meta_path
        sys.path = [str(path.parent), *sys.path]
        sys.meta_path = [finder, *sys.meta_path]
        try:
            return importlib.import_module("_ba_module")
        finally:
            sys.path, sys.meta_path = previous
            for name in files:
                sys.modules.pop(name, None)
            sys.modules.update(saved)


def oracle(library, fn):
    import ctypes as c
    types = dict(u8=c.c_uint8, i32=c.c_int32, u32=c.c_uint32, i64=c.c_int64, u64=c.c_uint64,
                 f64=c.c_double, bool=c.c_bool, bytes=c.POINTER(c.c_uint8))
    target = library["oracle_" + fn["symbol"]]
    signature = []
    for kind in fn["params"]:
        if kind in ENCODINGS:
            kind = "bytes"
        signature.append(types[kind])
        if kind == "bytes":
            signature.append(c.c_size_t)
    if fn["result"] == "result_i32":
        signature.extend((types["bytes"], c.c_size_t))
    target.argtypes = signature
    target.restype = types["i64" if fn["result"] in ("result_i32", "option_i32") else fn["result"]]

    def call(*args):
        flat, buffers = [], []
        for arg in args:
            if isinstance(arg, bytearray):
                flat.extend(((c.c_uint8 * len(arg)).from_buffer(arg), len(arg)))
            elif isinstance(arg, bytes):
                array = (c.c_uint8 * len(arg)).from_buffer_copy(arg)
                buffers.append((array, arg))
                flat.extend((array, len(arg)))
            else:
                flat.append(arg)
        value = target(*flat)
        if any(bytes(array) != original for array, original in buffers):
            raise ValueError("changed a read-only byte argument")
        return value

    return native_call(fn["params"], call)


def bind(mode, spec, name, fn):
    if mode == "blood":
        if os.environ.get("BA_TARGET") != "native" or not os.environ.get("BA_BUILD"):
            raise ValueError("expected BA_BUILD and BA_TARGET=native")
        path = Path(os.environ["BA_BUILD"]).resolve() / "native.py"
        return native_call(fn["params"], module(path, path.read_bytes()).exports[fn["symbol"]])
    if mode != "original":
        raise ValueError("expected original or blood")
    path, data = checked(spec, "source")
    for relative, sha in spec.get("crate", {}).items():
        if hashlib.sha256((HERE / relative).read_bytes()).hexdigest() != sha:
            raise ValueError("Rust package changed, translate again")
    imports = {(HERE / name).resolve(): sha for name, sha in spec.get("imports", {}).items()}
    for file, sha in imports.items():
        if hashlib.sha256(file.read_bytes()).hexdigest() != sha:
            raise ValueError(f"original dependency {file.name} changed, translate again")
    if spec["language"] == "python":
        original = getattr(module(path, data, imports), fn.get("origin") or name)
        if fn["result"] != "f64":
            return original

        def checked_float(*args):
            value = original(*args)
            if type(value) is not float:
                raise TypeError("Python returned a non-float for an f64 result")
            return value

        return checked_float
    if spec["language"] in ("c", "cpp", "go", "rust"):
        import ctypes as c
        library, _ = checked(spec, "library")
        return oracle(c.CDLL(str(library)), fn)
    raise ValueError("unsupported original language")


def invoke(fn, call, args):
    """Read a tagged return without using a table of expected error values."""
    kind = fn["result"]
    if kind not in ("option_i32", "result_i32"):
        return result(kind, call(*args))
    option = kind == "option_i32"
    error = bytearray(4096) if not option else None
    value = call(*args) if option else call(*args, error)
    if type(value) is not int:
        raise ValueError("invalid tagged result")
    if -2**31 <= value < 2**31:
        return {"some" if option else "ok": value}
    if option and value == 2**31:
        return {"none": True}
    if not option and 2**31 <= value <= 2**31 + len(error):
        return {"err": error[:value - 2**31].decode("utf-8")}
    raise ValueError("invalid tagged result")


def bash_results(spec, name, fn, batches):
    """Run the exact checked declarations once for the entire integer batch."""
    import subprocess

    _, data = checked(spec, "source")
    if (not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", name) or fn.get("origin", name) != name
            or fn["result"] != "i64" or any(t != "i64" for t in fn["params"])):
        raise ValueError("expected a named Bash integer function")
    # Rows have already passed scalar validation. Never interpolate input strings
    # or use per-user startup files, exported functions, BASH_ENV or SHELLOPTS.
    lines = [f"declare -F {name} >/dev/null || exit 1"]
    lines.extend(" ".join([name, *map(str, row)]) + " || exit 1" for row in batches)
    script = data + b"\n" + ("\n".join(lines) + "\n").encode("ascii")
    proc = subprocess.run(["bash", "--noprofile", "--norc"], input=script, capture_output=True,
                          env={"LC_ALL": "C", "PATH": os.environ.get("PATH", os.defpath)})
    answers = proc.stdout.splitlines(keepends=True)
    if (proc.returncode or proc.stderr or len(answers) != len(batches)
            or not all(re.fullmatch(rb"(?:0|-?[1-9][0-9]{0,18})\n", s) for s in answers)):
        raise ValueError("Bash must print exactly one decimal integer and exit successfully per call")
    return [result("i64", int(s)) for s in answers]


def main():
    sys.dont_write_bytecode = True
    spec = json.loads((HERE / "spec.json").read_bytes())
    request = json.loads(sys.stdin.buffer.read().decode("utf-8"), parse_float=decimal, parse_constant=decimal,
                         parse_int=lambda text: -0.0 if text == "-0" else int(text))
    name, rows = request.get("function"), request.get("inputs")
    if (len(request) != 2 or not isinstance(name, str) or name not in spec["functions"]
            or not isinstance(rows, list) or not rows):
        raise ValueError("expected a known function and a nonempty inputs array")
    fn = spec["functions"][name]
    if "str" in fn["params"] and spec["language"] != "python":
        raise ValueError("string inputs require a Python source")
    if "utf16" in fn["params"] and spec["language"] not in ("javascript", "typescript"):
        raise ValueError("UTF-16 inputs require a JavaScript or TypeScript source")
    if "utf8" in fn["params"] and spec["language"] not in ("go", "rust"):
        raise ValueError("UTF-8 inputs require a Go or Rust source")
    batches = [arguments(fn["params"], row) for row in rows]
    if sys.argv[1] == "original" and spec["language"] == "bash":
        values = bash_results(spec, name, fn, batches)
    else:
        call = bind(sys.argv[1], spec, name, fn)
        values = [invoke(fn, call, args) for args in batches]
    print(json.dumps(values, allow_nan=False))


if __name__ == "__main__":
    main()
