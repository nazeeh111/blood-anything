"""Check text lowering without invoking Blood. scripts/check_search.py replays both targets."""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from check_search import SOURCE, probes

from blood_anything.core import Problem
from blood_anything.translate_emit import emit
from blood_anything.translate_py import parse
from blood_anything.translate_text import _SPACE


def render(source, hints=None):
    functions = parse(source, "search.py", hints=hints)
    symbols = {f.name: f for f in functions}
    names = {name: "ba_" + name for name in symbols}
    return {fn.name: emit(fn, symbols, names, "python") for fn in functions}


class TextSearch(unittest.TestCase):
    def test_replay_inputs_and_reference_results(self):
        functions = render(SOURCE)
        namespace = {}
        exec(SOURCE, namespace)  # noqa: S102 - fixed test fixture, never user input
        rows, expected = probes()
        self.assertEqual(functions.keys(), rows.keys())
        for name, calls in rows.items():
            with self.subTest(function=name):
                actual = [namespace[name](*row) for row in calls]
                self.assertEqual(json.dumps(actual), json.dumps(expected[name]))
                kind = "bool" if type(actual[0]) is bool else "i32"
                self.assertIn(f"-> {kind} ", functions[name])

    def test_case_specialization_and_nested_calls(self):
        source = """def locate(s, t):
    pos = s.find(t)
    return pos + s.count(t) if t in s and not s.endswith(t) else -1
"""
        code = render(source, {"locate": ["str", "str"]})["locate"]
        self.assertIn("let v_pos: i32", code)
        self.assertIn("std.bytes.ends_with(v_s, v_t)", code)
        self.assertIn(" / 4u64).to_i32()", code)
        self.assertIn("std.num.max(v_t.len(), 4u64)", code)
        self.assertGreaterEqual(code.count("+= 4u64"), 3)
        with self.assertRaises(Problem):
            render(source)

    def test_literal_bytes_and_alignment(self):
        needle = '"\\\n}) // 😀\0e\u0301'
        for expr in (f"s.startswith({needle!r})", f"s.endswith({needle!r})", f"{needle!r} == s",
                     f"{needle!r} not in s", f"s.find({needle!r})", f"s.count({needle!r})"):
            with self.subTest(expr=expr):
                code = render(f"def f(s: str): return {expr}")["f"]
                self.assertNotIn("}) //", code)
                raw, = re.findall(r'b"((?:\\x[0-9a-f]{2})*)"', code)
                self.assertEqual(bytes.fromhex(raw.replace("\\x", "")), needle.encode("utf-32-le"))
        for expr in ("'A' in s", "s.count('A')", "s.find('A')"):
            code = render(f"def f(s: str): return {expr}")["f"]
            self.assertIn("+= 4u64", code)
            self.assertIn(r'b"\x41\x00\x00\x00"', code)

    def test_unchanged_character_comparisons_and_helper_resolution(self):
        code = render("""
def __text_find(x: int): return x > 0
def char(s: str):
    for c in s:
        if c == 'A': return s[0] == '😀'
    return False
def whole(s: str): return s == 'A'
def collision(s: str): return __text_find(s.find('A'))
""")
        self.assertIn("65i32", code["char"])
        self.assertIn("128512i32", code["char"])
        self.assertNotIn("std.bytes.eq", code["char"])
        self.assertIn("std.bytes.eq(v_s,", code["whole"])
        self.assertEqual(code["collision"].count("ba___text_find("), 1)
        self.assertIn("-> bool", code["collision"])

    def test_all_whitespace_scalars(self):
        actual = {cp for lo, hi in _SPACE for cp in range(lo, hi + 1)}
        self.assertEqual(actual, {i for i in range(sys.maxunicode + 1) if chr(i).isspace()})

    def test_unsupported_inputs_do_not_emit(self):
        for expr in ("s.find()", "s.count(t, 0)", "s.startswith(('A', 'B'))", "s.endswith(suffix=t)",
                     "s.find(t[0])", "s.find(None)", "s.count(d)", "s.find(4)", "d.find(s)",
                     "s[0] == 'ab'", "s[0] == t", "d == s", "3 in s", "s in d", "s < t",
                     "s == t == 'hello'", "s.split()", "len(s.split(' '))", "len(s.split(maxsplit=3))",
                     "len(d.split())", "s.strip().find(t)", r"s.find('\ud800')", r"'\udfff' in s",
                     "__text_count(s, t)", "s.rfind(t)", "s.startswith(*t)"):
            with self.subTest(expr=expr), self.assertRaises(Problem):
                render(f"def f(s: str, t: str, d: bytes): return {expr}")
        for source in ("len = 0\ndef f(s: str): return len(s.split())",
                       "def f(s: str):\n return len(s.split())\n len = 1"):
            with self.assertRaisesRegex(Problem, "shadowed len"):
                render(source)


if __name__ == "__main__":
    unittest.main()
