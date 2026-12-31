"""Exercise the generated adapters in fresh Python and Node processes."""
import ctypes as c
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


RUNTIME = Path(__file__).resolve().parents[1] / "src/blood_anything/runtime"
NODE = shutil.which("node")
SAFE = 2**53 - 1


def fn(params, result, origin="", symbol="ba_f"):
    return dict(params=params, result=result, origin=origin, symbol=symbol)


class Adapters(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ba-calls-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "generated"
        self.build = self.root / "build #1"
        self.out.mkdir()
        self.build.mkdir()
        for file in ("call.py", "call.mjs"):
            shutil.copyfile(RUNTIME / file, self.out / file)

    def spec(self, suffix, code, functions, **extra):
        path = self.root / ("source #1." + suffix)
        path.write_text(code)
        language = {"py": "python", "mts": "typescript", "c": "c",
                    "rs": "rust", "go": "go"}.get(suffix, "javascript")
        spec = dict(source="../" + path.name, source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    language=language, functions=functions, **extra)
        (self.out / "spec.json").write_text(json.dumps(spec))
        return path

    def invoke(self, runtime, name, rows, mode="original", target="native", error=None):
        if runtime == "node":
            cmd = [NODE, self.out / "call.mjs"]
        else:
            cmd = [sys.executable, "-B", self.out / "call.py"]
        request = rows if isinstance(rows, str) else json.dumps({"function": name, "inputs": rows})
        proc = subprocess.run([*cmd, mode], input=request, cwd=self.root, text=True, timeout=15,
                              env=dict(os.environ, BA_BUILD=str(self.build), BA_TARGET=target),
                              capture_output=True)
        if error is not None:
            self.assertNotEqual(proc.returncode, 0, request)
            self.assertIn(error, proc.stderr)
            self.assertEqual(proc.stdout, "")
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_python_dispatch_and_source_hash(self):
        source = self.spec("py", """
def score(data, bias, invert):
    assert type(data) is bytes and type(invert) is bool
    return bias + (-sum(data) if invert else sum(data))
def ok(): return True
""", {"f": fn(["bytes", "i32", "bool"], "i32", "score"), "ok": fn([], "bool")})
        rows = [[[255, 0, 1], 2, True], [[], -1, False]]
        self.assertEqual(self.invoke("py", "f", rows), [-254, -1])
        self.assertIs(self.invoke("py", "ok", [[]])[0], True)
        self.assertFalse((self.root / "__pycache__").exists())
        source.write_text("raise AssertionError('changed source ran')\n")
        self.invoke("py", "ok", [[]], error="original source changed")

    def test_python_text_keeps_code_points_across_adapters(self):
        values = ["", "A\0é€", "a\u0301", "\ufeff", "\U0001f600\U0010ffff", "\ufffd"]
        self.spec("py", """
def f(data, bias, tag):
    assert type(data) is str and type(tag) is bytes
    return len(data) + bias + tag[0]
""", {"f": fn(["str", "i32", "bytes"], "i32")})
        rows = [[s, -1, [2]] for s in values]
        expected = [len(s) + 1 for s in values]
        encoded = {b"".join(ord(ch).to_bytes(4, "little") for ch in s).hex(): len(s)
                   for s in values}
        self.assertEqual(self.invoke("py", "f", rows), expected)
        (self.build / "native.py").write_text(f"""
def check(data, bias, tag):
    assert type(data) is bytes and type(tag) is bytes
    return {encoded!r}[data.hex()] + bias + tag[0]
exports = {{"ba_f": check}}
""")
        self.assertEqual(self.invoke("py", "f", rows, "blood"), expected)
        if NODE:
            (self.build / "bridge.mjs").write_text("""
const known = """ + json.dumps(encoded) + """;
export default {ba_f(data, bias, tag) {
  if (!(data instanceof Uint8Array) || !(tag instanceof Uint8Array)) throw Error("missing byte view");
  return known[Buffer.from(data).toString("hex")] + bias + tag[0];
}};
""")
            self.assertEqual(self.invoke("node", "f", rows, "blood", "wasm"), expected)
            (self.build / "bridge.mjs").write_text("export default {ba_f(data) { data[0] = 42; return 1; }};")
            self.invoke("node", "f", [rows[1]], "blood", "wasm", error="read-only")

    def test_text_requires_valid_unicode_scalars_and_python_source(self):
        params = {"f": fn(["str"], "i32")}
        self.spec("py", "raise AssertionError('invalid input reached the source')", params)
        routes = [("py", "original", "native"), ("py", "blood", "native")]
        if NODE:
            routes.append(("node", "blood", "wasm"))
        for runtime, mode, target in routes:
            for bad in ("\ud800", "a\udfff", [97], 42):
                self.invoke(runtime, "f", [["valid"], [bad]], mode, target, error="Unicode string")
        self.spec("mjs", "throw Error('wrong language');", params)
        for runtime, mode, target in routes:
            self.invoke(runtime, "f", [["abc"]], mode, target, error="Python source")
        # A caller's locale or error policy cannot replace malformed UTF-8.
        raw = b'{"function":"f","inputs":[["\xff"]]}'
        self.spec("py", "", params)
        commands = [([sys.executable, "-B", self.out / "call.py"], b"UnicodeDecodeError")]
        if NODE:
            commands.append(([NODE, self.out / "call.mjs"], b"ERR_ENCODING_INVALID_ENCODED_DATA"))
        for cmd, message in commands:
            proc = subprocess.run([*cmd, "blood"], input=raw, cwd=self.root, capture_output=True,
                                  env=dict(os.environ, PYTHONIOENCODING="utf-8:replace"), timeout=15)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(message, proc.stderr)

    def test_utf8_oracle_uses_byte_lengths_and_preserves_nul(self):
        adapter = runpy.run_path(str(self.out / "call.py"))
        signature = fn(["utf8", "i32", "utf8"], "i32")
        pointer = c.POINTER(c.c_uint8)
        abi = [pointer, c.c_size_t, c.c_int32, pointer, c.c_size_t]
        received = []

        @c.CFUNCTYPE(c.c_int32, *abi)
        def callback(a, alen, bias, b, blen):
            received.append((bytes(a[:alen]), bias, bytes(b[:blen])))
            return alen - blen + bias

        call = adapter["oracle"]({"oracle_ba_f": callback}, signature)
        self.assertEqual(list(callback.argtypes), abi)
        for a, b in [("", "A\0é"), ("\ufeff", "🐍\U0010ffff")]:
            args = adapter["arguments"](signature["params"], [a, -2, b])
            self.assertEqual(call(*args), len(a.encode()) - len(b.encode()) - 2)
            self.assertEqual(received[-1], (a.encode(), -2, b.encode()))

    def test_text_wire_encoding_matches_source_language(self):
        rows = [[""], ["A\0é€"], ["a\u0301"], ["\ufeff"], ["🐍\U0010ffff"]]
        for suffix in ("rs", "go", "mjs", "mts"):
            js = suffix in ("mjs", "mts")
            kind, codec = ("utf16", "utf-16-le") if js else ("utf8", "utf-8")
            encoded = [s.encode(codec) for s, in rows]
            expected = [len(data) // (2 if js else 1) for data in encoded]
            known = dict(zip((data.hex() for data in encoded), expected))
            self.spec(suffix, "export function f(s) { return s.length; }" if js else "",
                      {"f": fn([kind], "i32")})
            (self.build / "native.py").write_text(
                f'exports = {{"ba_f": lambda data: {known!r}[data.hex()]}}\n')
            with self.subTest(suffix=suffix):
                self.assertEqual(self.invoke("py", "f", rows, "blood"), expected)
                self.invoke("py", "f", [["\ud800"]], "blood", error="Unicode string")
                if not NODE:
                    continue
                if js:
                    self.assertEqual(self.invoke("node", "f", rows), expected)
                    self.invoke("node", "f", [["\udfff"]], error="Unicode string")
                (self.build / "bridge.mjs").write_text("""
const known = """ + json.dumps(known) + """;
export default {ba_f(data) {
  if (!(data instanceof Uint8Array)) throw Error("missing byte view");
  return known[Buffer.from(data).toString("hex")];
}};
""")
                target = "native" if suffix == "mjs" else "wasm"
                self.assertEqual(self.invoke("node", "f", rows, "blood", target), expected)
                self.invoke("node", "f", [["\ud800"]], "blood", "wasm", error="Unicode string")
                (self.build / "bridge.mjs").write_text("export default {ba_f(data) { data[0]++; return 1; }};")
                self.invoke("node", "f", [rows[1]], "blood", "wasm", error="read-only")

    def test_text_rejects_cross_language_abis(self):
        for suffix, kind, message in (("rs", "utf16", "JavaScript"), ("mjs", "utf8", "Rust")):
            self.spec(suffix, "", {"f": fn([kind], "i32")})
            self.invoke("py", "f", [["abc"]], "blood", error=message)
            if NODE:
                self.invoke("node", "f", [["abc"]], "blood", "wasm", error=message)

    def test_ctypes_byte_positions_and_scalars(self):
        adapter = runpy.run_path(str(self.out / "call.py"))
        signature = fn(["u32", "bytes", "bool", "bytes", "i64", "f64"], "u64")
        pointer = c.POINTER(c.c_uint8)
        abi = [c.c_uint32, pointer, c.c_size_t, c.c_bool, pointer, c.c_size_t, c.c_int64, c.c_double]
        received = []

        @c.CFUNCTYPE(c.c_uint64, *abi)
        def callback(n, a, alen, ok, b, blen, wide, value):
            received.append((n, bytes(a[:alen]), ok, bytes(b[:blen]), wide, value))
            return SAFE

        call = adapter["oracle"]({"oracle_ba_f": callback}, signature)
        self.assertEqual(list(callback.argtypes), abi)
        self.assertIs(callback.restype, c.c_uint64)
        args = [2**32 - 1, [0, 255], True, [], -SAFE, 1.25]
        self.assertEqual(call(*adapter["arguments"](signature["params"], args)), SAFE)
        self.assertEqual(received, [(2**32 - 1, b"\0\xff", True, b"", -SAFE, 1.25)])

        @c.CFUNCTYPE(c.c_int32, pointer, c.c_size_t)
        def mutate(data, size):
            data[0] = 42
            return size

        bad = adapter["oracle"]({"oracle_ba_f": mutate}, fn(["bytes"], "i32"))
        with self.assertRaisesRegex(ValueError, "read-only"):
            bad(b"\x00")

    def test_oracle_rejects_changed_library_before_loading(self):
        (self.out / "oracle.bin").write_bytes(b"changed")
        self.spec("c", "int f(void) { return 1; }\n", {"f": fn([], "i32")},
                  library="oracle.bin", library_sha256=hashlib.sha256(b"prior").hexdigest())
        self.invoke("py", "f", [[]], error="original library changed")

    @unittest.skipUnless(NODE, "Node 24 is needed for JS/TS")
    def test_node_esm_cjs_typescript_and_source_hash(self):
        functions = {"f": fn(["bytes"], "u32", "sum"), "other": fn([], "i32", "default")}
        path = self.spec("mjs", """
export function sum(a) {
  if (!(a instanceof Uint8Array)) throw Error("expected a Uint8Array");
  return a.reduce((s, v) => s + v, 0);
}
export default () => -1;
""", functions)
        self.assertEqual(self.invoke("node", "f", [[[0, 255, 1]], [[]]]), [256, 0])
        self.assertEqual(self.invoke("node", "other", [[]]), [-1])
        path.write_text("throw Error('changed source ran');")
        self.invoke("node", "other", [[]], error="original source changed")
        self.spec("cjs", "module.exports = { ['su'+'m']: a => a.length };", functions)
        self.assertEqual(self.invoke("node", "f", [[[1, 2]]]), [2])
        self.spec("cjs", "module.exports = () => 3;", functions)
        self.assertEqual(self.invoke("node", "other", [[]]), [3])
        self.spec("mts", "export const sum = (a: Uint8Array): number => a.length;", functions)
        self.assertEqual(self.invoke("node", "f", [[[2, 4, 8]]]), [3])

    @unittest.skipUnless(NODE, "Node 24 is needed for JS/TS")
    def test_hidden_function_keeps_module_identity_and_public_exports(self):
        hidden = {"cost": dict(fn(["i32"], "i32"), local=True)}
        (self.root / "tax.mjs").write_text("export const tax = n => n + 2;\n")
        for suffix, code in [
            ("mjs", "import {tax} from './tax.mjs';\n"
                    "function cost(n) { return import.meta.url.includes('source%20%231.mjs') ? tax(n) : -1; }\n"
                    "export const publicFee = n => n + 5; // end"),
            ("cjs", "module.exports = { add: 2 }; function cost(n) { return n + module.exports.add; }"),
            ("mjs", "const globalThis = null; function cost(n) { return n + 2; }"),
            ("mts", "const cost = (n: number): number => n + 2;"),
            ("ts", "function cost(n: number): number { return n + 2; }"),
            ("js", "#!/usr/bin/env node\nfunction cost(n) { return n + 2; }"),
        ]:
            with self.subTest(suffix=suffix):
                path = self.spec(suffix, code, hidden)
                self.assertEqual(self.invoke("node", "cost", [[-3], [40]]), [-1, 42])
                self.assertEqual(path.read_text(), code)
        self.spec("mjs", "const globalThis = 7, global = 9; function cost(n) { return n; }", hidden)
        self.invoke("node", "cost", [[2]], error="missing local binding")
        self.spec("mjs", "function cost(n) { return n + 2; }", {"cost": fn(["i32"], "i32")})
        self.invoke("node", "cost", [[2]], error="missing original export")
        self.spec("mjs", "function cost(n) { return n; }", hidden)
        self.invoke("node", "cost", [[1]], "blood", error="bridge.mjs")

    @unittest.skipUnless(NODE, "Node 24 is needed for JS")
    def test_local_selector_must_be_an_identifier_before_module_execution(self):
        name = "fee); process.exit(0); //"
        self.spec("mjs", "throw Error('must not run');", {name: dict(fn(["i32"], "i32"), local=True)})
        self.invoke("node", name, [[1]], error="invalid local function name")
        path = self.spec("mjs", "function cost(x){return x;}", {"cost": dict(fn(["i32"], "i32"), local=True)})
        path.write_text("throw Error('changed module ran');")
        self.invoke("node", "cost", [[1]], error="original source changed")

    @unittest.skipUnless(NODE, "Node 24 is needed for JS")
    def test_mutated_read_only_bytes(self):
        self.spec("mjs", "export function f(a) { a[0] = 42; return 1; }",
                  {"f": fn(["bytes"], "i32")})
        self.invoke("node", "f", [[[7]]], error="read-only")

    def test_no_fallback_and_exact_numeric_inputs(self):
        functions = {"f": fn(["i64", "u64"], "i64"), "g": fn(["f64"], "f64", symbol="ba_g"),
                     "unsafe": fn([], "u64", symbol="ba_unsafe"),
                     "nonfinite": fn([], "f64", symbol="ba_nan")}
        self.spec("py", "raise AssertionError('unexpected original')", functions)
        (self.build / "native.py").write_text("""
exports = {"ba_f": lambda a, b: a + b, "ba_g": lambda x: x,
           "ba_unsafe": lambda: 2**53, "ba_nan": lambda: float("nan")}
""")
        (self.build / "bridge.mjs").write_text("""
export default {ba_f: (a, b) => a + b, ba_g: x => x,
                ba_unsafe: () => 2n**53n, ba_nan: () => NaN};
""")
        for runtime, target in [("py", "native"), *([("node", "wasm"), ("node", "native")] if NODE else [])]:
            with self.subTest(runtime=runtime, target=target):
                def call(name, rows, **kwargs):
                    return self.invoke(runtime, name, rows, "blood", target, **kwargs)

                self.assertEqual(call("f", [[-SAFE, SAFE], [-7, 3]]), [0, -4])
                values = call("g", [[-0.0], [0.0], [3.0], [-0.5], [1e-7]])
                self.assertEqual(json.dumps(values), "[-0.0, 0, 3, -0.5, 1e-07]")
                call("unsafe", [[]], error="lossless")
                call("nonfinite", [[]], error="lossless")
                call("g", '{"function":"g","inputs":[[1.0000000000000001]]}', error="round-trip")
                self.invoke(runtime, "f", [[1, 2]], "blood", "other", error="BA_TARGET")

    def test_invalid_rows_are_rejected_before_calling(self):
        functions = {"f": fn(["i32", "u32", "bool", "bytes", "u64"], "i32")}
        good = [-1, 0, False, [0], 1]
        for runtime in (["py", "node"] if NODE else ["py"]):
            self.spec("py" if runtime == "py" else "mjs", "invalid source!", functions)
            self.invoke(runtime, "f", [good, good[:-1]], error="arguments")
            for at, value in [(0, True), (0, 2**31), (0, -0.0), (0, 1.0), (1, -1),
                              (2, 1), (3, [True]), (3, [256]), (4, SAFE + 1)]:
                with self.subTest(runtime=runtime, at=at, value=value):
                    bad = good.copy()
                    bad[at] = value
                    self.invoke(runtime, "f", [good, bad], error="bytes" if at == 3 else "lossless")


if __name__ == "__main__":
    unittest.main()
