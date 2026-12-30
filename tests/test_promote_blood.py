"""Use real recorded comparisons and an isolated checkout, without invoking a compiler."""
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import promote_blood as pin
from blood_anything.core import Problem, load, save


class Promotion(unittest.TestCase):
    def setUp(self):
        old, new = "0.0.27", "0.0.28"
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.registry = self.root / "releases.json"
        self.record = load(pin.ROOT / f"evidence/compilers-{new}.json")
        previous, current = self.record["runs"]
        self.active = dict(version=new, previous=old, compiler="test",
                           test=dict(targets=["native", "wasm"], sha256=current["compiler"]["sha256"]))
        self.destination = self.root / f"evidence/compilers-{new}.json"
        self.readme = self.root / "README.md"
        self.badge = self.root / "docs/assets/compiler.svg"
        self.badge.parent.mkdir(parents=True)
        self.badge.write_text(" ".join([old] * 3))
        self.readme.write_text(f"Tested with Blood {old}\nKeep the historical {old} benchmark.\n")
        save(self.root / "evidence/compilers.json", load(pin.ROOT / "evidence/compilers.json"))
        pins = {k: v for k, v in pin.BLOOD.items() if pin.version_key(k) <= (0, 0, 27)}
        save(self.registry, pins)
        release = dict(version=new, sha256=pin.BLOOD[new])
        self.enterContext(patch.multiple(pin, ROOT=self.root, REGISTRY=self.registry, BLOOD=pins, DEFAULT=old))
        for name, value in dict(toolchain=self.active, home=self.root, previous_compiler="old",
                                latest=release, open_seal={"known": release}, replay=self.record,
                                file_hash=previous["compiler"]["sha256"]).items():
            self.enterContext(patch.object(pin, name, return_value=value))

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_dry_run_then_resume_preserves_authored_text(self):
        before = self.snapshot()
        pin.promote(apply=False)
        self.assertEqual(before, self.snapshot())
        save(self.destination, self.record)
        self.badge.write_text("0.0.28 " * 3)
        pin.promote(apply=True)
        self.assertEqual(load(self.destination), self.record)
        self.assertEqual(self.readme.read_text(), "Tested with Blood 0.0.28\nKeep the historical 0.0.27 benchmark.\n")
        self.assertEqual(load(self.registry), {**pin.BLOOD, "0.0.28": pin.latest()["sha256"]})

    def test_rejects_different_trace_without_writes(self):
        before = self.snapshot()
        other = deepcopy(self.record)
        other["runs"][1]["trace"] = "f" * 64
        pin.replay.return_value = other
        with self.assertRaises(Problem):
            pin.promote(apply=True)
        self.assertEqual(before, self.snapshot())

    def test_stale_writer_never_overwrites_a_newer_registry_or_damaged_evidence(self):
        from blood_anything.core import atomic as write

        def concurrent(path, data):
            write(path, data)
            if path == self.readme:
                save(self.registry, {"newer": "keep me"})
                save(self.destination, {"status": "incomplete"})

        with patch.object(pin, "atomic", side_effect=concurrent), self.assertRaisesRegex(Problem, "changed"):
            pin.promote(apply=True)
        self.assertEqual(load(self.registry), {"newer": "keep me"})
        self.assertEqual(load(self.destination), {"status": "incomplete"})

    def test_concurrent_promotions_are_serialized(self):
        def replay(_folder):
            with self.assertRaises(BlockingIOError):
                pin.promote(apply=True)
            return self.record

        pin.replay.side_effect = replay
        pin.promote(apply=True)
        self.assertEqual(load(self.destination), self.record)

    def test_existing_edits_are_never_overwritten(self):
        self.readme.write_text("Edited")
        before = self.snapshot()
        with self.assertRaisesRegex(Problem, "label"):
            pin.promote(apply=True)
        pin.replay.assert_not_called()
        self.assertEqual(before, self.snapshot())
