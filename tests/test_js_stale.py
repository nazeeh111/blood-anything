"""A new package scope changes Node's interpretation of unchanged modules."""
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, load, save
from blood_anything.session import Session
from blood_anything.status import inspect_status
from blood_anything.translate import _draft_sources, _prepare_plans, lower, verify_draft


class NodeScopes(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ba-scopes-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.src, self.out = self.root / "src", self.root / "out"
        self.lib = self.src / "lib"
        self.lib.mkdir(parents=True)
        self.package = self.src / "package.json"
        self.package.write_text('{"type":"module"}')
        self.nearer = self.lib / "package.json"
        self.source = self.lib / "fee.js"
        self.source.write_text("export function fee(n) { return n + 1; }")
        self.enterContext(patch("blood_anything.session.executable", return_value=Path(sys.executable)))

    def prepare(self):
        base, units, self.report = lower(self.src, self.out)
        _prepare_plans(base, self.out, units, self.report, None,
                       {"target": "wasm", "count": 2, "seed": 42, "low": 0, "high": 3, "custom": None})
        save(self.out / "translation.json", self.report)
        self.plan = self.out / "blood-anything.json"
        return Session.from_path(self.plan)

    def stale(self):
        self.assertEqual(inspect_status(self.root, self.out)["status"], "stale")
        self.assertEqual(inspect_status(self.root, plan=self.plan)["status"], "stale")
        with self.assertRaisesRegex(Problem, "stale"):
            _draft_sources(self.out, self.report)
        with self.assertRaisesRegex(Problem, "stale"):
            verify_draft(self.out)

    def test_sampled_library_rechecks_before_execution_and_recovers(self):
        session = self.prepare()
        identity = session.inputs()
        abi = {"sources": self.report["sources"], "wasm": {"sha256": "fixture"}}
        targets = ({"wasm": object()}, self.out, abi)
        metrics = {"bridge": {"calls": 2, "traps": 0, "id": "fixture"}}
        with patch("blood_anything.session.targets", return_value=targets), \
             patch("blood_anything.session.check_build"), \
             patch.object(Session, "execute", return_value=({"exit": 0}, metrics)):
            session.verify()
        self.enterContext(patch("blood_anything.session.check_build"))
        self.enterContext(patch.object(Session, "execute", side_effect=AssertionError("ran workload")))
        self.enterContext(patch("blood_anything.session.targets", side_effect=AssertionError("built port")))
        for package in (self.nearer, self.package):
            old = package.read_bytes() if package.exists() else None
            package.write_text('{"type":"commonjs"}')
            self.stale()
            for check in (lambda: session.unchanged(identity), session.audit, session.verify):
                with self.assertRaisesRegex(Problem, "stale"):
                    check()
            if old is None:
                package.unlink()
            else:
                package.write_bytes(old)
            session.unchanged(identity)
            self.assertEqual(session.audit()["status"], "sampled")
            self.assertEqual(inspect_status(self.root, self.out)["status"], "sampled")

    def test_first_recording_and_transitive_package(self):
        self.package.unlink()
        child = self.lib / "child"
        child.mkdir()
        (child / "init.js").write_text("// side effect")
        self.source.write_text("import './child/init.js';\n" + self.source.read_text())
        session = self.prepare()
        self.assertEqual(inspect_status(self.root, plan=self.plan)["status"], "planned")
        (child / "package.json").write_text("{}")
        with patch.object(Session, "execute", side_effect=AssertionError("ran workload")):
            self.stale()
            with self.assertRaisesRegex(Problem, "package.json changed"):
                session.record()

    def test_older_spec_uses_translation_report(self):
        session = self.prepare()
        path = self.out / "caller/spec.json"
        spec = load(path)
        del spec["absent_packages"]
        save(path, spec)
        identity = session.inputs()
        self.nearer.write_text("{}")
        with self.assertRaisesRegex(Problem, "stale"):
            session.unchanged(identity)
        self.nearer.unlink()
        session.unchanged(identity)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_direct_loader_and_caller_reject_new_scope(self):
        session = self.prepare()
        load_port = ["node", "--input-type=module", "-e", """
            import {loadPort} from './port.mjs';
            console.log((await loadPort('./blood-anything.json')).fee(4));
        """]
        for command in (session.original, load_port):
            for stale in (False, True, False):
                if stale:
                    self.nearer.write_text('{"type":"commonjs"}')
                else:
                    self.nearer.unlink(missing_ok=True)
                proc = subprocess.run(command, input='{"function":"fee","inputs":[[4]]}',
                                      cwd=self.out, capture_output=True, text=True, timeout=30, check=False)
                if stale:
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("package.json changed", proc.stderr)
                else:
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(proc.stdout.strip(), "5" if command is load_port else "[5]")
