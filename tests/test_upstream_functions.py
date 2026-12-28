"""Reproduce transient raw source failures without a network connection."""
import hashlib
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import upstream_functions as sources


class Fetch(unittest.TestCase):
    def attempt(self, *responses):
        record = dict(repository="owner/repo", commit="abc", path="file.py",
                      sha256=hashlib.sha256(b"source").hexdigest())
        clients = []
        for status, data in responses:
            client = MagicMock()
            reply = client.getresponse.return_value.__enter__.return_value
            reply.status = status
            reply.read.return_value = data
            clients.append(client)
        with patch.object(sources, "HTTPSConnection", side_effect=clients) as new, \
                patch.object(sources, "sleep") as wait:
            try:
                return sources._fetch(record, record)
            finally:
                self.assertEqual(new.call_count, len(responses))
                self.assertEqual(wait.call_count, len(responses) - 1)
                for client in clients:
                    client.close.assert_called_once_with()

    def test_503_recovers_with_identical_source_selection(self):
        self.assertEqual(self.attempt((503, b"down"), (200, b"source")), b"source")
        with self.assertRaisesRegex(OSError, "HTTP 503"):
            self.attempt(*[(503, b"")] * 4)

    def test_stop_on_integrity_failure_or_wrong_path(self):
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            self.attempt((200, b"replacement"))
        with self.assertRaisesRegex(OSError, "HTTP 404"):
            self.attempt((404, b""))


if __name__ == "__main__":
    unittest.main()
