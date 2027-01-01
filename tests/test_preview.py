"""Project previews exercise the ordinary translator without creating a draft."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

CLI = Path(__file__).resolve().parents[1] / "bin/blood-anything"


class Preview(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba-preview-"))).resolve()
        self.src = self.root / "src"
        self.src.mkdir()

    def invoke(self, *args, code=0, output="--agent"):
        result = subprocess.run([CLI, "translate", *args, *([output] if output else [])], cwd=self.root,
                                text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout[:320])
        if output:
            self.assertFalse(result.stderr)
            return json.loads(result.stdout)
        return result.stdout + result.stderr

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes() if p.is_file() else None
                for p in self.root.rglob("*")}

    def test_handoff_preserves_closure_targets_and_example_path_without_execution(self):
        (self.src / "cost.py").write_text("def fee(n): return n * 7\n")
        (self.src / "app.py").write_text("from cost import fee\n"
                                         "open('executed', 'w').close()\n"
                                         "def charge(n): return fee(n) + 1\n")
        (self.src / "skip.mjs").write_text("throw Error('never run')\n")
        (self.root / "--cases").write_text('{"function":"charge","inputs":[[82347]]}\n')
        before = self.snapshot()
        args = ["src", "./--port", "--preview", "-f", "charge", "--target", "both",
                "--cases", "./--cases", "--language", "python", "--strict"]
        plan = self.invoke(*args)
        self.assertEqual((plan["status"], plan["file_count"], plan["emitted"], plan["exports"]),
                         ("preview", 2, 2, 1))
        self.assertEqual(plan["entries"], [{"file": "app.py", "line": 3, "function": "charge",
                                            "params": ["i32"], "result": "i32"}])
        for key in ("code", "edit", "report", "plans"):
            self.assertNotIn(key, plan)
        self.assertNotIn("82347", json.dumps(plan))
        self.assertFalse(plan["next"]["runs_code"])
        self.assertEqual(plan["next"]["argv"][:2], ["blood-anything", "translate"])
        generated = self.invoke(*args, output="--json")
        self.assertTrue(generated["preview"])
        self.assertEqual(self.snapshot(), before)
        next_step = self.invoke(*plan["next"]["argv"][2:-1])
        self.assertEqual(next_step["next"]["argv"],
                         ["blood-anything", "verify", "--target", "both", "--cases", "./--cases",
                          "./--port", "--agent"])
        actual = {p.name: p.read_text() for p in (self.root / "--port/port").iterdir()}
        self.assertEqual(actual, generated["code"])
        self.assertFalse((self.root / "executed").exists())

    def test_command_corpus_handoff_does_not_execute_or_echo_arguments(self):
        from test_python_args import DIRECT
        for filename, code, cases, protocol in (
            ("quote.py", DIRECT, [["-0", "private case"], ["+17", "λ"]], "argv"),
            ("lines.py", "def size(s): return len(s)\nprint(size(input()))\n", ["private case\n"], "stdio"),
            ("count.mjs", "const s = process.argv[2] ?? ''\nconsole.log(s.length)", [["private case"]], "argv"),
        ):
            with self.subTest(filename=filename):
                (self.src / filename).write_text(code)
                rows = self.root / "my cases.jsonl"
                rows.write_text("".join(json.dumps(v) + "\n" for v in cases))
                out = filename + "-draft"
                opts = [f"src/{filename}", out, "--app", "--target", "both", "--cases", rows.name]
                before = self.snapshot()
                preview = self.invoke(*opts, "--preview")
                self.assertEqual(before, self.snapshot())
                self.assertFalse(preview["next"]["runs_code"])
                self.assertEqual(preview["protocol"], protocol)
                draft = self.invoke(*preview["next"]["argv"][2:-1])
                self.assertEqual(draft["protocol"], protocol)
                self.assertEqual(draft["next"], {
                    "argv": ["blood-anything", "verify", "--target", "both", "--cases", rows.name, out, "--agent"],
                    "runs_code": True})
                self.assertNotIn("private case", json.dumps([preview, draft]))
                rows.write_text('{"wrong":"private case"}\n')
                refused = self.invoke(*opts, "--preview", code=2)
                self.assertNotIn("private case", json.dumps(refused))
                self.assertNotIn("next", refused)

    def test_private_function_is_previewed_before_proposing_a_different_interface(self):
        source = self.src / "tax.mjs"
        source.write_text("function fee(n) { return n * 3; }")
        before = self.snapshot()
        plan = self.invoke(source, "--preview")
        self.assertFalse(plan["next"]["runs_code"])
        self.assertIn("--preview", plan["next"]["argv"])
        chosen = self.invoke(*plan["next"]["argv"][2:-1])
        self.assertEqual(chosen["exports"], 1)
        self.assertEqual(chosen["entries"][0]["params"], ["i32"])
        self.assertNotIn("--preview", chosen["next"]["argv"])
        self.assertEqual(self.snapshot(), before)

    def test_honest_partial_and_bounded_entries(self):
        (self.src / "mixed.py").write_text("".join(f"def price{i}(n): return n + {i}\n" for i in range(9))
                                           + "def bad(n): return {'n': n}\n")
        before = self.snapshot()
        result = self.invoke("src", "--preview", "--strict", code=2)
        self.assertTrue(result["partial"])
        self.assertEqual((len(result["entries"]), result["more_entries"], result["exports"]), (5, 4, 9))
        self.assertEqual(result["issues"][0]["function"], "bad")
        self.assertNotIn("next", result)
        missing = self.invoke("src", "--preview", "-f", "price1", "-f", "prcie3", code=2)
        self.assertNotIn("next", missing)
        self.assertIn("price3", [row["name"] for row in missing["available"]])
        self.assertEqual(self.snapshot(), before)

    def test_occupied_destination_and_effectful_flags(self):
        (self.src / "pricing.py").write_text("def tax(n): return n - 1\n")
        (self.root / "blood-port").mkdir()
        (self.root / "blood-port/port.blood").write_text("do not touch")
        before = self.snapshot()
        result = self.invoke("src", "--preview")
        self.assertNotIn("next", result)
        self.assertIn("fresh", result["hint"])
        for flag in ("--check", "--verify"):
            denied = self.invoke("src", "fresh", "--preview", flag, code=2)
            self.assertIn("--preview", denied["reason"])
        human = self.invoke("src", "new", "--preview", output=None)
        self.assertIn("pricing.py:1", human)
        self.assertIn("blood-anything translate", human)
        self.assertNotIn("blood-anything verify", human)
        self.assertEqual(self.snapshot(), before)

    def test_rust_public_signature_is_separate_from_the_wire_format(self):
        code = "pub fn choose(n: i32) -> Option<i32> { if n == 0 { return None; } Some(n) }"
        kernel = self.src / "choice.rs"
        kernel.write_text(code)
        result = self.invoke(kernel, "--preview")
        self.assertEqual(result["entries"][0]["result"], "Option<i32>")
        self.assertFalse((self.root / "blood-port").exists())

    def test_cargo_workspace_and_app_hand_off_without_compilers(self):
        from test_cargo_oracle import WORKSPACE
        for name, source in WORKSPACE.items():
            file = self.src / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text(source)
        source = self.root / "cmd.py"
        source.write_text("def score(n): return n+1\nprint(score(int(input())))\n")
        before = self.snapshot()
        cargo = self.invoke("src/Cargo.toml", "--preview", "-f", "total", "--strict")
        self.assertEqual((cargo["emitted"], cargo["exports"]), (3, 1))
        self.assertEqual(cargo["entries"][0]["file"], "cart/src/lib.rs")
        app = self.invoke(source, "--app", "--preview", "--target", "both")
        self.assertTrue(app["preview"])
        self.assertIn("--app", app["next"]["argv"])
        self.assertEqual(len(app["entries"]), 1)
        self.assertNotIn("verify", app["next"]["argv"])
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
