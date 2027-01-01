"""Observe only the intended Rust function, preserving the original source."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.rust_probes import instrument
from blood_anything.translate import lower_snippet


def observed(source, *names):
    units, report, _ = lower_snippet("snippet.rs", source.encode(), functions=names)
    assert report["exports"] == len(names), report
    return instrument(source, units[0][2], "BA123")


class RustProbes(unittest.TestCase):
    def test_exact_position_for_recursion_with_comments_and_test_names(self):
        source = '''const NOTE: &str = r#"fn fee(n: i32) -> i32 { }"#;
// λ { turns into a different UTF-8 offset
fn other(n: i32) -> i32 { n } #[inline] pub fn fee(mut n: i32) -> i32 /* { /* } */ */
{ if n <= 0 { return n; } n -= 1; fee(n) + 1 }
#[cfg(test)] mod tests { #[test] fn fee() { assert_eq!(super::fee(3), 3); } }
'''.replace("\n", "\r\n")
        copy = observed(source, "fee")
        left, right = source.split("{ if n")
        self.assertTrue(copy.startswith(left + "{ { use ::std::io::Write as _;"))
        self.assertTrue(copy.endswith(" if n" + right))
        self.assertEqual(copy.count("BA123fee"), 1)
        self.assertEqual(copy.count("\n"), source.count("\n"))
        self.assertIn('"BA123fee [{:?}]", n)', copy)

    def test_mixed_types_and_zero_arity_on_one_line(self):
        source = ("pub fn accept(data: &[u8], s: &str, n: u8, a: isize, b: usize, ok: bool) -> bool { ok } "
                  "pub fn zero() -> i32 { 0 }")
        copy = observed(source, "zero", "accept")
        self.assertIn('"BA123accept [{:?},{:?},{:?},{:?},{:?},{:?}]", data, '
                      '::std::primitive::str::as_bytes(s), n, a, b, ok)', copy)
        self.assertIn('"BA123zero []")', copy)
        self.assertIn("::std::primitive::isize, ::std::primitive::usize", copy)
        self.assertEqual(copy.count("::std::io::stderr().lock()"), 2)
        self.assertEqual(copy.count("::std::process::exit(74)"), 2)
        self.assertNotIn("\n", copy)

    def test_macro_cannot_silently_substitute_a_different_width(self):
        source = "macro_rules! alias { () => { type i32 = i16; } } alias!(); pub fn fee(n:i32)->i32 { n }"
        self.assertIn("let _: fn(::std::primitive::i32) -> _ = self::fee;", observed(source, "fee"))

    def test_substitution_removes_only_the_selected_body_and_keeps_the_test(self):
        text = """#![deny(warnings)]
pub fn fee(mut n:i32)->i32 {
    if n < 1 { return 0; }
    n += 5;
    n
}
#[test] fn weak() { assert!(fee(92) > 0); }
"""
        units, _, _ = lower_snippet("snippet.rs", text.encode(), functions=["fee"])
        copy = instrument(text, units[0][2], "BA456", mode="native")
        self.assertNotIn("n += 5", copy)
        self.assertIn("call_port_fee(n)", copy)
        self.assertIn("process::exit(75)", copy)
        self.assertIn("#[test] fn weak() { assert!(fee(92) > 0); }", copy)

    def test_declines_ambiguous_or_unreadable_bindings(self):
        exports = {"fee": dict(origin="fee", params=["i32"], result="i32", symbol="port_fee")}
        fn = "fn fee(n:i32)->i32 { n }"
        for source in ("const " + fn, "#[cfg(test)] " + fn, fn + fn,
                       fn + " type i32 = i16;", "use crate::Cost as i32; " + fn,
                       fn.replace("n:i32", "_:i32"), fn.replace("n:i32", "n:Amount"),
                       fn.replace("n:i32", "n:i64"), fn.replace("fee", "different")):
            with self.subTest(source=source), self.assertRaises(Problem):
                instrument(source, exports, "BA1")
        with self.assertRaisesRegex(Problem, "marker"):
            instrument(fn, exports, 'A"{}')
        with self.assertRaisesRegex(Problem, "top-level"):
            observed("pub mod child { pub fn fee(n:i32) -> i32 { n } }", "child__fee")
        with self.assertRaisesRegex(Problem, "unsupported Rust test input"):
            observed("pub fn fee(n:f64) -> f64 { n }", "fee")
