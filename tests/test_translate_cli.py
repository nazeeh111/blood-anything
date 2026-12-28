"""Public CLI integration tests. No compiler is required for static translation."""
from pathlib import Path
import json
import subprocess
from tempfile import TemporaryDirectory
import unittest

CLI = Path(__file__).resolve().parents[1] / "bin/blood-anything"


class TranslateCLI(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ba-source-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def cli(self, action, *args, status=0):
        proc = subprocess.run([CLI, action, "--json", *args], cwd=self.root,
                              capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, status, proc.stderr + proc.stdout[:500])
        return json.loads(proc.stdout)

    def test_narrow_and_keep_helpers_without_running_input(self):
        source = self.root / "calc.py"
        text = ('raise RuntimeError("do not import me")\n'
                'def double(x): return 2*x\n'
                'def bill(x): return double(x) - 3\n'
                'def complex(x): return x.upper()\n')
        source.write_text(text)
        result = self.cli("translate", "calc.py", "port", "-f", "bill", "--strict")
        self.assertEqual(result["status"], "emitted")
        self.assertEqual((result["emitted"], result["exports"]), (2, 1))
        out = self.root / "port/port/port.blood"
        generated = out.read_text()
        self.assertIn('port_double(', generated)
        self.assertIn('@export("port_bill")', generated)
        self.assertNotIn('@export("port_double")', generated)
        self.assertNotIn('complex', generated)
        self.cli("translate", "calc.py", "port", status=2)
        self.assertEqual(generated, out.read_text())
        self.assertEqual(source.read_text(), text)
        self.assertEqual(self.cli("translate", "calc.py", "strict", "--strict", status=2)["blocked"], 1)

    def test_blocked_dependency_does_not_generate_a_stub(self):
        (self.root / "app.rs").write_text("pub fn bad(x: i32) -> i32 { missing(x) }\n"
                                           "pub fn other(x: i32) -> i32 { bad(x) + 1 }\n")
        report = self.cli("translate", "app.rs", status=2)
        self.assertEqual(report["emitted"], 0)
        self.assertFalse((self.root / "blood-port/port").exists())
        self.assertEqual(len(report["files"][0]["functions"]), 2)

    def test_go_emits_a_real_draft_and_never_runs_the_workload_twice(self):
        text = ("def charge(x): return x * x + 1\n"
                "with open('hits','a') as counter: counter.write('x')\n"
                "print(sum(charge(i) for i in range(5000)))\n")
        (self.root / "app.py").write_text(text)
        result = self.cli("go", "--", "python3", "app.py")
        self.assertEqual(result["draft"]["emitted"], 1)
        draft = self.root / result["draft"]["directory"] / "port/port.blood"
        self.assertIn("port_charge", draft.read_text())
        self.assertEqual((self.root / "hits").read_text(), "x")
        draft.write_text("// user changes\n")
        self.cli("go", "--", "python3", "app.py")
        self.assertEqual(draft.read_text(), "// user changes\n")

    def test_ranked_caller_drafts_its_imported_helper_not_unmeasured_code(self):
        (self.root / "costs.py").write_text("def price(x): return x + 1\n")
        (self.root / "app.py").write_text(
            "from costs import price\n"
            "def unused(n): return n * n\n"
            "def total(n):\n"
            "    s = 0\n"
            "    for i in range(n): s += price(i)\n"
            "    return s\n"
            "if __name__ == '__main__': print(total(50000))\n")
        args = ["--", "python3", "app.py"]
        self.cli("go", "--profile-only", *args)
        self.assertFalse((self.root / ".blood-anything/draft").exists())
        report = self.cli("go", *args)
        out = self.root / report["draft"]["directory"]
        data = json.loads((out / "translation.json").read_bytes())
        rows = {row["name"]: row for rec in data["files"] for row in rec["functions"]}
        self.assertEqual(set(rows), {"total", "price"})
        self.assertEqual(rows["total"]["calls"], ["costs.py:price"])
        self.assertTrue(rows["total"]["exported"])
        self.assertFalse(rows["price"]["exported"])
        repeated = self.cli("go", *args)
        self.assertTrue(repeated["draft"]["kept"])
        self.assertIn("verify .blood-anything/draft", (out.parent / "TASK.md").read_text())

    def test_go_refuses_source_drift_before_sealing_the_first_response(self):
        (self.root / "lib.py").write_text("def price(x): return x + 1\n")
        (self.root / "app.py").write_text(
            "import lib\nfrom pathlib import Path\nprint(lib.price(1))\n"
            "Path('lib.py').write_text('def price(x): return x + 9')\n")
        failure = self.cli("go", "--", "python3", "app.py", status=2)
        self.assertIn("changed", failure["reason"])
        for name in ("first.json", "draft", "plan.json"):
            self.assertFalse((self.root / ".blood-anything" / name).exists())

    def test_go_detects_complete_command_and_wires_actual_input(self):
        (self.root / "charge.py").write_text("def fee(x): return x+2\nprint(fee(int(input())))\n")
        (self.root / "one").write_text("19\n")
        first = self.cli("go", "--stdin", "one", "--", "python3", "charge.py")
        self.assertEqual(first["draft"]["kind"], "app")
        plan = json.loads((self.root / first["plan"]).read_bytes())
        self.assertEqual(plan["port"]["dir"], ".blood-anything/draft/port")
        self.assertEqual(plan["cases"], [{"base64": "MTkK"}])
        self.assertNotIn("evidence", first)

    def test_folder_verification_keeps_edits_and_rejects_stale_sources(self):
        source = self.root / "maths.py"
        source.write_text("def double(n): return n + n\n")
        self.cli("translate", "maths.py", "draft")
        out = self.root / "draft/port/port.blood"
        edited = out.read_text() + "// local edit\n"
        out.write_text(edited)
        source.write_text("raise RuntimeError('do not run')\n")
        result = self.cli("verify", "draft", status=2)
        self.assertIn("stale draft", result["reason"])
        self.assertFalse((self.root / "draft/caller").exists())
        self.assertEqual(out.read_text(), edited)
        source.write_text("def double(n): return n + n\n")
        result = self.cli("verify", "draft", "--compiler", "./missing", "--count", "3", status=2)
        self.assertIn("missing", result["reason"])
        self.assertEqual(out.read_text(), edited)
        plan = self.root / "draft/blood-anything.json"
        self.assertEqual(len(json.loads(plan.read_bytes())["cases"][0]["inputs"]), 3)
        plan.write_text("{}")
        self.assertIn("plan changed", self.cli("verify", "draft", status=2)["reason"])
        self.assertEqual(plan.read_text(), "{}")

    def test_bad_batch_does_not_leave_half_a_caller_behind(self):
        (self.root / "score.mjs").write_text("export function score(n) { return n * 2; }")
        self.cli("translate", "score.mjs", "draft")
        cases = self.root / "cases.jsonl"
        cases.write_text('{"function":"score","inputs":[]}\n')
        self.assertIn("nonempty", self.cli("verify", "draft", "--cases", cases, status=2)["reason"])
        self.assertEqual(sorted(p.name for p in (self.root / "draft").iterdir()),
                         ["port", "translation.json"])
        cases.write_text('{"function":"score","inputs":[[3]]}\n')
        failure = self.cli("verify", "draft", "--cases", cases, "--compiler", "./missing", status=2)
        self.assertIn("missing", failure["reason"])
        self.assertTrue((self.root / "draft/port.mjs").is_file())

    def test_same_name_in_different_modules(self):
        for filename in ("a.py", "b.py"):
            (self.root / filename).write_text("def sum2(a, b): return a+b\n")
        report = self.cli("translate", ".", "paired")
        self.assertEqual(report["exports"], 2)
        self.assertEqual(len({f["functions"][0]["symbol"] for f in report["files"]}), 2)


if __name__ == "__main__":
    unittest.main()
