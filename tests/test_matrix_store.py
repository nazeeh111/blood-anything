"""Check the store passed to each compiler without running a real toolchain."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.build import compiler_session
from blood_anything.core import Problem, open_seal
from blood_anything.matrix import compare_compilers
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
