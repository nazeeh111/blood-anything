"""Validate release trust, anti-rollback and bounded discovery without network access."""
import json
from pathlib import Path
import sys
import unittest
from urllib.error import HTTPError
from urllib.request import Request
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything import blood_releases as releases
from blood_anything.core import Problem, digest


def metadata(version, hashes=None):
    tag = "v" + version
    hashes = hashes or releases.BLOOD[releases.DEFAULT]
    archives = {f"blood-{version}-{platform}.tar.gz": sha for platform, sha in hashes.items()}
    manifest = "".join(f"{sha}  {name}\n" for name, sha in archives.items()).encode()
    archives["SHA256SUMS.txt"] = digest(manifest)
    assets = [dict(id=i, url=f"{releases._API}/assets/{i}", name=name, state="uploaded",
                   browser_download_url=f"{releases._RELEASES}/download/{tag}/{name}",
                   size=len(manifest) if name == releases._SUMS else 1024, digest=f"sha256:{sha}")
              for i, (name, sha) in enumerate(archives.items(), 1)]
    return dict(id=42, url=releases._API + "/42", draft=False, prerelease=False, immutable=True,
                html_url=f"{releases._RELEASES}/tag/{tag}", tag_name=tag,
                published_at="2026-12-28T19:13:20Z", assets=assets), manifest


def discover(doc, manifest, **options):
    with patch.object(releases, "_read", side_effect=[json.dumps(doc).encode(), manifest]) as request:
        result = releases.latest(**options)
    assert request.call_count == 2
    assert request.call_args_list[0].args[0].endswith("/anomalyco/blood/releases/latest")
    assert request.call_args_list[1].args[0].endswith("/SHA256SUMS.txt")
    return result


class Releases(unittest.TestCase):
    def test_explicit_ci_auth_stays_on_the_release_api(self):
        with patch.dict("os.environ", {"BA_RELEASE_TOKEN": "test-only-value"}), \
             patch.object(releases, "build_opener") as factory:
            opener = factory.return_value
            response = opener.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"body"
            releases._read(releases._API + "/latest", 10)
            req = opener.open.call_args.args[0]
            self.assertEqual(req.get_header("Authorization"), "Bearer test-only-value")
            self.assertNotIn("Authorization", req.headers)
            releases._read(releases.url_for("0.0.26", "macos-arm64"), 10)
            self.assertIsNone(opener.open.call_args.args[0].get_header("Authorization"))

    def test_exact_pin_and_optional_previous_acceptance(self):
        record = discover(*metadata(releases.DEFAULT))
        self.assertEqual(record["sha256"], releases.BLOOD[releases.DEFAULT])
        self.assertEqual(discover(*metadata(releases.DEFAULT), known=record), record)
        self.assertEqual(record, json.loads(json.dumps(record)))
        self.assertEqual(releases.url_for("1.2.3", "linux-arm64"),
                         "https://github.com/anomalyco/blood/releases/download/v1.2.3/blood-1.2.3-linux-arm64.tar.gz")
        self.assertLess(releases.version_key("0.9.10"), releases.version_key("0.10.0"))

    def test_reject_unstable_and_unsafe_versions(self):
        for text in ("v1.2.3", "1.2", "1.02.3", "1.2.3-rc.1", "1.2.3+group", "1.2.3\n",
                     "../../tool", "１.２.３", None, True, "9" * 5000 + ".0.1"):
            with self.subTest(text=str(text)[:12]), self.assertRaises(Problem):
                releases.url_for(text, "linux-arm64")
        with self.assertRaises(Problem):
            releases.url_for("2.0.1", "linux-arm64/../test")

    def test_reject_identity_and_state_before_reading_asset(self):
        for key, val in (("draft", True), ("prerelease", True), ("immutable", False), ("id", True),
                         ("published_at", "2026-02-31T00:00:00Z"), ("tag_name", "v1.2.3-rc1"),
                         ("url", "https://api.github.com/repos/other/blood/releases/42"),
                         ("html_url", "https://github.com/other/blood/releases/tag/v3.4.5")):
            doc, _ = metadata("3.4.5")
            doc[key] = val
            with self.subTest(key=key), patch.object(releases, "_read", return_value=json.dumps(doc).encode()) as get:
                with self.assertRaises(Problem):
                    releases.latest()
                self.assertEqual(get.call_count, 1)

    def test_reject_incomplete_and_ambiguous_assets(self):
        for index in (0, 1, 2, 3):
            for mutation in ("missing", "duplicate", "url", "state", "digest", "size"):
                doc, manifest = metadata("3.4.5")
                assets = doc["assets"]
                if mutation == "missing":
                    del assets[index]
                elif mutation == "duplicate":
                    assets.append(assets[index])
                else:
                    assets[index][mutation] = None
                with self.subTest(index=index, mutation=mutation), self.assertRaises(Problem):
                    discover(doc, manifest)

    def test_reject_misrouted_or_modified_checksum_file(self):
        doc, manifest = metadata("3.4.5")
        doc["assets"][-1]["browser_download_url"] = "http://example.invalid/sums"
        with self.assertRaises(Problem):
            discover(doc, manifest)
        doc, manifest = metadata("3.4.5")
        with self.assertRaisesRegex(Problem, "manifest mismatch"):
            discover(doc, b"f" * len(manifest))
        for bad in (manifest + manifest, manifest + b"oops", manifest.split(b"\n", 1)[1],
                    manifest.replace(b"  blood-", b"  ../blood-"), b"0" * 64 + manifest[64:]):
            doc, _ = metadata("3.4.5")
            doc["assets"][-1].update(size=len(bad), digest="sha256:" + digest(bad))
            with self.assertRaises(Problem):
                discover(doc, bad)

    def test_reject_reused_asset_ids_and_unverified_manifest_entries(self):
        doc, text = metadata("3.4.5")
        first, second = doc["assets"][:2]
        first.update(id=second["id"], url=second["url"])
        with self.assertRaisesRegex(Problem, "duplicate"):
            discover(doc, text)
        doc, text = metadata("3.4.5")
        text += b"a" * 64 + b"  UPGRADE.md\n"
        doc["assets"][-1].update(size=len(text), digest="sha256:" + digest(text))
        with self.assertRaisesRegex(Problem, "disagree"):
            discover(doc, text)

    def test_reject_rollback_or_changed_pin_even_if_checksums_agree(self):
        changed = {**releases.BLOOD[releases.DEFAULT], "linux-arm64": "2" * 64}
        with self.assertRaisesRegex(Problem, "bundled pin"):
            discover(*metadata(releases.DEFAULT, changed))
        with self.assertRaisesRegex(Problem, "downgrade"):
            discover(*metadata("0.0.1"))
        known = discover(*metadata("3.2.1"))
        self.assertEqual(discover(*metadata("3.2.2", changed), known=known)["version"], "3.2.2")
        for doc in (metadata("3.2.0"), metadata("3.2.1", changed)):
            with self.assertRaises(Problem):
                discover(*doc, known=known)

    def test_network_limits_and_private_redirects(self):
        request = Request(releases._RELEASES + "/download/v1.2.3/SHA256SUMS.txt")
        redirect = releases._Redirect()
        for url in ("http://release-assets.githubusercontent.com/data", "https://example.invalid/payload",
                    "https://release-assets.githubusercontent.com@example.invalid/object"):
            with self.assertRaises(Problem):
                redirect.redirect_request(request, None, 302, "", {}, url)
        with patch.object(releases, "build_opener") as build:
            response = MagicMock(status=200)
            response.read.return_value = b"12345"
            build.return_value.open.return_value.__enter__.return_value = response
            with self.assertRaises(Problem):
                releases._read(releases._API, 4)
            response.read.assert_called_once_with(5)
            build.return_value.open.side_effect = HTTPError("https://example.invalid/?secret=test", 403,
                                                          "secret", {}, None)
            with self.assertRaisesRegex(Problem, "HTTP 403") as exc:
                releases._read(releases._API, 4)
            self.assertNotIn("secret", str(exc.exception))
            self.assertTrue(build.return_value.open.side_effect.closed)


class Feed(unittest.TestCase):
    def setUp(self):
        self.feed = releases.ReleaseFeed()
        self.opener = self.enterContext(patch.object(releases, "build_opener")).return_value.open
        self.doc, self.sums = metadata("3.4.5")
        self.known = discover(self.doc, self.sums)

    @staticmethod
    def reply(data, tag=None):
        result = MagicMock(status=200, headers={"ETag": tag})
        result.__enter__.return_value = result
        result.read.return_value = data if isinstance(data, bytes) else json.dumps(data).encode()
        return result

    def test_recheck_without_credentials_on_assets_or_duplicate_reads(self):
        unchanged = HTTPError(releases._LATEST, 304, "", {}, None)
        self.opener.side_effect = [self.reply(self.doc, 'W/"v1"'), self.reply(self.sums),
                                   unchanged, self.reply(self.doc, '"v2"')]
        with patch.dict("os.environ", {"BA_RELEASE_TOKEN": "private"}):
            for _ in range(3):
                self.assertIsNone(self.feed.poll(known=self.known))
        requests = [c.args[0] for c in self.opener.call_args_list]
        self.assertEqual([r.get_header("If-none-match") for r in requests], [None, None, 'W/"v1"', 'W/"v1"'])
        self.assertEqual([r.full_url for r in requests],
                         [releases._LATEST, self.doc["assets"][-1]["browser_download_url"],
                          releases._LATEST, releases._LATEST])
        self.assertIsNone(requests[1].get_header("Authorization"))
        self.assertTrue(unchanged.closed)

    def test_changed_pin_and_first_request_cannot_accept_304(self):
        def unchanged():
            return HTTPError(releases._LATEST, 304, "", {}, None)

        self.opener.side_effect = [unchanged(), self.reply(self.doc, '"v1"'), self.reply(self.sums), unchanged()]
        with self.assertRaises(Problem):
            self.feed.poll(known=self.known)
        result = self.feed.poll(known=None)
        self.assertEqual(result, self.known)
        result["sha256"]["macos-arm64"] = "9" * 64
        with self.assertRaises(Problem):
            self.feed.poll(known=result)
        self.assertIsNone(self.opener.call_args.args[0].get_header("If-none-match"))

    def test_changed_200_rechecks_assets_and_new_manifest_before_caching(self):
        doc, sums = metadata("3.4.6")
        damaged, _ = metadata("3.4.5")
        damaged["assets"][0]["digest"] = "sha256:" + "9" * 64
        self.opener.side_effect = [self.reply(self.doc, '"v1"'), self.reply(self.sums),
                                   self.reply(damaged, '"bad"'), self.reply(doc, '"bad"'), self.reply(b"bad"),
                                   self.reply(doc, '"v2"'), self.reply(sums)]
        self.assertIsNone(self.feed.poll(known=self.known))
        for _ in range(2):
            with self.assertRaises(Problem):
                self.feed.poll(known=self.known)
        self.assertEqual(self.feed.poll(known=self.known)["version"], "3.4.6")
        self.assertEqual(self.opener.call_count, 7)
        self.assertEqual(self.opener.call_args_list[-2].args[0].get_header("If-none-match"), '"v1"')

    def test_invalid_etag_is_never_echoed(self):
        self.opener.side_effect = [self.reply(self.doc, '"bad"\\r\\nX: value'), self.reply(self.sums),
                                   self.reply(self.doc)]
        for _ in range(2):
            self.assertIsNone(self.feed.poll(known=self.known))
        self.assertIsNone(self.opener.call_args.args[0].get_header("If-none-match"))

    @patch.object(releases.time, "time", return_value=1000)
    def test_retry_delays_are_bounded_and_sanitized(self, _):
        for status, headers, expected in (
                (429, {"Retry-After": "90"}, 90),
                (503, {"Retry-After": "Thu, 01 Jan 1970 00:18:20 GMT"}, 100),
                (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "3010"}, 2010),
                (429, {"Retry-After": "10", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1050"}, 50),
                (404, {"Retry-After": "90"}, None),
                (403, {"X-RateLimit-Remaining": "1", "X-RateLimit-Reset": "1010"}, None),
                (503, {"Retry-After": "9" * 5000}, None),
                (429, {"Retry-After": "1.2"}, None)):
            with self.subTest(status=status, expected=expected):
                self.opener.side_effect = HTTPError("https://example.invalid/?private", status, "private", headers, None)
                with self.assertRaises(Problem) as caught:
                    self.feed.poll(known=self.known)
                self.assertEqual(getattr(caught.exception, "retry_after", None), expected)
                self.assertNotIn("private", str(caught.exception))
                self.assertTrue(self.opener.side_effect.closed)


if __name__ == "__main__":
    unittest.main()
