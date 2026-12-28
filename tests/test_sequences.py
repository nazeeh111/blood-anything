"""Unicode code points, list ownership and index behavior in generated Blood."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.translate_emit import emit
from blood_anything.translate_py import parse


def compile_function(source):
    fn, = parse(source, "library.py")
    return emit(fn, {fn.name: fn}, {fn.name: "port_" + fn.name}, "python")


class Sequences(unittest.TestCase):
    def test_upstream_variants_use_local_rows(self):
        path = ROOT / "examples/distance/upstream/levenshtein_distance.py"
        fns = parse(path.read_text(), path.name)
        symbols = {f.name: f for f in fns}
        names = {name: "port_" + name for name in symbols}
        for name in ("levenshtein_distance", "levenshtein_distance_optimized"):
            code = emit(symbols[name], symbols, names, "python")
            self.assertIn("Vec.with_capacity<i32>", code)
            self.assertIn("std.bytes.load_u32_le", code)
            self.assertIn("move v_current_row", code)
            self.assertNotIn("if index", code)

    def test_reassigned_enumerate_index_still_counts_from_end(self):
        code = compile_function("""
def last(word: str) -> int:
    for i, c in enumerate(word):
        i = -1
        return ord(word[i])
    return 0
""")
        self.assertIn("if index < 0", code)
        self.assertIn("std.bytes.load_u32_le", code)

    def test_character_identity_and_arithmetic(self):
        code = compile_function("""
def score(text: str):
    total = 0
    for c in text:
        total = total + (c == '🦀')
    return total
""")
        self.assertIn("129408i32", code)
        self.assertIn("1i32", code)
        self.assertIn("4u64", code)

    def test_reject_alias_use_after_move_or_wrong_element_type(self):
        for source in (
            "a = [1]\nb = a\nb.append(3)\nreturn a[0]",
            "a = [1]\nfor i in range(n):\n b = [2]\n a = b\n b.append(3)\nreturn a[0]",
            "a = [1.5]\nreturn a[0]",
            "a = [1]\nif n:\n b = [2]\n a = b\nreturn a[0]",
            "return text[0]",
            "return 1 if text[0] == 65 else 0",
            "return ord(n)",
        ):
            with self.subTest(source=source), self.assertRaises(Problem):
                compile_function("def demo(text: str, n: int) -> int:\n " + source.replace("\n", "\n "))


if __name__ == "__main__":
    unittest.main()
