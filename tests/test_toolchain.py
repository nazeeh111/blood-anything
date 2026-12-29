"""Exercise the compiler download cache without a network or compiler."""
import hashlib
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.toolchain import _archive


class ToolchainCache(unittest.TestCase):
    def test_retry_an_incomplete_transfer_and_reuse_verified_bytes(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "sdk"
        content = b"complete"
        digest = hashlib.sha256(content).hexdigest()

        def fetch():
            return _archive(folder, path.name, digest, "https://example.invalid/")

        def transfer(cmd, *, check):
            self.assertTrue(check)
            cmd[-1].write_bytes(data)

        with patch("scripts.toolchain.subprocess.run", side_effect=transfer) as download:
            data = b"partial"
            with self.assertRaisesRegex(SystemExit, "checksum mismatch"):
                fetch()
            self.assertEqual(list(folder.iterdir()), [])
            data = content
            self.assertEqual(fetch().read_bytes(), content)
            self.assertEqual(fetch(), path)
            self.assertEqual(download.call_count, 2)
            path.write_bytes(b"unreviewed")
            with self.assertRaisesRegex(SystemExit, "checksum mismatch"):
                fetch()
            self.assertEqual(path.read_bytes(), b"unreviewed")
            self.assertEqual(download.call_count, 2)
