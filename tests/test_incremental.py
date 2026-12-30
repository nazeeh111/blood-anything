"""Byte parity, fallback and actual work avoided on the persistent Python path."""
from collections import OrderedDict
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything import engine, translate, translate_py
from blood_anything.core import parse, wire
from blood_anything.incremental import MAX_FUNCTIONS, PythonEdits
from blood_anything.snippet import snippet


BASE = """def fee(x: int) -> int: return x + 1
def top(x): return fee(x) + 3
def other(x): return x * 7
def final(x): return top(x) - 1
def stable(x): return x % 9
"""


class Incremental(unittest.TestCase):
    def setUp(self):
        self.cache = PythonEdits()

    def same(self, source, **options):
        args = dict(language="python", source=source, **options)
        expected = snippet(**args)
        frame = wire(dict(id=73, **args))
        result = engine._reply(frame, OrderedDict(), self.cache)
        self.assertEqual(result, wire(dict(version=1, ok=True, id=73, result=expected)))
        return expected

    def lowered(self, source):
        with patch.object(translate_py, "_function", wraps=translate_py._function) as lower:
            engine._reply(wire(dict(id=2, language="python", source=source)), OrderedDict(), self.cache)
        return [c.args[0].name for c in lower.call_args_list]

    def test_transitive_callers_and_new_dependency(self):
        self.same(BASE)
        edited = BASE.replace("x + 1", "x * 5")
        self.assertEqual(self.lowered(edited), ["fee", "top", "final"])
        self.same(edited)
        linked = edited.replace("x * 5", "other(x) - 3")
        self.assertEqual(self.lowered(linked), ["fee", "top", "other", "final"])
        self.same(linked)
        self.assertEqual(self.lowered(linked.replace("% 9", "% 3")), ["stable"])

    def test_inference_recursion_and_component_refusal(self):
        for edit in (
            BASE, BASE.replace("x + 1", "x > 0"),
            BASE.replace("x + 1", "x / 10"), BASE.replace("fee(x: int)", "fee(x: int, y: int)"),
            BASE.replace("fee(x) + 3", "unknown(x)"), BASE.replace("x * 7", "x / 2"),
            BASE.replace("x % 9", "x if x <= 1 else stable(x - 1)"),
            BASE.replace("x + 1", "x + other(x)"), BASE,
        ):
            self.same(edit)

    def test_globals_shadowing_and_changed_locations(self):
        self.same(BASE)
        for source in (
            "# coding: latin-1\n" + BASE, "# 🧶\n" + BASE,
            BASE.replace("x * 7", "x * 7  # 🧶"), BASE.replace("\n", "\r\n"),
            BASE.replace("x + 1", "x + SCALE") + "SCALE = 9\n",
            "SCALE = 4\n" + BASE.replace("x + 1", "x + SCALE"),
            BASE.replace("def other", "@cache\ndef other"),
            BASE.replace("def other", "def _other"), BASE.replace("other", "fee"),
            BASE.replace("return x * 7", "global top; return x * 7"),
            BASE.replace("return x * 7", "return (fee := x * 7)"),
            BASE.replace("return x * 7", "return x\\\n        * 7"), BASE.replace("return x * 7", "break"),
            BASE.replace("x % 9", "x %"), BASE.replace("fee(x: int)", "fee(x: int, x: int)"),
            BASE.replace("fee(x: int)", "fee(x: int=2)"), BASE.replace("fee", "abs"),
            BASE.replace("fee", "abs").replace("x * 7", "abs(x) * 7"),
            BASE.replace("fee", "abs").replace("x * 7", "abs(x) - 7"),
        ):
            with self.subTest(source=source[:35]):
                self.same(source)

    def test_other_requests_keep_the_normal_translator(self):
        self.same(BASE)
        self.same(BASE, functions=["top"])
        self.same(BASE, functions=["stable"], examples=[{"function": "stable", "inputs": [[7]]}])
        self.same(BASE + "print(fee(int(input())))\n", app=True)
        body = "def charge(x): return x * 2\n"
        data = wire(dict(id=1, language="ruby", source="def test(x)\n x - 2\nend\n"))
        self.assertEqual(engine._reply(data, OrderedDict(), self.cache),
                         engine._reply(data, OrderedDict()))
        self.same(body)
        self.assertEqual(self.lowered(BASE.replace("x * 7", "x - 15")), ["other"])

    def test_do_not_cache_private_source_or_oversize_modules(self):
        self.same(BASE + "# SECRET PASTED VALUE")
        self.assertNotIn("SECRET PASTED VALUE", repr(self.cache.__dict__))
        with patch.object(translate, "lower_snippet", wraps=translate.lower_snippet) as lower:
            frame = wire(dict(id=1, language="python", source=BASE + "# comment"))
            answer = parse(engine._reply(frame, OrderedDict(), self.cache))
            self.assertTrue(answer["ok"])
            lower.assert_not_called()
        other = PythonEdits()
        many = "".join(f"def cost{i}(n): return n + {i}\n" for i in range(MAX_FUNCTIONS + 1))
        frame = wire(dict(id=1, language="python", source=many))
        self.assertTrue(parse(engine._reply(frame, OrderedDict(), other))["ok"])
        self.assertFalse(other.entries)

    def test_recursion_boundary_matches_cold_worker_on_miss_and_edit(self):
        # This boundary depends on Python and the test runner's current stack.
        def probe(depth):
            source = BASE.replace("x * 7", "-" * depth + "x")
            frame = wire(dict(id=1, language="python", source=source))
            expected = engine._reply(frame, OrderedDict())
            for edits in (PythonEdits(), self.cache):
                self.assertEqual(engine._reply(frame, OrderedDict(), edits), expected, depth)
            return not parse(expected)["result"]["partial"]

        self.assertTrue(probe(1))
        low, high = 1, 350
        while high - low > 1:
            mid = (low + high) // 2
            if probe(mid):
                low = mid
            else:
                high = mid
        self.assertTrue(probe(low))

    def test_48_distinct_edits_match_cold_translations(self):
        functions = [f"def quote_{i}(x): return {i} * x + 7\n" for i in range(12)]
        for edit in range(48):
            position = (edit * 7) % len(functions)
            functions[position] = f"def quote_{position}(x): return x * {position} - {edit}\n"
            self.same("".join(functions))


if __name__ == "__main__":
    unittest.main()
