"""Exercise route selection and revocation with real local commands."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything import command
from blood_anything.core import Problem, open_seal, save, un64
from blood_anything.session import Session


class Routes(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="ba-routes-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tracked = self.root / "blood-anything.json"
        self.generated = self.root / ".blood-anything" / "plan.json"
        self.plan = {"version": 1, "original": ["/bin/cat"], "cases": ["sample"],
                     "port": {"kind": "command", "command": ["/bin/cat"]}}

    def cli(self, *args, status=0, data=b"request"):
        proc = subprocess.run([ROOT / "bin/blood-anything", *args], cwd=self.root,
                              input=data, capture_output=True, timeout=120)
        self.assertEqual(proc.returncode, status, (proc.stdout, proc.stderr))
        return proc

    def test_missing_explicit_plan_never_runs_the_other(self):
        self.plan["original"] = ["/bin/sh", "-c", "touch ran"]
        for present, missing in ((self.tracked, self.generated), (self.generated, self.tracked)):
            with self.subTest(missing=missing):
                save(present, self.plan)
                result = self.cli("run", "--plan", missing, status=2)
                self.assertIn(str(missing).encode(), result.stderr)
                self.assertFalse((self.root / "ran").exists())
                present.unlink()

    def test_null_explicit_plan_never_runs_the_default(self):
        self.plan["original"] = ["/bin/sh", "-c", "touch ran"]
        save(self.tracked, self.plan)
        alternate = self.root / "alternate.json"
        save(alternate, None)
        result = self.cli("run", "--plan", alternate, status=2)
        self.assertIn(b"expected a version 1 plan", result.stderr)
        self.assertFalse((self.root / "ran").exists())

    def test_ambiguous_defaults_do_not_run(self):
        save(self.tracked, self.plan)
        save(self.generated, {**self.plan, "original": ["/bin/echo", "other"]})
        self.assertIn(b"both", self.cli("run", status=2).stderr)
        self.assertEqual(self.cli("run", "--plan", self.tracked).stdout, b"request")
        self.assertEqual(self.cli("run", "--plan", self.generated).stdout, b"other\n")

    def test_original_does_not_need_a_verification_corpus(self):
        self.plan.update(protocol="json", cases="unavailable.jsonl")
        save(self.generated, self.plan)
        answer = self.cli("run", "--mode", "original", "--plan", self.generated, data=b"[3,4]")
        self.assertEqual(answer.stdout, b"[3,4]\n")
        self.cli("verify", status=2)

    def assert_revoked(self, session, recording):
        self.assertEqual(session.baseline.read_bytes(), recording)
        self.assertNotEqual(open_seal(session.latest)["status"], "sampled")
        with self.assertRaisesRegex(Problem, "no passing evidence"):
            session.audit()
        with self.assertRaisesRegex(Problem, "no passing evidence"):
            command.run(session, "blood", None, b"request")
        result, incident = command.run(session, "original", None, b"request")
        self.assertIsNone(incident)
        self.assertEqual(un64(result["stdout"]), b"request")

    def test_go_replay_drift_revokes_a_previous_pass(self):
        (self.root / "oracle.sh").write_text('if test -e drift; then echo changed; else cat; fi\n')
        self.plan["original"] = ["/bin/sh", "oracle.sh"]
        save(self.tracked, self.plan)
        args = ("go", "--plain", "--", *self.plan["original"])
        self.cli(*args)
        session = Session(self.root)
        self.assertEqual(session.audit()["status"], "sampled")
        first = session.work / "first.json"
        saved_first, recording = first.read_bytes(), session.baseline.read_bytes()
        self.cli("go", "--plain", "--", "/bin/cat", status=2)
        self.assertEqual(session.audit()["status"], "sampled")
        drift = self.root / "drift"
        drift.touch()
        self.assertIn(b"first response", self.cli(*args, status=2).stderr)
        drift.unlink()
        self.assertEqual(first.read_bytes(), saved_first)
        self.assert_revoked(session, recording)
        self.assertEqual(session.verify()["status"], "sampled")

    def test_shadow_mismatch_or_trap_returns_original_and_revokes_pass(self):
        # Exercise the comparison with real processes, independent of library compilation.
        adapter = ["/bin/sh", "-c", '''
            request=$(cat)
            case "$request" in
                mismatch) printf wrong ;;
                trap) kill -TERM $$ ;;
                *) printf %s "$request" ;;
            esac
        ''']
        self.plan["port"]["command"] = adapter
        session = Session(self.root, self.plan)
        runner = adapter, {}, None
        for request, field in (("mismatch", "path"), ("trap", "error")):
            with self.subTest(request=request):
                session.verify()
                recording = session.baseline.read_bytes()
                self.assertIsNone(command._shadow(session, runner, "sample")[1])
                self.assertEqual(session.audit()["status"], "sampled")
                original, incident = command._shadow(session, runner, request)
                self.assertEqual(un64(original["stdout"]), request.encode())
                self.assertIn(field, incident)
                self.assert_revoked(session, recording)


if __name__ == "__main__":
    unittest.main()
