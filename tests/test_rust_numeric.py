"""Lossless Rust integer and iterator lowering on independent source examples."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.runtime.call import arguments
from blood_anything.translate import _check_rows, _lower_modules
from blood_anything.translate_cases import cases, fresh_batches
from blood_anything.translate_emit import emit
from blood_anything.translate_oracle import _units
from blood_anything.translate_rust import parse


def render(source):
    functions = parse(source, "lib.rs")
    symbols = {f.name: f for f in functions}
    names = {name: "port_" + name for name in symbols}
    return {f.name: emit(f, symbols, names, "rust") for f in functions}


class RustNumeric(unittest.TestCase):
    def test_byte_argument_from_a_borrowed_slice_and_forward_reference(self):
        source = """
            pub fn digest(input: &[u8]) -> u64 {
                let mut bits = 0x8000_0000_0000_0001u64;
                for next in input {
                    bits = mix(bits, *next);
                }
                bits
            }
            fn mix(word: u64, part: u8) -> u64 {
                let x = word ^ (part as u64);
                x.wrapping_mul(0xff00_00ab).wrapping_add(x >> 7)
            }
        """
        digest, mix = parse(source, "lib.rs")
        self.assertEqual(mix.params, [("word", "u64"), ("part", "u32")])
        self.assertEqual(mix.rust_narrow, {"part": "u8"})
        code = render(source)
        self.assertIn("9223372036854775809u64", code[digest.name])
        self.assertIn("port_mix(v_bits, (v_next).to_u32())", code[digest.name])
        self.assertIn("assert(v_part <= 255u32)", code[mix.name])
        self.assertIn("v_word ^ (v_part).to_u64()", code[mix.name])
        self.assertIn("wrapping_mul(4278190251u64)", code[mix.name])
        self.assertIn("wrapping_add((v_x >> 7u64))", code[mix.name])

    def test_wrapping_is_selected_per_operation(self):
        for kind in ("u32", "i32", "u64", "i64"):
            with self.subTest(kind=kind):
                code = render(f"""fn delta(x: {kind}, y: {kind}) -> {kind} {{
                    x.wrapping_sub(y).wrapping_add(8).wrapping_mul(3) + 1
                }}""")["delta"]
                self.assertIn("wrapping_sub(v_y)", code)
                self.assertIn(f"wrapping_add(8{kind})", code)
                self.assertIn(f"wrapping_mul(3{kind}) + 1{kind}", code)

    def test_byte_parameters_and_results_retain_their_source_domain(self):
        code = render(r"""pub fn score(c: u8) -> u8 {
            match c {
                b'!'..=b'/' | b':'..=b'@' => 4,
                b'\r' | b'\t' => 5,
                _ => 0,
            }
        }
        pub fn ident(c: u8) -> u8 { c }
        pub fn mask(c: u8) -> u64 { (c as u64) ^ (b'\xff' as u64) }
        """)
        self.assertIn("v_c: u32) -> u32", code["score"])
        for test in (">= 33u32", "<= 47u32", ">= 58u32", "<= 64u32", "== 13u32", "== 9u32"):
            self.assertIn(test, code["score"])
        self.assertIn("return v_c", code["ident"])
        self.assertIn("255i32", code["mask"])

    def test_range_filters_accept_borrow_patterns_and_integer_operators(self):
        for predicate in ("|v| v % 3 == 1", "|v| *v % 3 == 1", "|&v| v % 3 == 1"):
            with self.subTest(predicate=predicate):
                code = render(f"""fn cost(low: i64, high: i64) -> i64 {{
                    (low..high).filter({predicate}).map(|v| v * 7).sum()
                }}""")["cost"]
                self.assertEqual(code.count("for "), 1)
                self.assertIn("for v_item_1 in v_low..v_high", code)
                self.assertIn("v_item_1 % 3i64", code)
                self.assertLess(code.index("continue"), code.index("v_item_1 * 7i64"))
                self.assertIn("let v_total_1: i64 = 0i64", code)

    def test_byte_arguments_checked_before_execution_and_on_resampling(self):
        source = b"pub fn widen(v: u8) -> u32 { v as u32 }"
        _, units = _lower_modules([ROOT / "lib.rs"], ROOT, set(), inline=source)
        (_, code, exports), = units
        self.assertIn("v_v: u32", code[0])
        self.assertEqual(exports["widen"]["params"], ["u8"])
        caller = _units(source, "rust", exports)["caller.rs"]
        self.assertIn(b"fn oracle_port_widen(a0: u8) -> u32", caller)
        self.assertIn(b"crate::widen(a0).into()", caller)
        for value in (-1, 256, True, 1.0, "7"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(Problem, "widen row 2: .*u8"):
                    _check_rows(units, [{"function": "widen", "inputs": [[1], [value]]}])
                with self.assertRaisesRegex(ValueError, "u8"):
                    arguments(["u8"], [value])
        domain = {"functions": {"widen": ["u8"]}, "min": -512, "max": 512}
        first, = cases(exports, 50, 17, -512, 512)
        second, = fresh_batches(domain, 206, 42, [first])
        self.assertCountEqual(first["inputs"] + second["inputs"], [[n] for n in range(256)])

    def test_inclusive_ranges_and_step_types(self):
        code = render("""fn power(n: u32, item_1: u64) -> u64 {
            (2..=n).map(|x| (x as u64).wrapping_mul(item_1)).sum::<u64>()
        }
        fn total(n: i32) -> i32 { (-2..n).sum() }
        fn count(n: u64) -> usize { (1..n).filter(|x| *x > 3).count() }
        """)
        self.assertIn("for v_item_2 in 2u32..=v_n", code["power"])
        self.assertIn("wrapping_mul(v_item_1)", code["power"])
        self.assertIn("-2i32..v_n", code["total"])
        self.assertIn("in 1u64..v_n", code["count"])

    def test_filter_after_map_preserves_width_and_evaluation_order(self):
        code = render("""fn selected(n: u32) -> u64 {
            (1..n).map(|k| (k as u64) * 5)
                .filter(|&k| k > 8 && k < 100).map(|k| k + 1).sum()
        }""")["selected"]
        self.assertEqual(code.count("for "), 1)
        self.assertEqual(code.count("to_u64()"), 1)
        self.assertIn("v_mapped_1: u64", code)
        self.assertIn("v_mapped_1 > 8u64", code)
        self.assertLess(code.index("continue"), code.index("v_mapped_1 + 1u64"))

    def test_refusals_stay_local(self):
        for params, expression in (
            ("x: f64", "x.wrapping_add(3.0) as u32"),
            ("x: u8", "x.wrapping_mul(7) as u32"),
            ("mut x: u8", "x += 1; x as u32"),
            ("x: u32", "(1i32..x).map(|v| v as u32).sum()"),
            ("x: u32", "(0..x).filter(|v| v as u32 > 1).sum()"),
            ("x: u32", "(0..x).filter(|v| **v > 1).sum()"),
            ("x: u32", "(0..x).map(|v| v as u64).sum::<u32>()"),
            ("x: u32", "(0..x).map(|&v| v).sum()"),
            ("x: u32", "(0..x).map(|v| v).collect()"),
        ):
            with self.subTest(expression=expression):
                bad, good = parse(f"""fn a({params}) -> u32 {{ {expression} }}
                    fn b() -> u32 {{ 1 }}""", "lib.rs")
                self.assertTrue(bad.reason)
                self.assertFalse(bad.body)
                self.assertFalse(good.reason)
        with self.assertRaises(Problem):
            render("fn bad(x: u32) -> u32 { x.wrapping_sub(1i64) }")


if __name__ == "__main__":
    unittest.main()
