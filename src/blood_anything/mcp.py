"""A local stdio MCP tool for static translation of inline source."""
from __future__ import annotations

import sys

from . import __version__
from .core import Problem, parse, wire
from .snippet import LANGUAGES, snippet

_MODERN = "2026-07-28"
_LEGACY = "2025-11-25"
_PREFIX = "io.modelcontextprotocol/"
_INFO = {"name": "blood-anything", "version": __version__}
_CAPABILITIES = {"tools": {}}
# Allow a 64 KiB source even with JSON's six-byte ASCII character escapes.
_FRAME = 512 * 1024
_TOOL = {
    "name": "translate_source",
    "title": "Translate source to Blood",
    "description": (
        "Translate one inline source file into editable Blood. Returns code, function locations "
        "and reasons for skips. Check partial and missing before using the result. "
        "Static only. No source execution, compiler, network or project access."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "source": {"type": "string", "minLength": 1, "description": "Source text up to 64 KiB UTF-8."},
            "language": {"type": "string", "enum": list(LANGUAGES)},
            "functions": {"type": "array", "items": {"type": "string"},
                          "description": "Select functions by name, including their local helpers."},
            "app": {"type": "boolean", "description": "Translate Python stdin or a self-contained JS/TS command with positional arguments."},
            "examples": {
                "type": "array", "minItems": 1,
                "description": "Infer library argument types from positional calls. Up to 64 KiB of JSON. "
                               "Never executed. Omit for app translations.",
                "items": {
                    "type": "object", "required": ["function", "inputs"], "additionalProperties": False,
                    "properties": {
                        "function": {"type": "string", "minLength": 1},
                        "inputs": {"type": "array", "minItems": 1, "items": {
                            "type": "array", "maxItems": 256, "items": {"anyOf": [
                                {"type": "number"}, {"type": "boolean"}, {"type": "string"},
                                {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}},
                            ]},
                        }},
                    },
                },
            },
        },
        "required": ["source", "language"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": False, "idempotentHint": True},
}


def _error(code, message, **data):
    return {"error": {"code": code, "message": message, **({"data": data} if data else {})}}


def _call(args):
    # Reject additional properties before calling Python. No paths or execution flags.
    try:
        if set(args) - _TOOL["inputSchema"]["properties"].keys() or not {"source", "language"} <= args.keys():
            raise Problem("Supply source and language. Only functions, app and examples are optional.")
        if "examples" in args and args["examples"] is None:
            raise Problem("examples must be a nonempty list of call batches")
        report = snippet(**args)
        failed = not report["emitted"] or bool(report["missing"])
    except Problem as exc:
        report = {"status": "blocked", "reason": str(exc)}
        failed = True
    return {"content": [{"type": "text", "text": wire(report).decode()}],
            "structuredContent": report, "isError": failed}


def _request(method, params, initialized):
    meta = params.get("_meta", {})
    if not isinstance(meta, dict):
        return _error(-32602, "_meta must be an object")
    if method == "initialize":
        if initialized or not isinstance(params.get("protocolVersion"), str):
            return _error(-32602, "Expected one initialize request with protocolVersion")
        return {"result": {"protocolVersion": _LEGACY, "serverInfo": _INFO, "capabilities": _CAPABILITIES}}

    # Legacy clients negotiate once. New clients supply version and capabilities
    # on every request, including discovery. Never reuse another request's metadata.
    modern = not initialized or _PREFIX + "protocolVersion" in meta or method == "server/discover"
    if modern:
        version = meta.get(_PREFIX + "protocolVersion")
        if not isinstance(version, str):
            return _error(-32602, "Supply protocolVersion in _meta or initialize a legacy session")
        if version != _MODERN:
            return _error(-32022, "Unsupported protocol version",
                          requested=version, supported=[_MODERN, _LEGACY])
        if not isinstance(meta.get(_PREFIX + "clientCapabilities"), dict):
            return _error(-32602, "Supply clientCapabilities in _meta")
    if method == "server/discover":
        result = {"supportedVersions": [_MODERN, _LEGACY], "capabilities": _CAPABILITIES,
                  "ttlMs": 60000, "cacheScope": "public"}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        if "cursor" in params:
            return _error(-32602, "The tool list fits on one page. Omit cursor.")
        result = {"tools": [_TOOL]}
        if modern:
            result.update(ttlMs=60000, cacheScope="public")
    elif method == "tools/call":
        if params.get("name") != _TOOL["name"]:
            return _error(-32602, "Unknown tool. Choose translate_source.")
        args = params.get("arguments", {})
        if not isinstance(args, dict):
            return _error(-32602, "arguments must be an object")
        result = _call(args)
    else:
        return _error(-32601, "Method not found")
    if modern:
        result.update(resultType="complete", _meta={_PREFIX + "serverInfo": _INFO})
    return {"result": result}


def serve() -> int:
    """Process one bounded JSON-RPC message per line until the client closes stdin."""
    initialized = False
    incoming, outgoing = sys.stdin.buffer, sys.stdout.buffer
    while line := incoming.readline(_FRAME + 1):
        ident = None
        if len(line) > _FRAME:
            while line and not line.endswith(b"\n"):
                line = incoming.readline(_FRAME)
            reply = _error(-32600, "Message exceeds 512 KiB. Send a smaller snippet.")
        else:
            try:
                req = parse(line.decode("utf-8"), "JSON-RPC")
            except (Problem, UnicodeError):
                reply = _error(-32700, "Expected one UTF-8 JSON object per line")
            else:
                if (not isinstance(req, dict) or req.get("jsonrpc") != "2.0"
                        or not isinstance(req.get("method"), str)
                        or "id" in req and type(req["id"]) not in (int, str)):
                    reply = _error(-32600, "Invalid JSON-RPC request")
                elif "id" not in req:
                    continue  # Never run a tool or reply to a notification.
                else:
                    ident, params = req["id"], req.get("params", {})
                    if not isinstance(params, dict):
                        reply = _error(-32602, "params must be an object")
                    else:
                        try:
                            reply = _request(req["method"], params, initialized)
                        except Exception:
                            # A parser fault must not disclose local paths or poison the next request.
                            reply = _error(-32603, "Translation failed internally. Reduce the snippet and retry.")
                        if req["method"] == "initialize" and "result" in reply:
                            initialized = True
        outgoing.write(wire({"jsonrpc": "2.0", "id": ident, **reply}) + b"\n")
        outgoing.flush()
    return 0
