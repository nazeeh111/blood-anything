"""Check comparison adjudication without a Node dependency or a compiler."""
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.comparison_peer import compare


class Peer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.task = SimpleNamespace(source="fee.mjs", function="fee", seed=[[1]], probe=[[2]],
                                    types="i64->i64", expected=[2, 3])
        self.result = {}

    def function(self, *, code="pub fn port()", expected=None, count=2, mismatch=False):
        def run(args):
            self.assertEqual(args[-1], "--json")
            dest = self.root / "converted"
            if args[2] == "bridge":
                self.assertIn("--draft", args)
                self.assertEqual(args[-2], self.task.types)
                self.assertEqual(json.loads(args[args.index("--cases") + 1].read_text()), [[1]])
                dest.mkdir()
                (dest / "port.blood").write_text(code)
                return 0, dict(status="BRIDGED", translation="automatic")
            if args[2] == "record":
                self.assertEqual(json.loads((dest / "cases.json").read_text()), [[1], [2]])
                (dest / "record.json").write_text(json.dumps({"expected": expected or [2, 3]}))
                return 0, dict(status="RECORDED", calls=2)
            self.assertEqual(args[2], "diff")
            return int(mismatch), dict(status="FAIL" if mismatch else "PASS", total=count,
                                       groups={"recorded": count}, matched=count - int(mismatch),
                                       first_mismatch={"index": 0} if mismatch else None)
        compare(self.root, self.task, self.root, run, self.result)

    def test_probes_follow_the_automatic_draft(self):
        self.function()
        self.assertEqual(self.result, dict(drafted=True, compiled=True, verified=True, matched=2,
                                           digest=sha256(b"pub fn port()").hexdigest()))

    def test_recorded_boolean_is_distinct_from_one(self):
        self.task.expected = [1, 3]
        self.function(expected=[True, 3])
        self.assertTrue(self.result["verified"])
        self.assertEqual(self.result["reason"], "oracle")
        self.assertNotIn("matched", self.result)

    def test_mismatch_retains_compilation_evidence(self):
        self.function(mismatch=True)
        self.assertTrue(self.result["compiled"])
        self.assertEqual(self.result["reason"], "mismatch")
        self.assertNotIn("verified", self.result)

    def test_bad_reference_is_not_a_port_mismatch(self):
        with self.assertRaisesRegex(RuntimeError, "invalid source"):
            self.function(expected=[42, 3], mismatch=True)

    def test_stubs_and_incomplete_reports_do_not_score(self):
        with self.assertRaisesRegex(RuntimeError, "implementation"):
            self.function(code="TODO_PORT")
        with self.assertRaisesRegex(RuntimeError, "replay count"):
            self.root /= "retry"
            self.root.mkdir()
            self.function(count=1)

    def test_setup_failure_is_not_a_translation_refusal(self):
        def error(message):
            return lambda _: (2, {"status": "ERROR", "error": message})
        for message in ("Cannot find package parser", "go not found on PATH", "blood timed out",
                        "No such file or directory: cargo", "Permission denied", "unknown error"):
            with self.assertRaises(RuntimeError):
                compare(self.root, self.task, self.root, error(message), self.result)
        compare(self.root, self.task, self.root, error("unsupported integral type"), self.result)
        self.assertEqual(self.result, dict(reason="draft", detail="unsupported integral type"))

    def test_diagnostic_can_never_override_a_failed_recording(self):
        self.task.source = "balance.c"
        self.task.expected = [-2, 1]

        def run(args):
            if args[2] == "bridge":
                dest = self.root / "converted"
                dest.mkdir()
                (dest / "port.blood").write_text("pub fn port()")
                return 0, dict(status="BRIDGED", translation="automatic")
            if args[2] == "record":
                return 2, dict(status="ERROR", error="result type differs from i64")
            self.assertEqual(args[1].name, "comparison_c.mjs")
            return 0, dict(raw=[4294967294, 1], declared=[-2, 1], actual=[-2, 1])

        compare(self.root, self.task, self.root, run, self.result)
        self.assertEqual(self.result["independent"], 2)
        self.assertEqual(self.result["reason"], "record")
        self.assertNotIn("verified", self.result)
        self.assertNotIn("matched", self.result)

    def test_application_gate_observes_the_same_binary_and_exact_streams(self):
        binary = sha256(b"test").hexdigest()

        def run(args):
            self.assertEqual(args[2], "app")
            if args[3] == "convert":
                self.assertFalse((self.root / "commands.json").exists())
                dest = args[5]
                (dest / "bin").mkdir(parents=True)
                (dest / "checkout").mkdir()
                (dest / "checkout/main.blood").write_text("pub fn main()")
                (dest / "bin/checkout").write_bytes(b"test")
                return 0, dict(status="BUILT", mode="app-convert", binary_sha256=binary)
            if args[3] == "record":
                spec = json.loads(args[4].read_text())
                self.assertEqual(spec["cases"], [{"args": []}, {"args": ["VIP"]}])
                raw = [dict(exit=0, stderr="", stdout=s) for s in ["Nzk1Cg==", "MAo="]]
                args[5].mkdir()
                (args[5] / "app.json").write_text(json.dumps(dict(spec=spec, expected=raw)))
                return 0, dict(status="RECORDED", cases=2)
            self.assertEqual(args[3], "gate")
            self.assertEqual(args[6], self.root / "converted/bin/checkout")
            return 0, dict(status="PASS", matched=2, total=2, binary_sha256=binary, original_rechecked=True)

        task = SimpleNamespace(source="shop.mjs", function=None, seed=[[]], probe=[["VIP"]],
                               expected=[dict(exit=0, stderr="", stdout=s) for s in ["795\n", "0\n"]])
        compare(self.root, task, self.root, run, self.result)
        self.assertEqual(self.result["matched"], 2)
        self.assertTrue(self.result["verified"])
