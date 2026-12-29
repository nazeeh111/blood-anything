"""Preserve explicit draft verification choices across an agent handoff."""
import json
import sys
import unittest
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.cli import main
from blood_anything.core import Problem, load, save
from blood_anything.session import Session


class PendingChecks(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(TemporaryDirectory(prefix="ba-pending-"))
        self.enterContext(chdir(work))
        Path("fee.py").write_text("def fee(n): return n * 3 + 7\n")

    def invoke(self, *argv, code=0):
        with redirect_stdout(StringIO()) as output:
            result = main(argv)
        self.assertEqual(result, code, output.getvalue())
        return json.loads(output.getvalue())

    def prepare(self, *argv):
        # Exercise actual CLI parsing and plan preparation, stopping before execution.
        with patch.object(Session, "verify", side_effect=Problem("stop before build")) as verify:
            result = self.invoke(*argv, code=2)
        verify.assert_called_once()
        self.assertEqual(result["reason"], "stop before build")
        return self.invoke(*result["next"]["argv"][1:])

    def test_reviewed_cases_rebase_and_drop_after_planning(self):
        row = {"function": "fee", "inputs": [[123456789]]}
        Path("src").mkdir()
        with chdir("src"):
            Path("--agent").write_text(json.dumps(row) + "\n")
            first = self.invoke("translate", "../fee.py", "../draft one", "--target", "both",
                                "--cases", "./--agent", "--compiler", "./private-tool", "--agent")
            self.assertEqual(first["next"]["argv"], [
                "blood-anything", "verify", "--target", "both", "--cases", "./--agent", "../draft one", "--agent"])
        report = Path("draft one/translation.json")
        saved = load(report)
        self.assertEqual(saved["pending"], {"target": "both", "cases": "../src/--agent"})
        resume = self.invoke("status", "draft one", "--agent")
        self.assertEqual(resume["next"]["argv"], [
            "blood-anything", "verify", "--target", "both", "--cases", "src/--agent", "draft one", "--agent"])
        for doc in (first, saved, resume):
            self.assertNotIn("123456789", json.dumps(doc))
            self.assertNotIn("private-tool", json.dumps(doc))
        replay = self.prepare(*resume["next"]["argv"][1:])
        plan = load(Path(replay["plan"]))
        self.assertEqual(plan["cases"], [row])
        self.assertEqual(set(plan["port"]["adapters"]), {"native", "wasm"})
        self.assertNotIn("pending", load(report))
        self.assertNotIn("pending", replay)
        self.assertEqual(replay["next"]["argv"], ["blood-anything", "verify", "draft one", "--agent"])
        # A leftover suggestion must never override an existing plan.
        save(report, {**load(report), "pending": saved["pending"]})
        self.assertEqual(self.invoke("status", "draft one", "--agent"), replay)

    def test_go_proposes_the_profiled_workload_before_new_samples(self):
        Path("fee.py").write_text("def fee(n): return n+1\nprint(fee(int(input())))\n")
        Path("trial").write_text("12345\n")
        cmd = ("go", "--stdin", "trial", "--agent", "--", "python3", "fee.py")
        first = self.invoke(*cmd)
        self.assertTrue(first["draft"]["workload"])
        self.assertFalse(first["next"]["runs_code"])
        check = ["blood-anything", "verify", "--plan", first["plan"], "--agent"]
        for entry in (first["next"]["argv"][1:], ["status", "--agent"]):
            resumed = self.invoke(*entry)
            self.assertEqual(resumed["next"], {"argv": check, "runs_code": True})
        self.assertEqual(load(Path(first["plan"]))["cases"], [{"base64": "MTIzNDUK"}])
        self.assertNotIn("12345", json.dumps(first))
        # Repeating go must inspect edits rather than repeat the cached "emitted" state.
        from blood_anything.command import draft_hot_module
        with Path(first["draft"]["directory"], "port/port.blood").open("a") as body:
            body.write("// edit\n")
        profile = {"inventory": {"files": {}}, "notes": []}
        draft_hot_module(profile, Path.cwd(), Path.cwd() / ".blood-anything", ["python3", "fee.py"])
        self.assertEqual(profile["draft"]["status"], "edited")

    def test_infeasible_fresh_input_does_not_lock_a_plan_or_replace_evidence(self):
        self.invoke("translate", "fee.py", "draft", "--agent")
        original = Path("draft/translation.json").read_bytes()
        with patch.object(Session, "verify") as verify:
            error = self.invoke("verify", "draft", "--fresh", "8", "--seed", "731", "--agent", code=2)
            self.assertIn("too few unseen", error["reason"])
            verify.assert_not_called()
        self.assertEqual(Path("draft/translation.json").read_bytes(), original)
        self.assertFalse(Path("draft/caller").exists())
        self.assertFalse(Path("draft/blood-anything.json").exists())
        self.prepare("verify", "draft", "--count", "8", "--min", "0", "--max", "100",
                     "--fresh", "8", "--seed", "731", "--agent")
        metadata = Path("draft/translation.json")
        previous = metadata.read_bytes()
        for count in ("-1", "94"):
            with patch.object(Session, "verify") as verify:
                self.invoke("verify", "draft", "--fresh", count, "--agent", code=2)
                verify.assert_not_called()
            self.assertEqual(metadata.read_bytes(), previous)

    def test_partial_recording_cannot_skip_original_source_checks(self):
        for name, source, flags, changed in [
            ("a.py", "def f(n): return n > 0\nprint(f(int(input())))\n", ["--app"], "a.py"),
            ("b.mjs", "const n = Number(process.argv[2] ?? 0)\nconsole.log(n*2)\n", ["--app"], "package.json"),
            ("lib/a.py", "def a(n): return n\n", [], "lib/b.py"),
        ]:
            with self.subTest(source=name):
                path = Path(name)
                path.parent.mkdir(exist_ok=True)
                path.write_text(source)
                if changed != name:
                    Path(changed).write_text("{}\n" if changed.endswith("json") else
                                             "def skipped(s): return s.upper()\n")
                out = name.replace("/", "-") + "-draft"
                self.invoke("translate", name if flags else "lib", out, *flags, "--agent")
                self.prepare("verify", out, "--count", "2", "--agent")
                saved = Path(out, "translation.json").read_bytes()
                with Path(changed).open("a") as f:
                    f.write("\n")
                with patch.object(Session, "verify") as verify:
                    self.invoke("verify", out, "--agent", code=2)
                    verify.assert_not_called()
                self.assertEqual(self.invoke("status", out, "--agent")["status"], "stale")
                self.assertEqual(Path(out, "translation.json").read_bytes(), saved)

    def test_sample_choices_survive_edits_and_reach_plan(self):
        flags = ["--target", "wasm", "--count", "3", "--min", "100", "--max", "200", "--seed", "731"]
        first = self.invoke("translate", "fee.py", "./--draft", *flags, "--agent")
        self.assertEqual(first["next"]["argv"], ["blood-anything", "verify", *flags, "./--draft", "--agent"])
        with Path(first["edit"][0]).open("a") as port:
            port.write("// local changes\n")
        resume = self.invoke("status", "./--draft", "--agent")
        self.assertEqual(resume["status"], "edited")
        self.assertEqual(resume["next"], first["next"])
        replay = self.prepare(*resume["next"]["argv"][1:])
        plan = load(Path(replay["plan"]))
        self.assertEqual(set(plan["port"]["adapters"]), {"wasm"})
        self.assertEqual(plan["seed"], 731)
        values = plan["cases"][0]["inputs"]
        self.assertEqual(len(values), 3)
        self.assertTrue(all(100 <= n <= 200 for n, in values))

    def test_app_suggestion_is_optional(self):
        with Path("fee.py").open("a") as app:
            app.write("print(fee(int(input())))\n")
        flags = ["--target", "both", "--count", "1", "--min", "7", "--max", "7", "--seed", "99"]
        first = self.invoke("translate", "fee.py", "--app", *flags, "--agent")
        self.assertEqual(first["next"]["argv"], ["blood-anything", "verify", *flags, "blood-port", "--agent"])
        self.assertEqual(self.invoke("status", "--agent")["next"], first["next"])
        replay = self.prepare("verify", "blood-port", "--agent")
        plan = load(Path(replay["plan"]))
        self.assertEqual(plan["port"]["targets"], ["native"])
        self.assertEqual(len(plan["cases"]), 32)

    def test_invalid_suggestions_cannot_add_flags_or_silently_use_defaults(self):
        result = self.invoke("translate", "fee.py", "--agent")
        report = Path(result["report"])
        draft = load(report)
        self.assertNotIn("pending", draft)
        Path("alias").symlink_to("fee.py")
        for pending in (["--compiler", "private-tool"], {"compiler": "private-tool"},
                        {"target": "--compiler"}, {"count": True}, {"count": 10001},
                        {"min": 17}, {"max": 2**53}, {"seed": "--plan"},
                        {"cases": "../fee.py", "seed": 1}, {"cases": "/private-tool"},
                        {"cases": "../missing"}, {"cases": "../.env"}, {"cases": "../alias"}):
            with self.subTest(pending=pending):
                save(report, {**draft, "pending": pending})
                status = self.invoke("status", "--agent")
                self.assertEqual(status["status"], "stale")
                self.assertNotIn("pending", status)
                self.assertNotIn("next", status)
                self.assertNotIn("private-tool", json.dumps(status))


if __name__ == "__main__":
    unittest.main()
