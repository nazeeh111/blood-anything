"""Check the store passed to each compiler without running a real toolchain."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.build import compiler_session
from blood_anything.core import Problem, key, open_seal
from blood_anything.matrix import CompilerPair, audit_pair, compare_compilers
from blood_anything.session import Session


class CompilerStores(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.old, self.new = self.root / "old", self.root / "blood"
        for exe in (self.old, self.new):
            exe.write_text(exe.name)
            exe.chmod(0o700)
        package = self.root / "port"
        package.mkdir()
        (package / "package.blood").write_text('Package { name: "sample" }')
        self.session = Session(self.root, dict(version=1, original=["/bin/cat"], cases=[""],
                               port=dict(kind="app", dir="port", entry="main", targets=["native", "wasm"])))
        self.enterContext(patch.dict(os.environ, BLOOD_DB="user-store"))
        self.enterContext(patch("blood_anything.session.observe", side_effect=self.observe))
        self.enterContext(patch("blood_anything.build.checked", side_effect=self.checked))
        self.stores = {}
        self.fail_candidate = False

    def observe(self, *args, **kwargs):
        self.assertEqual(os.environ["BLOOD_DB"], "user-store")
        return dict(exit=0, stdout="", stderr="", files={}), {}

    def checked(self, cmd, cwd, *, env=None, **kwargs):
        self.assertEqual(os.environ["BLOOD_DB"], "user-store")
        exe = Path(cmd[0])
        if cmd[1] == "--version":
            return "blood 0.0.1" if exe == self.old else "blood 0.0.2"
        self.assertIn("BLOOD_DB", env)
        db = Path(env["BLOOD_DB"])
        self.assertTrue(db.is_absolute() and db.parent.is_dir())
        self.assertEqual(self.stores.setdefault(exe, db), db)
        if self.fail_candidate and exe == self.new:
            raise Problem("incompatible compiler")
        if cmd[1] == "build":
            Path(cmd[cmd.index("-o") + 1]).write_text("checked artifact")
        return ""

    def test_managed_store_lasts_one_invocation_and_never_crosses_projects(self):
        from blood_anything.build import _compiler_env, compiler_info
        with compiler_session(), patch("blood_anything.toolchains.selected", return_value=self.new):
            compiler_info()
            self.session.verify()
            store = self.stores[self.new]
            self.assertTrue(store.parent.is_dir())
            self.assertEqual(_compiler_env(None, self.root / "port")["BLOOD_DB"], str(store))
            other = Path(_compiler_env(None, self.root / "sibling")["BLOOD_DB"])
            self.assertNotEqual(store, other)
            self.assertEqual(os.environ["BLOOD_DB"], "user-store")
            self.assertNotIn("BLOOD_DB", _compiler_env(None))
        self.assertFalse(store.parent.exists())
        self.assertFalse(other.parent.exists())

    def compare(self, *, managed):
        with compiler_session(refresh=False), patch("blood_anything.toolchains.selected", return_value=self.new):
            return compare_compilers(self.session, str(self.old), "blood" if managed else str(self.new),
                                     seed=None, fresh=None, budget=0)

    def assert_clean(self):
        self.assertEqual(set(self.stores), {self.old, self.new})
        self.assertNotEqual(self.stores[self.old], self.stores[self.new])
        self.assertTrue(all(not db.parent.exists() for db in self.stores.values()))
        self.assertEqual(os.environ["BLOOD_DB"], "user-store")

    def test_shared_builds_keep_per_caller_inputs_and_require_both_artifacts(self):
        other = Session(self.root, {**self.session.plan, "cases": ["different"]}, tag="sibling")
        pair = CompilerPair(self.root, str(self.old), str(self.new))
        first, current = pair.verify(self.session, seed=None, fresh=None, budget=0)
        second, latest = pair.verify(other, seed=None, fresh=None, budget=0)
        self.assertEqual([r["directory"] for r in first["runs"]], [r["directory"] for r in second["runs"]])
        self.assertNotEqual(first["runs"][0]["trace"], second["runs"][0]["trace"])
        self.assertEqual(len(list((self.session.work / "builds").iterdir())), 2)
        self.assertEqual(audit_pair(self.session, current, key(first)), ["blood 0.0.1", "blood 0.0.2"])
        with self.assertRaisesRegex(Problem, "changed"):
            audit_pair(other, latest, key(first))
        original = self.root / first["runs"][0]["directory"] / "app.wasm"
        original.write_bytes(b"damaged old artifact")
        self.assertEqual(other.audit()["status"], "sampled")
        with self.assertRaisesRegex(Problem, "artifact"):
            audit_pair(other, latest, key(second))

    def test_bad_selection_does_not_erase_the_previous_verdict(self):
        self.compare(managed=False)
        evidence = self.session.work / "compilers.json"
        previous = evidence.read_bytes(), self.session.latest.read_bytes()
        with self.assertRaisesRegex(Problem, "identical"):
            compare_compilers(self.session, str(self.new), str(self.new), seed=None, fresh=None, budget=0)
        self.assertEqual(previous, (evidence.read_bytes(), self.session.latest.read_bytes()))

    def test_agent_retry_preserves_benchmark_inputs_and_new_sync_destination(self):
        from blood_anything.agent import response
        from blood_anything.cli import parser
        failure = dict(status="mismatch", target="native", regression="next/regressions/ba-one.json",
                       reduced=dict(before_bytes=2, after_bytes=1, difference={"path": "/stdout"}),
                       toolchain_update=dict(status="not_activated", previous="1.0.0", candidate="1.1.0"))
        cli = parser()
        for options in (["bench", "--pairs", "17", "--seed", "32", "--fresh", "9", "--budget", "1"],
                        ["verify", "draft", "--seed", "40", "--fresh", "18", "--compiler", "./mine"],
                        ["sync", "old", "--out", "next", "--verify"]):
            args = cli.parse_args(options)
            result = response(args, failure, 1)
            self.assertEqual(result["toolchain_update"], failure["toolchain_update"])
            retry = cli.parse_args(result["next"]["argv"][1:])
            if args.action == "sync":
                self.assertEqual((retry.action, retry.draft), ("verify", Path("next")))
                self.assertEqual(result["regression"], failure["regression"])
            else:
                for name in ("action", "seed", "fresh", "budget", "compiler", "pairs"):
                    self.assertEqual(getattr(args, name, None), getattr(retry, name, None))

    def test_comparison_retry_preserves_the_pair_and_only_applicable_sampling_flags(self):
        from blood_anything.agent import response
        from blood_anything.cli import parser
        failure = dict(status="mismatch", target="native", regression="regressions/ba-one.json",
                       reduced=dict(before_bytes=2, after_bytes=1, difference={"path": "/stdout"}),
                       compiler_comparison=dict(status="reference-failed", runs=[
                           {"compiler": {"version": "blood 0.0.1"}}]))
        options = ["verify", "draft", "--against", "previous", "--budget", "0", "--seed", "8"]
        for extra in ([], ["--fresh", "3"]):
            args = parser().parse_args(options + extra)
            report = response(args, failure, 1)
            self.assertEqual(report["compiler"], "blood 0.0.1")
            self.assertEqual(report["stage"], "reference-failed")
            self.assertTrue(report["next"]["runs_code"])
            retry = parser().parse_args(report["next"]["argv"][1:])
            self.assertEqual((retry.against, retry.budget, retry.draft), ("previous", 0, Path("draft")))
            self.assertEqual((retry.seed, retry.fresh), (8, 3) if extra else (None, None))

    def test_managed_default_uses_distinct_stores_for_each_compiler(self):
        self.assertEqual(self.compare(managed=True)["status"], "sampled")
        self.assert_clean()

    def test_explicit_compilers_leave_caller_environment_intact(self):
        self.assertEqual(self.compare(managed=False)["status"], "sampled")
        self.assert_clean()

    def test_second_build_failure_cleans_both_stores_and_revokes_pass(self):
        self.fail_candidate = True
        with self.assertRaisesRegex(Problem, "incompatible compiler"):
            self.compare(managed=True)
        self.assert_clean()
        self.assertEqual(open_seal(self.session.latest)["status"], "incomplete")


if __name__ == "__main__":
    unittest.main()
