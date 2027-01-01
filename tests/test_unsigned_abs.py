"""Rust unsigned_abs must preserve signed minima and infer an unsigned result."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_emit import emit
from blood_anything.translate_rust import parse


def render(source):
    symbols = {fn.name: fn for fn in parse(source, "magnitude.rs")}
    names = {name: "port_" + name for name in symbols}
    return {name: emit(fn, symbols, names, "rust") for name, fn in symbols.items()}


class UnsignedAbs(unittest.TestCase):
    def test_minimum_is_never_negated_directly(self):
        for width in (32, 64):
            with self.subTest(width=width):
                low = -(1 << (width - 1))
                code = render(f"fn m() -> u{width} {{ ({low}i{width}).unsigned_abs() }}")["m"]
                named = render(f"fn m() -> u{width} {{ i{width}::MIN.unsigned_abs() }}")["m"]
                self.assertEqual(code, named)
                self.assertIn(f"let signed_value = std.i{width}.MIN", code)
                self.assertIn(f"(-(signed_value + 1)).to_u{width}() + 1", code)
                self.assertIn(f"else {{ signed_value.to_u{width}() }}", code)
                high = render(f"fn m() -> u{width} {{ i{width}::MAX.unsigned_abs() }}")["m"]
                self.assertIn(f"let signed_value = {-low - 1}i{width}", high)

    def test_associated_constants_require_builtin_types(self):
        bad, = parse("use other::Counter as i32; fn m() -> u32 { i32::MIN.unsigned_abs() }", "m.rs")
        self.assertIn("shadow", bad.reason)

    def test_extern_crate_alias_cannot_resolve_as_integer_minimum(self):
        # rustc resolves the crate's MIN here, so the magnitude is 7.
        for alias in ("i32", "r#i32"):
            bad, good = parse(f"""extern crate self as {alias};
                pub const MIN: i64 = -7;
                pub fn magnitude() -> u32 {{ i32::MIN.unsigned_abs() as u32 }}
                pub fn extra(n: i64) -> i64 {{ n + 1 }}""", "m.rs")
            self.assertIn("shadow", bad.reason)
            self.assertFalse(good.reason)

    def test_constant_width_respects_late_alias_and_module_scope(self):
        # The magnitude here is u16. Multiplying by 32768 wraps to zero.
        for declarations in ("type i32 = i16; const X: i32 = -2;", "const X: i32 = -2; type i32 = i16;"):
            bad, good = parse(f"""mod custom {{ {declarations}
                pub fn wrapped() -> bool {{ X.unsigned_abs().wrapping_mul(32768) == 0 }}
            }}
            pub fn extra(n: i32) -> u32 {{ n.unsigned_abs() }}""", "m.rs")
            self.assertIn("unsupported Rust constant X", bad.reason)
            self.assertFalse(good.reason)

    def test_receiver_runs_once_and_cannot_capture_a_helper(self):
        code = render("""fn unsigned_abs(x: i64) -> i64 { x }
            fn weight(x: i64) -> u64 {
                let x = unsigned_abs(x).unsigned_abs();
                x.wrapping_mul(3) + 1
            }""")["weight"]
        self.assertEqual(code.count("port_unsigned_abs(v_x)"), 1)
        self.assertIn("wrapping_mul(3u64) + 1u64", code)

    def test_operand_and_iterator_widths_are_unsigned(self):
        code = render("""fn square(x: i64) -> bool { 7 < (x + 1).unsigned_abs() }
            fn total(n: i32) -> u32 { (-2..n).map(|x| x.unsigned_abs()).sum() }""")
        self.assertIn("7u64 <", code["square"])
        self.assertIn(": u32 = 0u32", code["total"])

    def test_wrong_width_or_receiver_is_declined(self):
        for expr in ("2u32", "3u64", "5.0", "true", "4", "bytes[0]", "x.unsigned_abs()"):
            with self.subTest(expr=expr):
                bad, good = parse(f"""fn bad(bytes: &[u8], x: i32) -> u32 {{ ({expr}).unsigned_abs() }}
                    fn good(x: i32) -> u32 {{ x.unsigned_abs() }}""", "magnitude.rs")
                self.assertIn("unsigned_abs requires", bad.reason)
                self.assertFalse(good.reason)
        with self.assertRaisesRegex(Problem, "expected u64, got u32"):
            render("fn bad(x: i32) -> u64 { x.unsigned_abs() }")
