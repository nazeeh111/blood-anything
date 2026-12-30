"""Exercise the actual stdio transport without a compiler, SDK or network."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from blood_anything.snippet import LANGUAGES, snippet

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
PREFIX = "io.modelcontextprotocol/"
META = {PREFIX + "protocolVersion": MODERN, PREFIX + "clientCapabilities": {}}
INIT = {"protocolVersion": LEGACY, "clientInfo": {"name": "trial", "version": "1"}, "capabilities": {}}


def rpc(ident, method, **params):
    request = dict(jsonrpc="2.0", id=ident, method=method, params=params)
    return json.dumps(request, ensure_ascii=False).encode()


def call(ident, args):
    return rpc(ident, "tools/call", name="translate_source", arguments=args, _meta=META)


class Stdio(unittest.TestCase):
    def exchange(self, *messages):
        with TemporaryDirectory(prefix="ba-stdio-") as work:
            p = subprocess.run([SRC.parent / "bin/blood-anything", "mcp"], cwd=work,
                               input=b"\n".join(messages) + b"\n", capture_output=True, timeout=180)
            self.assertEqual(p.returncode, 0, p.stderr[:500])
            self.assertEqual(p.stderr, b"")
            self.assertEqual(list(Path(work).iterdir()), [])
            return [json.loads(line) for line in p.stdout.splitlines()]

    def test_legacy_session_never_runs_original(self):
        source = ("open('should-never-exist', 'w').close()\nraise RuntimeError('never run me')\n"
                  "def double(x): return x + x\ndef total(n): return double(n) + 1\n")
        args = dict(language="python", source=source, functions=["total"])
        responses = self.exchange(
            rpc(1, "initialize", **INIT),
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}',
            rpc(2, "tools/list"), rpc("test", "tools/call", name="translate_source", arguments=args),
            b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"translate_source"}}',
            rpc(3, "ping"))
        self.assertEqual([r["id"] for r in responses], [1, 2, "test", 3])
        hello, listing, answer, ping = [r["result"] for r in responses]
        self.assertEqual(hello["protocolVersion"], LEGACY)
        self.assertEqual(hello["capabilities"], {"tools": {}})
        self.assertEqual(ping, {})
        tool, = listing["tools"]
        self.assertEqual(tool["name"], "translate_source")
        self.assertEqual(tool["inputSchema"]["properties"]["language"]["enum"], list(LANGUAGES))
        self.assertFalse(tool["inputSchema"]["additionalProperties"])
        self.assertFalse(answer["isError"])
        self.assertEqual(answer["structuredContent"], snippet(**args))
        report = json.loads(answer["content"][0]["text"])
        self.assertEqual(answer["structuredContent"], report)
        self.assertEqual((report["status"], report["emitted"], report["exports"]), ("emitted", 2, 1))
        self.assertEqual(set(report["code"]), {"package.blood", "port.blood"})

    def test_modern_metadata_is_checked_on_each_request(self):
        source = "pub fn square(n: i32) -> i32 { n * n }"
        discover, tool, missing, wrong, malformed, listing = self.exchange(
            rpc(1, "server/discover", _meta=META),
            call(2, dict(language="rust", source=source)), rpc(3, "tools/list"),
            rpc(4, "server/discover", _meta={**META, PREFIX + "protocolVersion": "2099-01-01"}),
            rpc(5, "ping", _meta={PREFIX + "protocolVersion": MODERN}), rpc(6, "tools/list", _meta=META))
        self.assertEqual(discover["result"]["supportedVersions"], [MODERN, LEGACY])
        for response in (discover, listing):
            self.assertEqual(response["result"]["cacheScope"], "public")
            self.assertGreaterEqual(response["result"]["ttlMs"], 0)
        self.assertNotIn("cacheScope", tool["result"])
        for response in (discover, listing, tool):
            result = response["result"]
            self.assertEqual(result["resultType"], "complete")
            self.assertEqual(result["_meta"][PREFIX + "serverInfo"]["name"], "blood-anything")
        self.assertIn("v_n * v_n", tool["result"]["structuredContent"]["code"]["port.blood"])
        self.assertEqual([r["error"]["code"] for r in (missing, wrong, malformed)], [-32602, -32022, -32602])
        self.assertEqual(wrong["error"]["data"]["supported"], [MODERN, LEGACY])

    def test_app_preview_infers_typed_lines_without_consuming_another_message(self):
        source = "def fits(text, n): return len(text) <= n\nprint(fits(input(), int(input())))"
        reply, ping = self.exchange(call(1, {"language": "python", "source": source, "app": True}),
                                    rpc(2, "ping", _meta=META))
        data = reply["result"]["structuredContent"]
        self.assertEqual((data["kind"], data["status"], data["exports"]), ("app", "emitted", 0))
        self.assertEqual(data["hints"], {"fits": ["str", "i32"]})
        self.assertIn("ba_codepoints(lines[0])", data["code"]["port.blood"])
        self.assertEqual(ping["id"], 2)
        self.assertNotIn("error", ping)

    def test_inline_examples_are_type_hints_only(self):
        private = "π👩‍💻-private-example"
        source = "export function score(text, enabled){ return enabled ? text.length : 0; }"
        example = {"function": "score", "inputs": [[private, True], ["", False]]}
        base = dict(language="javascript", source=source)
        invalid = [
            None, [], "/tmp/data.json", [dict(example, inputs=[])],
            [dict(example, path="/tmp/data.json")], [dict(example, function="unknown")],
            [dict(example, function=private, inputs=[None])],
            [dict(example, function="private_example_name", inputs=[None])],
            [dict(example, inputs=[[private, True], [1, False]])],
            [dict(example, inputs=[[True, private]])],
            [dict(example, inputs=[[private]])], [dict(example, inputs=[["é" * 32768, True]])],
        ]
        listing, *blocked, valid = self.exchange(
            rpc(1, "tools/list", _meta=META),
            *(call(i, dict(base, examples=bad)) for i, bad in enumerate(invalid, 2)),
            call(20, dict(language="python", source="def f(n): return n\nprint(f(int(input())))",
                          app=True, examples=[{"function": "f", "inputs": [[1]]}])),
            call(21, dict(base, examples=[example])))
        tool, = listing["result"]["tools"]
        self.assertIn("examples", tool["inputSchema"]["properties"])
        for reply in blocked:
            self.assertTrue(reply["result"]["isError"])
            self.assertEqual(reply["result"]["structuredContent"]["status"], "blocked")
        self.assertNotIn(private, json.dumps([*blocked, valid], ensure_ascii=False))
        self.assertNotIn("private_example_name", str(blocked))
        result = valid["result"]
        self.assertFalse(result["isError"])
        report = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), report)
        self.assertEqual(report["files"][0]["functions"][0]["params"], ["utf16", "bool"])
        self.assertEqual(report["status"], "emitted")
        self.assertIn("v_enabled: bool", report["code"]["port.blood"])
        self.assertIn("UTF-16LE", report["code"]["port.blood"])

    def test_no_files_or_commands_and_clear_diagnostics(self):
        args = dict(language="python", source="def keep(x): return x")
        invalid = [{**args, "path": "../secret.py"}, {**args, "verify": True},
                   {**args, "functions": "keep"}, {**args, "app": 1},
                   {**args, "source": "é" * 33000}, {"language": "python"}]
        replies = self.exchange(*(call(i, arg) for i, arg in enumerate(invalid)),
                                call(8, {**args, "functions": ["absent"]}),
                                call(9, {**args, "source": args["source"] + "\ndef no(x): return x.upper()"}),
                                call(10, {**args, "source": args["source"] + "\nprint(keep(int(input())))",
                                          "app": True}))
        for response in replies[:-3]:
            self.assertTrue(response["result"]["isError"])
            self.assertTrue(response["result"]["structuredContent"]["reason"])
        self.assertEqual(replies[-3]["result"]["structuredContent"]["missing"], ["absent"])
        self.assertTrue(replies[-3]["result"]["isError"])
        partial = replies[-2]["result"]["structuredContent"]
        self.assertTrue(partial["partial"])
        self.assertEqual(partial["blocked"], 1)
        self.assertIn("pub fn main()", replies[-1]["result"]["structuredContent"]["code"]["port.blood"])

    def test_missing_selector_offers_exact_names_without_changing_the_translation(self):
        source = ("raise RuntimeError('never execute')\n"
                  "def quoted(n): return n.upper()\n"
                  + "".join(f"def item{i}(x): return x + {i}\n" for i in range(8))
                  + "def quote(n): return n * 314159\n")
        args = dict(source=source, language="python")
        absent, mixed, other = self.exchange(
            call(1, dict(args, functions=["qoute"])),
            call(2, dict(args, functions=["qoute", "item0"])),
            call(3, dict(language="rust", source="pub fn sum(n: i32) -> i32 { n+1 }", functions=["sun"])))
        for answer in (absent, mixed):
            result = answer["result"]
            data = result["structuredContent"]
            self.assertTrue(result["isError"])
            self.assertEqual(data, json.loads(result["content"][0]["text"]))
            self.assertEqual(data["missing"], ["qoute"])
            self.assertEqual(len(data["available"]), 5)
            self.assertEqual(data["available"][0], {"name": "quote", "line": 11})
            self.assertNotIn("quoted", [row["name"] for row in data["available"]])
            self.assertNotIn("314159", str(result))
        self.assertEqual(absent["result"]["structuredContent"]["code"], {})
        self.assertIn("port_item0", data["code"]["port.blood"])
        self.assertNotIn("item0", [row["name"] for row in data["available"]])
        self.assertEqual(other["result"]["structuredContent"]["available"], [{"name": "sum", "line": 1}])
        retry, = self.exchange(call(4, dict(args, functions=[data["available"][0]["name"]])))
        self.assertFalse(retry["result"]["isError"])
        self.assertIn("port_quote", retry["result"]["structuredContent"]["code"]["port.blood"])

    def test_framing_recovers_without_echoing_private_input(self):
        messages = [b"not-json", b"\xff", b"[]", b'{"jsonrpc":"2.0","method":"ping","id":false}',
                    b'x' * (530 * 1024), rpc(2, "shell", _meta=META),
                    rpc(3, "tools/call", name="run", arguments={"command": "do not echo"}, _meta=META),
                    call(4, ["not an object"]), rpc(5, "ping", _meta=META)]
        replies = self.exchange(*messages)
        self.assertEqual([r["error"]["code"] for r in replies[:-1]],
                         [-32700, -32700, -32600, -32600, -32600, -32601, -32602, -32602])
        self.assertNotIn("do not echo", str(replies))
        self.assertEqual(replies[-1]["result"]["resultType"], "complete")
