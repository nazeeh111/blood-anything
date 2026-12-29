"""Exercise the persistent translator without a compiler or network."""
import json
import select
import subprocess
import sys
import unittest
from collections import OrderedDict
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything import engine, mcp
from blood_anything.core import Problem, wire
from blood_anything.snippet import snippet
from blood_anything.translate import lower

BASE = {"language": "python", "source": "def twice(x): return x + x"}


class Worker(unittest.TestCase):
    def exchange(self, *lines, server=engine):
        source = BytesIO(b"\n".join(lines))
        out = BytesIO()
        with patch.object(server, "sys", SimpleNamespace(
                stdin=SimpleNamespace(buffer=source), stdout=SimpleNamespace(buffer=out))):
            self.assertEqual(server.serve(), 0)
        self.assertTrue(out.getvalue().endswith(b"\n"))
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_cli_replies_before_eof_and_handles_multiple_requests(self):
        with TemporaryDirectory() as work, subprocess.Popen(
                [ROOT / "bin/blood-anything", "serve"], cwd=work, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                for ident in (0, 'a\n"雪', -1):
                    child.stdin.write(wire(dict(BASE, id=ident)) + b"\n")
                    child.stdin.flush()
                    self.assertTrue(select.select([child.stdout], [], [], 90)[0], "missing flushed reply")
                    self.assertEqual(child.stdout.readline(), wire({"version": 1, "id": ident, "ok": True,
                                                                      "result": snippet(**BASE)}) + b"\n")
                child.stdin.close()
                self.assertEqual(child.wait(timeout=30), 0)
                self.assertEqual(child.stderr.read(), b"")
                self.assertEqual(child.stdout.read(), b"")
                self.assertFalse(list(Path(work).iterdir()))
            finally:
                if child.poll() is None:
                    child.kill()

    def test_mixed_inputs_match_independent_translations(self):
        inputs = [BASE, dict(BASE, source=BASE["source"] + "\ndef bad(x): return x.upper()"),
                  dict(BASE, functions=["absent"]), dict(BASE, source="def x(:"),
                  dict(BASE, source=BASE["source"] + "\nprint(twice(int(input())))", app=True),
                  {"language": "javascript", "source": "console.log(12 * 3);", "app": True},
                  {"language": "rust", "source": "pub fn twice(x: i32) -> i32 { x + x }"},
                  dict(BASE, examples=[{"function": "twice", "inputs": [[1]]}]), BASE]
        replies = self.exchange(*(wire(dict(args, id=i, version=1)) for i, args in enumerate(inputs)))
        self.assertEqual(replies, [{"version": 1, "id": i, "ok": True, "result": snippet(**args)}
                                   for i, args in enumerate(inputs)])

    def test_bad_frames_and_private_data_recover_at_next_line(self):
        private = "PRIVATE_912x"
        frames = [b"\xff", b"not JSON", b"", b"[]", b'{"id":1,"id":2}', b"[" * 10000,
                  b'{"id":"\\ud800"}', b"x" * (engine.MAX_FRAME_BYTES * 2) + wire(dict(BASE, id=888)),
                  wire(dict(BASE, id=True)), wire(BASE), wire(dict(BASE, id=4, version=True)),
                  wire(dict(BASE, id=5, path=private)), wire(dict(BASE, id=6, verify=True)),
                  wire(dict(BASE, id=7, examples=None)), wire(dict(BASE, id=8, app=1)),
                  wire(dict(BASE, id=9, examples=[{"function": private, "inputs": [[{}]]}])),
                  wire(dict(BASE, id=10, source=private * 7000)), wire(dict(BASE, id=11))]
        replies = self.exchange(*frames)
        self.assertEqual(len(replies), len(frames))
        self.assertTrue(all(not row["ok"] and "error" in row for row in replies[:-1]))
        self.assertEqual([row["id"] for row in replies], [None] * 10 + list(range(4, 12)))
        self.assertEqual(replies[7]["error"]["code"], "too_large")
        self.assertNotIn(private, str(replies))
        self.assertEqual(replies[-1]["result"], snippet(**BASE))

    def test_frame_limit_includes_the_delimiter(self):
        line = wire(dict(BASE, id=3))
        first, second, third = self.exchange(line.ljust(engine.MAX_FRAME_BYTES - 1),
                                              line.ljust(engine.MAX_FRAME_BYTES), wire(dict(BASE, id=4)))
        self.assertTrue(first["ok"])
        self.assertEqual(second["error"]["code"], "too_large")
        self.assertEqual(third["id"], 4)
        self.assertEqual(third["result"], first["result"])

    def test_cache_scope_bound_and_typed_examples(self):
        args = dict(BASE, source="def size(x): return len(x)\n# private_source",
                    examples=[{"function": "size", "inputs": [["private_value"]]}])
        with patch.object(engine, "_translate", wraps=engine._translate) as run:
            first, second = self.exchange(wire(dict(args, id=0)), wire(dict(args, id=1)))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(first["result"], second["result"])
            self.exchange(wire(dict(args, id=2)))
            self.assertEqual(run.call_count, 2)
            for _ in range(2):
                self.assertEqual(mcp._call(args)["structuredContent"], first["result"])
            self.assertEqual(run.call_count, 4)
        cache = OrderedDict()
        engine._reply(wire(dict(args, id=0)), cache)
        self.assertNotIn("private_", str(cache))
        for i in range(engine._CACHE_SIZE + 1):
            engine._reply(wire(dict(BASE, id=i, source=BASE["source"] + f"\n# {i}")), cache)
        self.assertEqual(len(cache), engine._CACHE_SIZE)
        self.assertTrue(all(isinstance(item, bytes) for item in cache.values()))
        typed = dict(BASE, source="def twice(x: int): return x + x")
        good, bad = self.exchange(*(wire(dict(typed, id=i, examples=[{"function": "twice", "inputs": [[value]]}]))
                                    for i, value in enumerate((1, True))))
        self.assertTrue(good["ok"])
        self.assertFalse(bad["ok"])

    def test_internal_error_is_private_and_never_cached(self):
        original = engine._translate
        with patch.object(engine, "_translate", side_effect=[RuntimeError("/private/fault"), original(**BASE)]):
            error, result = self.exchange(wire(dict(BASE, id=1)), wire(dict(BASE, id=2)))
        self.assertEqual(error["error"]["code"], "internal")
        self.assertNotIn("/private", str(error))
        self.assertEqual(result["result"], snippet(**BASE))

    def test_inline_uses_no_project_or_temporary_source_files(self):
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected read")), \
                patch.object(Path, "open", side_effect=AssertionError("unexpected open")), \
                patch("tempfile.mkdtemp", side_effect=AssertionError("unexpected workspace")):
            self.assertEqual(snippet(**BASE)["emitted"], 1)
            self.assertTrue(snippet("console.log(1)", "javascript", app=True)["code"])
            with self.assertRaisesRegex(Problem, "self-contained"):
                snippet("import { x } from './private.mjs'; console.log(x())", "javascript", app=True)

    def test_inline_package_matches_file_translation(self):
        for language, name, source, app in (
                ("python", "snippet.py", BASE["source"], False),
                ("python", "snippet.py", BASE["source"] + "\nprint(twice(int(input())))", True),
                ("javascript", "snippet.mjs", "console.log(12 * 3);", True),
                ("typescript", "snippet.mts", "export function f(x: number) { return x + 1 }", False)):
            with self.subTest(language=language, app=app), TemporaryDirectory() as work:
                path, out = Path(work) / name, Path(work) / "draft"
                path.write_bytes(source.encode())
                _, _, file_report = lower(path, out, app=app)
                inline = snippet(source, language, app=app)
                self.assertEqual(inline["sources"], file_report["sources"])
                for filename, text in inline["code"].items():
                    self.assertEqual(text.encode(), (out / "port" / filename).read_bytes())
                self.assertFalse({"selection", "sampling", "source_root"} & inline.keys())
                self.assertNotIn("generated_sha256", str(inline))


if __name__ == "__main__":
    unittest.main()
