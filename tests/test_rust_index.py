"""Rust byte enumeration lowers to a usize range and a single indexed read."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.translate_emit import emit
from blood_anything.translate_rust import parse


INDEXED = """
pub fn position(data: &[u8]) -> usize {
    for (i, &b) in data.iter().enumerate() {
        if b == b':' { return i; }
    }
    data.len()
}

pub fn weighted(data: &[u8]) -> u64 {
    let mut sum = 0u64;
    for (i, b) in data.iter().copied().enumerate() {
        if b == 0 { continue; }
        sum += (i as u64 + 1) * u64::from(b);
    }
    sum
}

pub fn text_weight(s: &str) -> usize {
    let mut sum: usize = 0;
    for (i, b) in s.bytes().enumerate() {
        sum += (i + 1) * (b as usize);
    }
    sum
}
"""


def render(source):
    fn, = parse(source, "index.rs")
    return emit(fn, {}, {fn.name: fn.name}, "rust")


class RustIndex(unittest.TestCase):
    def test_one_range_and_byte_read_per_loop(self):
        functions = parse(INDEXED, "index.rs")
        self.assertEqual([f.name for f in functions], ["position", "weighted", "text_weight"])
        for fn in functions:
            code = emit(fn, {}, {fn.name: fn.name}, "rust")
            self.assertIn("for v_i in 0u64..", code)
            self.assertEqual(code.count("[v_i].to_i32()"), 1)

    def test_shared_references_and_utf8_views_match_explicit_indexing(self):
        expected = render("""fn text_weight(s: &str) -> usize {
            let mut sum: usize = 0;
            for i in 0..s.len() {
                let b = s.as_bytes()[i];
                sum += (i + 1) * (b as usize);
            }
            sum
        }""")
        for pattern, source, read in (("b", "s.bytes()", "b"),
                                      ("b", "s.as_bytes().iter()", "*b"),
                                      ("&b", "s.as_bytes().into_iter()", "b"),
                                      ("b", "view.iter().cloned()", "b")):
            with self.subTest(source=source):
                code = render(f"""fn text_weight(s: &str) -> usize {{
                    let view = s.as_bytes();
                    let mut sum: usize = 0;
                    for (i, {pattern},) in {source}.enumerate() {{
                        sum += (i + 1) * ({read} as usize);
                    }}
                    sum
                }}""")
                self.assertEqual(code, expected)

    def test_bindings_shadow_after_resolving_source_and_do_not_escape(self):
        code = render("""fn score(data: &[u8]) -> usize {
            let mut sum = 0;
            for (data, &b) in data.iter().enumerate() { sum += data * b as usize; }
            for (i, _) in data.iter().enumerate() { sum += i; }
            sum
        }""")
        self.assertIn("for v_data_1 in 0u64..v_data.len()", code)
        self.assertIn("v_data[v_data_1]", code)
        self.assertIn("for v_i in 0u64..v_data.len()", code)
        self.assertNotIn("v_data[v_i]", code)

    def test_ignored_position_keeps_direct_iteration(self):
        source = """fn zeros(data: &[u8]) -> usize {
            let mut n = 0;
            for (_, &b) in data.iter().enumerate() { if b == 0 { n += 1; } }
            n
        }"""
        self.assertEqual(render(source), render(source.replace("(_, &b) in data.iter().enumerate()", "&b in data")))

    def test_unsupported_patterns_decline_only_the_affected_function(self):
        for clause in ("(i, &b) in data.iter()", "(i, &b) in data.iter().copied().enumerate()",
                       "(i, b) in data.iter().enumerate()", "(b, &b) in data.iter().enumerate()",
                       "(i, b) in data.iter().enumerate().rev()", "(i, b) in data.iter().enumerate(1)",
                       "(i, &b) in data.enumerate()", "(i, b) in 0..data.len()",
                       "b in data.iter().enumerate()"):
            with self.subTest(clause=clause):
                bad, good = parse(f"""fn f(data: &[u8]) -> usize {{
                    for {clause} {{ return b as usize; }} 0
                }}
                fn ok() -> usize {{ 1 }}""", "lib.rs")
                self.assertTrue(bad.reason)
                self.assertFalse(bad.body)
                self.assertFalse(good.reason)
