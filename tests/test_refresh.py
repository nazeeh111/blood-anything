"""A source refresh keeps prior plans, recordings, drafts and signed decisions intact."""
from contextlib import chdir
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.accelerate import accelerate, audit_acceleration
from blood_anything.core import STATE, Problem, blood_sources, file_hash, open_seal, save, seal
from blood_anything.session import Session
from blood_anything.status import inspect_status


def targets(root, config, *, shared=None, **kwargs):
    if shared:
        out, abi = shared
    else:
        # The real scripts, guards and checks still run. Stand in only for
        # the compiler in this portable test. CI repeats with compiled Blood.
        out = root / "build"
        out.mkdir()
        app = out / "app"
        src = (root / config["dir"] / "port.blood").read_text()
        answer = next(n for n in (123, 456, 789) if str(n) in src)
        app.write_text(f"#!/bin/sh\necho {answer}\n")
        app.chmod(0o700)
        abi = dict(compiler={"version": "stand-in"}, sources=blood_sources(root / config["dir"]),
                   artifacts={"app": file_hash(app)})
        save(out / "abi.json", abi)
    return {"native": ([str(out / "app")], {}, None)}, out, abi


class Refresh(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba refresh "))).resolve()
        self.enterContext(chdir(self.root))
        self.enterContext(patch("blood_anything.session.targets", targets))
        self.source = Path("score.py")
        self.cmd = ["python3", str(self.source)]
        self.edit(123)
        self.state = Path(STATE)

    def edit(self, value):
        self.source.write_text(f"def score(): return {value}\nprint(score())\n")

    def trial(self, **kw):
        return accelerate(self.cmd, plain=True, pairs=1, **kw)

    def snapshot(self):
        return {p: file_hash(p) for p in self.state.rglob("*") if p.is_file()}

    def test_repeat_refresh_isolated_from_prior_evidence(self):
        original = self.trial()
        plans = {original["plan"]}
        for value in (456, 789):
            before = self.snapshot()
            self.edit(value)
            self.assertEqual(inspect_status(self.root)["status"], "stale")
            with self.assertRaisesRegex(Problem, "stale"):
                self.trial()
            result = self.trial(refresh=True)
            self.assertNotIn(result["plan"], plans)
            plans.add(result["plan"])
            self.assertEqual(audit_acceleration(result["benchmark"]), result)
            self.assertEqual(inspect_status(self.root)["status"], "kept")
            plan = Path(result["plan"])
            session = Session.from_path(plan, read_only=True)
            self.assertEqual(session.root, self.root)
            self.assertEqual(session.work, plan.resolve().parent)
            self.assertEqual(session.regressions().parent, session.work)
            self.assertEqual({p: file_hash(p) for p in before}, before)
        with self.assertRaisesRegex(Problem, "unchanged"):
            self.trial(refresh=True)
        with self.assertRaises(Problem):
            audit_acceleration(original["benchmark"])
        first = plan.parent / "first.json"
        first.write_text("{}")
        with self.assertRaises(Problem):
            audit_acceleration(result["benchmark"])

    def test_edited_first_answer_or_changed_command_cannot_start_replay(self):
        with self.assertRaisesRegex(Problem, "earlier completed"):
            self.trial(refresh=True)
        self.trial()
        self.edit(456)
        with patch("blood_anything.accelerate.go") as run:
            with self.assertRaises(Problem):
                accelerate([*self.cmd, "extra"], refresh=True)
            first = self.state / "first.json"
            seal(first, dict(open_seal(first), outcome={}))
            with self.assertRaisesRegex(Problem, "first response"):
                self.trial(refresh=True)
            self.assertFalse(list(self.state.glob("refresh-*")))
            run.assert_not_called()

    def test_manifest_and_secondary_inputs_are_part_of_the_old_measurement(self):
        Path("a").write_text("hello")
        Path("b").write_text("world")
        paths = Path("sizes.jsonl")
        paths.write_text('{"label":"second","stdin":"b"}\n')
        self.trial(stdin="a", workloads=paths)
        self.edit(456)
        with patch("blood_anything.accelerate.go") as run:
            for p in (Path("b"), paths):
                original = p.read_bytes()
                p.write_bytes(original + b"\n")
                with self.assertRaisesRegex(Problem, "workload"):
                    self.trial(stdin="a", workloads=paths, refresh=True)
                p.write_bytes(original)
            run.assert_not_called()
        trial = self.trial(stdin="a", workloads=paths, refresh=True)
        self.assertEqual(len(trial["workloads"]), 2)
        self.assertEqual(audit_acceleration(trial["benchmark"]), trial)

    def test_conflicting_edit_stops_before_running_the_changed_source(self):
        first = self.trial()
        port = Path(first["draft"]) / "port/port.blood"
        edit = port.read_bytes().replace(b"123i32", b"111i32")
        self.assertNotEqual(edit, port.read_bytes())
        port.write_bytes(edit)
        self.edit(456)
        before = self.snapshot()
        with patch("blood_anything.accelerate.go") as run:
            with self.assertRaisesRegex(Problem, "cannot refresh"):
                self.trial(refresh=True)
            run.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_clean_merge_preserves_an_edited_helper_and_the_prior_threshold(self):
        def update(n):
            self.source.write_text(f"def helper(): return 0\ndef score(): return helper() + {n}\nprint(score())\n")

        update(123)
        first = self.trial(threshold=1.75)
        edit = Path(first["draft"]) / "port/port.blood"
        before = edit.read_bytes()
        edit.write_bytes(before.replace(b"0i32", b"(0i32 + 0i32)"))
        self.assertNotEqual(before, edit.read_bytes())
        update(456)
        second = self.trial(refresh=True)
        self.assertEqual(second["threshold"], 1.75)
        self.assertEqual(second["refresh"]["preserved"], 1)
        self.assertEqual(second["refresh"]["previous"], open_seal(Path(first["benchmark"]))["evidence"])
        self.assertIn(b"(0i32 + 0i32)", (Path(second["draft"]) / "port/port.blood").read_bytes())
        self.assertIn(b"123i32", edit.read_bytes())
        self.assertEqual(second, audit_acceleration(second["benchmark"]))

    def test_invalid_scope_cannot_redirect_an_audit(self):
        trial = self.trial()
        receipt = Path(trial["benchmark"])
        record = open_seal(receipt)
        linked = self.state / ("refresh-" + "a" * 16)
        linked.symlink_to(self.root, target_is_directory=True)
        for scope in ("../other", "refresh-1/../x", linked.name, "", None, False):
            seal(receipt, dict(record, version=3, scope=scope))
            with self.subTest(scope=scope), self.assertRaises(Problem):
                audit_acceleration(receipt)
