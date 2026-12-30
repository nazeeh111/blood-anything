"""Bounded, local JSON Lines transport for static inline translations."""
from __future__ import annotations

import sys
from collections import OrderedDict

from .core import Problem, key, parse, require, wire
from .snippet import _translate

# A single escaped character in the 64 KiB source can occupy six JSON bytes.
MAX_FRAME_BYTES = 512 * 1024
# Each immutable result is already capped at 256 KiB. No source or example keys.
_CACHE_SIZE = 16
_FIELDS = {"source", "language", "functions", "app", "examples"}


def read_frame(stream):
    """Return None at EOF and b'' for one oversized line, draining its entire tail."""
    line = stream.readline(MAX_FRAME_BYTES + 1)
    if len(line) <= MAX_FRAME_BYTES:
        return line or None
    while line and not line.endswith(b"\n"):
        line = stream.readline(MAX_FRAME_BYTES)
    return b""


def translate(args, *, edits=None):
    """Validate the shared agent schema before passing keyword arguments to Python."""
    require({"source", "language"} <= args.keys() <= _FIELDS,
            "Supply source and language. Only functions, app and examples are optional.")
    require("examples" not in args or args["examples"] is not None,
            "examples must be a nonempty list of call batches")
    if edits is not None and args["language"] in ("python", "rust"):
        return _translate(**args, _edits=edits)
    return _translate(**args)


def _error(ident, code, message):
    return wire({"version": 1, "id": ident, "ok": False, "error": {"code": code, "message": message}})


def _reply(line, cache, edits=None):
    if not line:
        return _error(None, "too_large", "Message exceeds 512 KiB. Send a smaller snippet.")
    try:
        args = parse(line.decode("utf-8"))
    except (Problem, UnicodeError):
        return _error(None, "invalid_json", "Expected one UTF-8 JSON object per line.")
    if not isinstance(args, dict) or type(args.get("id")) not in (str, int):
        return _error(None, "invalid_request", "Supply a string or integer id with each request.")
    ident = args.pop("id")
    version = args.pop("version", 1)
    if type(version) is not int or version != 1:
        return _error(ident, "invalid_request", "Expected version 1.")
    try:
        # Canonical JSON keeps 1, true, 1.0 and -0.0 distinct, including inside examples.
        fingerprint = key(args)
        encoded = cache.get(fingerprint)
        if encoded is None:
            _, encoded = translate(args, edits=edits)
            cache[fingerprint] = encoded
            if len(cache) > _CACHE_SIZE:
                cache.popitem(last=False)
        else:
            cache.move_to_end(fingerprint)
        # Only concatenate already encoded JSON. Never interpolate caller text.
        return b'{"id":' + wire(ident) + b',"ok":true,"result":' + encoded + b',"version":1}'
    except Problem as exc:
        return _error(ident, "invalid_request", str(exc)[:512])
    except Exception:
        return _error(ident, "internal", "Translation failed internally. Reduce the snippet and retry.")


def serve() -> int:
    """One ordered reply per request. Only this client's stdio lifetime owns the cache."""
    from .incremental import ModuleEdits
    edits = ModuleEdits()
    incoming, outgoing = sys.stdin.buffer, sys.stdout.buffer
    cache = OrderedDict()
    while (line := read_frame(incoming)) is not None:
        outgoing.write(_reply(line, cache, edits) + b"\n")
        outgoing.flush()
        del line
    return 0
