"""Run one batch against the recorded source, its compiled oracle, or Blood."""
import ctypes as c
from decimal import Decimal
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
TYPES = dict(i32=c.c_int32, u32=c.c_uint32, i64=c.c_int64, u64=c.c_uint64,
             f64=c.c_double, bool=c.c_bool, bytes=c.POINTER(c.c_uint8))
SAFE = 2**53 - 1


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
    elif kind in ("i32", "u32", "i64", "u64"):
        if type(value) is int and abs(value) <= SAFE and TYPES[kind](value).value == value:
            return value
    raise ValueError(f"expected a lossless JSON {kind}")


def arguments(params, row):
    if not isinstance(row, list) or len(row) != len(params):
        raise ValueError(f"expected a row of {len(params)} arguments")
    args = []
    for kind, value in zip(params, row):
        if kind != "bytes":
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


def module(path, data):
    # Execute the checked bytes, even if an old timestamp-based .pyc still exists.
    spec = importlib.util.spec_from_file_location("_ba_module", path)
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded
    sys.path.insert(0, str(path.parent))
    exec(spec.loader.source_to_code(data, str(path)), vars(loaded))
    return loaded


def oracle(library, fn):
    target = library["oracle_" + fn["symbol"]]
    signature = []
    for kind in fn["params"]:
        signature.append(TYPES[kind])
        if kind == "bytes":
            signature.append(c.c_size_t)
    target.argtypes = signature
    target.restype = TYPES[fn["result"]]

    def call(*args):
        flat, buffers = [], []
        for arg in args:
            if isinstance(arg, bytes):
                array = (c.c_uint8 * len(arg)).from_buffer_copy(arg)
                buffers.append((array, arg))
                flat.extend((array, len(arg)))
            else:
                flat.append(arg)
        value = target(*flat)
        if any(bytes(array) != original for array, original in buffers):
            raise ValueError("changed a read-only byte argument")
        return value

    return call


def bind(mode, spec, name, fn):
    if mode == "blood":
        if os.environ.get("BA_TARGET") != "native" or not os.environ.get("BA_BUILD"):
            raise ValueError("expected BA_BUILD and BA_TARGET=native")
        path = Path(os.environ["BA_BUILD"]).resolve() / "native.py"
        return module(path, path.read_bytes()).exports[fn["symbol"]]
    if mode != "original":
        raise ValueError("expected original or blood")
    path, data = checked(spec, "source")
    for relative, sha in spec.get("crate", {}).items():
        if hashlib.sha256((HERE / relative).read_bytes()).hexdigest() != sha:
            raise ValueError("Rust package changed, translate again")
    if spec["language"] == "python":
        return getattr(module(path, data), fn.get("origin") or name)
    if spec["language"] in ("c", "cpp", "go", "rust"):
        library, _ = checked(spec, "library")
        return oracle(c.CDLL(str(library)), fn)
    raise ValueError("unsupported original language")


def main():
    sys.dont_write_bytecode = True
    spec = json.loads((HERE / "spec.json").read_bytes())
    request = json.load(sys.stdin, parse_float=decimal, parse_constant=decimal,
                        parse_int=lambda text: -0.0 if text == "-0" else int(text))
    name, rows = request.get("function"), request.get("inputs")
    if (len(request) != 2 or not isinstance(name, str) or name not in spec["functions"]
            or not isinstance(rows, list) or not rows):
        raise ValueError("expected a known function and a nonempty inputs array")
    fn = spec["functions"][name]
    batches = [arguments(fn["params"], row) for row in rows]
    call = bind(sys.argv[1], spec, name, fn)
    print(json.dumps([result(fn["result"], call(*args)) for args in batches], allow_nan=False))


if __name__ == "__main__":
    main()
