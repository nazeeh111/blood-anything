"""Check the shared numeric oracle and the denominators of the in-process timings."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import bench_scale as scale
from blood_anything.core import Problem, digest


class Scale(unittest.TestCase):
    def test_numeric_drivers_and_observed_rust_digests(self):
        for label, names, observed in (
                ("small_numeric", scale.SMALL, "c4b14b182465aa33810b8216e0386794c80a56937402d8a9f5b8d594b5ca1bfe"),
                ("large_numeric", scale.LARGE, "cb245d23e3e1e2b32a8adb9d5a4d0bc1f709978e7c5e32ffabbe04afa36c4693")):
            expected = scale.expected(label)
            self.assertEqual(len(expected.splitlines()), len(names) * 3)
            self.assertEqual(digest(expected), observed)
            rust = scale.driver(label, "rustc")
            ours = scale.driver(label, scale.peer.OURS)
            peer = scale.driver(label, scale.peer.PEER_NAME)
            self.assertEqual(peer.removeprefix("namespace baport"), ours.replace("port_", ""))
            for name in names:
                self.assertEqual(rust.count(name + "("), 3)
                self.assertIn("port_" + name + "(", ours)

    def test_warm_metrics_cannot_credit_a_partial_translation(self):
        path = Path("small_numeric.rs")
        sample = "bench: iters=5 bytes=3 translated_fns=8 elapsed_ms=25"
        with patch.object(Path, "read_bytes", return_value=b"src"), \
                patch.object(scale, "checked", return_value=sample) as run, \
                patch.object(scale, "lower_snippet", return_value=(None, dict(emitted=8, partial=False), {})):
            stats = scale.in_process(path, Path("."), {}, 3)
            self.assertEqual(stats["summary"]["peer_ns"], 5_000_000)
            for bad in ("bytes=1", "iters=3", "translated_fns=7"):
                run.return_value = sample + " " + bad
                with self.assertRaisesRegex(Problem, "incomplete"):
                    scale.in_process(path, Path("."), {}, 1)
