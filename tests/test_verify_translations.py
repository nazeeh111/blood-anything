"""Exercise fresh-to-saved replay comparison offline."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest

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
