"""Drive the agent interface as a new client with no state outside the project."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

CLI = Path(__file__).resolve().parents[1] / "bin/blood-anything"
SOURCE = 'def fee(n): return n * 3 + 7\n'


class Client(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory(prefix="ba-client-")
        self.addCleanup(work.cleanup)
        self.cwd = Path(work.name)

    def invoke(self, *args, data=b"", code=0):
        result = subprocess.run([CLI, *args], cwd=self.cwd, input=data, capture_output=True, timeout=240)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout[:500])
        self.assertEqual(result.stderr, b"")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        doc = json.loads(result.stdout)
        self.assertEqual((doc["version"], doc["exit"]), (1, code))
        return doc

    def test_stdin_is_static_and_returns_real_source(self):
        app = "raise RuntimeError('never run me')\n" + SOURCE
        result = self.invoke("translate", "-", "--language", "python", "--agent", data=app.encode())
        self.assertEqual(result["status"], "emitted")
        self.assertIn("v_n * 3i32", result["code"]["port.blood"])
        self.assertFalse(list(self.cwd.iterdir()))
        self.invoke("translate", "-", "--language", "python", "--agent", "--verify",
                    data=app.encode(), code=2)
        self.assertFalse(list(self.cwd.iterdir()))

    def test_blank_compiler_or_comparison_is_rejected_before_replay(self):
        for option, value in (("--against", ""), ("--against", "  "), ("--compiler", "")):
            result = self.invoke("verify", "--plan", "never-opened.json", option, value, "--agent", code=2)
            self.assertIn("nonempty compiler path", result["reason"])
            self.assertIn(option, result["reason"])
        self.assertFalse(list(self.cwd.iterdir()))

    def test_helpful_errors_and_untouched_files(self):
        self.assertEqual(self.invoke("--agent", "status")["status"], "empty")
        self.assertFalse(list(self.cwd.iterdir()))
        problem = self.invoke("translate", "-", "--agent", "--language", "unknown", code=2)
        self.assertIn("usage", problem)
        self.assertEqual(problem["status"], "blocked")
        result = self.invoke("verify", "--agent", "not a port", code=2)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(list(self.cwd.iterdir()))

    def test_reviewed_examples_survive_the_handoff_without_leaking_their_values(self):
        js = 'export function size(s, enabled) { return enabled ? s.length : 0; }\n'
        (self.cwd / "main.mjs").write_text(js)
        inputs = self.cwd / "--inputs"
        inputs.write_text('{"function":"size","inputs":[["private-text",true]]}\n')
        result = self.invoke("translate", "main.mjs", "./--draft", "--cases", "./--inputs",
                             "--target", "both", "--agent")
        self.assertEqual(result["next"], dict(runs_code=True, argv=[
            "blood-anything", "verify", "--target", "both", "--cases", "./--inputs", "./--draft", "--agent"]))
        self.assertNotIn("private-text", json.dumps(result))
        self.assertNotIn("private-text", (self.cwd / result["report"]).read_text())
        source = self.invoke("translate", "-", "--language", "javascript", "--cases", "./--inputs",
                             "--agent", data=js.encode())
        self.assertEqual(source["code"]["port.blood"], (self.cwd / result["edit"][0]).read_text().replace(
            "main.mjs:1", "snippet.mjs:1"))
        self.assertNotIn("private-text", json.dumps(source))

    def test_compact_partial_translation_and_resume_with_spaces(self):
        name = "port with spaces"
        code = SOURCE + "".join(f"def skip{i}(v): return v.upper()\n" for i in range(300))
        (self.cwd / "cost.py").write_text(code)
        result = self.invoke("translate", "cost.py", name, "--agent", "--strict", code=2)
        self.assertTrue(result["partial"])
        self.assertEqual((result["emitted"], result["blocked"], result["more_issues"]), (1, 300, 295))
        self.assertLess(len(json.dumps(result)), 2200)
        self.assertIn("reason", result["issues"][0])
        self.assertEqual(result["next"], {"argv": ["blood-anything", "verify", name, "--agent"],
                                          "runs_code": True})
        self.assertTrue((self.cwd / result["report"]).is_file())
        port = self.cwd / result["edit"][0]
        self.assertIn("port_fee", port.read_text())
        port.write_text(port.read_text() + "// local changes\n")
        status = self.invoke("status", name, "--agent")
        self.assertEqual(status["status"], "edited")
        self.assertEqual(status["next"], result["next"])
        blocked = self.invoke("translate", "cost.py", name, "--agent", code=2)
        self.assertFalse(blocked["next"]["runs_code"])
        self.assertEqual(self.invoke(*blocked["next"]["argv"][1:])["status"], "edited")
        self.assertTrue(port.read_text().endswith("// local changes\n"))

    def test_go_profile_handoff_no_duplicate_execution(self):
        (self.cwd / "app.py").write_text(SOURCE + '''
if __name__ == "__main__":
    with open("runs", "a") as f:
        f.write("x")
    print(sum(fee(x) for x in range(5000)))
''')
        data = self.invoke("go", "--agent", "--", "python3", "app.py", "--agent")
        self.assertNotIn("inventory", data)
        self.assertNotIn("nodes", data)
        self.assertEqual(data["status"], "profiled")
        self.assertFalse(data["next"]["runs_code"])
        self.assertTrue((self.cwd / data["task"]).is_file())
        result = self.invoke(*data["next"]["argv"][1:])
        self.assertEqual(result["status"], "emitted")
        self.assertTrue(result["next"]["runs_code"])
        self.assertEqual((self.cwd / "runs").read_text(), "x")

    def test_mismatch_saves_the_case_but_omits_private_payloads(self):
        private = "agent-private-483"
        (self.cwd / "rows").write_text(json.dumps([private]) + "\n")
        data = self.invoke("compare", "--agent", "--budget", "0", "--cases", "rows",
                           "--", "/bin/cat", ":::", "/bin/echo", "[]", code=1)
        self.assertEqual(data["status"], "mismatch")
        self.assertTrue((self.cwd / data["regression"]).is_file())
        self.assertNotIn(private, json.dumps(data))

    def test_literal_option_like_directory_cannot_dispatch_default_plan(self):
        (self.cwd / "cost.py").write_text(SOURCE)
        default = {"version": 1, "original": ["python3", "-c", "open('wrong', 'w').close()"],
                   "cases": [""], "port": {"kind": "command", "command": ["/bin/cat"]}}
        (self.cwd / "blood-anything.json").write_text(json.dumps(default))
        first = self.invoke("translate", "cost.py", "./--agent", "--agent")
        second = self.invoke("status", "./--agent", "--agent")
        for reply in [first, second]:
            self.assertEqual(reply["next"]["argv"], ["blood-anything", "verify", "./--agent", "--agent"])
        result = self.invoke(*first["next"]["argv"][1:], "--compiler", "./missing", code=2)
        self.assertIn("missing", result["reason"])
        self.assertFalse((self.cwd / "wrong").exists())
        self.assertFalse((self.cwd / ".blood-anything").exists())

    def test_nested_explicit_and_generated_plan_regression_paths(self):
        for relative in ("draft/blood-anything.json", "project/.blood-anything/plan.json"):
            path = self.cwd / relative
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"version": 1, "original": ["/bin/cat"], "cases": ["cost"],
                                        "port": {"kind": "command", "command": ["/bin/echo", "wrong"]}}))
            failure = self.invoke("verify", "--plan", relative, "--agent", "--budget", "0", code=1)
            state = self.invoke("status", "--plan", relative, "--agent")
            self.assertEqual(state["status"], "mismatch")
            self.assertEqual(failure["regression"], state["regression"])
            self.assertTrue((self.cwd / failure["regression"]).is_file())

    def test_one_command_request_is_not_three_observed_calls(self):
        (self.cwd / "rows").write_text('{"function":"f","inputs":[1,2,3]}\n')
        result = self.invoke("compare", "--agent", "--cases", "rows",
                             "--", "/bin/cat", ":::", "/bin/cat")
        self.assertEqual(result["verified_samples"], 1)

    def test_local_setup_in_one_request(self):
        before = self.invoke("skill", "all", "--check", "--agent", code=2)
        self.assertFalse(before["current"])
        self.assertFalse(list(self.cwd.iterdir()))
        saved = self.invoke("skill", "all", "--agent")
        self.assertTrue(saved["current"])
        self.assertEqual(len(saved["skills"]), 3)
        self.assertEqual(saved, self.invoke("skill", "all", "--check", "--agent"))


if __name__ == "__main__":
    unittest.main()
