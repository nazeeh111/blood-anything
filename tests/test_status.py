"""Status is a read-only resume point. Live behavior is checked through the session audit."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, file_hash, load, save, seal
from blood_anything.session import Failure, Session
from blood_anything.status import inspect_status
from blood_anything.translate import lower


class Status(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ba-inspect-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.plan = self.root / "blood-anything.json"
        self.config = dict(version=1, original=["/bin/cat"], protocol="json",
                           cases=[{"private": "secret label"}],
                           port={"kind": "command", "command": ["/bin/cat"]})

    def inspect(self, *args, **kwargs):
        def snapshot():
            return sorted((str(p), p.lstat().st_mtime_ns) for p in self.root.rglob("*"))
        before = snapshot()
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected command")), \
             patch.object(Session, "execute", side_effect=AssertionError("unexpected workload")):
            report = inspect_status(self.root, *args, **kwargs)
        self.assertEqual(snapshot(), before)
        self.assertNotIn("secret label", json.dumps(report))
        return report

    def test_latest_generated_trial_is_audited_and_redacted(self):
        state = self.root / ".blood-anything"
        state.mkdir()
        save(state / "plan.json", self.config)
        first = state / "acceleration-ffffffffffff.json"
        latest = state / "acceleration-aaaaaaaaaaaa.json"
        save(first, {})
        save(latest, {})
        os.utime(first, (1000, 1000))
        full = dict(status="prepared", benchmark=str(latest.relative_to(self.root)),
                    launch=["hidden", "secret label"], rollback=["secret label"],
                    stdin="secret label", speedup=1.3, launcher=".blood-anything/run-id")
        with patch("blood_anything.accelerate.audit_acceleration", return_value=full) as audit:
            result = self.inspect()
            self.assertEqual(result["scope"], "acceleration")
            self.assertEqual(result["status"], "prepared")
            self.assertEqual(result["speedup"], 1.3)
            self.assertEqual(self.inspect(plan=state / "plan.json")["status"], "planned")
            audit.assert_called_once_with(latest)
        self.assertEqual(self.inspect()["status"], "stale")
        latest.unlink()
        latest.symlink_to(first)
        with patch("blood_anything.accelerate.audit_acceleration", side_effect=AssertionError):
            self.assertEqual(self.inspect()["status"], "stale")

    def test_no_artifacts_or_unverified_plan(self):
        self.assertEqual(self.inspect()["status"], "empty")
        save(self.plan, self.config)
        report = self.inspect()
        self.assertEqual(report["status"], "planned")
        self.assertEqual(report["plan"], "blood-anything.json")
        self.assertFalse((self.root / ".blood-anything").exists())
        self.assertEqual(self.inspect(plan=Path("unknown.json"))["status"], "blocked")

    def test_checked_against_files_without_replaying_commands(self):
        (self.root / "dep.py").write_text("version = 1")
        save(self.plan, {**self.config, "sources": ["dep.py"]})
        runner = Session.from_path(self.plan)
        runner.record()
        self.assertEqual(self.inspect()["status"], "recorded")
        runner.verify()
        report = self.inspect()
        self.assertEqual(report["status"], "sampled")
        self.assertEqual(report["targets"], ["command"])
        self.assertEqual(report["verified_samples"], 1)
        self.assertEqual(report["evidence"], ".blood-anything/latest.json")
        (self.root / "dep.py").write_text("version = 2")
        self.assertEqual(self.inspect()["status"], "stale")
        runner.invalidate("secret label")
        self.assertEqual(self.inspect()["status"], "incomplete")

    def test_mismatch_retains_only_local_fixture_reference(self):
        save(self.plan, {**self.config, "port": {"kind": "command", "command": ["/bin/echo", "1"]}})
        with self.assertRaises(Failure):
            Session.from_path(self.plan).verify(budget=0)
        report = self.inspect()
        self.assertEqual(report["status"], "mismatch")
        fixture = self.root / report["regression"]
        self.assertTrue(fixture.is_file())
        fixture.write_text("{}")
        self.assertEqual(self.inspect()["status"], "stale")

    def test_profile_and_conflicting_defaults(self):
        plan = self.root / ".blood-anything/plan.json"
        save(plan, self.config)
        runner = Session.from_path(plan)
        seal(plan.parent / "first.json", dict(identity=runner.inputs(), input=self.config["cases"][0],
                                              outcome=runner.stable(None, self.config["cases"][0], "original")))
        save(plan.parent / "draft/translation.json", {"status": "checked"})
        report = self.inspect()
        self.assertEqual(report["status"], "profiled")
        self.assertEqual(report["draft"], ".blood-anything/draft")
        save(self.plan, self.config)
        with self.assertRaisesRegex(Problem, "both"):
            self.inspect()
        with self.assertRaises(Problem):
            self.inspect(self.root, plan=self.plan)
        self.assertEqual(self.inspect(plan=plan)["status"], "profiled")
        self.assertEqual(self.inspect(plan=self.plan)["status"], "profiled")
        plan.write_text("{}")
        self.assertEqual(self.inspect(plan=plan)["status"], "blocked")

    def test_static_translation_is_never_inferred_to_have_passed(self):
        source = self.root / "source.py"
        source.write_text("raise RuntimeError('never import me')\n"
                          "def square(x): return x * x\ndef skipped(x): return x.upper()\n")
        out = self.root / "blood-port"
        lower(source, out)
        report = self.inspect()
        self.assertEqual(report["status"], "emitted")
        self.assertTrue(report["partial"])
        self.assertEqual((report["emitted"], report["blocked"]), (1, 1))
        self.assertEqual(report["diagnostics"][0]["function"], "skipped")
        self.assertEqual(self.inspect(Path("blood-port")), report)
        file = out / "translation.json"
        data = load(file)
        save(file, {**data, "status": "checked"})
        self.assertEqual(self.inspect()["status"], "checked")
        port = out / "port/port.blood"
        port.write_text(port.read_text() + "// edit\n")
        self.assertEqual(self.inspect()["status"], "edited")
        save(file, {**data, "status": "sampled", "verified_samples": 999})
        self.assertEqual(self.inspect()["status"], "stale")
        save(file, data)
        source.write_text("def square(n): return n")
        self.assertEqual(self.inspect()["status"], "stale")

    def test_unrelated_passing_plan_cannot_approve_a_translation(self):
        source = self.root / "source.py"
        source.write_text("def square(x): return x * x\n")
        out = self.root / "review"
        lower(source, out)
        other = out / "blood-anything.json"
        save(other, self.config)
        Session.from_path(other).verify()
        self.assertEqual(self.inspect(plan=other)["status"], "sampled")
        data = load(out / "translation.json")
        data["files"][0].update(plan=other.name, plan_sha256=file_hash(other))
        save(out / "translation.json", {**data, "status": "sampled"})
        self.assertEqual(self.inspect(out)["status"], "stale")

    @unittest.skipUnless(sys.platform == "darwin", "macOS system temp aliases")
    def test_system_temp_alias_retains_project_symlink_checks(self):
        with TemporaryDirectory(prefix="ba-aliased-", dir="/tmp") as d:
            base = Path(d)
            self.assertNotEqual(base, base.resolve())
            plan = base / "test.json"
            save(plan, self.config)
            report = inspect_status(base.resolve(), plan=plan)
            self.assertEqual(report["status"], "planned")
            self.assertEqual(report["plan"], "test.json")
            fake = base / "fake.json"
            fake.symlink_to(plan)
            with self.assertRaisesRegex(Problem, "symlinked"):
                inspect_status(base.resolve(), plan=fake)

    def test_symlinks_and_damaged_reports(self):
        save(self.plan, self.config)
        self.plan.with_name("alias.json").symlink_to(self.plan)
        with self.assertRaises(Problem):
            self.inspect(plan=Path("alias.json"))
        save(self.root / ".blood-anything/other.json", {"secret label": "secret label"})
        (self.root / ".blood-anything/latest.json").symlink_to("other.json")
        self.assertEqual(self.inspect()["status"], "blocked")
        out = self.root / "review"
        save(out / "translation.json", {"status": "sampled", "version": 1})
        self.assertEqual(self.inspect(out)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
