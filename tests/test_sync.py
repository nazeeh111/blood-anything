"""Exercise sync with real files. Never execute the original or invoke a compiler."""
import json
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.cli import main
from blood_anything.core import Problem, load, save
from blood_anything.session import Session
from blood_anything.status import inspect_status
from blood_anything.sync import describe_sync, sync
from blood_anything.translate import translate, verify_draft


def snapshot(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class Sync(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.src = self.root / "source"
        self.src.mkdir()
        self.old, self.new = self.root / "old draft", self.root / "updated draft"
        self.f = self.src / "fees.py"
        self.f.write_text("def fee(n): return n + 7\ndef discount(n): return n - 1\n")
        self.port = self.old / "port" / "port.blood"
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("sync ran code")))

    def test_cli_handoff_caps_changes_and_refuses_overwrite(self):
        translate(self.f, self.old, count=7)
        self.f.write_text(self.f.read_text() + "".join(f"def f{i}(n): return n + {i}\n" for i in range(8)))
        argv = ["sync", str(self.old), "--out", str(self.new), "--agent"]
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(argv), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "written")
        self.assertEqual(len(result["affected_exports"]), 5)
        self.assertEqual(result["more_affected_exports"], 3)
        self.assertEqual(result["next"], {"runs_code": True, "argv": [
            "blood-anything", "verify", "--count", "7", str(self.new), "--agent"]})
        before = snapshot(self.new)
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(argv), 2)
        self.assertEqual(json.loads(output.getvalue())["status"], "blocked")
        self.assertEqual(snapshot(self.new), before)

    def test_cross_file_impact_and_read_only_inspection(self):
        script = self.src / "app.py"
        script.write_text("from fees import fee as cost\ndef sale(x): return cost(x)\n"
                          "def total(x): return sale(x) * 2\ndef unrelated(x): return x\n"
                          "raise Exception('must never run')\n")
        translate(self.src, self.old, functions=["total", "unrelated"])
        original = snapshot(self.root)
        self.assertEqual(sync(self.old)["status"], "current")
        self.assertEqual(snapshot(self.root), original)
        before = snapshot(self.old)
        self.f.write_text(self.f.read_text().replace("7", "10"))
        changed = sync(self.old)
        self.assertEqual(changed["status"], "changed", changed)
        self.assertEqual(changed["changed"], ["fees.py"])
        self.assertEqual(changed["changed_functions"], ["fees.py:fee"])
        self.assertEqual(changed["affected_functions"], ["app.py:sale", "app.py:total", "fees.py:fee"])
        self.assertEqual(changed["affected_exports"], ["app.py:total"])
        self.assertIn("app.py:total", describe_sync(changed))
        self.assertEqual(snapshot(self.old), before)
        self.assertFalse(self.new.exists())

    def test_unchanged_tree_skips_lowering_but_rediscovers_added_files(self):
        translate(self.src, self.old)
        with patch("blood_anything.sync.lower", side_effect=AssertionError("unneeded regeneration")):
            self.assertEqual(sync(self.old)["status"], "current")
        (self.src / "new.py").write_text("def total(n): return n + 1\n")
        self.assertEqual(sync(self.old)["added"], ["new.py"])
        self.assertEqual(sync(self.old, destination=self.new)["status"], "written")
        with patch("blood_anything.sync.lower", side_effect=AssertionError("unneeded regeneration")):
            self.assertEqual(sync(self.new)["status"], "current")
        self.f.write_text(self.f.read_text().replace("7", "8"))
        self.assertEqual(sync(self.new)["changed_functions"], ["fees.py:fee"])

    def test_changed_generator_refreshes_even_when_sources_match(self):
        translate(self.src, self.old)
        with (patch("blood_anything.sync._generator_id", return_value="different"),
              patch("blood_anything.sync.lower", side_effect=Problem("regenerate")) as rebuild):
            self.assertEqual(sync(self.old)["blockers"], ["regenerate"])
            rebuild.assert_called_once()

    def test_cargo_manifest_change_marks_only_its_package_before_verification(self):
        manifest = self.src / "Cargo.toml"
        manifest.write_text('[workspace]\nmembers = ["left", "right"]\n')
        for name in ("left", "right"):
            folder = self.src / name
            (folder / "src").mkdir(parents=True)
            (folder / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nedition = "2021"\n')
            (folder / "src/lib.rs").write_text("pub fn inc(n: i32) -> i32 { n + 1 }\n")
        translate(manifest, self.old)
        self.assertEqual(sync(self.old)["status"], "current")
        crate = self.src / "left/Cargo.toml"
        crate.write_text(crate.read_text().replace("2021", "2024"))
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["changed"], ["left/Cargo.toml"])
        self.assertEqual(result["changed_functions"], [])
        self.assertEqual(result["affected_exports"], ["left/src/lib.rs:inc"])
        self.assertEqual(sync(self.new)["status"], "current")
        manifest.write_text(manifest.read_text() + 'resolver = "2"\n')
        result = sync(self.new)
        self.assertEqual(result["changed"], ["Cargo.toml"])
        self.assertEqual(result["affected_exports"], ["left/src/lib.rs:inc", "right/src/lib.rs:inc"])

    def test_cargo_metadata_change_reaches_selected_transitive_caller(self):
        if __package__:
            from .test_cargo_oracle import WORKSPACE
        else:
            from test_cargo_oracle import WORKSPACE

        for name, data in WORKSPACE.items():
            path = self.src / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)
        translate(self.src / "Cargo.toml", self.old, functions=["total"])
        manifest = self.src / "unit/Cargo.toml"
        manifest.write_text(manifest.read_text().replace("2018", "2021"))
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["changed"], ["unit/Cargo.toml"])
        self.assertEqual(result["changed_functions"], [])
        self.assertEqual(result["affected_functions"], [
            "cart/src/lib.rs:total", "rates/src/lib.rs:adjust", "unit/src/lib.rs:price"])
        self.assertEqual(result["affected_exports"], ["cart/src/lib.rs:total"])
        self.assertEqual(sync(self.new)["status"], "current")

    def test_rust_module_merges_methods_but_protects_generated_harness(self):
        source = self.src / "counter.rs"
        code = ("pub struct Counter { count: i64 }\nimpl Counter {\n"
                "    pub fn first(&self) -> i64 { self.count + 1 }\n"
                "    pub fn second(&self) -> i64 { self.count - 2 }\n}\n")
        source.write_text(code)
        report = translate(source, self.old, target="both", count=8)
        self.assertEqual(report["kind"], "module")
        self.port.write_text(self.port.read_text().replace("1i64", "9i64"))
        source.write_text(code.replace("- 2", "- 3"))
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["preserved"], ["counter.rs:Counter__first"])
        self.assertEqual(result["changed_functions"], ["counter.rs:Counter__second"])
        self.assertEqual(result["verify"], ["blood-anything", "verify", "--target", "both",
                                            "--count", "8", str(self.new)])
        updated = (self.new / "port/port.blood").read_text()
        self.assertIn("9i64", updated)
        self.assertIn("3i64", updated)
        self.assertEqual(sync(self.new)["status"], "current")
        source.write_text(source.read_text().replace("count: i64", "count: i64, extra: i64"))
        self.assertEqual(sync(self.new)["affected_exports"],
                         ["counter.rs:Counter__first", "counter.rs:Counter__second"])
        for name in ("types.blood", "wire.blood"):
            with self.subTest(name):
                managed = self.new / "port" / name
                original = managed.read_bytes()
                managed.write_bytes(original + b"// user change\n")
                third = self.root / "latest"
                result = sync(self.new, destination=third)
                self.assertEqual(result["status"], "conflict", result)
                self.assertIn("port/" + name, result["conflicts"])
                self.assertFalse(third.exists())
                managed.write_bytes(original)

    def test_damaged_baseline_cannot_discard_edits(self):
        translate(self.f, self.old)
        manifest = self.old / "translation.json"
        self.port.write_text(self.port.read_text().replace("1i32", "2i32"))
        self.f.write_text(self.f.read_text().replace("7", "9"))
        for damage in ("output", "selection", "digest", "function"):
            with self.subTest(damage):
                report = load(manifest)
                original = manifest.read_bytes()
                rec = report["files"][0]
                if damage == "output":
                    rec.pop("output")
                elif damage == "selection":
                    report["selected"] = ["fee"]
                elif damage == "function":
                    rec["functions"].append(rec["functions"][-1])
                else:
                    rec["functions"][-1]["generated_sha256"] = "0" * 64
                save(manifest, report)
                before = snapshot(self.old)
                self.assertEqual(sync(self.old, destination=self.new)["status"], "blocked")
                self.assertFalse(self.new.exists())
                self.assertEqual(snapshot(self.old), before)
                manifest.write_bytes(original)

    def test_three_way_merge_and_followup_conflict(self):
        translate(self.f, self.old)
        self.port.write_text(self.port.read_text().replace("1i32", "2i32"))
        self.f.write_text("# new lines\n" + self.f.read_text().replace("7", "9"))
        before = snapshot(self.old)
        answer = sync(self.old, destination=self.new)
        self.assertEqual(answer["status"], "written", answer)
        self.assertEqual(answer["preserved"], ["fees.py:discount"])
        self.assertEqual(answer["changed_functions"], ["fees.py:fee"])
        self.assertEqual(snapshot(self.old), before)
        updated = (self.new / "port/port.blood").read_text()
        for item in ("9i32", "2i32", "// fees.py:3"):
            self.assertIn(item, updated)
        self.assertEqual(inspect_status(self.root, self.new)["status"], "edited")
        self.f.write_text(self.f.read_text().replace("- 1", "- 4"))
        latest = self.root / "latest"
        answer = sync(self.new, destination=latest)
        self.assertEqual(answer["status"], "conflict")
        self.assertEqual(answer["conflicts"], ["fees.py:discount"])
        self.assertFalse(latest.exists())

    def test_add_remove_and_unchanged_bindings(self):
        translate(self.src, self.old, languages={"python"})
        self.port.write_text("// local edit\n" + self.port.read_text())
        self.f.with_suffix(".js").write_text("throw true")
        extra = self.src / "maths.py"
        extra.write_text("def add(n): return n+1\n")
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["added"], ["maths.py"])
        self.assertEqual(result["affected_exports"], ["maths.py:add"])
        self.assertEqual((self.new / "port/port.blood").read_bytes(), self.port.read_bytes())
        self.assertEqual(sync(self.new)["status"], "current")
        with (patch.object(Session, "verify", side_effect=Problem("stop before build")),
              self.assertRaisesRegex(Problem, "stop before build")):
            verify_draft(self.new)
        extra.unlink()
        third = self.root / "latest"
        result = sync(self.new, destination=third)
        self.assertEqual(result["removed"], ["maths.py"])
        self.assertEqual(result["affected_exports"], ["maths.py:add"])
        self.assertEqual((third / "port/port.blood").read_bytes(), self.port.read_bytes())
        self.assertEqual((third / "port/package.blood").read_bytes(),
                         (self.old / "port/package.blood").read_bytes())

    def test_missing_inputs_and_incomplete_coverage_block_publication(self):
        translate(self.f, self.old)
        (self.src / "ignored.py").write_text("def other(): return 2")
        self.assertEqual(sync(self.old)["status"], "current")
        self.f.write_text("def fee(n): return eval(n)\ndef discount(n): return n - 1\n")
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("fees.py:fee", str(result["blockers"]))
        self.f.unlink()
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["removed"], ["fees.py"])
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(self.new.exists())

    def test_plan_sampling_survives_without_plan_or_evidence(self):
        translate(self.f, self.old, seed=123)
        with (patch.object(Session, "verify", side_effect=Problem("stop before build")),
              self.assertRaisesRegex(Problem, "stop before build")):
            verify_draft(self.old, target="both", count=4, seed=777, low=10, high=25)
        before = snapshot(self.old)
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["verify"], ["blood-anything", "verify", "--target", "both", "--count",
                         "4", "--min", "10", "--max", "25", "--seed", "777", str(self.new)])
        self.assertEqual(snapshot(self.old), before)
        self.assertEqual({p.name for p in self.new.iterdir()}, {"translation.json", "port"})
        saved = load(self.new / "translation.json")
        self.assertEqual(saved["status"], "emitted")
        self.assertNotIn("plan", saved["files"][0])
        self.assertNotIn("evidence", saved["files"][0])

    def test_cases_follow_moved_destination_and_missing_cases_are_blocking(self):
        batches = self.root / "my cases.jsonl"
        batches.write_text('{"function":"fee","inputs":[[1234]]}\n')
        translate(self.f, self.old, functions=["fee"], inputs=batches)
        target = self.new / "sub" / "trial"
        result = sync(self.old, destination=target)
        self.assertEqual(result["verify"], ["blood-anything", "verify", "--cases", str(batches), str(target)])
        self.assertNotIn("1234", str(result))
        self.assertEqual(sync(target)["status"], "current")
        batches.unlink()
        self.assertEqual(sync(target)["status"], "blocked")

    def test_staging_failure_publishes_nothing_and_allows_retry(self):
        translate(self.f, self.old)
        self.f.write_text(self.f.read_text().replace("7", "8"))
        before = snapshot(self.root)
        with patch("blood_anything.sync.save", side_effect=OSError("disk full")):
            result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse(self.new.exists())
        self.assertEqual(sync(self.old, destination=self.new)["status"], "written")

    def test_refuse_nested_existing_or_symlinked_destinations(self):
        translate(self.f, self.old)
        before = snapshot(self.old)
        link = self.root / "link"
        link.symlink_to(self.old, target_is_directory=True)
        for target in (self.old, self.old / "nested", link, link / "nested"):
            self.assertEqual(sync(self.old, destination=target)["status"], "blocked")
        self.assertEqual(snapshot(self.old), before)
        outside = self.root / "other"
        outside.mkdir()
        redirected = self.root / "redirect"
        redirected.symlink_to(outside, target_is_directory=True)
        self.assertEqual(sync(self.old, destination=redirected / "new")["status"], "blocked")
        self.assertEqual(list(outside.iterdir()), [])

    def test_same_arity_app_contract_change_requires_review(self):
        self.f.write_text("def fee(n): return n + 1\nprint(fee(int(input())))\n")
        translate(self.f, self.old, app=True)
        for update in ("def fee(n): return len(n)\nprint(fee(input()))\n",
                       "def fee(n): return n > 0\nprint(fee(int(input())))\n"):
            with self.subTest(update):
                self.f.write_text(update)
                result = sync(self.old, destination=self.new)
                self.assertEqual(result["status"], "blocked", result)
                self.assertIn("contract changed", str(result["blockers"]))
                self.assertFalse(self.new.exists())

    def test_app_with_edited_helper_and_changed_entry_keeps_exactly_one_main(self):
        self.f.write_text("def fee(n): return n + 7\ndef run(n): return fee(n) * 2\n"
                          "print(run(int(input())))\n")
        translate(self.f, self.old, app=True)
        self.port.write_text(self.port.read_text().replace("7i32", "8i32"))
        self.f.write_text(self.f.read_text().replace("* 2", "* 4"))
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["preserved"], ["fees.py:fee"])
        body = (self.new / "port/port.blood").read_text()
        self.assertEqual(body.count("pub fn main("), 1)
        self.assertIn("8i32", body)
        self.assertIn("4i32", body)

    def test_same_signature_cannot_switch_between_stdin_and_python_argv(self):
        body = "def fee(n): return n + 1\n"
        stdin = body + "print(fee(int(input())))\n"
        argv = "import sys\n" + body + "print(fee(int(sys.argv[1])))\n"
        for i, (before, after) in enumerate(((argv, stdin), (stdin, argv))):
            old = self.root / f"before-{i}"
            self.f.write_text(before)
            translate(self.f, old, app=True)
            saved = snapshot(old)
            self.f.write_text(after)
            result = sync(old, destination=self.new)
            self.assertEqual(result["status"], "blocked", result)
            self.assertIn("contract changed", str(result["blockers"]))
            self.assertFalse(self.new.exists())
            self.assertEqual(saved, snapshot(old))

    def test_python_argv_signature_is_bound_to_the_generator_baseline(self):
        self.f.write_text("import sys\ndef fee(n): return n + 1\nprint(fee(int(sys.argv[1])))\n")
        translate(self.f, self.old, app=True)
        path = self.old / "translation.json"
        report = load(path)
        self.assertEqual(report.pop("python_args"), ["i32"])
        save(path, report)
        self.assertIn("baseline changed", str(sync(self.old)["blockers"]))

    def test_node_application_import_and_package_scope_are_part_of_sync(self):
        main = self.src / "main.mjs"
        main.write_text('import {fee} from "./price.mjs";\n'
                        'const id = process.argv[2] ?? "";\nconsole.log(fee(id, id.startsWith("A")));\n')
        helper = self.src / "price.mjs"
        helper.write_text("export function fee(id, active) { return active ? id.length : 0; }\n")
        report = translate(main, self.old, app=True)
        entry = "main.mjs:" + report["entry"]
        (self.src / "package.json").write_text('{"type":"module"}')
        result = sync(self.old)
        self.assertEqual(result["added"], ["package.json"], result)
        self.assertEqual(result["affected_exports"], [entry])
        helper.write_text(helper.read_text().replace(": 0", ": 1"))
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["changed_functions"], ["price.mjs:fee"])
        self.assertEqual(result["affected_exports"], [entry])
        self.assertEqual(sync(self.new)["status"], "current")
        helper.unlink()
        result = sync(self.new)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["removed"], ["price.mjs"])
        self.assertEqual(result["affected_exports"], [entry])

    def test_conservative_conflict_for_missing_or_ambiguous_blood(self):
        translate(self.f, self.old)
        self.port.write_text(self.port.read_text().replace("// fees.py:1", "// no marker"))
        self.f.write_text(self.f.read_text().replace("7", "8"))
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(self.new.exists())
        self.port.unlink()
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(self.new.exists())

    def test_untranslated_import_is_detected_after_plan_preparation(self):
        helper = self.src / "side_module.py"
        helper.write_text("saved = 1\n")
        self.f.write_text("import side_module\n" + self.f.read_text())
        translate(self.f, self.old)
        with (patch.object(Session, "verify", side_effect=Problem("stop before build")),
              self.assertRaisesRegex(Problem, "stop before build")):
            verify_draft(self.old)
        helper.write_text("saved = 2\n")
        result = sync(self.old)
        self.assertEqual(result["status"], "changed", result)
        self.assertEqual(result["changed"], ["side_module.py"])
        self.assertEqual(result["affected_exports"], ["fees.py:discount", "fees.py:fee"])
        self.assertEqual(sync(self.old, destination=self.new)["status"], "written")
        self.assertEqual(sync(self.new)["status"], "current")
        helper.write_text("saved = 3\n")
        self.assertEqual(sync(self.new)["changed"], ["side_module.py"])

    def test_tree_impact_includes_dependencies_without_emitted_functions(self):
        helper = self.src / "rates.py"
        helper.write_text("saved = 1\n")
        self.f.write_text("import rates\n" + self.f.read_text())
        translate(self.src, self.old)
        with (patch.object(Session, "verify", side_effect=Problem("stop before build")),
              self.assertRaisesRegex(Problem, "stop before build")):
            verify_draft(self.old)
        self.assertEqual(sync(self.old)["status"], "current")
        helper.write_text("saved = 2\n")
        result = sync(self.old)
        self.assertEqual(result["changed"], ["rates.py"])
        self.assertEqual(result["affected_exports"], ["fees.py:discount", "fees.py:fee"])

    def test_dependency_modified_during_merge_blocks_publication(self):
        from blood_anything.sync import _merge

        helper = self.src / "rates.py"
        helper.write_text("saved = 1\n")
        self.f.write_text("import rates\n" + self.f.read_text())
        translate(self.f, self.old)
        with (patch.object(Session, "verify", side_effect=Problem("stop before build")),
              self.assertRaisesRegex(Problem, "stop before build")):
            verify_draft(self.old)

        def interrupted(*args):
            _merge(*args)
            helper.write_text("saved = 2\n")

        with patch("blood_anything.sync._merge", side_effect=interrupted):
            result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("source changed during sync", result["blockers"])
        self.assertFalse(self.new.exists())

    def test_legacy_report_does_not_expand_unrecorded_selection(self):
        translate(self.f, self.old)
        path = self.old / "translation.json"
        report = load(path)
        report.pop("selection")
        report.pop("generator")
        for row in report["files"][0]["functions"]:
            row.pop("generated_sha256")
        save(path, report)
        (self.src / "unrelated.py").write_text("raise Exception()\n")
        self.f.write_text(self.f.read_text().replace("7", "9"))
        result = sync(self.old, destination=self.new)
        self.assertEqual(result["status"], "written", result)
        self.assertEqual(result["added"], [])
        self.assertEqual(result["changed_functions"], ["fees.py:fee"])
        self.assertTrue(result["warnings"])


if __name__ == "__main__":
    unittest.main()
