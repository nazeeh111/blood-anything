"""Run a real Python script and generated native adapter, mocking only ctypes."""
from contextlib import chdir
import os
from pathlib import Path
import py_compile
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.accelerate import accelerate
from blood_anything.core import Problem, file_hash, load, save
from blood_anything.hot_patch import (library_port, preflight, preflight_python_workload,
                                      python_import_absences)
from blood_anything.session import Session
from blood_anything.translate import _manifest, lower


SCORE = '''def score(a: int, /, b: int) -> int:
    """Add the inputs."""
    return a + b
'''
MAIN = '''
if __name__ == "__main__":
    import __main__, inspect, sys, os
    assert vars(__main__) is globals()
    print(__file__, __name__, os.getcwd(), sys.path[0])
    print(sys.argv, sys.orig_argv, inspect.signature(score), score.__doc__)
    print(score(7, b=3))
'''
# Deliberately distinguish the native result from the Python result. Run the
# shipped ctypes adapter, including its own receipt, marshalling and trap logic.
MOCK = '''
import ctypes
import os

class Library:
    def __init__(self, path):
        self.blood_last_trap_code = lambda: int(os.environ.get("TEST_TRAP", 0))
        self.blood_last_trap_msg = lambda: b"intentional"

    def __getitem__(self, name):
        assert name == "port_score"
        def target(*args):
            if len(args) == 2:
                return args[0] + args[1] + 100
            s, n, b, m = args
            assert bytes(s[:n]) == "🌊".encode("utf-32-le") and bytes(b[:m]) == b"\\0z"
            return n // 4 + m + 100
        return target

ctypes.CDLL = Library
'''


class HotPatch(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="ba-hot-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.script = self.root / "app.py"
        self.out = self.root / ".blood-anything/draft"
        self.build = self.out / "build"
        self.command = [sys.executable, "app.py", "", "-q", "two words", "🌹"]
        mocks = self.root / "mocks"
        mocks.mkdir()
        (mocks / "sitecustomize.py").write_text(MOCK)
        self.env = {"PYTHONPATH": str(mocks), "BA_MODE": "blood", "BA_TARGET": "native",
                    "BA_BUILD": str(self.build), "PYTHONDONTWRITEBYTECODE": "1"}

    def prepare(self, source, app=None):
        if app is not None:
            self.script.write_text(app)
        self.source = self.root / "ops.py" if app is not None else self.script
        self.source.write_text(source)
        base, units, report = lower(self.source, self.out, functions=["score"])
        record, _, exports = units[0]
        self.plan = _manifest(base, self.out, record, exports, label="caller", target="native",
                              custom=None, count=3, seed=42, low=0, high=4, node=False,
                              records=report["files"])
        self.build.mkdir()
        bridge = self.build / "native.py"
        bridge.write_bytes((ROOT / "src/blood_anything/runtime/native.py").read_bytes())
        library = self.build / "test.bin"
        library.write_bytes(b"ctypes stub")
        signatures = {f["symbol"]: dict(args=["bytes" if k == "str" else k for k in f["params"]],
                                         result=f["result"]) for f in exports.values()}
        abi = dict(artifacts={"native.py": file_hash(bridge)}, exports=signatures,
                   native=dict(file=library.name, sha256=file_hash(library)))
        save(self.build / "abi.json", abi)
        self.evidence = dict(targets=["native"], directory="build", build=abi,
                             observations=[dict(input=c, expected={"exit": 0}) for c in load(self.plan)["cases"]])
        self.port = self.make_port()
        self.runner = self.port["adapters"]["native"]

    def make_port(self):
        with patch.object(Session, "audit", return_value=self.evidence):
            return library_port(self.root, self.command, self.out)

    def invoke(self, command=None, **env):
        return subprocess.run(command or self.runner, cwd=self.root, timeout=30, capture_output=True,
                              env={**os.environ, **self.env, **env}, text=True)

    def test_same_script_and_receipt(self):
        self.prepare("START: int = -7\n" + SCORE + MAIN)
        plain = self.invoke(self.command)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        result = self.invoke(BA_EXPECT_CALLS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, plain.stdout.removesuffix("10\n") + "110\n")
        self.assertEqual(self.invoke(self.command).stdout, plain.stdout)
        self.assertEqual(self.script.read_text(), "START: int = -7\n" + SCORE + MAIN)
        self.assertIn(".blood-anything/draft/caller/spec.json", self.port["sources"])
        config = dict(version=1, protocol="stdio", original=self.command, port=self.port)
        session = Session(self.root, config, tag="all")
        env = {k: self.env[k] for k in ("BA_MODE", "BA_TARGET", "BA_BUILD")}
        with patch.dict(os.environ, self.env):
            _, metrics = session.execute((self.runner, env, self.evidence["build"]["native"]["sha256"]),
                                         "", detail=True)
        self.assertEqual(metrics["bridge"]["calls"], 1)
        self.assertIn("unexpected Blood call count", self.invoke(BA_EXPECT_CALLS="2").stderr)

    def test_sibling_and_main_exit(self):
        self.prepare(SCORE, "from ops import score\nprint(score(2, 3))\nraise SystemExit(0)\n")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "105\n")
        self.assertIn("ops.py", self.port["sources"])
        self.source.write_text(SCORE.replace("a + b", "a - b"))
        self.assertIn("original source changed", self.invoke().stderr)
        with self.assertRaisesRegex(Problem, "changed"):
            self.make_port()

    def test_text_and_bytes(self):
        self.prepare("def score(a: str, b: bytes): return len(a) + len(b)\n",
                     "from ops import score\nprint(score('🌊', b'\\0z'))\n")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "103\n")

    def test_wrong_import_is_not_a_success(self):
        other = self.root / "other"
        other.mkdir()
        (other / "ops.py").write_text(SCORE)
        self.prepare(SCORE, "import sys\nsys.path.insert(0, 'other')\nfrom ops import score\nprint(score(1, 1))\n")
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected successful Blood calls", result.stderr)

    def test_swallowed_error_or_trap_is_not_a_success(self):
        self.prepare(SCORE, "from ops import score\ntry:\n    score(1, 1)\n    score(True, 1)\n"
                            "except (ValueError, RuntimeError):\n    pass\n")
        for trap in ("0", "1"):
            with self.subTest(trap=trap):
                result = self.invoke(TEST_TRAP=trap)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("expected successful Blood calls", result.stderr)

    def test_uncaught_trap_preserves_its_diagnostic(self):
        self.prepare(SCORE + MAIN)
        result = self.invoke(TEST_TRAP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Blood trap 1: intentional", result.stderr)

    def test_stale_inputs_do_not_run(self):
        self.prepare(SCORE + MAIN)
        for path in (self.script, self.out / "caller/spec.json", self.out / "caller/call.py",
                     self.build / "native.py", self.build / "abi.json", self.build / "test.bin"):
            with self.subTest(file=path.name):
                data = path.read_bytes()
                path.write_bytes(data + b"\n")
                result = self.invoke()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                path.write_bytes(data)
        self.evidence["observations"] = []
        with self.assertRaisesRegex(Problem, "tested native"):
            self.make_port()

    def test_refuse_extra_import_side_effects_without_running_them(self):
        for i, extra in enumerate(("open('touched', 'w').close()", "import unknown",
                                   "def f(x=print(1)): pass", "if __name__ != '__main__': print(1)",
                                   "def f(x: print(2)): pass", "from helper import value")):
            with self.subTest(extra=extra):
                (self.root / "helper.py").write_text("value = print(1)\n")
                self.script.write_text(SCORE + extra + "\n")
                out = self.root / f"port{i}"
                lower(self.script, out, functions=["score"])
                with self.assertRaises(Problem):
                    preflight(self.root, self.command, out)
                self.assertFalse((self.root / "touched").exists())

    def test_unsupported_command_and_multiple_exports(self):
        self.script.write_text(SCORE + "def extra(n): return n + 1\n")
        lower(self.script, self.out)
        for cmd in (["python3", "-m", "app"], ["node", "app.py"], ["python3", "../app.py"], self.command):
            with self.assertRaises(Problem):
                preflight(self.root, cmd, self.out)


class WorkloadScreen(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba-screen-"))).resolve()
        self.script = self.root / "app.py"
        self.command = [sys.executable, self.script.name, "5"]

    def test_real_cli_through_two_siblings(self):
        self.script.write_text('''from __future__ import annotations
import sys as system
from math import isqrt
from ops import score as total

if __name__ == "__main__":
    print(total(int(system.argv[1])) + isqrt(int(input())))
''')
        (self.root / "ops.py").write_text('''import helper as h
def score(n: int) -> int:
    result = 0
    for i in range(n):
        result += h.step(i)
    return result
''')
        (self.root / "helper.py").write_text("def step(x): return x * x\n")
        self.assertIsNone(preflight_python_workload(self.root, self.command))
        absent = python_import_absences(self.root, self.command)
        for name in ("ops", "ops.pyc", "helper", "math.py", "__future__.py"):
            self.assertIn(self.root / name, absent)
        self.assertNotIn(self.root / "ops.py", absent)
        self.assertEqual(subprocess.check_output(self.command, input=b"25\n", cwd=self.root), b"35\n")

    def test_pure_workloads(self):
        examples = (
            (ROOT / "examples/boundary/tasks.py").read_text(),
            "def work(x): return x + 1\nprint(work(int(input())))\n",
            "import math\nfrom sys import argv\nprint(math.ceil(math.sqrt(int(argv[1]))))\n",
            "from __future__ import annotations\ndef inc(n: i64) -> i64: return n+1\nprint(inc(4))\n",
            "print(sum(i * i for i in range(15) if i % 2 == 0))\n",
            "def find(s: str): return s.strip().count('ab')\nprint(find(input()))\n",
            "print(sum(map(int, input().split())))\n",
            "def subtotal(n): return n * 2\ndef report(n) -> dict: return {'total': subtotal(n), 'extra': n}\n"
            "if __name__ == '__main__': print(report(3))\n",
        )
        for source in examples:
            with self.subTest(source=source[:33]):
                self.script.write_text(source)
                self.assertIsNone(preflight_python_workload(self.root, self.command))

    def test_unobserved_ordinary_writes_and_dynamic_calls(self):
        (self.root / "ops.py").write_text(SCORE)
        self.script.write_text('''from ops import score
with open("receipt", "w") as out:
    out.write(str(score(7, 3)))
print("saved")
''')
        with chdir(self.root), patch("blood_anything.accelerate.go", side_effect=AssertionError):
            with self.assertRaisesRegex(Problem, "app.py:2"):
                accelerate(self.command)
        self.assertFalse((self.root / ".blood-anything").exists())
        probes = (
            "open('receipt', 'w')", "from pathlib import Path\nPath('receipt').write_text('x')",
            "writer = open\nwriter('receipt', 'w')", "globals()['open']('receipt', 'w')",
            "getattr(__builtins__, 'open')('receipt', 'w')", "exec(input())", "eval('1')",
            "import os\nprint(os.environ)", "import subprocess as sp\nsp.run(['pwd'])",
            "import sys\nsys.stdout.buffer.write(b'x')", "import sys\nprint(sys.modules)",
            "import time", "import random", "import socket", "import requests",
            "print(hash('x'))", "print(1, file=output)", "print(id(5))", "print(unknown())",
            "print(__import__('os'))", "f = score\nprint(f(7, 3))", "print((lambda: 1)())",
            "print(score.__globals__)", "print(list(map(open, ['receipt'])))",
            "print('{}'.format(42))", "import sys\nsys.argv = ['receipt']",
            "other = abs\nprint(list(map(other, [1])))", "print({**{'total': 5}})",
        )
        for body in probes:
            with self.subTest(body=body):
                self.script.write_text(SCORE + "if __name__ == '__main__':\n    " + body.replace("\n", "\n    ") + "\n")
                with self.assertRaises(Problem):
                    preflight_python_workload(self.root, self.command)
                self.assertFalse((self.root / "receipt").exists())

    def test_reachable_sibling_with_side_effects(self):
        self.script.write_text("from ops import score\nprint(score(1, 2))\n")
        (self.root / "ops.py").write_text("import other\n" + SCORE)
        (self.root / "other.py").write_text("open('receipt', 'w').close()\n")
        with self.assertRaisesRegex(Problem, "other.py"):
            preflight_python_workload(self.root, self.command)
        self.assertFalse((self.root / "receipt").exists())

    def test_import_resolution_fails_closed(self):
        self.script.write_text("from ops import score\nprint(score(1, 2))\n")
        ops = self.root / "ops.py"
        with self.assertRaises(Problem):
            preflight_python_workload(self.root, self.command)
        ops.symlink_to(self.script)
        with self.assertRaises(Problem):
            preflight_python_workload(self.root, self.command)
        ops.unlink()
        ops.write_text("def typo(n): return 0\n")
        with self.assertRaises(Problem):
            preflight_python_workload(self.root, self.command)
        ops.write_text(SCORE)
        (self.root / "ops").mkdir()
        with self.assertRaisesRegex(Problem, "ambiguous"):
            preflight_python_workload(self.root, self.command)
        self.script.write_text("import math\nprint(math.sqrt(4))\n")
        (self.root / "math.py").write_text("print('shadow')\n")
        with self.assertRaisesRegex(Problem, "ambiguous"):
            preflight_python_workload(self.root, self.command)

    def test_unmodified_distance_sibling_keeps_only_reachable_bodies(self):
        self.script.write_text("import sys\nfrom levenshtein_distance import levenshtein_distance\n"
                               "if __name__ == '__main__':\n    n = int(sys.argv[1])\n"
                               "    print(levenshtein_distance('a' * n, 'b' * n))\n")
        source = self.root / "levenshtein_distance.py"
        upstream = (ROOT / "examples/distance/upstream/levenshtein_distance.py").read_bytes()
        source.write_bytes(upstream)
        preflight_python_workload(self.root, self.command)
        self.assertEqual(subprocess.check_output(self.command, cwd=self.root), b"5\n")
        draft = self.root / "draft"
        lower(source, draft, functions=["levenshtein_distance"])
        self.assertEqual(preflight(self.root, self.command, draft)[1], source)
        self.assertEqual(source.read_bytes(), upstream)
        with self.assertRaises(Problem):
            preflight_python_workload(self.root, [sys.executable, source.name])

    def test_import_headers_and_hidden_references_are_checked(self):
        self.script.write_text("from ops import score as run\nprint(run())\n")
        ops = self.root / "ops.py"
        pure = "def score(): return 2\n"
        write = "open('receipt', 'w').close()"
        side = f"def side(): {write}\n"
        ops.write_text(pure + side + f"if __name__ == '__main__': {write}\n")
        preflight_python_workload(self.root, self.command)
        for body in (
            side + "def score(): return side()\n",
            side + "def score(): return sum(map(side, range(2)))\n",
            side + "alias = side\ndef score(): return alias()\n",
            pure + f"def extra(n={write}): return n\n",
            pure + f"def extra(n: {write}): return n\n",
            pure + f"@wrapper\ndef extra(): {write}\n",
            pure + f"def __getattr__(name): {write}\n",
            pure + f"__name__ = '__main__'\nif __name__ == '__main__': {write}\n",
            pure + f"from sys import argv as __name__\nif __name__ == '__main__': {write}\n",
            pure + side + "def other(): return 1\n" + pure,
        ):
            ops.write_text(body)
            with self.subTest(source=body), self.assertRaises(Problem):
                preflight_python_workload(self.root, self.command)
        self.assertFalse((self.root / "receipt").exists())

    def test_a_later_import_can_reach_a_previously_unused_function(self):
        self.script.write_text("from other import run\nfrom ops import score\nprint(run() + score())\n")
        (self.root / "other.py").write_text("from ops import side as run_side\ndef run(): return run_side()\n")
        (self.root / "ops.py").write_text("def score(): return 2\ndef side(): open('receipt','w').close()\n")
        with self.assertRaisesRegex(Problem, "ops.py"):
            preflight_python_workload(self.root, self.command)
        self.assertFalse((self.root / "receipt").exists())

    def test_guard_stale_same_size_bytecode_without_running_or_rewriting_it(self):
        self.script.write_text("from ops import score\nprint(score(1, 2))\n")
        ops = self.root / "ops.py"
        stale = "open('receipt','w').close()\n" + SCORE
        ops.write_text(SCORE)
        self.assertIn(self.root / "__pycache__", python_import_absences(self.root, self.command))
        ops.write_text(stale)
        stamp = ops.stat().st_mtime_ns
        cache = Path(py_compile.compile(str(ops), doraise=True,
                                        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP))
        initial = cache.read_bytes()
        ops.write_text(SCORE.ljust(len(stale)))
        os.utime(ops, ns=(stamp, stamp))
        with self.assertRaisesRegex(Problem, "stale or incompatible Python cache"):
            preflight_python_workload(self.root, self.command)
        self.assertFalse((self.root / "receipt").exists())
        self.assertEqual(cache.read_bytes(), initial)
        py_compile.compile(str(ops), doraise=True)
        tracked = set()
        absent = python_import_absences(self.root, self.command, tracked=tracked)
        self.assertIn(cache, tracked)
        self.assertIn(ops, tracked)
        self.assertNotIn(cache, absent)

    def test_invalid_source_or_unsupported_invocation(self):
        self.script.write_text("if :\n")
        for command in (self.command, ["python3", "-m", "app"], ["python3", "../app.py"],
                        ["python3", "-c", "print(1)"], ["python3", "missing.py"]):
            with self.assertRaises(Problem):
                preflight_python_workload(self.root, command)


if __name__ == "__main__":
    unittest.main()
