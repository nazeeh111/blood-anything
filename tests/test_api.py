"""Exercise the in-process routes without installing the Blood compiler."""
import inspect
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
from blood_anything.api import load_port
from blood_anything.core import Problem, file_hash, load, save
from blood_anything.session import Session
from blood_anything.translate import _manifest, lower


class Ports(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="ba-api-")
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name).resolve() / "maths.py"
        self.source.write_text('''def score(a: int, /, b: int) -> int:
    """Subtract b."""
    return a - b

def weight(data: bytes) -> int:
    return len(data)
''')
        self.out = self.source.parent / "tested"
        base, units, summary = lower(self.source, self.out)
        record, _, exports = units[0]
        self.plan = _manifest(base, self.out, record, exports, label="caller", target="native",
                              custom=None, count=3, seed=42, low=0, high=4, node=False,
                              records=summary["files"])
        self.spec = self.out / "caller/spec.json"

    def test_rollback_needs_no_build_evidence_adapter_or_compiler(self):
        (self.out / "caller/call.py").unlink()
        with patch.object(Session, "audit", side_effect=AssertionError):
            functions = load_port(str(self.plan))
        self.assertFalse((self.out / ".blood-anything").exists())
        self.assertEqual(functions.score(5, b=2), 3)
        self.assertEqual(functions.score.__name__, "score")
        self.assertEqual(functions.score.__doc__, "Subtract b.")
        self.assertEqual(str(inspect.signature(functions.score)), "(a: int, /, b: int) -> int")
        self.assertEqual(functions.weight(data=b"abc"), 3)
        with self.assertRaises(TypeError):
            functions.score(a=5, b=2)
        with self.assertRaises(TypeError):
            functions.weight(bytearray(b"a"))
        with self.assertRaises(ValueError):
            functions.score(True, 1)

    def test_reject_before_import(self):
        self.source.write_text("raise AssertionError('stale code ran')")
        with self.assertRaisesRegex(Problem, "changed"):
            load_port(self.plan)
        with self.assertRaisesRegex(Problem, "reporter"):
            load_port(self.plan, mode="shadow")
        with self.assertRaisesRegex(Problem, "expected original"):
            load_port(self.plan, mode="typo")
        session = Session.from_path(self.plan)
        session.invalidate("verification interrupted")
        for mode in ("blood", "shadow"):
            with self.assertRaisesRegex(Problem, "no passing evidence"):
                load_port(self.plan, mode=mode, report=lambda event: None)

    def test_wrong_language(self):
        save(self.spec, {**load(self.spec), "language": "rust"})
        with self.assertRaisesRegex(Problem, "Python translation"):
            load_port(self.plan)

    def test_unsupported_signatures_are_rejected_at_load(self):
        for parameters in ("a, *, b", "a, b=0", "a, *b", "a, **b"):
            with self.subTest(parameters=parameters):
                self.source.write_text(f"def score({parameters}): return a\n")
                save(self.spec, {**load(self.spec), "source_sha256": file_hash(self.source)})
                with self.assertRaisesRegex(Problem, "positional parameters"):
                    load_port(self.plan)

    def test_siblings_ignore_old_bytecode_and_restore_the_callers_imports(self):
        src = self.source.parent / "original"
        src.mkdir()
        helper = src / "helpers.py"
        helper.write_text("def twice(x): return 9*x\n")
        timestamp = helper.stat().st_mtime_ns
        py_compile.compile(str(helper), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        helper.write_text("def twice(x): return 2*x\n")
        os.utime(helper, ns=(timestamp, timestamp))
        source = src / "maths.py"
        source.write_text("import sys\nfrom helpers import twice\n"
                          "assert vars(sys.modules[__name__]) is globals()\n"
                          "def score(x): return twice(x) + 1\n")
        out = self.source.parent / "linked"
        base, units, summary = lower(src, out, functions=("score",))
        record, _, exports = next(unit for unit in units if unit[0]["path"] == source.name)
        plan = _manifest(base, out, record, exports, label="caller", target="native",
                         custom=None, count=3, seed=42, low=0, high=4, node=False,
                         records=summary["files"])
        adapter = subprocess.check_output([sys.executable, "-B", *load(plan)["original"][1:]],
                                          cwd=out, input=b'{"function":"score","inputs":[[4]]}')
        self.assertEqual(adapter.strip(), b"[9]")
        path, finders = sys.path[:], sys.meta_path[:]
        previous = {"_ba_module": object(), "helpers": object()}
        with patch.dict(sys.modules, previous):
            functions = load_port(plan)
            self.assertEqual(functions.score(x=4), 9)
            self.assertEqual((sys.path, sys.meta_path), (path, finders))
            for name, saved in previous.items():
                self.assertIs(sys.modules[name], saved)
            source.write_text("import sys\nfrom helpers import twice\n"
                              "sys.path.pop(0)\nraise RuntimeError('on import')\n")
            spec = out / "caller/spec.json"
            save(spec, {**load(spec), "source_sha256": file_hash(source)})
            with self.assertRaisesRegex(RuntimeError, "on import"):
                load_port(plan)
            self.assertEqual((sys.path, sys.meta_path), (path, finders))
            for name, saved in previous.items():
                self.assertIs(sys.modules[name], saved)
            helper.write_text("raise AssertionError('stale helper executed')\n")
            with self.assertRaisesRegex(ValueError, "helpers.py changed"):
                load_port(plan)

    def native_evidence(self):
        # Use the real generated Python bridge, substituting only its C library
        # and the evidence normally produced by the compiler integration test.
        bridge = self.out / "native.py"
        bridge.write_bytes((ROOT / "src/blood_anything/runtime/native.py").read_bytes())
        exports = {fn["symbol"]: {"args": ["bytes" if kind == "str" else kind for kind in fn["params"]],
                                  "result": fn["result"]}
                   for fn in load(self.spec)["functions"].values()}
        sha = file_hash(bridge)
        abi = dict(exports=exports, artifacts={"native.py": sha},
                   native={"file": "native.py", "sha256": sha})
        save(self.out / "abi.json", abi)
        evidence = dict(targets=["native"], directory=".", build=abi,
                        original={"sources": {"caller/spec.json": file_hash(self.spec)}},
                        observations=[{"input": case, "expected": {"exit": 0}}
                                      for case in load(self.plan)["cases"]])
        return evidence

    def test_text_original_shadow_and_native_share_one_signature(self):
        self.source.write_text("def score(a: str, /, b: str): return len(a) + len(b)\n")
        spec = load(self.spec)
        fn = spec["functions"]["score"]
        fn["params"] = ["str", "str"]
        spec.update(functions={"score": fn}, source_sha256=file_hash(self.source))
        save(self.spec, spec)
        save(self.plan, {**load(self.plan), "cases": [{"function": "score", "inputs": [["x", "y"]]}]})
        evidence = self.native_evidence()
        seen, events = [], []

        def candidate(a, na, b, nb):
            seen.append((bytes(a[:na]), bytes(b[:nb])))
            return (na + nb) // 4

        with patch.object(Session, "audit", return_value=evidence), patch("ctypes.CDLL") as cdll:
            lib = cdll.return_value
            lib.blood_last_trap_code.return_value = 0
            lib.__getitem__.return_value.side_effect = candidate
            for mode in ("original", "shadow", "blood"):
                port = load_port(self.plan, mode=mode, report=events.append)
                self.assertEqual(port.score("🙂", b="\0é"), 3)
                self.assertEqual(port.score("", ""), 0)
                with self.assertRaises(TypeError):
                    port.score(b"not text", "")
                with self.assertRaises(ValueError):
                    port.score("valid", "\ud800")
            self.assertEqual(events, [])
            self.assertEqual(seen, [(bytes.fromhex("42f60100"), bytes.fromhex("00000000e9000000")),
                                    (b"", b"")] * 2)
            for incorrect in ("str", "mut_bytes"):
                evidence["build"]["exports"][fn["symbol"]]["args"][0] = incorrect
                with self.assertRaisesRegex(Problem, "wrong native ABI"):
                    load_port(self.plan, mode="blood")

    def test_native_route_and_mismatches(self):
        bridge = self.out / "native.py"
        evidence = self.native_evidence()
        events = []
        with patch.object(Session, "audit", return_value=evidence), patch("ctypes.CDLL") as cdll:
            lib = cdll.return_value
            lib.blood_last_trap_code.return_value = 0
            candidate = lib.__getitem__.return_value
            candidate.return_value = 8
            shadow = load_port(self.plan, mode="shadow", report=events.append)
            self.assertEqual(shadow.score(5, b=2), 3)
            self.assertEqual(events, [dict(function="score", expected=3, actual=8, mutations=[])])
            blood = load_port(self.plan, mode="blood")
            self.assertEqual(blood.score(5, b=2), 8)
            candidate.assert_called_with(5, 2)
            lib.blood_last_trap_code.return_value = 1
            lib.blood_last_trap_msg.return_value = b"trap"
            self.assertEqual(shadow.weight(data=b"abc"), 3)
            self.assertEqual(events[-1]["function"], "weight")
            self.assertIn("Blood trap", events[-1]["error"])
            with self.assertRaisesRegex(RuntimeError, "Blood trap"):
                blood.weight(b"abc")
            evidence["targets"] = ["wasm"]
            with self.assertRaisesRegex(Problem, "native target"):
                load_port(self.plan, mode="blood")
        bridge.unlink()
        (self.out / "abi.json").unlink()
        self.assertEqual(load_port(self.plan).score(5, b=2), 3)


if __name__ == "__main__":
    unittest.main()
