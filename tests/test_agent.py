"""Drive the agent interface as a new client with no state outside the project."""
import json
from pathlib import Path
import shlex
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

    def test_counterexample_to_replay_does_not_run_code_or_overwrite_a_case(self):
        sentinel = self.cwd / "ran"
        (self.cwd / "rates.py").write_text(f"open({str(sentinel)!r}, 'w').close()\n"
                                           "def charge(n): return 9 if n < 1000003 else 23\n")
        self.invoke("translate", "rates.py", "draft", "--target", "both", "--agent")
        args = ("prove", "draft", "--min", "-2147483648", "--max", "2147483647", "--agent")
        dest = self.cwd / "--rare case.jsonl"
        proof = self.invoke(*args, "--case-out", "./--rare case.jsonl")
        self.assertEqual(proof["status"], "proved")
        self.assertEqual(proof["functions"][0]["region_count"], 2)
        self.assertFalse(dest.exists())
        path = self.cwd / "draft/port/port.blood"
        path.write_text(path.read_text().replace(" < ", " <= "))
        reply = self.invoke(*args, "--case-out", "./--rare case.jsonl", code=1)
        self.assertEqual(reply["case"], {"function": "charge", "inputs": [[1000003]]})
        self.assertEqual(json.loads(dest.read_text()), reply["case"])
        self.assertEqual(reply["next"], {
            "argv": ["blood-anything", "verify", "--target", "both", "--cases", "./--rare case.jsonl",
                     "draft", "--agent"], "runs_code": True})
        dest.write_text("keep\n")
        for arg in ("./--rare case.jsonl", "draft/port/other.blood"):
            refused = self.invoke(*args, "--case-out", arg, code=1)
            self.assertEqual(refused["status"], "counterexample")
            self.assertIn("case_error", refused)
            self.assertNotIn("next", refused)
            self.assertNotIn("case_path", refused)
        self.assertEqual(dest.read_text(), "keep\n")
        self.assertFalse((self.cwd / "draft/port/other.blood").exists())
        self.assertFalse(sentinel.exists())

    def test_stdin_is_static_and_returns_real_source(self):
        app = "raise RuntimeError('never run me')\n" + SOURCE
        result = self.invoke("translate", "-", "--language", "python", "--agent", data=app.encode())
        self.assertEqual(result["status"], "emitted")
        self.assertIn("v_n * 3i32", result["code"]["port.blood"])
        self.assertFalse(list(self.cwd.iterdir()))
        self.invoke("translate", "-", "--language", "python", "--agent", "--verify",
                    data=app.encode(), code=2)
        self.assertFalse(list(self.cwd.iterdir()))

    def test_misspelling_returns_exact_names_without_selecting_them(self):
        source = "def quote(n): return n * 3 + 7\n"
        reply = self.invoke("translate", "-", "--language", "python", "-f", "qoute", "--agent",
                            data=source.encode(), code=2)
        self.assertEqual(reply["available"], [{"name": "quote", "line": 1}])
        self.assertEqual((reply["emitted"], reply["exports"], reply["code"]), (0, 0, {}))
        self.assertFalse(list(self.cwd.iterdir()))
        folder = self.cwd / "source"
        folder.mkdir()
        (folder / "fees.py").write_text(source + "def helper(x): return x + 1\n")
        (folder / "extra.py").write_text("def helper(x): return x + 2\n")
        reply = self.invoke("translate", "source", "trial", "-f", "qoute", "--agent", code=2)
        self.assertEqual(reply["available"], [{"file": "fees.py", "name": "quote", "line": 1}])
        self.assertFalse((self.cwd / "trial/port").exists())
        resumed = self.invoke("status", "trial", "--agent")
        self.assertEqual(resumed["available"], reply["available"])
        self.assertIn("-f NAME", resumed["hint"])
        self.assertNotIn("next", resumed)
        fixed = self.invoke("translate", "source", "selected", "-f", "quote", "--agent")
        self.assertNotIn("available", fixed)
        self.assertEqual(fixed["exports"], 1)
        (folder / "fees.py").write_text(source.replace("quote", "qoute"))
        stale = self.invoke("status", "trial", "--agent")
        self.assertEqual(stale["status"], "stale")
        self.assertNotIn("available", stale)
        self.assertNotIn("hint", stale)

    def test_missing_selector_keeps_partial_draft_without_running_checks(self):
        sentinel = self.cwd / "ran"
        compiler = self.cwd / "compiler"
        compiler.write_text(f"#!/bin/sh\n: > {shlex.quote(str(sentinel))}\nexit 1\n")
        compiler.chmod(0o700)
        source = f"open({str(sentinel)!r}, 'w').close()\n" + SOURCE + "def quote(n): return n + 1\n"
        (self.cwd / "fee.py").write_text(source)
        selection = ("-f", "fee", "-f", "qoute")
        for flag in ("check", "verify"):
            reply = self.invoke("translate", "fee.py", flag, *selection, "--" + flag,
                                "--compiler", "./compiler", "--agent", code=2)
            self.assertEqual((reply["status"], reply["exports"], reply["partial"]), ("emitted", 1, True))
            self.assertTrue((self.cwd / reply["edit"][0]).is_file())
            self.assertFalse((self.cwd / flag / "blood-anything.json").exists())
            for result in (reply, self.invoke("status", flag, "--agent")):
                self.assertEqual(result["available"], [{"name": "quote", "line": 3}])
                self.assertIn("-f NAME", result["hint"])
                self.assertNotIn("next", result)
            self.assertFalse(sentinel.exists())

        # A long list of unsupported bodies must not hide the missing selector.
        skipped = "".join(f"def f{i}(x): return {{'value': x}}\n" for i in range(6))
        filters = [arg for i in range(6) for arg in ("-f", f"f{i}")]
        preview = self.invoke("translate", "-", "--language", "python", *selection, *filters,
                              "--agent", code=2, data=(source + skipped).encode())
        self.assertEqual(preview["issues"][0]["function"], "qoute")
        self.assertIn("-f NAME", preview["hint"])
        self.assertIn("port.blood", preview["code"])
        self.assertFalse(sentinel.exists())

    def test_blank_compiler_or_comparison_is_rejected_before_replay(self):
        for option, value in (("--against", ""), ("--against", "  "), ("--compiler", "")):
            result = self.invoke("verify", "--plan", "never-opened.json", option, value, "--agent", code=2)
            self.assertIn("nonempty compiler path", result["reason"])
            self.assertIn(option, result["reason"])
        self.assertFalse(list(self.cwd.iterdir()))

    def test_select_private_function_in_a_fresh_draft_without_execution(self):
        source = "raise RuntimeError('never run me')\ndef _fee(n): return n * 3 + 7\n"
        (self.cwd / "--cost.py").write_text(source)
        result = self.invoke("translate", "./--cost.py", "./--draft", "--strict",
                             "--target", "both", "--min", "0", "--agent")
        self.assertEqual((result["status"], result["exports"]), ("emitted", 0))
        self.assertEqual(result["selectable"], [dict(function="_fee", file="--cost.py", line=2)])
        self.assertEqual(result["more_selectable"], 0)
        self.assertIn("-f NAME", result["hint"])
        self.assertFalse(result["next"]["runs_code"])
        self.assertNotIn("--verify", result["next"]["argv"])
        self.assertIn("--strict", result["next"]["argv"])
        port = self.cwd / result["edit"][0]
        port.write_text(port.read_text() + "// keep my changes\n")
        status = self.invoke("status", "./--draft", "--agent")
        self.assertEqual(status["selectable"], result["selectable"])
        self.assertEqual(status["hint"], result["hint"])
        self.assertNotIn("next", status)
        text = subprocess.check_output([CLI, "status", "./--draft"], cwd=self.cwd, text=True, timeout=240)
        self.assertIn(status["hint"], text)
        self.assertNotIn("blood-anything verify", text)
        selected = self.invoke(*result["next"]["argv"][1:])
        self.assertEqual(selected["exports"], 1)
        self.assertEqual(selected["next"], dict(runs_code=True, argv=[
            "blood-anything", "verify", "--target", "both", "--min", "0", "./--draft-selected", "--agent"]))
        self.assertTrue(port.read_text().endswith("// keep my changes\n"))
        self.assertNotIn("selectable", selected)

    def test_private_choices_are_bounded_and_never_guess_a_destination(self):
        source = "".join(f"static int fee{i}(int n) {{ return n + {i}; }}\n" for i in range(7))
        (self.cwd / "fees.c").write_text(source)
        result = self.invoke("translate", "fees.c", "draft", "--agent")
        self.assertEqual(result["more_selectable"], 2)
        self.assertEqual(result["selectable"], [
            dict(function=f"fee{i}", file="fees.c", line=i + 1) for i in range(5)])
        self.assertNotIn("next", result)
        single = source.splitlines()[0]
        preview = self.invoke("translate", "-", "--language", "c", "--agent", data=single.encode())
        self.assertEqual(preview["selectable"][0]["function"], "fee0")
        self.assertNotIn("next", preview)
        (self.cwd / "one.c").write_text(single)
        (self.cwd / "one-selected").symlink_to("missing")
        occupied = self.invoke("translate", "one.c", "one", "--agent")
        self.assertNotIn("next", occupied)
        self.assertTrue((self.cwd / "one-selected").is_symlink())

    def test_directory_selector_explains_every_match_without_picking_a_file(self):
        src = self.cwd / "--src"
        (src / "tax rates").mkdir(parents=True)
        for i in range(7):
            (src / "tax rates" / f"cost{i}.py").write_text(f"def _fee(n): return n + {i}\n")
        unselected = self.invoke("translate", "./--src", "--preview", "--agent")
        self.assertIn("every match", unselected["hint"])
        self.assertNotIn("next", unselected)

        preview = self.invoke("translate", "./--src", "draft", "-f", "_fee", "--preview", "--agent")
        self.assertEqual(preview["exports"], 7)
        self.assertFalse(preview["next"]["runs_code"])
        self.assertFalse((self.cwd / "draft").exists())
        draft = self.invoke(*preview["next"]["argv"][1:])
        self.assertNotIn("next", draft)
        resumed = self.invoke("status", "draft", "--agent")
        self.assertNotIn("next", resumed)
        for reply in (preview, draft, resumed):
            self.assertIn("source file", reply["hint"])
            self.assertEqual(reply["matches"], [
                dict(function="_fee", file=f"tax rates/cost{i}.py", line=1) for i in range(5)])
            self.assertEqual(reply["more_matches"], 2)

        (self.cwd / "rows").write_text('{"function":"_fee","inputs":[[2]]}\n')
        blocked = self.invoke("translate", "./--src", "-f", "_fee", "--preview",
                              "--cases", "rows", "--agent", code=2)
        self.assertIn("source file", blocked["reason"])
        blocked = self.invoke("verify", "draft", "--cases", "rows", "--compiler", "./missing", "--agent", code=2)
        self.assertIn("source file", blocked["reason"])
        single = self.invoke("translate", "./--src/tax rates/cost1.py", "one", "-f", "_fee",
                             "--preview", "--cases", "rows", "--agent")
        self.assertNotIn("matches", single)
        self.assertEqual(single["exports"], 1)
        selected = self.invoke(*single["next"]["argv"][1:])
        self.assertTrue(selected["next"]["runs_code"])
        self.assertIn("rows", selected["next"]["argv"])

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

    def test_cases_keep_the_selected_file_across_a_directory_link_and_parent(self):
        (self.cwd / "shop").mkdir()
        (self.cwd / "shop" / "rate.py").write_text(SOURCE)
        selected = self.cwd / "review set"
        (selected / "src").mkdir(parents=True)
        (self.cwd / "active").symlink_to("review set/src", target_is_directory=True)
        (selected / "rates.jsonl").write_text('{"function":"fee","inputs":[[98765]]}\n')
        (self.cwd / "rates.jsonl").write_text('{"function":"fee","inputs":[[0]]}\n')
        preview = self.invoke("translate", "shop", "draft", "--preview", "--agent",
                              "--cases", "active/../rates.jsonl")
        draft = self.invoke(*preview["next"]["argv"][1:])
        resumed = self.invoke("status", "draft", "--agent")
        for reply in (preview, draft, resumed):
            args = reply["next"]["argv"]
            self.assertEqual(args[args.index("--cases") + 1], "review set/rates.jsonl")
            self.assertNotIn("98765", json.dumps(reply))
        path = self.cwd / draft["report"]
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["sampling"]["cases"], "../review set/rates.jsonl")
        saved["pending"]["cases"] = "../active/../rates.jsonl"
        path.write_text(json.dumps(saved))
        stale = self.invoke("status", "draft", "--agent")
        self.assertEqual(stale["status"], "stale")
        self.assertNotIn("next", stale)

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
