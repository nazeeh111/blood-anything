"""A local stdio MCP tool for static translation of inline source."""
from __future__ import annotations

import sys

from . import __version__
from .core import Problem, parse, wire
from .engine import read_frame, translate
from .snippet import LANGUAGES

_MODERN = "2026-07-28"
_LEGACY = "2025-11-25"
_PREFIX = "io.modelcontextprotocol/"
_INFO = {"name": "blood-anything", "version": __version__}
_CAPABILITIES = {"tools": {}}
_TOOL = {
    "name": "translate_source",
    "title": "Translate source to Blood",
    "description": (
        "Translate one inline source file into editable Blood. Returns code, function locations "
        "and reasons for skips. Check partial and missing before using the result. "
        "For missing names, available may list exact names and lines. Retry with the intended name in functions. "
        "Static only. No source execution, compiler, network or project access."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "source": {"type": "string", "minLength": 1, "description": "Source text up to 64 KiB UTF-8."},
            "language": {"type": "string", "enum": list(LANGUAGES)},
            "functions": {"type": "array", "items": {"type": "string"},
                          "description": "Select functions by name, including their local helpers."},
            "app": {"type": "boolean", "description": "Translate Python stdin or a self-contained Python/JS/TS command with positional arguments."},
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
    # Modern requests can belong to different clients. Never share a result cache here.
    try:
        report, encoded = translate(args)
        failed = not report["emitted"] or bool(report["missing"])
    except Problem as exc:
        report = {"status": "blocked", "reason": str(exc)[:512]}
        encoded = wire(report)
        failed = True
    return {"content": [{"type": "text", "text": encoded.decode()}],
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


def _handle(line, initialized):
    """Keep client payloads scoped to this request, even while waiting for stdin."""
    if not line:
        return None, _error(-32600, "Message exceeds 512 KiB. Send a smaller snippet."), initialized
    try:
        req = parse(line.decode("utf-8"), "JSON-RPC")
    except (Problem, UnicodeError):
        return None, _error(-32700, "Expected one UTF-8 JSON object per line"), initialized
    if (not isinstance(req, dict) or req.get("jsonrpc") != "2.0"
            or not isinstance(req.get("method"), str)
            or "id" in req and type(req["id"]) not in (int, str)):
        return None, _error(-32600, "Invalid JSON-RPC request"), initialized
    if "id" not in req:
        return None, None, initialized  # Never run a tool or reply to a notification.
    ident, params = req["id"], req.get("params", {})
    if not isinstance(params, dict):
        return ident, _error(-32602, "params must be an object"), initialized
    try:
        reply = _request(req["method"], params, initialized)
    except Exception:  # A parser fault must not disclose local paths or poison the next request.
        reply = _error(-32603, "Translation failed internally. Reduce the snippet and retry.")
    return ident, reply, initialized or (req["method"] == "initialize" and "result" in reply)


def serve() -> int:
    """Process one bounded JSON-RPC message per line until the client closes stdin."""
    initialized = False
    incoming, outgoing = sys.stdin.buffer, sys.stdout.buffer
    while (line := read_frame(incoming)) is not None:
        ident, reply, initialized = _handle(line, initialized)
        if reply is not None:
            outgoing.write(wire({"jsonrpc": "2.0", "id": ident, **reply}) + b"\n")
            outgoing.flush()
        del line, ident, reply
    return 0
