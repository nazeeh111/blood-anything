"""Concrete callers of homogeneous Rust integer helpers retain their real ABI."""
import ast
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.snippet import snippet
from blood_anything.translate_rust import parse

EXAMPLE = """
use std::ops::Add;

pub fn discount(n: i32) -> i32 { clamp(n, -5, 9) }
pub fn quota(n: u64) -> u64 { clamp::<u64>(n, 1, 12_345_678_910) }
pub fn both(n: i64) -> i64 {
    let a = clipped(n, -3, 0);
    let b = clipped(n, 0, 7);
    combine(a, b)
}
pub fn below(a: u32, b: u32) -> bool { less(a, b) }

fn clamp<T: Ord + Copy>(x: T, low: T, high: T) -> T {
    if x < low { low } else if x > high { high } else { x }
}
fn clipped<T>(x: T, low: T, high: T) -> T where T: Ord {
    x.max(low).min(high)
}
fn combine<T: Add<Output = T>>(a: T, b: T) -> T { a + b }
fn less<T: PartialOrd>(a: T, b: T) -> bool { a < b }
"""
FUNCTIONS = ("discount", "quota", "both", "below")


class RustGenerics(unittest.TestCase):
    def test_caller_selection_does_not_expose_fictitious_helpers(self):
        result = snippet(EXAMPLE, "rust", functions=FUNCTIONS)
        self.assertFalse(result["partial"])
        self.assertEqual((result["emitted"], result["exports"]), (4, 4))
        code = result["code"]["port.blood"]
        self.assertEqual(code.count("@export"), 4)
        self.assertIn("v_n < -5i32", code)
        self.assertIn("v_n > 12345678910u64", code)
        self.assertIn("return (v_a + v_b)", code)
        self.assertIn("return (v_a < v_b)", code)
        self.assertNotIn("port_clamp", code)
        whole = snippet(EXAMPLE, "rust")
        self.assertTrue(whole["partial"])
        self.assertEqual(whole["blocked"], 4)
        generic = snippet(EXAMPLE, "rust", functions=["clamp"])
        self.assertEqual(generic["status"], "blocked")
        self.assertIn("concrete caller", generic["files"][0]["functions"][0]["reason"])

    def test_separate_instantiations_do_not_reuse_argument_bindings(self):
        result = snippet(EXAMPLE, "rust", functions=["both"])
        code = result["code"]["port.blood"]
        self.assertIn("std.num.min(std.num.max(v_n, -3i64), 0i64)", code)
        self.assertIn("std.num.min(std.num.max(v_n, 0i64), 7i64)", code)

    def test_signed_edges_explicit_types_and_where_clause(self):
        result = snippet("""
            fn lower<X>(a:X, b:X) -> X where X: core::cmp::Ord, {
                if a < b { return a; }
                b
            }
            pub fn bottom() -> i64 { lower::<i64>(-9223372036854775808, 0) }
            pub fn example() -> i32 { lower(8i32, -1) }
        """, "rust", functions=["bottom", "example"])
        self.assertEqual(result["emitted"], 2)
        self.assertIn("std.i64.MIN", result["code"]["port.blood"])
        self.assertIn("8i32 < -1i32", result["code"]["port.blood"])

    def test_branch_order_and_local_shadowing(self):
        generic, caller = parse("""
            fn choose<T:Ord>(x:T, y:T) -> T { if x < y { x } else { y } }
            fn sample(x:i32,y:i32)->i32 {
                let x = y;
                choose(y, x)
            }
        """, "lib.rs")
        self.assertTrue(generic.reason)
        self.assertFalse(caller.reason)
        self.assertEqual(ast.dump(caller.body[-1]), ast.dump(ast.parse("return y if y < x_1 else x_1").body[0]))

    def test_all_widths_share_the_standard_arithmetic_emitter(self):
        for width in ("i32", "u32", "i64", "u64"):
            for op, bound in (("+", "Add"), ("-", "Sub"), ("*", "Mul"), ("/", "Div"), ("%", "Rem"),
                              ("&", "BitAnd"), ("|", "BitOr"), ("^", "BitXor")):
                src = f"""fn apply<T: std::ops::{bound}<Output=T>>(a:T, b:T)->T{{ a {op} b }}
                    pub fn wrapper(x:{width}, y:{width})->{width}{{apply(x,y)}}"""
                with self.subTest(width=width, op=op):
                    emitted = snippet(src, "rust", functions=["wrapper"])
                    explicit = snippet(f"pub fn wrapper(x:{width}, y:{width})->{width}{{x {op} y}}",
                                       "rust", functions=["wrapper"])
                    self.assertEqual(emitted["exports"], 1)
                    for key in ("package.blood", "port.blood"):
                        self.assertEqual(emitted["code"][key].splitlines()[1:],
                                         explicit["code"][key].splitlines()[1:])

    def test_module_local_selection_is_isolated(self):
        result = snippet("""
            pub mod a {
                fn pick<T:Ord>(a:T,b:T) -> T { if a < b {a} else {b} }
                pub fn low(x:i32)->i32 { pick(x, 3) }
            }
            pub mod b {
                fn pick<T:Ord>(a:T,b:T) -> T { if a > b {a} else {b} }
                pub fn high(x:i32)->i32 { pick(x, 3) }
            }
        """, "rust", functions=["a__low", "b__high"])
        code = result["code"]["port.blood"]
        self.assertIn("v_x < 3i32", code)
        self.assertIn("v_x > 3i32", code)

    def test_decline_conflicts_narrowing_and_unknown_widths(self):
        for expression in ("select(1, 2)", "select::<u64>(x, 1)", "select(x, y)", "select(z, 0)",
                           "select(x, 2147483648)", "select::<u32>(-1, 0)", "select(x)", "select(x, 1.0)",
                           "select::<_>(x, 1)", "select::<i32, i32>(x, 1)", "select(x, false)"):
            with self.subTest(expression=expression):
                result = snippet(f"""
                    fn select<T>(a:T,b:T) -> T {{ a }}
                    pub fn wrapper(x:i32,y:i64,z:u8)->i32 {{ {expression} }}
                """, "rust", functions=["wrapper"])
                self.assertEqual(result["status"], "blocked")

    def test_never_drop_or_double_evaluate_computed_inputs(self):
        for arg in ("1 / x", "work(x)", "x + 1", "x.abs()", "x as i32"):
            result = snippet(f"""
                fn left<T>(a:T, b:T)->T {{ a }}
                fn work(x:i32)->i32 {{ x }}
                pub fn test(x:i32)->i32 {{ left(x, {arg}) }}
            """, "rust", functions=["test"])
            self.assertEqual(result["status"], "blocked", arg)

    def test_decline_unknown_traits_effects_and_type_aliases_locally(self):
        for helper in (
            "fn op<T:Ord>(a:T,b:T)->T{ println!(\"hello\"); a }",
            "fn op<T:Ord>(a:T,b:T)->T{ unseen(a,b) }",
            "fn op<T:Ord>(a:T,b:T)->T{ if a < b { a } }",
            "fn op<T:Ord>(a:T,b:T)->T{ a + b }",
            "fn op<T:Special>(a:T,b:T)->T{ a }",
            "fn op<T:std::ops::Sub<Output=T>>(a:T,b:T)->T{ a + b }",
            "fn op<T,const N:usize>(a:T,b:T)->T{ a }",
            "fn op<T,U>(a:T,b:U)->T{ a }",
            "type Num = i32; fn op<T:Ord>(a:T,b:Num)->T{ a }",
            "trait Ord {} fn op<T:Ord>(a:T,b:T)->T{ a }",
            "use helper::Ord; fn op<T:Ord>(a:T,b:T)->T{ a }",
            "use demo::Fuzzy as Ord; fn op<T:Ord>(a:T,b:T)->T{ a }",
            "fn op<T:Ord>(a:T,b:T)->T{a} fn op<T:Ord>(a:T,b:T)->T{b}",
            "#[cfg(feature=\"demo\")] fn op<T:Ord>(a:T,b:T)->T{a}",
        ):
            with self.subTest(helper=helper):
                result = snippet(helper + """
                    pub fn wrapper(x:i32)->i32 { op(x, 3) }
                    pub fn sibling(x:i32)->i32 { x }
                """, "rust", functions=["wrapper", "sibling"])
                self.assertEqual((result["exports"], result["blocked"]), (1, 1))
                self.assertIn("port_sibling", result["code"]["port.blood"])

    def test_unrelated_borrowed_lifetime_still_works(self):
        result = snippet("fn id<T>(x:T)->T{x} pub fn width<'a>(s:&'a str)->usize{s.len()}",
                         "rust", functions=["width"])
        self.assertEqual(result["exports"], 1)


if __name__ == "__main__":
    unittest.main()
