"""Validate the cross-tool metadata contract apart from the individual scorecards."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit_trials
from blood_anything.core import Problem


class Trials(unittest.TestCase):
    def test_published_rust_edits_match_the_table_and_reject_drift(self):
        root = audit_trials.ROOT
        record = audit_trials.load(root / "evidence/linked-rust.json")
        page = (root / "docs/benchmarks.md").read_text()
        self.assertIn(audit_trials.published_edits(), page)
        for run in [record, *record["repeat"]]:
            self.assertIn(run["raw"]["revision"], page)
            self.assertIn(f"actions/runs/{run['run']}/job/{run['job']}", page)
        for tamper in (
            lambda case: case["pairs"].pop(),
            lambda case: case["initial"].update(full_ns=0),
            lambda case: case["pairs"][0].update(reuse_cpu_ns=True),
            lambda case: case["pairs"][0].update(source_sha256="0" * 64),
            lambda case: case["pairs"][0].update(generated_sha256=case["initial"]["generated_sha256"]),
            lambda case: case["summary"].update(ratio=10),
            lambda case: case["cpu"].update(interval=None),
        ):
            data = deepcopy(record["raw"])
            tamper(data["cases"]["shared_helper"])
            with self.assertRaises(Problem):
                audit_trials.linked(data)

    def test_historical_peer_cannot_be_relabelled_as_a_fresh_comparison(self):
        host = audit_trials.load(audit_trials.ROOT / "evidence/trials.json")["hosts"][0]
        audit_trials.rust_module(host["rust"])
        with self.assertRaisesRegex(Problem, "unexpected peer input"):
            audit_trials.rust_module(dict(host["rust"], revision="a" * 40))

    def test_guarded_command_table_and_full_input_inventory(self):
        root = audit_trials.ROOT
        record = audit_trials.load(root / "evidence/subtotal.json")
        results = (root / "docs/benchmarks.md").read_text()
        self.assertIn(audit_trials.command_trials(record), results)
        for host in record["hosts"]:
            self.assertIn(host["revision"], results)
            self.assertIn(f"actions/runs/{host['run']}/job/{host['job']}", results)
        for alter in (lambda r: r.update(output="3"), lambda r: r["pairs"].pop(),
                      lambda r: r["pairs"][0].__setitem__(3, 0), lambda r: r.update(interval=[2, 3]),
                      lambda r: r.update(status="prepared"), lambda r: r.update(n=1000)):
            changed = deepcopy(record)
            alter(changed["hosts"][1]["data"]["rows"][1])
            with self.assertRaises(Problem):
                audit_trials.command_trials(changed)

    def test_upstream_command_replays_use_the_same_source_and_sample_inventory(self):
        root = audit_trials.ROOT
        record = audit_trials.load(root / "evidence/command.json")
        results = (root / "docs/benchmarks.md").read_text()
        self.assertIn(audit_trials.command_trials(record, imported=True), results)
        for host in record["hosts"]:
            self.assertIn(host["revision"], results)
            self.assertIn(f"actions/runs/{host['run']}/job/{host['job']}", results)
        for field, value in (("sha256", "0" * 64), ("driver_sha256", "f" * 64),
                             ("samples", 31), ("portable_samples", 4)):
            altered = deepcopy(record)
            altered["hosts"][0]["data"][field] = value
            with self.subTest(field=field), self.assertRaises(Problem):
                audit_trials.command_trials(altered, imported=True)

    def test_replay_rejects_distinct_but_incorrect_output(self):
        data = audit_trials.engine.linked_rust(1)
        self.assertNotIn("[", audit_trials.linked(data, replay=True))
        data["cases"]["shared_helper"]["initial"]["generated_sha256"] = "0" * 64
        with self.assertRaisesRegex(Problem, "fresh Rust translation"):
            audit_trials.linked(data, replay=True)
        data["sources_sha256"] = "0" * 64
        with self.assertRaisesRegex(Problem, "measured translation sources"):
            audit_trials.linked(data, replay=True)

    @patch.object(audit_trials, "inline")
    @patch.object(audit_trials, "rust_module")
    @patch.object(audit_trials, "application")
    def test_read_toolchain_identity_from_each_raw_schema(self, application, rust, inline):
        revision = "1" * 40
        host = dict(system="Darwin", machine="arm64")
        data = dict(revision=revision,
                    engine=dict(host, revision=revision, python="3.14.7"),
                    application=dict(host, python="3.14.7", compiler="blood 1.0.0"),
                    rust=dict(host, revision=revision, versions=dict(python="3.14.7", blood="blood 1.0.0")))
        audit_trials.audit(data)
        application.assert_called_once()
        inline.assert_called_once()
        rust.assert_called_once()
        for section, name, value in (
            ("application", "compiler", "blood 1.0.1"), ("engine", "machine", "x86_64"), ("application", "system", "Linux"),
            ("rust", "versions", dict(python="3.12.4")), ("rust", "revision", "2" * 40)):
            with self.subTest(section=section), self.assertRaises(Problem):
                audit_trials.audit({**data, section: {**data[section], name: value}})


if __name__ == "__main__":
    unittest.main()
