"""Challenge the offline translation audit without changing published evidence."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import audit


class TranslationAudit(unittest.TestCase):
    def test_recompute_saved_answers(self):
        output = io.StringIO()
        with redirect_stdout(output):
            audit.audit_translations()
        for count, total in ((10, 1685), (5, 1153), (2, 2048)):
            self.assertIn(f"{count} exports · {total} recomputed answers", output.getvalue())

    def test_reject_tampered_evidence(self):
        read = audit.document
        path = audit.EVIDENCE / "translated.json"
        changes = [
            ("exports", 9), ("emitted", 10), ("inputs", 1684), ("targets", ["native"]),
            ("files/calendar.py/original", "0" * 64), ("compiler/sha256", "a" * 64),
            ("results/extra", {}), ("results/signum", None),
            ("results/isleap/source", "ryu.rs"), ("results/leapdays/count", 127),
            ("results/div5/calls/native", 129), ("results/div100/calls/wasm", 128.0),
            ("results/paethPredictor/inputs_sha256", "0" * 64),
            ("results/number_of_haar_features/outputs_sha256", "f" * 64),
        ]
        for field, value in changes:
            with self.subTest(field=field):
                data = read(path)
                node = data
                *keys, leaf = field.split("/")
                for key in keys:
                    node = node[key]
                if value is None:
                    del node[leaf]
                else:
                    node[leaf] = value
                with patch.object(audit, "document", lambda p: data if p == path else read(p)):
                    with self.assertRaises(ValueError):
                        audit.audit_translations()
