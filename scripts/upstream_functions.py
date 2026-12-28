#!/usr/bin/env python3
"""Fetch pinned source inputs as data, without building or importing them."""
from __future__ import annotations

import argparse
import hashlib
from http.client import HTTPSConnection, IncompleteRead
import json
from pathlib import Path
from time import sleep

MANIFEST = Path(__file__).with_name("translation-inputs.json")


def _check(data: bytes, expected: str, name: str) -> None:
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch for {name}")


def _fetch(entry: dict, part: dict) -> bytes:
    path = f"/{entry['repository']}/{entry['commit']}/{part['path']}"
    for attempt in range(4):
        connection = HTTPSConnection("raw.githubusercontent.com", timeout=30)
        try:
            connection.request("GET", path)
            with connection.getresponse() as response:
                if response.status in {408, 429, 500, 502, 503, 504}:
                    raise ConnectionError(f"HTTP {response.status} fetching {path}")
                if response.status != 200:
                    raise OSError(f"HTTP {response.status} fetching {path}")
                data = response.read(1024 * 1024 + 1)
            _check(data, part["sha256"], path)
            return data
        except (ConnectionError, TimeoutError, IncompleteRead):
            if attempt == 3:
                raise
        finally:
            connection.close()
        sleep(2 ** attempt)


def _source(name: str, entry: dict) -> bytes:
    if "parts" not in entry:
        return _fetch(entry, entry)
    # Rust groups use inclusive, one-based line ranges, joined with a single LF.
    selected = []
    for part in entry["parts"]:
        lines = _fetch(entry, part).splitlines()
        for first, last in part["lines"]:
            if not 1 <= first <= last <= len(lines):
                raise ValueError(f"invalid line range for {part['path']}")
            selected.extend(lines[first - 1:last])
    data = b"\n".join(selected)
    _check(data, entry["sha256"], name)
    return data


def prepare(out: Path) -> None:
    """Write the five inputs. Reuse identical files and never replace a file."""
    manifest = json.loads(MANIFEST.read_bytes())
    pending = {}
    for name, entry in manifest.items():
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError(f"invalid input name {name!r}")
        target = out / name
        if target.is_symlink():
            raise FileExistsError(target)
        if target.exists():
            if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != entry["sha256"]:
                raise FileExistsError(f"existing input differs: {target}")
        else:
            pending[target] = entry
    # Check every response and every assembled file before writing any inputs.
    ready = {target: _source(target.name, entry) for target, entry in pending.items()}
    out.mkdir(parents=True, exist_ok=True)
    for target, data in ready.items():
        with target.open("xb") as handle:
            handle.write(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    prepare(parser.parse_args().out)
