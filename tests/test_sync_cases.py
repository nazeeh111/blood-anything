"""Only the failing request should cross a draft boundary."""
import json
from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, load, save
from blood_anything.session import Session
from blood_anything.status import inspect_status
from blood_anything.sync import describe_sync, sync
from blood_anything.sync_cases import bind_replays, replay_cases
from blood_anything.translate import translate, verify_draft


class SyncCases(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.src = self.root / "src"
        self.src.mkdir()
        self.f = self.src / "fee.py"
        self.f.write_text("def fee(n): return n + 1\n")
        self.old = self.root / "old"
        self.new = self.root / "new"
        self.next = self.root / "next"
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected execution")))

    def prepare(self, draft, **kwargs):
        with (patch.object(Session, "verify", side_effect=Problem("stop before build")),
              self.assertRaisesRegex(Problem, "stop before build")):
            verify_draft(draft, **kwargs)
        return load(draft / "translation.json")

    def fixture(self, request, *, draft=None, source=None):
        folder = draft or self.old
        report = load(folder / "translation.json")
        rec = next(r for r in report["files"] if source is None or r["path"] == source)
        session = Session.from_path(folder / rec["plan"], read_only=True)
        return folder / session._save_regression(request, {"stdout": "SECRET-OLD-ANSWER", "exit": 0})

    def library(self):
        translate(self.f, self.old)
        self.prepare(self.old)
        return self.fixture({"function": "fee", "inputs": [[1234]]})

    def test_repeated_sync_carries_only_inputs_then_records_new_truth(self):
        original = self.library()
        before = original.read_bytes()
        self.f.write_text("def fee(n): return n + 5\n")
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["replay_inputs"], 1)
        self.assertIn("Regression inputs", describe_sync(result))
        self.assertNotIn("1234", json.dumps(result))
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertEqual(original.read_bytes(), before)
        for path in self.new.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"SECRET-OLD-ANSWER", path.read_bytes())
        self.f.write_text("def fee(n): return n + 7\n")
        self.assertEqual(sync(self.new, destination=self.next)["status"], "written")
        self.assertEqual(sync(self.next)["replay_inputs"], 1)
        self.prepare(self.next, count=2)
        plan = load(self.next / "blood-anything.json")
        self.assertEqual(plan["cases"][-1], {"function": "fee", "inputs": [[1234]]})
        self.assertEqual(len(plan["cases"]), 2)
        self.assertFalse((self.next / "caller/regressions").exists())
        self.fixture({"function": "fee", "inputs": [[1234], [5678]]}, draft=self.next)
        final = self.root / "final"
        self.assertEqual(sync(self.next, destination=final)["replay_inputs"], 2)
        self.prepare(final, count=2)
        inputs = [row for batch in load(final / "blood-anything.json")["cases"] for row in batch["inputs"]]
        self.assertEqual(inputs.count([1234]), 1)
        self.assertEqual(inputs.count([5678]), 1)

    def test_custom_batch_preserves_signature_and_discrepancies(self):
        source = self.root / "examples.jsonl"
        source.write_text('{"function":"fee","inputs":[[1]]}\n')
        translate(self.f, self.old, inputs=source)
        self.prepare(self.old, inputs=source)
        self.fixture({"function": "fee", "inputs": [[5678]]})
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.prepare(self.new, inputs=source)
        calls = load(self.new / "blood-anything.json")["cases"]
        self.assertEqual(calls[-1], {"function": "fee", "inputs": [[5678]]})

    def test_typed_rows_deduplicate_per_function_without_altering_requested_cases(self):
        self.f.write_text("def fee(n): return n + 1\ndef tax(n): return n - 5\n")
        translate(self.f, self.old)
        self.prepare(self.old)
        self.fixture({"function": "fee", "inputs": [[10], [12], [12]]})
        self.fixture({"function": "tax", "inputs": [[10]]})
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["replay_inputs"], 3)
        self.assertEqual(sync(self.old)["replay_inputs"], 3)
        rec = load(self.new / "translation.json")["files"][0]
        requests = [{"function": "fee", "inputs": [[10], [10]]}]
        signatures = {n: {"params": ["i32"]} for n in ("fee", "tax")}
        merged = replay_cases(self.new, rec, requests, protocol="json", functions=signatures)
        self.assertEqual(merged[0], requests[0])
        self.assertEqual({r["function"]: r["inputs"] for r in merged[1:]}, {"fee": [[12]], "tax": [[10]]})
        self.assertEqual(len(requests), 1)
        signatures["fee"]["params"] = ["u32"]
        with self.assertRaisesRegex(Problem, "signature changed"):
            replay_cases(self.new, rec, requests, protocol="json", functions=signatures)

    def test_same_export_name_in_different_files_stays_isolated(self):
        other = self.src / "tax.py"
        other.write_text("def fee(n): return n + 10\n")
        translate(self.src, self.old)
        self.prepare(self.old)
        self.fixture({"function": "fee", "inputs": [[2345]]}, source="tax.py")
        self.fixture({"function": "fee", "inputs": [[3456]]}, source="fee.py")
        self.f.write_text("def fee(n, extra): return n + extra\n")
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["replay_inputs"], 1)
        self.assertIn("fee.py:fee", str(result["warnings"]))
        report = self.prepare(self.new, count=2)
        for rec in report["files"]:
            calls = load(self.new / rec["plan"])["cases"]
            self.assertEqual(len(calls), 2 if rec["path"] == "tax.py" else 1)
            if rec["path"] == "tax.py":
                self.assertEqual(calls[-1]["inputs"], [[2345]])

    def test_old_scope_symlinks_bad_hash_and_malformed_inputs_are_blocked(self):
        path = self.library()
        saved = path.read_bytes()
        path.write_bytes(saved.replace(b"1234", b"3456"))
        self.assertEqual(sync(self.old, destination=self.new)["status"], "blocked")
        path.write_bytes(saved)
        private = self.root / "private"
        path.rename(private)
        path.symlink_to(private)
        self.assertEqual(sync(self.old, destination=self.new)["status"], "blocked")
        path.unlink()
        path.hardlink_to(private)
        self.assertEqual(sync(self.old, destination=self.new)["status"], "blocked")
        path.unlink()
        self.fixture({"function": "fee", "inputs": [["oops"]]})
        self.assertEqual(sync(self.old, destination=self.new)["status"], "blocked")
        self.assertFalse(self.new.exists())

    def test_deleted_or_changed_corpus_blocks_status_sync_and_preparation(self):
        self.library()
        self.assertEqual(sync(self.old, destination=self.new)["status"], "written")
        corpus, = (self.new / "synced-inputs").iterdir()
        report = load(self.new / "translation.json")
        before = json.dumps(report)
        bind_replays(self.new, report, report["files"])
        self.assertEqual(json.dumps(report), before)
        corpus.write_bytes(corpus.read_bytes().replace(b"1234", b"9999"))
        for action in ("change", "delete"):
            if action == "delete":
                corpus.unlink()
            with self.subTest(action):
                self.assertEqual(sync(self.new)["status"], "blocked")
                self.assertEqual(sync(self.new, destination=self.next)["status"], "blocked")
                self.assertEqual(inspect_status(self.root, self.new)["status"], "stale")
                with self.assertRaises(Problem):
                    bind_replays(self.new, report, report["files"])
                with self.assertRaises(Problem):
                    verify_draft(self.new)
                self.assertFalse((self.new / "caller").exists())
                self.assertFalse(self.next.exists())

    def test_deleted_replay_metadata_cannot_hide_the_last_regression(self):
        self.library()
        self.assertEqual(sync(self.old, destination=self.new)["status"], "written")
        manifest = self.new / "translation.json"
        report = load(manifest)
        del report["files"][0]["replay"]
        save(manifest, report)
        for remove_inputs in (False, True):
            if remove_inputs:
                (self.new / "synced-inputs").rename(self.root / "missing")
            with self.subTest(remove_inputs=remove_inputs):
                self.assertEqual(inspect_status(self.root, self.new)["status"], "stale")
                self.assertEqual(sync(self.new)["status"], "blocked")
                with self.assertRaisesRegex(Problem, "baseline changed"):
                    verify_draft(self.new)
                self.assertFalse((self.new / "caller").exists())

    def test_forged_plan_cannot_redirect_regressions(self):
        self.library()
        file = self.old / "blood-anything.json"
        plan = load(file)
        plan["regressions"] = "../elsewhere"
        save(file, plan)
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(self.new.exists())

    def test_stdin_and_argv_are_literal_and_not_replayed_during_sync(self):
        for name, source, request in (
                ("app.py", "def fee(n): return n + 1\nprint(fee(int(input())))\n", "1234\n"),
                ("probe.mjs", 'const id = process.argv[2] ?? "";\nconsole.log(id.length);\n', ["a b", "--literal"])):
            with self.subTest(name):
                script = self.src / name
                script.write_text(source)
                old, new = self.root / ("old-" + name), self.root / ("new-" + name)
                translate(script, old, app=True)
                self.prepare(old)
                self.fixture(request, draft=old)
                result = sync(old, destination=new)
                self.assertEqual(result["status"], "written", result)
                self.prepare(new, count=1)
                self.assertIn(request, load(new / "blood-anything.json")["cases"])

    def test_two_file_command_preserves_driver_regressions_across_helper_edits(self):
        driver = self.src / "bill.py"
        driver.write_text("import sys\nfrom fee import fee as total\nprint(total(int(sys.argv[1])))\n")
        first = translate(driver, self.old, app=True, target="both")
        self.assertEqual(first["python_module"], "fee")
        self.assertEqual(first["files"][0]["functions"], [])
        self.assertEqual(first["files"][1]["output"], "port.blood")
        self.prepare(self.old, target="both")
        request = ["9999"]
        original = self.fixture(request, source="bill.py")
        for i, (old, new) in enumerate(((self.old, self.new), (self.new, self.next)), 2):
            self.f.write_text(f"def fee(n): return n + {i}\n")
            result = sync(old, destination=new)
            self.assertEqual(result["status"], "written", result)
            self.assertEqual(result["replay_inputs"], 1)
            self.assertIn("fee.py:fee", result["affected_exports"])
            self.assertEqual(result["changed"], ["fee.py"])
            corpus, = (new / "synced-inputs").glob("*.json")
            self.assertNotIn("SECRET", corpus.read_text())
            self.assertEqual(load(corpus)["path"], "bill.py")
        self.prepare(self.next, count=1, target="both")
        plan = load(self.next / "blood-anything.json")
        self.assertEqual(plan["original"], ["python3", "../src/bill.py"])
        self.assertEqual(plan["port"]["python_module"], "fee")
        self.assertIn(request, plan["cases"])
        self.assertTrue(original.is_file())

    def test_thin_command_rejects_ambiguous_imports_and_conflicting_edits(self):
        driver = self.src / "bill.py"
        driver.write_text("from fee import fee as total\nprint(total(int(input())))\n")
        translate(driver, self.old, app=True)
        self.prepare(self.old)
        plan = Session(self.old)
        identity = plan.inputs()
        self.assertEqual(list(identity["original"]["imports"]), ["fee.py"])
        package = self.src / "fee"
        package.mkdir()
        (package / "__init__.py").write_text("def fee(n): return 999\n")
        with self.assertRaises(Problem):
            plan.inputs()
        self.assertEqual(inspect_status(self.root, self.old)["status"], "stale")
        self.assertEqual(sync(self.old, destination=self.new)["status"], "blocked")
        self.assertFalse(self.new.exists())
        package.rename(self.src / "elsewhere")
        self.assertEqual(plan.inputs(), identity)
        port = self.old / "port/port.blood"
        manual = port.read_text().replace("1i32", "8i32")
        port.write_text(manual)
        self.f.write_text("def fee(n): return n + 3\n")
        self.assertNotEqual(plan.inputs(), identity)
        update = sync(self.old, destination=self.new)
        self.assertEqual(update["status"], "conflict", update)
        self.assertEqual(port.read_text(), manual)
        self.assertFalse(self.new.exists())

    def test_python_argv_preserves_required_slots_across_successive_edits(self):
        code = "import sys\ndef fee(text, n): return len(text) + n\nprint(fee(sys.argv[1], int(sys.argv[2])))\n"
        self.f.write_text(code)
        translate(self.f, self.old, app=True)
        self.prepare(self.old)
        request = ["two words\n🙂", "-0", "--literal"]
        original = self.fixture(request)
        self.f.write_text(code.replace("+ n", "+ n + 2"))
        first = sync(self.old, destination=self.new)
        self.assertEqual((first["status"], first["replay_inputs"]), ("written", 1), first)
        self.assertEqual(sync(self.new)["replay_inputs"], 1)
        self.f.write_text(code.replace("+ n", "+ n + 3"))
        second = sync(self.new, destination=self.next)
        self.assertEqual((second["status"], second["replay_inputs"]), ("written", 1), second)
        corpus, = (self.next / "synced-inputs").iterdir()
        self.assertEqual(load(corpus), {"path": "fee.py", "protocol": "argv",
                                        "signatures": ["str", "i32"], "inputs": [request]})
        self.assertIn("SECRET-OLD-ANSWER", original.read_text())
        self.prepare(self.next, count=1)
        plan = load(self.next / "blood-anything.json")
        self.assertEqual(plan["protocol"], "argv")
        self.assertEqual(plan["port"]["python_args"], ["str", "i32"])
        self.assertEqual(plan["cases"][-1], request)

    def test_python_argv_regression_cannot_default_a_missing_or_empty_number(self):
        self.f.write_text("import sys\ndef fee(n): return n + 1\nprint(fee(int(sys.argv[1])))\n")
        translate(self.f, self.old, app=True)
        self.prepare(self.old)
        for request in ([], [""], ["5.5"]):
            with self.subTest(request=request):
                path = self.fixture(request)
                result = sync(self.old, destination=self.new)
                self.assertEqual(result["status"], "blocked", result)
                self.assertFalse(self.new.exists())
                path.unlink()

    def test_corpus_limit_blocks_instead_of_truncating(self):
        self.library()
        with patch("blood_anything.sync_cases._MAX_FILES", 0):
            self.assertEqual(sync(self.old, destination=self.new)["status"], "blocked")
        self.assertFalse(self.new.exists())

    def test_rust_dispatch_ids_do_not_cross_module_boundaries(self):
        module = self.src / "steps.rs"
        module.write_text("pub struct Counter { count: i64 }\n"
                          "impl Counter { pub fn next(&self) -> i64 { self.count + 1 } }\n")
        translate(module, self.old)

        def mock_compile(cmd, cwd, **kwargs):
            (cwd / cmd[-1]).write_bytes(b"test oracle")

        with patch("blood_anything.rust_project.checked", side_effect=mock_compile):
            self.prepare(self.old)
        self.fixture("0 10\n")
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertIn("dispatch IDs", str(result["warnings"]))
        self.assertEqual(result["replay_inputs"], 0)
        self.assertFalse((self.new / "synced-inputs").exists())


if __name__ == "__main__":
    unittest.main()
