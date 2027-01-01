"""Observe trusted script calls without changing either source or command output."""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.runtime.trace_calls import MAX_ROW_BYTES, MAX_ROWS, Observer, Refused

TRACE = ROOT / "src/blood_anything/runtime/trace_calls.py"

# Run the real Python adapter and receipt writer. Only the compiled library is stubbed.
NATIVE = r'''
import ctypes
import os

class Library:
    def __init__(self, path):
        self.blood_last_trap_code = lambda: int(os.getenv("TEST_TRAP", "0"))
        self.blood_last_trap_msg = lambda: b"private native diagnostic"

    def __getitem__(self, name):
        assert name == "port_fee"
        def call(x, *extra):
            if extra:
                n, data, length = extra
                assert bytes(x[:n]) == "🌊\n".encode("utf-32-le")
                assert bytes(data[:length]) == b"\0\xff"
                return n // 4 + length
            if os.getenv("TEST_BOOL"):
                return bool(x)
            if os.getenv("TEST_ABS"):
                return abs(x)
            if str(x) in os.getenv("TEST_BAD", "").split(","):
                return x + 1
            return x
        return call

ctypes.CDLL = Library
'''


class Trace(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="trace here "))).resolve()
        self.app = self.root / "calculate.py"
        self.report = self.root / "calls.json"
        self.env = dict(os.environ, BA_TRACE_PATH=str(self.report))

    def invoke(self, source=None, line=1, *, direct=False, stdin=b""):
        prefix = [] if direct else [TRACE, source or self.app.name, "fee", str(line)]
        return subprocess.run([sys.executable, "-B", *prefix, self.app.name, "two words", "", "🌊", "-v"],
                              input=stdin, env=self.env, cwd=self.root, capture_output=True, timeout=30)

    def shadow(self, params=("i32",), result="i32", source=None):
        def digest(path):
            return hashlib.sha256(path.read_bytes()).hexdigest()

        app = self.root / source if source else self.app
        caller = self.root / "draft/caller"
        caller.mkdir(parents=True)
        spec = dict(language="python", source=os.path.relpath(app, caller), source_sha256=digest(app),
                    functions=dict(fee=dict(symbol="port_fee", origin="fee", params=params, result=result)))
        path = caller / "spec.json"
        path.write_text(json.dumps(spec))
        build = self.root / "draft/build"
        build.mkdir()
        library = build / "stub.bin"
        library.write_bytes(b"mock")
        bridge = build / "native.py"
        bridge.write_bytes(TRACE.with_name("native.py").read_bytes())
        args = ["bytes" if k == "str" else k for k in params]
        abi = dict(artifacts={"native.py": digest(bridge)}, exports=dict(port_fee=dict(args=args, result=result)),
                   native=dict(file=library.name, sha256=digest(library)))
        (build / "abi.json").write_text(json.dumps(abi))
        (self.root / "sitecustomize.py").write_text(NATIVE)
        self.shadow_path = self.root / "shadow.json"
        self.witness = self.root / "witness.json"
        self.env.pop("BA_TRACE_PATH")
        self.env.update(PYTHONPATH=str(self.root), BA_TARGET="native", BA_MODE="blood", BA_BUILD=str(build),
                        BA_WITNESS=str(self.witness), BA_SHADOW_SPEC=str(path), BA_SHADOW_PATH=str(self.shadow_path))

    def test_entry_identity_keyword_binding_and_stdio(self):
        self.app.write_text("""import sys, __main__
def fee(x, /, y):
    x += 2
    return x * y
assert vars(__main__) is globals()
print(__name__, __file__, sys.argv, sys.orig_argv, sys.path[0])
print("diagnostic", file=sys.stderr)
print(fee(int(input()), y=4))
sys.exit(0)
""")
        before = self.app.read_bytes()
        normal = self.invoke(direct=True, stdin=b"5\n")
        traced = self.invoke(line=2, stdin=b"5\n")
        self.assertEqual((normal.returncode, normal.stdout, normal.stderr), (0, traced.stdout, traced.stderr))
        self.assertEqual(traced.returncode, 0)
        self.assertEqual(self.app.read_bytes(), before)
        stream = hashlib.sha256(b"[5,4]\n28\n").hexdigest()
        self.assertEqual(json.loads(self.report.read_bytes()), dict(version=1, calls=1, stream_sha256=stream, truncated=False,
                         distinct_lower_bound=1, rows=[dict(args=[5, 4], value=28)]))
        self.assertFalse(self.report.stat().st_mode & 0o077)

    def test_sibling_ignores_recursion_and_other_definitions(self):
        (self.root / "ops.py").write_text("""def fee(n):
    return 1 if n <= 1 else n * fee(n - 1)
""")
        self.app.write_text("""def fee(n): return 0
from ops import fee as factorial
def other():
    def fee(n): return 99
    return fee(4)
print(fee(0), other(), factorial(5), factorial(5), factorial(3))
""")
        result = self.invoke("ops.py")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"0 99 120 120 6\n", b""))
        data = json.loads(self.report.read_bytes())
        self.assertEqual((data["calls"], data["distinct_lower_bound"]), (3, 2))
        self.assertEqual(data["stream_sha256"], hashlib.sha256(b"[5]\n120\n[5]\n120\n[3]\n6\n").hexdigest())
        self.assertEqual(data["rows"], [dict(args=[5], value=120), dict(args=[3], value=6)])

    def test_shadow_catches_first_unsampled_mismatch_and_checks_every_call(self):
        (self.root / "ops.py").write_text("def fee(x): return x\n")
        self.app.write_text("from ops import fee as price\nprint(sum(price(i) >= 0 for i in range(400)))\n")
        original = self.invoke("ops.py")
        self.assertEqual((original.returncode, original.stdout), (0, b"400\n"))
        data = json.loads(self.report.read_bytes())
        seen = {row["args"][0] for row in data["rows"]}
        first, later = [i for i in range(400) if i not in seen][:2]
        stream = hashlib.sha256(b"".join(f"[{i}]\n{i}\n".encode() for i in range(400))).hexdigest()
        self.assertEqual(data["stream_sha256"], stream)
        self.shadow(source="ops.py")
        self.env["TEST_BAD"] = f"{first},{later}"
        check = self.invoke("ops.py")
        self.assertEqual((check.returncode, check.stdout, check.stderr), (0, original.stdout, original.stderr))
        self.assertEqual(json.loads(self.shadow_path.read_bytes()), dict(
            version=1, calls=400, stream_sha256=stream, mismatch=dict(args=[first], value=first)))
        self.assertEqual(json.loads(self.witness.read_bytes())["calls"], 400)
        self.assertFalse(self.shadow_path.stat().st_mode & 0o077)

    def test_shadow_text_and_immutable_bytes(self):
        self.app.write_text('def fee(s, data): return len(s) + len(data)\nprint(fee("🌊\\n", b"\\0\\xff"))\n')
        self.shadow(("str", "bytes"))
        check = self.invoke()
        self.assertEqual((check.returncode, check.stdout, check.stderr), (0, b"4\n", b""))
        self.assertIsNone(json.loads(self.shadow_path.read_bytes())["mismatch"])
        self.assertEqual(json.loads(self.witness.read_bytes())["calls"], 1)

    def test_shadow_distinguishes_signed_zero(self):
        self.app.write_text("def fee(x): return x\nprint(fee(-0.0))\n")
        self.shadow(("f64",), "f64")
        self.env["TEST_ABS"] = "1"
        check = self.invoke()
        self.assertEqual((check.returncode, check.stdout), (0, b"-0.0\n"))
        failure = json.loads(self.shadow_path.read_bytes())["mismatch"]
        self.assertEqual(math.copysign(1, failure["value"]), -1)

    def test_shadow_distinguishes_booleans_from_integers(self):
        self.app.write_text("def fee(x): return x\nprint(fee(1))\n")
        self.shadow()
        self.env["TEST_BOOL"] = "1"
        self.assertEqual(self.invoke().stdout, b"1\n")
        failure = json.loads(self.shadow_path.read_bytes())["mismatch"]
        self.assertIs(type(failure["value"]), int)

    def test_native_trap_cannot_escape_into_workload_or_publish_a_match(self):
        self.app.write_text("def fee(x): return x\nprint(fee(3), fee(5))\n")
        self.shadow()
        self.env["TEST_TRAP"] = "1"
        check = self.invoke()
        self.assertNotEqual(check.returncode, 0)
        self.assertEqual(check.stdout, b"3 5\n")
        self.assertNotIn(b"private native diagnostic", check.stderr)
        self.assertFalse(self.shadow_path.exists())
        self.assertEqual(json.loads(self.witness.read_bytes())["traps"], 1)

    def test_shadow_refuses_an_unrepresentable_call_before_invoking_blood(self):
        self.app.write_text("def fee(x): return 42\nprint(fee(2147483648))\n")
        self.shadow()
        check = self.invoke()
        self.assertNotEqual(check.returncode, 0)
        self.assertEqual(check.stdout, b"42\n")
        self.assertNotIn(b"2147483648", check.stderr)
        self.assertFalse(self.shadow_path.exists())
        self.assertEqual(json.loads(self.witness.read_bytes())["calls"], 0)

    def test_shadow_refuses_changed_bridge_source_or_existing_report_before_execution(self):
        self.app.write_text("def fee(x): return x\nprint(fee(4))\n")
        self.shadow()
        for path in (self.app, self.root / "draft/build/native.py", self.root / "draft/build/stub.bin"):
            before = path.read_bytes()
            path.write_bytes(before + b"\n")
            blocked = self.invoke()
            self.assertNotEqual(blocked.returncode, 0)
            self.assertEqual(blocked.stdout, b"")
            self.assertFalse(self.shadow_path.exists() or self.witness.exists())
            path.write_bytes(before)
        self.shadow_path.write_bytes(b"keep")
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertEqual(self.shadow_path.read_bytes(), b"keep")

    def test_rehashed_foreign_adapter_is_never_executed(self):
        self.app.write_text("def fee(x): return x\nprint(fee(4))\n")
        self.shadow()
        path = self.root / "draft/build/native.py"
        path.write_text('print("wrong adapter")\n')
        manifest = path.with_name("abi.json")
        abi = json.loads(manifest.read_bytes())
        abi["artifacts"]["native.py"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(abi))
        blocked = self.invoke()
        self.assertNotEqual(blocked.returncode, 0)
        self.assertEqual(blocked.stdout, b"")
        self.assertFalse(self.shadow_path.exists() or self.witness.exists())

    def test_unicode_bytes_boolean_and_signed_zero(self):
        self.app.write_text('def fee(text, data, flag, x): return x\n'
                            'for x in (0.0, -0.0): fee("é🌊\\x00", b"\\x00\\xff", True, x)\n')
        proc = self.invoke()
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))
        values = json.loads(self.report.read_bytes())["rows"]
        self.assertEqual([math.copysign(1, row["value"]) for row in values], [1, -1])
        self.assertEqual(values[0]["args"][:2], ["é🌊\0", [0, 255]])
        self.assertIs(values[0]["args"][2], True)

    def test_refuse_unobserved_unstable_or_invalid_calls(self):
        for source in (
                "def fee(x): return x\n",
                "def fee(*x): return 1\nfee(2)\n",
                "def fee(x): return None\nfee(2)\n",
                "def fee(x): return 1//x\ntry: fee(0)\nexcept ZeroDivisionError: pass\nfee(1)\n",
                "def fee(x): return state\nfor state in (1, 2): fee(4)\n",
                "def fee(x): return 1\nfee(4)\nimport sys\nsys.setprofile(None)\n",
                "def fee(x): return 1\nfee(4)\nopen(__file__, 'a').write('# changed')\n"):
            with self.subTest(source=source):
                self.app.write_text(source)
                self.assertNotEqual(self.invoke().returncode, 0)
                self.assertFalse(self.report.exists())

    def test_exit_and_diagnostics_do_not_leak_call_values(self):
        for tail in ("raise ValueError(secret)", "raise SystemExit(7)"):
            self.app.write_text("def fee(x): return len(x)\nsecret = 'trace-private-89'\nfee(secret)\n" + tail)
            proc = self.invoke()
            self.assertEqual(proc.returncode, 7 if "SystemExit" in tail else 1)
            self.assertNotIn(b"trace-private-89", proc.stdout + proc.stderr)
            self.assertFalse(self.report.exists())
        self.assertNotEqual(self.invoke(line=4).returncode, 0)
        self.assertFalse(self.report.exists())

    def test_existing_or_redirected_destination_prevents_execution(self):
        self.app.write_text("def fee(x): return x\nprint(fee(4))\n")
        self.report.write_bytes(b"keep")
        for path in [self.report, self.root / "link", self.root / "broken"]:
            if path != self.report:
                path.symlink_to(self.report if path.name == "link" else self.root / "missing")
            self.env["BA_TRACE_PATH"] = str(path)
            proc = self.invoke()
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
            self.assertEqual(self.report.read_bytes(), b"keep")
        self.assertFalse((self.root / "missing").exists())

    def test_bounded_sample_keeps_edges_and_has_reproducible_order(self):
        trials = []
        for _ in range(2):
            observer = Observer("", "fee", 1)
            for n in (900, *range(2000), -4, 9):
                observer.remember((n,), n + 1)
                self.assertLessEqual(len(observer.samples), MAX_ROWS)
            trials.append(observer.report())
        self.assertEqual(*trials)
        data = trials[0]
        self.assertEqual((data["calls"], data["distinct_lower_bound"]), (2003, MAX_ROWS + 1))
        self.assertTrue(data["truncated"])
        self.assertTrue({900, 1999, -4, 9} <= {v["args"][0] for v in data["rows"]})
        with self.assertRaisesRegex(Refused, "unstable"):
            observer.remember((900,), 3)

    def test_reject_lossy_or_changing_types(self):
        for value in (None, float("nan"), float("inf"), 2**53, [4], bytearray([4]), "a" * MAX_ROW_BYTES):
            with self.subTest(kind=type(value)), self.assertRaises(Refused):
                Observer("", "fee", 1).remember((value,), True)
        for later in ((True, 0), (1.0, 0), (1, False), (1, 0.0)):
            observer = Observer("", "fee", 1)
            observer.remember((1,), 0)
            with self.assertRaisesRegex(Refused, "type changed"):
                observer.remember((later[0],), later[1])
        observer = Observer("", "fee", 1)
        observer.remember((1,), -0.0)
        with self.assertRaisesRegex(Refused, "unstable"):
            observer.remember((1,), +0.0)


if __name__ == "__main__":
    unittest.main()
