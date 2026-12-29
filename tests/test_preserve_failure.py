"""Replay generated discrepancies with an in-process stand-in for the native bridge."""
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Failure, Problem, blood_sources, open_seal, save
from blood_anything.session import PLAN, Session


def fee(n):
    return {"function": "fee", "inputs": [[n]]}


class FreshReplay(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba-fresh-"))).resolve()
        port = self.root / "port"
        port.mkdir()
        (port / "package.blood").write_text('Package { name: "fee" }\n')
        self.path = self.root / PLAN
        save(self.path, {
            "version": 1, "original": ["/bin/cat"], "protocol": "json", "cases": [fee(0)],
            "domain": {"type": "calls", "functions": {"fee": ["i32"]}, "min": 0, "max": 100},
            "port": {"kind": "library", "dir": "port", "entry": "fee", "calls": "inputs",
                     "adapters": {"native": ["/bin/cat"]}},
        })
        self.broken = {1, 100}
        runners = {"native": (["/bin/cat"], {}, "mock")}
        abi = {"sources": blood_sources(port), "native": {"sha256": "mock"}}
        self.enterContext(patch("blood_anything.session.targets", return_value=(runners, port, abi)))
        self.enterContext(patch("blood_anything.session.check_build"))
        self.observe = self.enterContext(patch("blood_anything.session.observe", side_effect=self.response))

    def response(self, cmd, root, value, protocol, *, witness, **kwargs):
        output = [n + int(bool(witness) and n in self.broken) for n, in value["inputs"]]
        return {"exit": 0, "stdout": output}, {"bridge": {"id": witness, "calls": len(output), "traps": 0}}

    def test_partial_repair_cannot_pass_plain_replay(self):
        session = Session.from_path(self.path)
        session.verify()
        recording = session.baseline.read_bytes()
        with self.assertRaises(Failure) as first:
            session.verify(fresh=1, seed=731)
        report = first.exception.report
        self.assertEqual(report["input"], fee(100))
        self.assertEqual(open_seal(self.root / report["regression"])["input"], fee(1))
        files = {p: (p.stat().st_ino, p.read_bytes()) for p in session.regressions().glob("ba-*.json")}
        self.broken.remove(1)
        with self.assertRaises(Failure) as replay:
            Session.from_path(self.path).verify()
        self.assertEqual(replay.exception.report["input"], fee(100))
        self.assertEqual(len(files), 2)
        for path, snapshot in files.items():
            self.assertEqual((path.stat().st_ino, path.read_bytes()), snapshot)
        self.assertEqual(session.baseline.read_bytes(), recording)
        self.broken.clear()
        passed = session.verify()
        self.assertCountEqual([r["input"] for r in passed["observations"]], [fee(0), fee(1), fee(100)])
        self.assertEqual(session.audit(), passed)
        with self.assertRaisesRegex(Problem, "too few unseen"):
            session.preflight_fresh(99, 731)

    def test_unreduced_failure_creates_one_fixture(self):
        session = Session.from_path(self.path)
        with self.assertRaises(Failure):
            session.verify(fresh=1, seed=731, budget=0)
        self.assertEqual([v for _, v, _ in session._saved()], [fee(100)])

    def test_preflight_does_not_follow_regression_symlinks(self):
        draft = Session.from_path(self.path, read_only=True)
        draft.regressions().mkdir()
        (draft.regressions() / "ba-link.json").symlink_to(self.path)
        with self.assertRaisesRegex(Problem, "symlink"):
            draft.preflight_fresh(1, 731)
        self.assertFalse(draft.work.exists())

    def test_preflight_preserves_unrecorded_plan_and_passing_evidence(self):
        draft = Session.from_path(self.path, read_only=True)
        self.assertEqual(draft.preflight_fresh(1, 731), [fee(100)])
        with patch("blood_anything.translate_cases.LIMIT", 32), self.assertRaisesRegex(Problem, "byte limit"):
            draft.preflight_fresh(1, 731)
        self.assertFalse(draft.work.exists())
        self.observe.assert_not_called()
        session = Session.from_path(self.path)
        passed = session.verify()
        self.observe.reset_mock()
        for count in (-1, 101):
            with self.subTest(count=count), self.assertRaises(Problem):
                session.verify(fresh=count, seed=731)
            self.assertEqual(session.audit(), passed)
        self.observe.assert_not_called()
