"""Corrupt comparison receipts and check that unsupported inputs cannot inflate a score."""
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit_comparison as suite


class PublishedRepeat(unittest.TestCase):
    def test_native_cli_scores_the_supplied_host_and_rejects_incomplete_replay(self):
        published = suite.EVIDENCE / "comparison.json"
        host = json.loads(published.read_bytes())["hosts"][0]
        row = next(r for r in host["tasks"] if r["id"] == "reserve")
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "native.json"

        def run(*args):
            path.write_text(json.dumps(host))
            return subprocess.run([sys.executable, "-B", suite.__file__, "--native", path, *args],
                                  capture_output=True, text=True)

        original = row["nazeeh111"]
        row["nazeeh111"] = {"reason": "draft", "detail": "unsupported input"}
        result = run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(host["revision"], result.stdout)
        self.assertIn("total 11/11/12", result.stdout)
        self.assertIn("total 5/6/12", result.stdout)
        self.assertNotIn("Repeat", result.stdout)
        self.assertNotIn("total 12/12/12", result.stdout)
        self.assertEqual(run(published).returncode, 2)
        self.assertIn("use --peer and --cache together", run("--peer", path.parent).stderr)

        row["nazeeh111"] = original
        original["matched"] -= 1
        rejected = run()
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("reserve nazeeh111 incomplete replay", rejected.stderr)

    def test_repeat_reconstructs_exact_files_and_rejects_drift(self):
        data = json.loads((suite.EVIDENCE / "comparison.json").read_text())
        repeat, _, pairs = suite.replay_timings(data)
        self.assertEqual((len(repeat), pairs), (4, 40))
        data["repeat"]["hosts"]["Linux"]["draft_ns"][suite.TOOLS[0]][0] += 1
        with self.assertRaisesRegex(ValueError, "reconstruct"):
            suite.replay_timings(data)


class ComparisonAudit(unittest.TestCase):
    def setUp(self):
        def task(name, group):
            return {"id": name, "group": group, "seeds": 4, "probes": 32,
                    "source": "a"*64, "inputs": "b"*64, "expected": "c"*64}

        rows = [task("float", "peer"), task("fare", "ours"), task("loop", "external"), task("pricing-py", "control")]
        self.enterContext(patch.object(suite, "CORPUS", suite.identity(rows)))
        for row in rows:
            for tool in suite.TOOLS:
                row[tool] = {"verified": True, "drafted": True, "compiled": True, "matched": 36, "digest": "d"*64}
        peer = suite.TOOLS[1]
        rows[1][peer] = {"reason": "draft", "detail": "unsupported CLI"}
        rows[2][peer] = {
            "reason": "record", "detail": "result type differs from i64", "drafted": True, "compiled": True,
            "digest": "d"*64, "observer": {"input": [1, 2], "raw": 4294967294, "declared": -2}, "independent": 36,
        }
        tools = dict.fromkeys(("python3", "node", "ruby", "rustc", "go", "clang"), "test")
        tools["blood"] = "blood 0.0.25 (store vintage #e480e909)"
        self.data = {"run": 1, "hosts": [
            {"version": 1, "revision": "e"*40, "peer": suite.PEER, "tools": tools.copy(), "tasks": deepcopy(rows),
             "system": system, "machine": machine, "blood_sha256": digest,
             "draft_ns": {tool: [i * 10**6 for i in range(1, 11)] for tool in suite.TOOLS}}
            for system, (machine, digest) in suite.COMPILERS.items()]}

    def test_c_observer_never_adds_a_cli_verification(self):
        report = suite.audit(self.data)["Linux", "vincentkoc"]
        self.assertEqual(report["groups"]["total"], (1, 2, 3))
        self.assertEqual(report["groups"]["control"], (1, 1, 1))
        self.assertEqual(report["median_ms"], 5.5)
        self.data["hosts"][0]["tasks"][2]["vincentkoc"]["independent"] = 35
        self.assertEqual(suite.audit(self.data)["Linux", "vincentkoc"]["groups"]["total"], (1, 1, 3))

    def test_invalid_manifest_timing_and_stages(self):
        for field, value in (("revision", "f"*40), ("peer", "f"*40), ("blood_sha256", "0"*64), ("system", "Darwin"),
                             ("tasks.0.group", "control"), ("tasks.1.inputs", "a"*64), ("tasks.1.seeds", 3),
                             ("tasks.0.nazeeh111.matched", 35), ("tasks.0.nazeeh111.compiled", 1),
                             ("tasks.0.nazeeh111.digest", "f"*64), ("tasks.0.nazeeh111.verified", False),
                             ("tasks.1.vincentkoc.detail", "unsupported: ENOENT"), ("tasks.1.vincentkoc.verified", True),
                             ("tasks.2.vincentkoc.observer.declared", 2), ("tasks.2.vincentkoc.independent", 37),
                             ("tasks.3.vincentkoc", {"reason": "draft", "detail": "unsupported"}),
                             ("draft_ns.vincentkoc.0", True), ("draft_ns.nazeeh111", [12]*9)):
            data = deepcopy(self.data)
            target = data["hosts"][0]
            *parents, key = [int(s) if s.isdecimal() else s for s in field.split(".")]
            for part in parents:
                target = target[part]
            target[key] = value
            with self.subTest(field=field), self.assertRaises((ValueError, RuntimeError)):
                suite.audit(data)

    def test_repeated_probe_within_a_task_or_across_seeds_is_invalid(self):
        for seed in ([0], [1]):
            task = SimpleNamespace(id="example", seed=[seed], probe=[[i] for i in range(1, 33)],
                                   expected=[0]*33)
            if seed == [0]:
                task.probe[-1] = task.probe[0]
            with patch.object(suite, "tasks", return_value=[task]), self.assertRaisesRegex(ValueError, "repeated"):
                suite.regenerate(None, None)

    def test_duplicate_json_keys(self):
        with self.assertRaisesRegex(ValueError, "duplicate field"):
            json.loads('{"a":0,"a":1}', object_pairs_hook=suite.unique)
