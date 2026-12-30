"""Exercise fresh-to-saved replay comparison offline."""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import verify_translations as replay


class ReplayEvidence(unittest.TestCase):
    def setUp(self):
        self.saved = json.loads((replay.ROOT / "evidence/translated.json").read_bytes())

    def test_compiler_image_is_host_specific(self):
        fresh = deepcopy(self.saved)
        fresh["compiler"]["sha256"] = "9" * 64
        version = fresh["compiler"]["version"]
        fresh["compiler"]["version"] = version.replace("(store", "(#ace02030, store")
        replay.compare(self.saved, fresh)
        self.assertEqual(self.saved["compiler"]["version"], version)

    def test_new_compiler_requires_its_own_pin_and_the_same_port_and_observations(self):
        for fixture in ("translated.json", "go-stdlib.json", "unicode.json"):
            old = replay.reference(fixture, "0.0.25")
            latest = replay.reference(fixture, "0.0.26")
            self.assertTrue(latest["compiler"]["version"].startswith("blood 0.0.26 "))
            self.assertEqual(old, {**latest, "compiler": old["compiler"]})
            with self.assertRaisesRegex(SystemExit, "compiler/version"):
                replay.compare(old, latest)
            changed = deepcopy(latest)
            changed["compiler"]["version"] = changed["compiler"]["version"].replace("33f2e756", "00000000")
            with self.assertRaisesRegex(SystemExit, "compiler/version"):
                replay.compare(latest, changed)
            changed = deepcopy(latest)
            next(iter(changed["results"].values()))["calls"]["wasm"] -= 1
            with self.assertRaisesRegex(SystemExit, "calls/wasm"):
                replay.compare(latest, changed)
        with self.assertRaisesRegex(SystemExit, "unverified compiler version"):
            replay.reference("translated.json", "9.9.9")

    def test_current_release_matches_the_recorded_inputs_and_outputs(self):
        for fixture in ("translated.json", "go-stdlib.json", "unicode.json"):
            baseline = replay.reference(fixture, "0.0.25")
            current = replay.reference(fixture, replay.DEFAULT)
            self.assertTrue(current["compiler"]["version"].startswith(f"blood {replay.DEFAULT} "))
            self.assertEqual(baseline, {**current, "compiler": baseline["compiler"]})

    def test_default_and_cli_choices_come_from_bundled_pins(self):
        from blood_anything.blood_releases import DEFAULT
        from scripts import verify_distance
        parser = argparse.ArgumentParser()
        replay.compiler_option(parser)
        self.assertEqual(parser.parse_args([]).blood_version, DEFAULT)
        self.assertEqual(verify_distance.verify.__kwdefaults__["version"], DEFAULT)

    def test_each_release_needs_the_matching_predecessor_and_observations(self):
        evidence = Path(self.enterContext(TemporaryDirectory())) / "evidence"
        evidence.mkdir()
        for name in ("translated.json", "compilers.json", "compilers-0.0.26.json"):
            (evidence / name).write_bytes((replay.ROOT / "evidence" / name).read_bytes())
        first = evidence / "compilers-0.0.26.json"
        second = evidence / "compilers-0.0.27.json"
        old = json.loads(first.read_bytes())["runs"][1]
        new = deepcopy(old)
        new["compiler"] = new["build"]["compiler"] = dict(version="blood 0.0.27 (fixture)", sha256="7" * 64)
        pair = {"runs": [old, new], "status": "sampled"}
        self.enterContext(patch.object(replay, "ROOT", evidence.parent))
        self.enterContext(patch.dict(replay.BLOOD, {"0.0.27": {}}))

        def read():
            return replay.reference("translated.json", "0.0.27")

        with self.assertRaisesRegex(SystemExit, second.name):
            read()
        second.write_text(json.dumps(pair))
        self.assertEqual(read(), {**self.saved, "compiler": new["compiler"]})
        for field, value in [
            ("status", "incomplete"), ("trace", "b" * 64), ("targets", ["native"]), ("cases", 5.0),
            ("recording", "f" * 64), ("compiler", old["compiler"]), ("build/compiler", old["compiler"]),
            ("build/sources", {}), ("build/artifacts/app.wasm", "9" * 64),
        ]:
            with self.subTest(field=field):
                broken = deepcopy(pair)
                cursor = broken["runs"][1]
                *nodes, name = field.split("/")
                for node in nodes:
                    cursor = cursor[node]
                cursor[name] = value
                second.write_text(json.dumps(broken))
                with self.assertRaisesRegex(SystemExit, second.name):
                    read()
        for row in pair["runs"]:
            row["trace"] = "a" * 64
        second.write_text(json.dumps(pair))
        with self.assertRaisesRegex(SystemExit, second.name):
            read()
        first.unlink()
        with self.assertRaisesRegex(SystemExit, first.name):
            read()
        self.assertEqual(replay.reference("translated.json", "0.0.25"), self.saved)

    def test_detect_drift_and_name_the_record(self):
        for path, value in [
            ("compiler/sha256", ""), ("compiler/version", "blood 0.0.24 (store vintage #e480e909)"),
            ("compiler/version", "blood 0.0.25 (store vintage #00000000)"),
            ("files/calendar.py/generated", "a" * 64), ("files/ryu.rs/original", "b" * 64),
            ("files/untracked.rs", {}), ("results/signum", None), ("exports", 9),
            ("inputs", 1686), ("emitted", 12), ("targets", ["wasm"]),
            ("results/isleap/calls/wasm", 400.0), ("results/leapdays/calls/native", 127),
            ("results/div5/inputs_sha256", "c" * 64), ("results/div10/outputs_sha256", "d" * 64),
        ]:
            with self.subTest(path=path):
                fresh = deepcopy(self.saved)
                node = fresh
                *parents, key = path.split("/")
                for part in parents:
                    node = node[part]
                if value is None:
                    del node[key]
                else:
                    node[key] = value
                with self.assertRaisesRegex(SystemExit, re.escape(key)):
                    replay.compare(self.saved, fresh)

    def test_hash_current_file_bytes(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "translated.blood"
            file.write_bytes(b"// original\n")
            recorded = sha256(file.read_bytes()).hexdigest()
            self.assertEqual(replay.checked_file(file, recorded), recorded)
            file.write_bytes(b"// changed\n")
            with self.assertRaisesRegex(SystemExit, "translated.blood"):
                replay.checked_file(file, recorded)
