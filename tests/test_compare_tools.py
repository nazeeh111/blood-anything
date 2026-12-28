"""Failure modes which must stop an entire public comparison."""
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import compare_tools as suite


class Comparison(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = SimpleNamespace(entry="fee.py", function="fee", seed=[[5]], probe=[[4]], expected=[5, 4])
        self.result = {}

    def run_local(self, run):
        suite.compare_ours(None, self.task, self.root, run, self.result)

    def test_unrecognized_or_missing_tool_errors_invalidate_the_run(self):
        for doc in ({"status": "error", "error": "No such file or directory: cargo"},
                    {"status": "blocked", "reason": "unexpected response"}):
            with self.assertRaises(RuntimeError):
                self.run_local(lambda _: (2, doc))
            self.assertFalse(self.result)
        self.run_local(lambda _: (2, {"status": "blocked", "reason": "unsupported pattern"}))
        self.assertEqual("draft", self.result["reason"])

    def test_bad_mismatch_report_gets_no_compilation_credit(self):
        def run(args):
            if args[1] == "translate":
                path = self.root / "converted/port/port.blood"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"pub fn port() {}")
                return 0, dict(status="emitted", exports=1, partial=False,
                               sources={path.name: sha256(path.read_bytes()).hexdigest()})
            return 2, dict(status="mismatch", difference=None)

        with self.assertRaisesRegex(RuntimeError, "invalid mismatch"):
            self.run_local(run)
        self.assertNotIn("compiled", self.result)

    def test_timed_draft_must_equal_verified_implementation(self):
        path = self.root / "port.blood"
        path.write_bytes(b"pub fn port() {}")
        digest = sha256(path.read_bytes()).hexdigest()
        local, peer = suite.NAMES
        verified = {local: {"digest": suite.checksum({path.name: digest})}, peer: {"digest": digest}}
        for tool in suite.NAMES:
            suite.check_timed(tool, path, verified)
        path.write_bytes(b"pub fn alternate() {}")
        for tool in suite.NAMES:
            with self.assertRaisesRegex(RuntimeError, "verified implementation"):
                suite.check_timed(tool, path, verified)
