"""Use real recorded comparisons and an isolated checkout, without invoking a compiler."""
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import promote_blood as pin
from blood_anything.core import Problem, load, parse, save, wire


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

    def _hosted(self):
        """Serve made-up job envelopes around the checked-in local replay."""
        head = "c" * 40
        release = pin.latest()
        api, runs, notes = {}, [], []
        for i, (host, path) in enumerate(pin.hosted_blood.WORKFLOWS.items(), start=1):
            run = dict(path=path, id=i, run_attempt=2, conclusion="success", event="push", head_sha=head,
                       head_branch="main", head_repository=dict(full_name=pin.hosted_blood.REPO))
            runs.append(run)
            job = dict(id=i+10, head_sha=head, run_attempt=2, conclusion="success")
            api[f"actions/runs/{i}/attempts/2/jobs"] = dict(jobs=[job])
            pair = deepcopy(self.record)
            if host == "linux":
                for index, row in enumerate(pair["runs"]):
                    row["build"].update(os="linux", machine="x86_64")
                    row["compiler"]["sha256"] = row["build"]["compiler"]["sha256"] = str(index) * 64
            envelope = dict(revision=head, run=i, attempt=2, release=deepcopy(release), pair=pair)
            note = dict(title=pin.hosted_blood.NOTICE, message=wire(envelope).decode(), annotation_level="notice")
            notes.append(note)
            api[f"check-runs/{i+10}/annotations?per_page=100"] = [note]
        api[f"actions/runs?head_sha={head}&event=push&per_page=100"] = dict(workflow_runs=runs)
        self.enterContext(patch.object(pin.hosted_blood, "_api", side_effect=api.__getitem__))
        self.enterContext(patch.object(pin.hosted_blood, "revision", return_value=head))
        return runs, notes, api

    def test_two_pushes_promote_without_selecting_or_installing_a_local_sdk(self):
        self._hosted()
        before = self.snapshot()
        pin.promote(apply=False, ci=True)
        self.assertEqual(before, self.snapshot())
        pin.promote(apply=True, ci=True)
        self.assertEqual(load(self.registry)["0.0.28"], pin.latest()["sha256"])
        saved = load(self.destination)
        self.assertEqual(saved["runs"], self.record["runs"])
        self.assertEqual(saved["hosted"]["jobs"]["linux"]["job"], 11)
        self.assertEqual(saved["hosted"]["jobs"]["darwin"]["run"], 2)
        pin.toolchain.assert_not_called()
        pin.replay.assert_not_called()

    def test_hosted_refuses_unrelated_or_failed_jobs_and_modified_replays(self):
        runs, notes, api = self._hosted()
        before = self.snapshot()
        for obj, field, bad in (
                (runs[0], "conclusion", "failure"), (runs[1], "head_branch", "other"),
                (runs[1], "head_sha", "d" * 40), (runs[0], "event", "pull_request"),
                (runs[0], "head_repository", {"full_name": "other/project"}),
                (api["actions/runs/2/attempts/2/jobs"]["jobs"][0], "run_attempt", 1),
                (notes[1], "annotation_level", "warning")):
            with self.subTest(field=field), patch.dict(obj, {field: bad}), self.assertRaises(Problem):
                pin.promote(apply=True, ci=True)
        for tamper in (
            lambda e: e.update(run=2),
            lambda e: e.update(attempt=1),
            lambda e: e["release"].update(version="0.0.99"),
            lambda e: e["pair"]["runs"][1].update(trace="f" * 64),
            lambda e: e["pair"]["runs"][1]["build"].update(machine="arm64"),
            lambda e: e["pair"]["runs"][1]["build"]["artifacts"].pop("wasi.mjs"),
            lambda e: e["pair"]["runs"][1]["build"].update(wasm=e["pair"]["runs"][1]["build"]["native"]),
            lambda e: e["pair"]["runs"][1]["build"]["artifacts"].pop("app.wasm"),
            lambda e: e["pair"]["runs"][0]["build"]["native"].update(sha256="f" * 64),
        ):
            envelope = parse(notes[0]["message"].encode())
            tamper(envelope)
            with patch.dict(notes[0], message=wire(envelope).decode()), self.assertRaises(Problem):
                pin.promote(apply=True, ci=True)
        self.assertEqual(before, self.snapshot())

    def test_hosted_rejects_a_new_run_attempt_while_reading_receipts(self):
        runs, _, api = self._hosted()
        before = self.snapshot()

        def reread(path):
            if path.startswith("check-runs/12/"):
                runs[0]["run_attempt"] += 1
            return api[path]

        pin.hosted_blood._api.side_effect = reread
        with self.assertRaisesRegex(Problem, "changed"):
            pin.promote(apply=True, ci=True)
        self.assertEqual(before, self.snapshot())

    def test_hosted_rechecks_release_and_head_before_writing(self):
        self._hosted()
        before = self.snapshot()
        good = pin.latest()
        pin.latest.side_effect = [good, {**good, "version": "0.0.99"}]
        with self.assertRaisesRegex(Problem, "release changed"):
            pin.promote(apply=True, ci=True)
        pin.latest.side_effect = None
        pin.hosted_blood.revision.side_effect = ["c" * 40, "d" * 40]
        with self.assertRaisesRegex(Problem, "selection or pins changed"):
            pin.promote(apply=True, ci=True)
        self.assertEqual(before, self.snapshot())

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
