"""Strict wire format, local evidence files and provenance."""
from __future__ import annotations

import base64
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
import shutil
import tempfile
from pathlib import Path

LIMIT = 16 * 1024 * 1024
ROOT = Path(__file__).resolve().parent
STATE = ".blood-anything"
IGNORE = {"node_modules", "vendor", "target", "dist", "build", "out", "coverage",
          "__pycache__", "venv", "env", "site-packages"}


class Problem(Exception):
    """A configuration or execution error. Never a successful comparison."""

    draft: str | None = None


class Failure(Exception):
    """A verified behavioral discrepancy, distinct from setup errors."""

    def __init__(self, report):
        super().__init__(report)
        self.report = report


def require(condition, message):
    if not condition:
        raise Problem(message)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _bad_number(value):
    raise Problem(f"invalid JSON number {value}")


def _float(value):
    number = float(value)
    try:
        if math.isfinite(number) and Decimal(repr(number)) == Decimal(value):
            return number
    except InvalidOperation:
        pass
    raise Problem(f"number cannot round-trip through binary64: {value}, use a string tag")


def parse(data, where="input"):
    try:
        value = json.loads(data, object_pairs_hook=_unique, parse_constant=_bad_number,
                           parse_float=_float, parse_int=lambda s: -0.0 if s == "-0" else int(s))
        wire(value)  # require Unicode scalar values
        return value
    except (ValueError, RecursionError, Problem) as exc:
        raise Problem(f"invalid {where}: {exc}") from exc


def wire(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def key(data):
    return digest(wire(data))


def file_hash(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def b64(data):
    return base64.b64encode(data).decode("ascii")


def un64(text):
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise Problem("expected base64 bytes") from exc


def path_argument(path):
    """Keep a leading dash in a relative path from becoming a command option."""
    name = os.fspath(path)
    return "./" + name if name.startswith("-") else name


def within(root, name):
    require(isinstance(name, str) and name and "\0" not in name and not Path(name).is_absolute(),
            f"expected a relative path, got {name!r}")
    path = (root / name).resolve()
    require(path.is_relative_to(root.resolve()), f"path escapes the project: {name}")
    return path


def mkdir(path):
    require(not path.is_symlink(), f"refusing symlink {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def state(root):
    folder = mkdir(root / STATE)
    if not (folder / ".gitignore").exists():
        atomic(folder / ".gitignore", b"*\n", new=True)
    return folder


def atomic(path, data, *, new=False):
    mkdir(path.parent)
    require(not path.is_symlink(), f"refusing symlink {path}")
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".writing-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if new:
            try:
                os.link(temp, path)
            except FileExistsError as exc:
                raise Problem(f"{path} already exists, kept its contents") from exc
        else:
            os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def save(path, data, *, new=False):
    atomic(path, json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False,
                            allow_nan=False).encode() + b"\n", new=new)


def load(path):
    return parse(path.read_bytes(), path.name)


def seal(path, payload, *, new=False):
    save(path, {"sha256": key(payload), "data": payload}, new=new)


def open_seal(path):
    doc = load(path)
    require(isinstance(doc, dict) and "data" in doc and doc.get("sha256") == key(doc["data"]),
            f"{path.name} is incomplete or has changed")
    return doc["data"]


def argv(items):
    require(isinstance(items, list) and items and all(
        isinstance(s, str) and "\0" not in s for s in items) and items[0],
        "expected a nonempty command as an array of arguments")
    return items


def executable(cmd, root):
    program = argv(cmd)[0]
    found = root / program if "/" in program else shutil.which(program)
    require(found and Path(found).is_file() and os.access(found, os.X_OK),
            f"could not run {program!r} in {root}")
    return Path(found).absolute()


def language_files(root, names):
    """Explicit files are the trust boundary. Never scan credentials or arbitrary home paths."""
    paths = {}
    for name in names:
        path = within(root, name)
        require(path.is_file() and not path.name.startswith(".env"), f"invalid source {name}")
        paths[name] = file_hash(path)
    return paths


def blood_sources(folder):
    require(folder.is_dir() and (folder / "package.blood").is_file(),
            f"expected package.blood in {folder}")
    files = [p.relative_to(folder).as_posix() for p in folder.rglob("*")
             if not any(q.startswith(".") for q in p.relative_to(folder).parts)
             and p.is_file() and p.suffix in {".blood", ".c", ".cpp", ".h", ".lock"}]
    return language_files(folder, sorted(files))


def first_diff(a, b, path=()):
    """Use typed leaves. In Python True == 1 and 0.0 == -0.0."""
    if type(a) is not type(b):
        return path, "type", a, b
    if isinstance(a, dict):
        for field in sorted(a.keys() | b.keys()):
            if field not in a or field not in b:
                return (*path, field), "missing", field in a, field in b
            if diff := first_diff(a[field], b[field], (*path, field)):
                return diff
    elif isinstance(a, list):
        if len(a) != len(b):
            return path, "length", len(a), len(b)
        for i, (left, right) in enumerate(zip(a, b)):
            if diff := first_diff(left, right, (*path, i)):
                return diff
    elif a != b or (isinstance(a, float) and math.copysign(1, a) != math.copysign(1, b)):
        return path, "value", a, b
    return None


def difference(left, right):
    diff = first_diff(left, right)
    if not diff:
        return None
    path, kind, before, after = diff
    pointer = "/" + "/".join(str(k).replace("~", "~0").replace("/", "~1") for k in path)
    return dict(path=pointer, kind=kind, expected=before, actual=after)
