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

    def test_same_name_in_different_modules(self):
        for filename in ("a.py", "b.py"):
            (self.root / filename).write_text("def sum2(a, b): return a+b\n")
        report = self.cli("translate", ".", "paired")
        self.assertEqual(report["exports"], 2)
        self.assertEqual(len({f["functions"][0]["symbol"] for f in report["files"]}), 2)


if __name__ == "__main__":
    unittest.main()
