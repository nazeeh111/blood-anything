"""Discover immutable Blood releases without installing or executing a toolchain."""
from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
import os
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .core import Problem, digest, key, parse, require

_API = "https://api.github.com/repos/anomalyco/blood/releases"
_RELEASES = "https://github.com/anomalyco/blood/releases"
_LATEST = _API + "/latest"
_SUMS = "SHA256SUMS.txt"
_LIMIT = 64 * 1024
_NUMBER = r"(?:0|[1-9][0-9]{0,8})"


def version_key(version: str) -> tuple[int, int, int]:
    """Only canonical release numbers can become path components."""
    require(isinstance(version, str) and re.fullmatch(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}", version),
            "expected a stable Blood version with three numeric components")
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


# Published experiments keep their pins. Upgrades add a verified release
# to the registry only after a reference replay on both targets.
REGISTRY = Path(__file__).with_name("releases.json")
BLOOD = parse(REGISTRY.read_bytes(), "bundled Blood release pins")
DEFAULT = max(BLOOD, key=version_key)
for _hashes in BLOOD.values():
    require(set(_hashes) == {"linux-arm64", "linux-x86_64", "macos-arm64"}
            and all(re.fullmatch("[0-9a-f]{64}", value) for value in _hashes.values()),
            "invalid compiler archive pins")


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


def _retry_after(status, headers):
    """Use explicit server advice, never an unbounded delay or content from the body."""
    fields = {k.lower(): v for k, v in (headers or {}).items()}
    exhausted = fields.get("x-ratelimit-remaining") == "0"
    if status not in (403, 429, 503) and not exhausted:
        return None
    now = int(time.time())
    delay = fields.get("retry-after", "")
    reset = fields.get("x-ratelimit-reset", "")
    waits = []
    if re.fullmatch("[0-9]{1,5}", delay):
        waits.append(int(delay))
    elif 0 < len(delay) <= 64:
        try:
            until = parsedate_to_datetime(delay)
            if until.tzinfo is not None:
                waits.append(int(until.timestamp()) - now)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    if exhausted and re.fullmatch("[0-9]{1,10}", reset):
        waits.append(int(reset) - now)
    return max((wait for wait in waits if 0 < wait <= 86400), default=None)


def _request(url, limit, etag=None):
    headers = {"User-Agent": "blood-anything/release-check"}
    if url == _LATEST:
        headers["Accept"] = "application/vnd.github+json"
    try:
        request = Request(url, headers=headers)
        if url == _LATEST:
            if token := os.getenv("BA_RELEASE_TOKEN"):
                request.add_unredirected_header("Authorization", f"Bearer {token}")
            if etag:
                request.add_unredirected_header("If-None-Match", etag)
        with build_opener(_Redirect()).open(request, timeout=20) as response:
            if response.status == 304 and etag:
                return None, etag
            require(response.status == 200, "unexpected HTTP status for Blood release")
            data = response.read(limit + 1)
            tag = response.headers.get("ETag") if url == _LATEST else None
    except HTTPError as exc:
        exc.close()
        if exc.code == 304 and etag:
            return None, etag
        failure = Problem(f"cannot check Blood releases (HTTP {exc.code}). Retry later or use the pinned version.")
        if delay := _retry_after(exc.code, exc.headers):
            failure.retry_after = delay
        raise failure from None
    except (OSError, HTTPException, ValueError):
        # Never forward signed download URLs, server bodies or credentials.
        raise Problem("cannot check Blood releases (network or TLS error). Retry later or use the pinned version.") from None
    require(0 < len(data) <= limit, "empty or oversized Blood release metadata")
    valid = isinstance(tag, str) and re.fullmatch(r'(?:W/)?"[!#-~]{1,256}"', tag)
    return data, tag if valid else None


def _read(url, limit):
    return _request(url, limit)[0]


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
    return _verify(_read(_LATEST, 1024 * 1024), known)[0]


def _verify(raw, known, cached=None):
    try:
        release = parse(raw, "Blood release metadata")
    except Problem:
        raise Problem("invalid Blood release metadata") from None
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
    data = cached if cached is not None and digest(cached) == checksum else None
    if data is None:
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
    return result, data


class ReleaseFeed:
    """Keep one verified response in memory for an opt-in foreground watcher."""

    def __init__(self):
        self._pin = self._etag = self._manifest = None

    def poll(self, *, known):
        """Return a verified candidate, or None when the accepted release is current."""
        require(known is None or isinstance(known, dict), "invalid prior Blood release")
        fingerprint = key(known) if known is not None else None
        matches = fingerprint is not None and self._pin == fingerprint
        raw, etag = _request(_LATEST, 1024 * 1024, self._etag if matches else None)
        if raw is None:
            require(matches and self._etag, "unexpected unchanged Blood release")
            return None
        result, manifest = _verify(raw, known, self._manifest if matches else None)
        self._pin, self._etag, self._manifest = key(result), etag, manifest
        return None if self._pin == fingerprint else result
