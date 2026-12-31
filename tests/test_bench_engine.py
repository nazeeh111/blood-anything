"""Guard matched inputs, parity and independence of the worker measurements."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import bench_engine as bench
from blood_anything.snippet import snippet


def launch(work, mode, items):
    replies = [snippet(s, "python") for s in items]
    return replies, dict(reply_ns=[10] * len(items), wall_ns=10 * len(items) + 5,
                         cpu_ns=len(items), max_rss_bytes=100)


class EngineBenchmark(unittest.TestCase):
    @patch.object(bench, "launch", side_effect=launch)
    @patch.object(bench, "identity", return_value={})
    def test_new_worker_per_pair_and_one_change_to_the_module(self, _, run):
        report = bench.benchmark(3)
        self.assertEqual(run.call_count, 4 * 6)  # Includes one unmeasured pair.
        rows = report["raw"]
        self.assertEqual([r["first"] for r in rows], ["fresh", "serve", "fresh"])
        self.assertEqual(len({h for r in rows for h in r["input_sha256"]}), 12)
        for row in rows:
            digests = row["generated_sha256"]
            self.assertEqual(digests[1], digests[2])
            self.assertEqual(len(set(digests)), 4)
            self.assertEqual(row["fresh"]["wall_ns"], 75)
            self.assertEqual(row["serve"]["wall_ns"], 55)
        module, edit = bench.sources(200)[-2:]
        self.assertEqual(sum(a != b for a, b in zip(module.splitlines(), edit.splitlines(), strict=True)), 1)
        batch = report["summary"]["batch"]
        self.assertIsNone(batch["interval"])
        self.assertEqual(batch["speedup"], 75 / 55)
        self.assertEqual(bench.summarize(rows * 4)["batch"]["interval"], [75 / 55] * 2)
        self.assertEqual(report["summary"]["requests_per_second"]["fresh"], 5e9 / 75)

    def test_refuse_divergent_stale_and_partial_translations(self):
        for error, message in (("worker", "disagreed"), ("both", "stale"), ("partial", "incomplete")):
            def corrupt(work, mode, items):
                replies, metrics = launch(work, mode, items)
                for reply in replies:
                    if error == "partial":
                        reply["partial"] = True
                    elif error == "both" or mode == "serve":
                        reply["code"] = {"port.blood": "stale"}
                return replies, metrics

            with self.subTest(error=error), patch.object(bench, "launch", corrupt):
                with self.assertRaisesRegex(bench.Problem, message):
                    bench.pair(".", 1)

    def test_shared_helper_and_full_dependency_edits(self):
        report = bench.linked_rust(2)
        self.assertEqual(set(report["cases"]), {"shared_helper", "all_dependencies"})
        for timings in report["cases"].values():
            self.assertEqual(len(timings["pairs"]), 2)
            rows = [timings["initial"], *timings["pairs"]]
            self.assertEqual(len({r["source_sha256"] for r in rows}), 3)
            self.assertEqual(len({r["generated_sha256"] for r in rows}), 3)
            self.assertIsNone(timings["summary"]["interval"])

    def test_source_change_invalidates_timings(self):
        with patch.object(bench, "identity", side_effect=[{}, {"revision": "changed"}]), \
                patch.object(bench, "pair", return_value={}), self.assertRaisesRegex(bench.Problem, "changed"):
            bench.benchmark(1)

    def test_stalled_worker_is_reaped(self):
        real_popen, children = subprocess.Popen, []

        def start(*args, **kwargs):
            children.append(real_popen(*args, **kwargs))
            return children[-1]

        with tempfile.TemporaryDirectory() as work:
            script = Path(work) / "stall.py"
            script.write_text("import sys\nsys.stdin.read()\n")
            with patch.object(bench, "CLI", script), patch.object(bench, "TIMEOUT", 0.1), \
                    patch.object(subprocess, "Popen", start), self.assertRaisesRegex(bench.Problem, "timed out"):
                bench.launch(work, "serve", ["def inc(x): return x+1"])
            self.assertIsNotNone(children[0].returncode)


if __name__ == "__main__":
    unittest.main()
