"""A source refresh keeps prior plans, recordings, drafts and sealed decisions intact."""
from contextlib import chdir
from pathlib import Path
import sys
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.accelerate import accelerate, audit_acceleration
from blood_anything.agent import response
from blood_anything.core import STATE, Problem, blood_sources, file_hash, open_seal, save, seal
from blood_anything.session import Session
from blood_anything.status import inspect_status


def targets(root, config, *, shared=None, **kwargs):
    if shared:
        out, abi = shared
    else:
        # The real scripts, guards and checks still run. Stand in only for
        # the compiler in this portable test. CI repeats with compiled Blood.
        out = root / f"build-{len(list(root.glob('build-*')))}"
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
        return accelerate(self.cmd, plain=True, pairs=kw.pop("pairs", 1), **kw)

    def snapshot(self):
        return {p: file_hash(p) for p in self.state.rglob("*") if p.is_file()}

    def test_repeat_refresh_isolated_from_prior_evidence(self):
        original = self.trial()
        plans = {original["plan"]}
        for value in (456, 789):
            before = self.snapshot()
            self.edit(value)
            stale = inspect_status(self.root)
            self.assertEqual(stale["status"], "stale")
            hint = response(SimpleNamespace(action="status"), stale, 0)["next"]
            self.assertEqual(hint, dict(argv=["blood-anything", "sync", stale["draft"], "--agent"], runs_code=False))
            self.assertIn(str(Path(stale["draft"]).parent / "plan.json"), plans)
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

    def test_primary_stdin_cannot_change_during_sync(self):
        from blood_anything.sync import sync
        data = Path("input")
        data.write_bytes(b"12345")
        self.trial(stdin=data)
        self.edit(456)

        def race(*args, **kwargs):
            result = sync(*args, **kwargs)
            data.write_bytes(b"other")
            return result

        with patch("blood_anything.refresh.sync", side_effect=race), patch("blood_anything.accelerate.go") as run:
            with self.assertRaisesRegex(Problem, "same bytes"):
                self.trial(refresh=True, stdin=data)
            run.assert_not_called()
        data.write_bytes(b"12345")
        refreshed = self.trial(refresh=True, stdin=data)
        self.assertEqual(refreshed["status"], "kept")

    def test_interrupted_refresh_rejects_redirected_regressions_and_resumes(self):
        first = self.trial(pairs=2)
        self.edit(456)
        with patch("blood_anything.accelerate.go", side_effect=Problem("interrupted")):
            with self.assertRaisesRegex(Problem, "interrupted"):
                self.trial(refresh=True)
        folder, = self.state.glob("refresh-*")
        earlier = Path("regressions")
        earlier.mkdir(exist_ok=True)
        redirected = folder / "regressions"
        redirected.symlink_to(earlier.resolve(), target_is_directory=True)
        before = self.snapshot()
        with patch("blood_anything.accelerate.go") as run:
            with self.assertRaisesRegex(Problem, "linked"):
                self.trial(refresh=True)
            run.assert_not_called()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(list(earlier.iterdir()), [])
        redirected.unlink()
        updated = accelerate(self.cmd, plain=True, refresh=True)
        self.assertEqual(updated["pairs"], first["pairs"])
        self.assertEqual(Path(updated["draft"]).parent, folder)

    def test_failed_refresh_points_the_agent_at_the_repair_and_keeps_the_case(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        from blood_anything.cli import main

        def agent(*args, exit):
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main([*args]), exit, output.getvalue())
            return json.loads(output.getvalue())

        def update(n):
            self.source.write_text(f"def helper(): return 0\ndef score(): return helper() + {n}\nprint(score())\n")

        update(123)
        first = self.trial(pairs=2)
        edited = Path(first["draft"]) / "port/port.blood"
        edited.write_bytes(edited.read_bytes().replace(b"0i32", b"123i32"))
        update(456)
        before = self.snapshot()
        args = ["go", "--accelerate", "--refresh", "--plain", "--agent", "--", *self.cmd]
        with patch("blood_anything.accelerate.go", side_effect=Problem("interrupted")):
            interrupted = agent(*args, exit=2)
        failure = agent(*args, exit=1)
        draft = failure["draft"]
        self.assertNotEqual(draft, first["draft"])
        self.assertEqual(draft, interrupted["draft"])
        for report in (failure, interrupted):
            self.assertEqual(report["next"], dict(argv=["blood-anything", "status", draft, "--agent"], runs_code=False))
        self.assertEqual(agent(*failure["next"]["argv"][1:], exit=0)["status"], "mismatch")
        case = Path(failure["regression"])
        self.assertTrue(case.is_relative_to(draft))
        saved = file_hash(case)
        port = Path(draft) / "port/port.blood"
        port.write_bytes(port.read_bytes().replace(b"123i32", b"0i32"))
        repaired = agent(*args, exit=0)
        self.assertEqual((repaired["status"], repaired["draft"], repaired["pairs"]), ("kept", draft, 2))
        self.assertEqual(file_hash(case), saved)
        self.assertEqual({p: file_hash(p) for p in before}, before)

    def test_failed_sync_cannot_leave_an_incomplete_revision(self):
        self.trial()
        self.edit(456)
        with patch("blood_anything.refresh.seal", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.trial(refresh=True)
        self.assertFalse(list(self.state.glob("refresh-*")))
        self.assertFalse(list(self.state.glob(".prepare-*")))
        rename = Path.rename

        def interrupt(path, target):
            if path.name.startswith(".prepare-") and path.parent == self.root / STATE:
                raise OSError("interrupted publish")
            return rename(path, target)

        with patch.object(Path, "rename", interrupt):
            with self.assertRaisesRegex(OSError, "interrupted publish"):
                self.trial(refresh=True)
        self.assertFalse(list(self.state.glob("refresh-*")))
        self.assertFalse(list(self.state.glob(".prepare-*")))
        self.assertEqual(self.trial(refresh=True)["status"], "kept")

    def test_rechecking_the_same_draft_does_not_erase_the_previous_trial_basis(self):
        from blood_anything.translate import verify_draft
        first = self.trial()
        verify_draft(Path(first["draft"]))
        # A new verification cannot authorize use of the previous launcher.
        with self.assertRaises(Problem):
            audit_acceleration(first["benchmark"])
        self.edit(456)
        second = self.trial(refresh=True)
        self.assertEqual(second["status"], "kept")
        self.assertEqual(second, audit_acceleration(second["benchmark"]))

    def test_draft_regression_cannot_disappear_between_measurement_and_refresh(self):
        trial = self.trial()
        draft = Path(trial["draft"])
        caller = Session.from_path(draft / "blood-anything.json")
        value = caller.cases[0]
        fixture = draft / caller._save_regression(value, caller.execute(None, value)[0])
        self.trial()
        fixture.rename(fixture.with_suffix(".removed"))
        self.edit(456)
        with patch("blood_anything.accelerate.go") as run:
            with self.assertRaisesRegex(Problem, "regressions"):
                self.trial(refresh=True)
            run.assert_not_called()

    def test_renaming_a_report_cannot_select_an_unrelated_refresh(self):
        decision = Path(self.trial()["benchmark"])
        decision.rename(self.state / "acceleration-000000000000.json")
        self.edit(456)
        stale = inspect_status(self.root)
        self.assertNotIn("draft", stale)
        self.assertNotIn("next", response(SimpleNamespace(action="status"), stale, 0))
        with patch("blood_anything.accelerate.go") as run:
            with self.assertRaisesRegex(Problem, "report path"):
                self.trial(refresh=True)
            run.assert_not_called()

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
