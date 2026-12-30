"""Two different originals with the same export must each pass on both compilers."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, blood_sources, file_hash, load, save
from blood_anything.session import Session
from blood_anything.status import inspect_status
from blood_anything.translate import translate, verify_draft


class ComparisonIntegrity(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.out = self.root / "draft"
        self.meta = self.out / "translation.json"
        src = self.root / "src"
        src.mkdir()
        for name, delta in (("left", 1), ("right", 2)):
            (src / f"{name}.py").write_text(f"def inc(n): return n + {delta}\n")
        translate(src, self.out)
        self.opts = dict(against=str(self.root / "old"), compiler=str(self.root / "new"))
        for module in ("build", "matrix"):
            self.enterContext(patch(f"blood_anything.{module}.compiler_info", self.info))
        self.builds = self.enterContext(patch("blood_anything.build.build", side_effect=self.build))
        self.calls = self.enterContext(patch("blood_anything.session.observe", side_effect=self.observe))
        initial = verify_draft(self.out, count=3, **self.opts)
        self.assertEqual(initial["verified_samples"], 6)
        self.assertEqual(self.builds.call_count, 2)
        self.assertEqual(self.status()["status"], "sampled")
        self.calls.reset_mock()
        self.builds.reset_mock()

    @staticmethod
    def info(path, cwd, *, db=None):
        n = 1 if Path(path).name == "old" else 2
        return Path(path), dict(version=f"blood 0.0.{n}", sha256=str(n) * 64)

    def build(self, root, config, *, compiler, **kwargs):
        out = Path(mkdtemp(dir=root))
        artifact = out / "mock"
        artifact.write_text(str(compiler))
        sha = file_hash(artifact)
        abi = dict(version=1, compiler=self.info(compiler, root)[1], entry=config["entry"],
                   sources=blood_sources(root / config["dir"]), exports={},
                   native=dict(file=artifact.name, sha256=sha), artifacts={artifact.name: sha})
        save(out / "abi.json", abi)
        return out, abi

    @staticmethod
    def observe(cmd, root, value, protocol, *, witness=None, **kwargs):
        source = load((root / cmd[1]).with_name("spec.json"))["source"]
        delta = {"left.py": 1, "right.py": 2}[Path(source).name]
        answers = [row[0] + delta for row in value["inputs"]]
        metrics = dict(bridge=dict(calls=len(answers), traps=0, id=witness)) if witness else {}
        return dict(exit=0, stdout=answers, stderr="", files={}), metrics

    def status(self):
        return inspect_status(self.root, self.out)

    def snapshot(self):
        return {p: p.read_bytes() if p.is_file() else None for p in self.out.rglob("*")}

    def assert_refused_before_replay(self):
        before = self.snapshot()
        self.assertNotEqual(self.status()["status"], "sampled")
        for options in (self.opts, {}):
            with self.assertRaises(Problem):
                verify_draft(self.out, **options)
        self.calls.assert_not_called()
        self.builds.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_stale_later_caller_does_not_run_the_first(self):
        second = load(self.meta)["files"][1]
        spec = self.out / load(self.out / second["plan"])["sources"][0]
        spec.write_bytes(spec.read_bytes() + b"\n")
        self.assert_refused_before_replay()

    def test_duplicate_plan_with_matching_hash(self):
        report = load(self.meta)
        first, second = report["files"]
        for field in ("plan", "plan_sha256"):
            second[field] = first[field]
        save(self.meta, report)
        self.assert_refused_before_replay()

    def test_swapped_plans_with_matching_hashes(self):
        report = load(self.meta)
        first, second = report["files"]
        for field in ("plan", "plan_sha256"):
            first[field], second[field] = second[field], first[field]
        save(self.meta, report)
        self.assert_refused_before_replay()

    def test_swapped_contents_under_the_right_names(self):
        report = load(self.meta)
        left, right = [self.out / rec["plan"] for rec in report["files"]]
        a, b = left.read_bytes(), right.read_bytes()
        left.write_bytes(b)
        right.write_bytes(a)
        for rec in report["files"]:
            rec["plan_sha256"] = file_hash(self.out / rec["plan"])
        save(self.meta, report)
        self.assert_refused_before_replay()

    def interrupt_between_compilers(self, error):
        verify, seen = Session.verify, []

        def interrupted(session, **kwargs):
            seen.append(Path(kwargs["compiler"]).name)
            if len(seen) == 2:
                raise error("interrupted after reference replay")
            return verify(session, **kwargs)

        with patch.object(Session, "verify", interrupted), self.assertRaises(error):
            verify_draft(self.out, **self.opts)
        self.assertEqual(seen, ["old", "new"])
        self.assertNotEqual(self.status()["status"], "sampled")
        plan = self.out / load(self.meta)["files"][0]["plan"]
        self.assertEqual(inspect_status(self.root, plan=plan)["status"], "incomplete")
        self.assertEqual(verify_draft(self.out, **self.opts)["verified_samples"], 6)
        self.assertEqual(self.status()["status"], "sampled")

    def test_interrupted_pair_cannot_mix_compilers(self):
        self.interrupt_between_compilers(KeyboardInterrupt)

    def test_invalid_candidate_cannot_mix_compilers(self):
        self.interrupt_between_compilers(ValueError)

    def test_ordinary_recheck_does_not_claim_a_pair(self):
        verify_draft(self.out)
        self.assertEqual(self.status()["status"], "sampled")
        self.assertNotIn("compilers", self.status())
        self.assertNotIn("compilers", load(self.meta))
