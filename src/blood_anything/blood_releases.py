"""Discover immutable Blood releases without installing or executing a toolchain."""
from __future__ import annotations

from datetime import datetime
from http.client import HTTPException
import os
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .core import Problem, digest, parse, require

# Official compiler archives by platform. Published experiments keep their pins.
BLOOD = {
    "0.0.27": {
        "macos-arm64": "cc95dee3f8a31e936fe7514a99278d6b0498cbb72079a117b37cb08515e1ce2a",
        "linux-x86_64": "cf8ed8424b7a6bf28425c3464ba9f4d4c005bd0a3c424a14df612ece0e28878a",
        "linux-arm64": "ad4bcbe4fe12e65ca046b0d20f3ee0da6071c7149c9a466cf1626da9133971a8",
    },
    "0.0.26": {
        "macos-arm64": "d057a989731a975d68da322a5cee546b72dff5a0553ae9a7df0bf3cdbe2bf028",
        "linux-x86_64": "48d8559540831112ae35d5699db990eec5176566eee8e3ac29505fd34e62c1e6",
        "linux-arm64": "5dfb7513c951b806aa32caf6c2bfedefd07e509571634624f5f27062ad219870",
    },
    "0.0.25": {
        "macos-arm64": "d480f13c805a11a829297fd5dcc9cb0cef71fbcbbacae87725dd3edaabdbe566",
        "linux-x86_64": "0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84",
        "linux-arm64": "68a0dd09f4386ee8a39c4120857e015fc94afa1830ca98341bb7a0fb294b2249",
    },
}
DEFAULT = "0.0.27"
_API = "https://api.github.com/repos/anomalyco/blood/releases"
_RELEASES = "https://github.com/anomalyco/blood/releases"
_SUMS = "SHA256SUMS.txt"
_LIMIT = 64 * 1024
_NUMBER = r"(?:0|[1-9][0-9]{0,8})"


def version_key(version: str) -> tuple[int, int, int]:
    """Only canonical release numbers can become path components."""
    require(isinstance(version, str) and re.fullmatch(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}", version),
            "expected a stable Blood version with three numeric components")
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def url_for(version: str, platform: str) -> str:
    version_key(version)
    require(isinstance(platform, str) and platform in BLOOD[DEFAULT], "unsupported Blood release platform")
    return f"{_RELEASES}/download/v{version}/blood-{version}-{platform}.tar.gz"


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urlsplit(newurl)
        require(req.full_url.startswith(_RELEASES + "/download/") and dest.scheme == "https"
                and dest.netloc == "release-assets.githubusercontent.com", "unexpected release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read(url, limit):
    headers = {"User-Agent": "blood-anything/release-check"}
    if url.startswith(_API):
        headers["Accept"] = "application/vnd.github+json"
    try:
        request = Request(url, headers=headers)
        # Hosted runners share anonymous API quotas. Use only the explicitly
        # supplied read token on the API request, never on asset redirects.
        if url == _API + "/latest" and (token := os.getenv("BA_RELEASE_TOKEN")):
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        with build_opener(_Redirect()).open(request, timeout=20) as response:
            require(response.status == 200, "unexpected HTTP status for Blood release")
            data = response.read(limit + 1)
    except (OSError, HTTPException, ValueError) as exc:
        # A GitHub redirect can contain a short-lived access token.
        reason = "network or TLS error"
        if isinstance(exc, HTTPError):
            exc.close()
            reason = f"HTTP {exc.code}"
        raise Problem(f"cannot check Blood releases ({reason}). Retry later or use the pinned version.") from None
    require(0 < len(data) <= limit, "empty or oversized Blood release metadata")
    return data


def _asset(asset, tag, name):
    ident = asset.get("id")
    require(type(ident) is int and ident > 0 and asset.get("url") == f"{_API}/assets/{ident}"
            and asset.get("browser_download_url") == f"{_RELEASES}/download/{tag}/{name}"
            and asset.get("state") == "uploaded" and type(asset.get("size")) is int and asset["size"] > 0,
            "invalid Blood release asset")
    value = asset.get("digest")
    require(isinstance(value, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", value),
            "missing GitHub SHA-256 for Blood release asset")
    return value[7:]


def _checksums(data):
    hashes = {}
    for line in data.splitlines():
        match = re.fullmatch(rb"([a-f0-9]{64}) [ *]([A-Za-z0-9][A-Za-z0-9_.-]*)", line)
        require(match is not None, "invalid Blood SHA256SUMS.txt row")
        name = match[2].decode("ascii")
        require(name not in hashes, "duplicate Blood release checksum")
        hashes[name] = match[1].decode("ascii")
    return hashes


def latest(*, known=None):
    """Return verified metadata. Pass the last accepted record to prevent downgrades."""
    release = parse(_read(_API + "/latest", 1024 * 1024), "Blood release metadata")
    require(isinstance(release, dict) and release.get("draft") is False and release.get("prerelease") is False
            and release.get("immutable") is True, "expected a published immutable Blood release")
    ident, tag, published = release.get("id"), release.get("tag_name"), release.get("published_at")
    require(type(ident) is int and ident > 0 and release.get("url") == f"{_API}/{ident}"
            and isinstance(tag, str) and tag.startswith("v") and release.get("html_url") == f"{_RELEASES}/tag/{tag}",
            "invalid Blood release identity")
    try:
        timestamp = datetime.strptime(published, "%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError):
        raise Problem("missing or invalid Blood publication time") from None
    require(timestamp.isoformat() + "Z" == published, "invalid Blood publication time")
    version = tag[1:]
    require(known is None or isinstance(known, dict), "invalid prior Blood release")
    previous = DEFAULT if known is None else known.get("version")
    require(version_key(version) >= max(version_key(DEFAULT), version_key(previous)),
            "refusing a Blood release downgrade")
    assets = release.get("assets")
    require(isinstance(assets, list) and all(isinstance(a, dict) and isinstance(a.get("name"), str) for a in assets),
            "missing Blood release assets")
    by_name = {a["name"]: a for a in assets}
    require(len(by_name) == len(assets) and _SUMS in by_name, "missing checksum manifest or duplicate release asset")
    manifest = by_name[_SUMS]
    checksum = _asset(manifest, tag, _SUMS)
    require(manifest["size"] <= _LIMIT, "oversized Blood checksum manifest")
    data = _read(manifest["browser_download_url"], manifest["size"])
    require(len(data) == manifest["size"] and digest(data) == checksum, "Blood checksum manifest mismatch")
    listed = _checksums(data)
    require(_SUMS not in listed, "self-referential Blood checksum manifest")
    seen = {manifest["id"]}
    for name, sha in listed.items():
        require(name in by_name and _asset(by_name[name], tag, name) == sha,
                "Blood checksums disagree with GitHub release assets")
        require(by_name[name]["id"] not in seen, "duplicate Blood release asset identity")
        seen.add(by_name[name]["id"])
    hashes = {}
    for platform in BLOOD[DEFAULT]:
        name = url_for(version, platform).rsplit("/", 1)[1]
        require(name in listed, f"missing Blood archive or checksum for {platform}")
        hashes[platform] = listed[name]
    require(version not in BLOOD or hashes == BLOOD[version], "published Blood archive differs from bundled pin")
    result = dict(version=version, sha256=hashes, release_id=ident, url=release["html_url"],
                  published_at=published, checksums_sha256=checksum)
    if known is not None and version == previous:
        require(all(known.get(k) == v for k, v in result.items()), "previously accepted Blood release changed")
    return result
