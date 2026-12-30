"""Multiple end-to-end decisions must stay bound to their own arguments and inputs."""
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.accelerate import _guard, _summarize, accelerate, describe_acceleration
from blood_anything.core import Problem, b64
from blood_anything.session import Session
from blood_anything.workloads import read_workloads, trial_session


class Workloads(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        Path("app.py").write_text("import sys\nprint(int(sys.argv[1]))\n")
        self.cmd = ["python3", "app.py", "12"]
        self.path = Path("sizes.jsonl")
        self.path.write_text('{"label":"tiny","args":["0"]}\n')

    def session(self, command, *, stdin=None):
        runner = ["python3", "patch.py", "spec.json", "pin", *command[1:]]
        return Session(self.root, dict(version=1, protocol="stdio", original=command,
                       cases=["" if stdin is None else {"base64": b64(stdin)}], sources=["app.py"],
                       port=dict(kind="library", dir="port", entry="translated", adapters={"native": runner})))

    def test_arguments_are_appended_once_without_changing_the_profile(self):
        session = self.session(self.cmd)
        tasks, files = read_workloads(self.root, self.path, self.cmd, None)
        trial = trial_session(session, tasks, files)
        self.assertEqual(trial.sizes(), [("profile", ["12"]), ("tiny", ["0"])])
        self.assertEqual(trial.original, self.cmd[:2])
        self.assertEqual(trial.port["adapters"]["native"][4:], ["app.py"])
        self.assertEqual(session.port["adapters"]["native"][4:], ["app.py", "12"])
        self.assertEqual(trial.execute(None, trial.cases[1])[0]["stdout"], b64(b"0\n"))
        self.path.write_text('{"label":"tiny","args":["1"]}\n')
        with self.assertRaisesRegex(Problem, "changed"):
            trial_session(session, tasks, files)

    def test_preserve_binary_stdin_and_pin_all_files(self):
        Path("first").write_bytes(b"\0first")
        Path("other").write_bytes(b"\xff\n")
        self.path.write_text('{"label":"different","stdin":"other"}\n')
        session = self.session(self.cmd, stdin=b"\0first")
        tasks, files = read_workloads(self.root, self.path, self.cmd, "first")
        trial = trial_session(session, tasks, files)
        self.assertEqual(trial.protocol, "stdio")
        self.assertEqual(trial.cases[1], {"base64": b64(b"\xff\n")})
        self.assertEqual(trial.original, self.cmd)
        old = trial.inputs()
        Path("other").write_bytes(b"\xff")
        with self.assertRaisesRegex(Problem, "stale"):
            trial.unchanged(old)

    def test_reject_ambiguous_private_or_unmeasured_buckets(self):
        for row in ({"label": "profile", "args": []}, {"label": 42, "args": []},
                    {"label": "broken", "args": [1]}, {"label": "bad", "args": ["a\0b"]},
                    {"label": "other", "args": [], "command": ["unknown"]},
                    {"label": "duplicate", "args": ["12"]}, {"label": "empty", "stdin": "../outside"}):
            with self.subTest(row=row), self.assertRaises(Problem):
                self.path.write_text(json.dumps(row))
                trial_session(self.session(self.cmd), *read_workloads(self.root, self.path, self.cmd, None))

    def test_no_side_effects_before_rejection(self):
        Path("app.py").write_text("from ops import score\nopen('receipt', 'w').write(str(score(5)))\n")
        Path("ops.py").write_text("def score(n): return n * 3\n")
        with self.assertRaises(Problem):
            accelerate(self.cmd, workloads=self.path)
        self.assertFalse(Path("receipt").exists())
        self.assertFalse(Path(".blood-anything").exists())

    def test_environment_and_receipt_drift_fail_closed(self):
        launcher = Path("run")
        launcher.write_bytes(_guard(self.root, self.cmd, {Path("app.py").absolute()},
                                    set(), None, ["/bin/echo", "ok"], {}))
        launcher.chmod(0o700)
        sentinel = Path("preserve")
        sentinel.write_bytes(b"saved")
        for override in ({"PYTHONIOENCODING": "utf-16-le"}, {"PYTHONINTMAXSTRDIGITS": "640"},
                         {"PYTHONPYCACHEPREFIX": "cache"}, {"PYTHONINSPECT": "1"}, {"BA_WITNESS": str(sentinel)}):
            result = subprocess.run(["./run", "12"], input=b"", capture_output=True, env={**os.environ, **override})
            self.assertEqual(result.returncode, 125, result)
        self.assertEqual(sentinel.read_bytes(), b"saved")

    def test_mixed_result_exposes_only_profitable_launchers(self):
        tasks, _ = read_workloads(self.root, self.path, self.cmd, None)
        rows = [dict(decision=decision, pairs=11, speedup=rate, interval=[rate * .9, rate * 1.1],
                     original={}, candidate={}) for decision, rate in (("migrate", 3.), ("keep", .3))]
        record = dict(kind="library", samples=32, calls=[7, 1], threshold=1.1, evidence="9" * 64,
                      benchmark={"results": {"native": {"buckets": rows}}})
        report = _summarize(self.root, self.root / "raw.json", self.root / "latest.json", record, tasks)
        self.assertEqual(report["prepared"], 1)
        self.assertEqual(report["workloads"][0]["launch"][-1], "12")
        self.assertIsNone(report["workloads"][1]["launcher"])
        self.assertEqual(report["workloads"][1]["rollback"], ["python3", "app.py", "0"])
        self.assertIn("keep original", describe_acceleration(report))


if __name__ == "__main__":
    unittest.main()
