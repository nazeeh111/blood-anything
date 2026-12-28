"""Adversarial replays with real POSIX commands and deliberately damaged observations."""
from __future__ import annotations

from copy import deepcopy
import json
import shutil
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem, b64, save, seal, un64
from blood_anything.lift import lift
from blood_anything.session import Failure, Session


class Replay(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ba-replay-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = {"version": 1, "original": ["/bin/cat"], "cases": ["a"],
                     "port": {"kind": "command", "command": ["/bin/cat"]}}

    def cli(self, *args, status=0):
        proc = subprocess.run([ROOT / "bin/blood-anything", "go", "--plain", "--json",
                               *args, "--", "/bin/cat"], cwd=self.root, timeout=120,
                               capture_output=True, text=True)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    @unittest.skipUnless(shutil.which("cc"), "a C compiler is needed to build the original")
    def test_compiled_original_contract_before_blood_build(self):
        path = self.root / "-calc.c"
        path.write_text("int total(int x, int y) { return x * y - 3; }\n")
        plan = lift(self.root, path.name, "total", "bill", 2, 4)
        session = Session.from_path(plan)
        self.assertEqual(session.execute(None, [2, 4])[0]["stdout"], 5)
        for bad in ([2, 5], [True, 3], [4, 3, 2]):
            with self.subTest(bad=bad), self.assertRaisesRegex(Problem, "signed integer contract"):
                session.execute(None, bad)
        path.write_text(path.read_text().replace("- 3", "- 1"))
        with self.assertRaisesRegex(Problem, "stale"):
            session._recording()

    def test_translated_batch_shrinks_the_failing_row_without_switching_exports(self):
        session = Session(self.root, dict(self.plan, protocol="json", cases=[{}]))
        # An unrelated shorter export also fails. It must never be a proposed repair target.
        session.port["calls"] = "inputs"
        observed = []
        def execute(runner, request):
            observed.append(request["function"])
            if not request["inputs"] or any(len(row) != 1 for row in request["inputs"]):
                raise Problem("invalid batch")
            output = []
            for n, in request["inputs"]:
                if request["function"] == "first":
                    output.append(n * n + int(bool(runner) and n == 9))
                else:
                    output.append(n + 1 + int(bool(runner)))
            return {"exit": 0, "stdout": output}, {}
        session.execute = execute
        value = {"function": "first", "inputs": [[i] for i in range(64)]}
        left = execute(None, value)[0]
        right = execute("bad", value)[0]
        result = session._failure("native", "bad", value, left, right, 20, None)
        self.assertEqual(set(observed), {"first"})
        self.assertEqual(result["reduced"]["input"], {"function": "first", "inputs": [[9]]})
        self.assertEqual(session._saved()[0][1], result["reduced"]["input"])
        self.assertEqual(result["reduced"]["difference"]["path"], "/stdout/0")

    def test_repeat_go_jsonl(self):
        path = self.root / "original.jsonl"
        path.write_text('{"first":1}\n{"second":2}\n')
        args = ["--cases", path.name]
        self.assertEqual(self.cli(*args)["stage"], "profiled")
        plan = self.root / ".blood-anything/plan.json"
        config = json.loads(plan.read_bytes())
        config["port"] = self.plan["port"]
        save(plan, config)
        report = self.cli(*args)
        self.assertEqual(len(report["evidence"]["observations"]), 2)
        path.write_text('{"first":2}\n')
        self.assertIn("stale", self.cli(*args, status=2)["reason"])

    def test_repeat_go_byte_file(self):
        path = self.root / "packet"
        path.write_bytes(bytes(range(256)))
        args = ["--stdin", "packet"]
        self.cli(*args)
        self.assertEqual(self.cli(*args)["stage"], "profiled")
        path.write_bytes(b"replacement")
        self.assertIn("stdin", self.cli(*args, status=2)["reason"])

    def test_raw_bytes_reduce_on_octet_boundaries(self):
        self.plan["cases"] = [{"base64": b64(bytes(range(1, 28)) + b"\xff" + b"good")}]
        self.plan["port"]["command"] = ["/usr/bin/env", "LC_ALL=C", "/usr/bin/tr", "-d", r"\377"]
        with self.assertRaises(Failure) as caught:
            Session(self.root, self.plan).verify(budget=45)
        reduced = caught.exception.report["reduced"]
        self.assertEqual(un64(reduced["input"]["base64"]), b"\xff")
        self.assertEqual((reduced["before_bytes"], reduced["after_bytes"]), (32, 1))

    def test_repeated_input_cannot_have_two_stable_answers(self):
        script = self.root / "answer.sh"
        script.write_text('echo x >> "$1"; if [ "$(wc -l < "$1")" -le 2 ]; then echo one; else echo two; fi\n')
        self.plan["cases"] = ["a", "a"]
        self.plan["original"] = ["/bin/sh", script.name, "--left"]
        self.plan["port"]["command"] = ["/bin/sh", script.name, "--right"]
        with self.assertRaisesRegex(Problem, "unstable"):
            Session(self.root, self.plan).verify()

    def test_audit_validates_decision_policy_and_pair_order(self):
        session = Session(self.root, self.plan)
        data = session.verify(pairs=2)
        for damaged in ("threshold", "order", "crossover", "zero_time", "source", "repeats"):
            with self.subTest(damaged=damaged):
                evidence = deepcopy(data)
                bench = evidence["benchmark"]
                target = bench["results"]["command"]
                raw = target["buckets"][0]["raw"]
                if damaged == "threshold":
                    bench["min_speedup"] = 1.01
                elif damaged == "order":
                    raw[1]["first"] = "original"
                elif damaged == "crossover":
                    target["first_winning_intervals"] = [["tiny", "huge"]]
                elif damaged == "zero_time":
                    raw[0]["candidate"]["wall_ns"] = 0
                elif damaged == "source":
                    evidence["observations"][0]["source"] = "generated"
                elif damaged == "repeats":
                    evidence["repeats"] = 1
                seal(session.latest, evidence)
                with self.assertRaises(Problem):
                    session.audit()


if __name__ == "__main__":
    unittest.main()
