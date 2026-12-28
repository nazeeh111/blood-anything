"""Source-to-AST checks for the Rust translation subset."""
from pathlib import Path
import ast
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.translate_rust import parse


class RustFrontend(unittest.TestCase):
    def one(self, source):
        fn, = parse(source, "lib.rs")
        self.assertFalse(fn.reason, fn.reason)
        return fn

    def assertBody(self, fn, expected):
        self.assertFalse(fn.reason, fn.reason)
        actual = ast.Module(fn.body, [])
        self.assertEqual(ast.dump(actual), ast.dump(ast.parse(expected)))

    def test_module_paths_private_helpers_and_tail_branches(self):
        functions = parse("""
            pub mod pricing {
                fn cut(x: i32) -> i32 { x / 3 }
                #[inline]
                pub fn net(price: i32, free: bool,) -> i32 {
                    if free { 0 }
                    else if price < 9 { return price; }
                    else { let off: i32 = cut(price); price - off }
                }
            }
            pub fn checkout(x: i32) -> i32 { pricing::net(x, false) }
        """, "src/lib.rs")
        self.assertEqual([f.name for f in functions], ["pricing__cut", "pricing__net", "checkout"])
        self.assertEqual([f.public for f in functions], [False, True, True])
        cut, net, checkout = functions
        self.assertEqual((net.origin, net.line), ("pricing::net", 5))
        self.assertEqual(net.params, [("price", "i32"), ("free", "bool")])
        self.assertBody(cut, "return x / 3")
        self.assertBody(net, """if free:
    return 0
elif price < 9:
    return price
else:
    off: i32 = pricing__cut(price)
    return price - off""")
        self.assertBody(checkout, "return pricing__net(x, False)")

    def test_shadowing_inside_and_outside_branch(self):
        fn = self.one("""fn tally(mut x: i32) -> i32 {
            let x_1 = x;
            if x < 0 { let x = -x; if x > 2 { return x; } }
            x += x_1;
            let x = x * 2;
            x
        }""")
        self.assertBody(fn, """x_1 = x
if x < 0:
    x_2 = -x
    if x_2 > 2:
        return x_2
x += x_1
x_3 = x * 2
return x_3""")

    def test_mutable_counters_and_range_endpoints(self):
        fn = self.one("""pub fn count(mut end: i32) -> i32 {
            while end > 100 { end /= 2; }
            let mut total = 0;
            for i in 1..=end {
                if i & 1 == 0 { continue; }
                if total > 100 { break; }
                total += i;
            }
            total
        }""")
        self.assertBody(fn, """while end > 100:
    end /= 2
total = 0
for i in range_inclusive(1, end):
    if i & 1 == 0:
        continue
    if total > 100:
        break
    total += i
return total""")

    def test_byte_slices_and_explicit_casts(self):
        fn = self.one("""pub fn checksum<'a>(data: &'a [u8]) -> u64 {
            if data.is_empty() { return 0; }
            let mut sum: u64 = 0;
            for i in 0..data.len() { sum += data[i] as u64; }
            sum
        }""")
        self.assertEqual(fn.params, [("data", "bytes")])
        self.assertEqual(fn.result, "u64")
        self.assertBody(fn, """if len(data) == 0:
    return 0
sum: u64 = 0
for i in range(0, len(data)):
    sum += u64(data[i])
return sum""")
        for pattern, source, read in (("&b", "data", "b"), ("b", "data.iter()", "*b"),
                                      ("b", "data.iter().copied()", "b")):
            with self.subTest(source=source):
                fn = self.one(f"""fn add(data: &[u8]) -> i32 {{
                    let mut n = 0;
                    for {pattern} in {source} {{ n += i32::from({read}); }}
                    n
                }}""")
                self.assertBody(fn, "n = 0\nfor b in data:\n    n += i32(b)\nreturn n")

    def test_typed_literals_boolean_and_conditional_initializers(self):
        fn = self.one("""fn weight(x: i32, active: bool) -> f64 {
            let k = if !active || x < 0 { 0.25 } else { 1.0 };
            (x.abs().max(1) as f64) * k
        }""")
        self.assertBody(fn, "k = 0.25 if not active or x < 0 else 1.0\nreturn f64(max(abs(x), 1)) * k")
        mask = self.one("fn mask(x: u32) -> u32 { !x & 0xff_00u32 }")
        expr = mask.body[0].value
        self.assertIsInstance(expr.left.op, ast.Not)
        self.assertEqual((expr.right.kind, expr.right.value), ("u32", 0xff00))

    def test_unsuffixed_and_fixed_width_accumulators(self):
        fn = self.one("""fn count(data: &[u8]) -> usize {
            let mut count = 0;
            for &b in data { if b == 0 { count += 1; } }
            count
        }""")
        self.assertEqual(fn.result, "u64")
        self.assertIsNone(fn.body[0].value.kind)  # Inferred by the emitter from the return.
        fixed = self.one("fn fixed() -> u64 { let n = 2u32; n as u64 }")
        self.assertEqual(fixed.body[0].value.kind, "u32")

    def test_narrow_results_are_only_widened_when_proven_safe(self):
        for kind, lower, upper in (("i8", -128, 127), ("i16", -32768, 32767),
                                   ("u8", 0, 255), ("u16", 0, 65535)):
            with self.subTest(kind=kind):
                fn = self.one(f"""pub fn limits(x: f64) -> {kind} {{
                    if x < 0.0 {{ return {lower}; }}
                    if x == 0.0 {{ 0 }} else {{ {upper} }}
                }}""")
                self.assertEqual(fn.result, kind[0] + "32")
                typed = self.one(f"fn cap() -> {kind} {{ {upper}_{kind} }}")
                self.assertEqual(typed.body[0].value.value, upper)
                for invalid in (str(lower - 1), str(upper + 1), f"x as {kind}", "1 + 2",
                                f"(1{kind} + 2{kind})", "1u32"):
                    bad, = parse(f"fn bad(x: i32) -> {kind} {{ {invalid} }}", "lib.rs")
                    self.assertTrue(bad.reason, invalid)
        byte = self.one("fn first(data: &[u8]) -> u8 { data[0] }")
        self.assertEqual(byte.result, "u32")
        self.assertBody(byte, "return data[0]")

    def test_narrow_helpers_require_widening_before_arithmetic(self):
        first, safe, unsafe = parse("""
            fn first(data: &[u8]) -> u8 { data[0] }
            fn more(data: &[u8]) -> u32 { (first(data) as u32) + 1 }
            fn mask(data: &[u8]) -> u32 { (!first(data)) as u32 }
        """, "lib.rs")
        self.assertEqual(first.result, "u32")
        self.assertBody(safe, "return u32(first(data)) + 1")
        self.assertIn("widen", unsafe.reason)

    def test_deep_function_does_not_hide_next_function(self):
        deep = "(" * 2000 + "x" + ")" * 2000
        bad, good = parse(f"fn deep(x:i32)->i32{{{deep}}} fn ok()->i32{{12}}", "lib.rs")
        self.assertIn("deep", bad.reason)
        self.assertBody(good, "return 12")

    def test_methods_and_casts_stay_distinct_from_named_helpers(self):
        fn = self.one("""fn report(data: &[u8]) -> i32 {
            len(data) + data.len() as i32 + std::cmp::max(1, 2)
        }""")
        expr = fn.body[0].value
        self.assertFalse(getattr(expr.left.left.func, "builtin", False))
        self.assertTrue(expr.left.right.func.builtin)
        self.assertTrue(expr.left.right.args[0].func.builtin)
        self.assertTrue(expr.right.func.builtin)

    def test_isolated_refusals_and_balanced_lexical_groups(self):
        functions = parse('''
            /* fn ghost() { /* nested */ } */
            const TEXT: &str = r#"fn invisible() { }"#;
            macro_rules! demo { () => { fn generated() { } } }
            extern "C" { fn imported(x: i32) -> i32; }
            fn generic<T>(x: T) -> T { x }
            fn edit(buf: &mut [u8]) -> i32 { 1 }
            #[cfg(feature = "optional")]
            fn conditional() -> i32 { 1 }
            impl Thing { fn member(&self) -> i32 { 2 } }
            fn side_effect(x: i32) -> i32 { println!("}"); x }
            pub fn visible() -> i32 { 3 }
        ''', "src/lib.rs")
        self.assertEqual([f.name for f in functions],
                         ["imported", "generic", "edit", "conditional", "Thing__member",
                          "side_effect", "visible"])
        for fn in functions[:-1]:
            self.assertTrue(fn.reason, fn.name)
            self.assertEqual(fn.body, [])
        self.assertBody(functions[-1], "return 3")

    def test_reject_invalid_bindings_and_unsupported_operations(self):
        for body in ("let n = x; n += 2; n", "if x > 0 { let n = x; } n",
                     "break; x", "x.wrapping_add(2)", "let value = x; value(x)",
                     "x as bool", "let n = x; n; x"):
            with self.subTest(body=body):
                fn, = parse(f"fn bad(x: i32) -> i32 {{ {body} }}", "lib.rs")
                self.assertTrue(fn.reason)
        for source in ("fn broken() -> i32 { 1", "fn 5(x: i32) -> i32 { x }", "mod stray { ]"):
            with self.subTest(source=source), self.assertRaises(Problem):
                parse(source, "lib.rs")


if __name__ == "__main__":
    unittest.main()
