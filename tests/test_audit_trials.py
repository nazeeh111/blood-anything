"""Validate the cross-tool metadata contract apart from the individual scorecards."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit_trials
from blood_anything.core import Problem


class Trials(unittest.TestCase):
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
