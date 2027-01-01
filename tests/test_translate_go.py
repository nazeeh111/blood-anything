"""Pure Go front-end checks. The parser never runs the input program."""
from __future__ import annotations

import ast
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_emit import emit
from blood_anything.translate_go import parse


def functions(code):
    parsed = parse("package metrics\n" + code, "metrics.go")
    return {fn.name: fn for fn in parsed}


def render(code):
    symbols = functions(code)
    names = {name: "ba_" + name for name in symbols}
    return {name: emit(fn, symbols, names, "go") for name, fn in symbols.items()}


class Go(unittest.TestCase):
    def test_strings_keep_byte_length_and_rune_count_distinct(self):
        fn = functions("""func Excess(a, b string) int {
    return len(a) - len([]rune(b))
}""")["Excess"]
        self.assertFalse(fn.reason, fn.reason)
        self.assertEqual(fn.params, [("a", "utf8"), ("b", "utf8")])
        self.assertEqual(ast.unparse(fn.body[0]), "return len(a) - __utf8_count(b)")
        self.assertTrue(fn.body[0].value.right.func.builtin)
        for package, name in (('import "unicode/utf8"', "utf8"),
                              ('import (\n text "unicode/utf8"\n)', "text")):
            with self.subTest(package=package):
                fn = functions(f"""{package}
func N(s string) int {{ return {name}.RuneCountInString(s) }}""")["N"]
                self.assertFalse(fn.reason, fn.reason)
                self.assertEqual(ast.unparse(fn.body[0]), "return __utf8_count(s)")
                self.assertTrue(fn.body[0].value.func.builtin)

    def test_string_byte_loops_and_wrapping_before_widening(self):
        fns = functions("""func Score(s string) int {
    n := 0
    for i := 0; i < len(s); i++ { n += int(s[i]) }
    return n
}
func First(s string) int { if len(s)==0 { return 0 }; return int(s[0]+1) }""")
        for fn in fns.values():
            self.assertFalse(fn.reason, fn.reason)
            self.assertEqual(fn.params, [("s", "utf8")])
        loop = fns["Score"].body[2]
        self.assertEqual(ast.unparse(loop.test), "i < len(s)")
        self.assertEqual(ast.unparse(loop.body[0]), "n += i64(s[i])")
        self.assertEqual(ast.unparse(fns["First"].body[-1]), "return i64(s[0] + 1 & 255)")

    def test_string_range_uses_utf8_byte_offsets_and_skips_continuations(self):
        for header in ("i := range s", "i, _ := range s", "range s"):
            with self.subTest(header=header):
                index = "_" if header == "range s" else "i"
                action = "n++" if index == "_" else "n += i"
                code = f"func F(s string) int {{ n := 0; for {header} {{ {action} }}; return n }}"
                fn = functions(code)["F"]
                self.assertFalse(fn.reason, fn.reason)
                loop = fn.body[1]
                self.assertEqual(ast.unparse(loop.iter), "range(len(s))")
                self.assertEqual(ast.unparse(loop.body[0].test), f"s[{index}] & 192 == 128")
                self.assertIsInstance(loop.body[0].body[0], ast.Continue)
                body = render(code)["F"]
                self.assertIn("& 192i64", body)
                self.assertIn("== 128i64", body)
                self.assertLess(body.index("continue"), body.index("v_n = "))

    def test_string_refusals_preserve_rune_and_binding_semantics(self):
        for header in ("_, r := range s", "i, r := range s"):
            with self.subTest(header=header):
                fn = functions(f"func N(s string) int {{ for {header} {{ }}; return 0 }}")["N"]
                self.assertIn("runes", fn.reason)
        for code in ("func N(s string) int { s = s; return 1 }",
                     "func N(s string) int { s[0] = 9; return 1 }",
                     "func N(s string) string { return s }",
                     "func N(s []byte) int { return len([]rune(s)) }",
                     "func len(a []rune) int { return 0 }\nfunc N(s string) int { return len([]rune(s)) }",
                     'import "example.org/utf8"\nfunc N(s string) int { return utf8.RuneCountInString(s) }',
                     'import "unicode/utf8"\nfunc N(utf8, s string) int { return utf8.RuneCountInString(s) }'):
            with self.subTest(code=code):
                self.assertTrue(functions(code)["N"].reason)

    def test_typed_groups_private_helper_and_control_flow(self):
        code = """func clip(x, lo, hi int32) int32 {
    if x < lo { return lo } else if x > hi { return hi }
    return x
}
func Score(a, b int32, active bool, scale float64) float64 {
    if v := clip(a-b, -5, 5); active && v != 0 {
        return float64(v)*scale
    }
    return 0
}"""
        fns = functions(code)
        self.assertEqual(list(fns), ["clip", "Score"])
        self.assertFalse(fns["clip"].public)
        self.assertTrue(fns["Score"].public)
        self.assertEqual(fns["Score"].line, 6)
        self.assertEqual(fns["Score"].params, [("a", "i32"), ("b", "i32"),
                                                ("active", "bool"), ("scale", "f64")])
        self.assertIn("ba_clip(", render(code)["Score"])

    def test_three_clause_for_continue_executes_own_update(self):
        code = """func Sum(n int32) int32 {
    var total int32
    for i := int32(0); i < n; i++ {
        for j := 2; j > 0; j-- {
            if j == 1 { continue }
            total += i
        }
        if i & 1 == 0 { continue }
        total -= i
    }
    return total
}"""
        fn = functions(code)["Sum"]
        self.assertFalse(fn.reason)
        self.assertEqual(fn.body[0].value.value, 0)
        outer = fn.body[2]
        self.assertIsInstance(outer, ast.While)
        inner = outer.body[1]
        for loop, branch, index in [(inner, inner.body[0], "j"), (outer, outer.body[2], "i")]:
            self.assertEqual(loop.body[-1].target.id, index)
            update, jump = branch.body
            self.assertEqual(ast.dump(update), ast.dump(loop.body[-1]))
            self.assertIsInstance(jump, ast.Continue)
        self.assertIn("continue", render(code)["Sum"])

    def test_each_for_initializer_has_its_own_type(self):
        code = """func Scoped(n int) int {
    for i := int32(0); i < 2; i++ { n += int(i) }
    for i := 0; i < n; i++ { if i == 3 { break } }
    return n
}"""
        self.assertIn("ba_Scoped(", render(code)["Scoped"])

    def test_simultaneous_assignment_and_integer_operations(self):
        code = """func GCD(a, b int) int {
    for b != 0 { a, b = b, a%b }
    return a
}
func Mask(x, mask uint32) uint32 {
    x &^= mask
    return ^x | 1 << 5
}
func Div(x, y int64) int64 { return x/y }"""
        fns = functions(code)
        self.assertEqual(fns["GCD"].params, [("a", "i64"), ("b", "i64")])
        swap = fns["GCD"].body[0].body[0]
        self.assertIsInstance(swap.targets[0], ast.Tuple)
        self.assertIsInstance(swap.value.elts[1].op, ast.Mod)
        mask, result = fns["Mask"].body
        self.assertIsInstance(mask.op, ast.BitAnd)
        self.assertIsInstance(mask.value.op, ast.Invert)
        self.assertIsInstance(result.value.right.op, ast.LShift)
        self.assertIsInstance(fns["Div"].body[0].value.op, ast.Div)
        self.assertEqual(set(render(code)), set(fns))

    def test_three_way_simultaneous_assignments_read_old_values(self):
        code = """func Window(n int) int {
    a, b, c := 0, 1, 1
    for i := 0; i < n; i++ { a, b, c = b, c, a+b+c }
    return a
}"""
        fn = functions(code)["Window"]
        self.assertFalse(fn.reason, fn.reason)
        first, _, loop, _ = fn.body
        self.assertTrue(first.declare)
        self.assertFalse(loop.body[0].declare)
        self.assertEqual(ast.unparse(loop.body[0].value), "(b, c, a + b + c)")
        body = render(code)["Window"]
        start = body.index("while ")
        self.assertLess(body.index("let next_c", start), body.index("v_a = ", start))
        self.assertIn("v_b = next_b", body[start:])
        self.assertIn("v_c = next_c", body[start:])
        for bad in ("a, b, c = b, c", "a, b, c = 1, 2, 3, 4", "a, b, c := 1, 2, 3",
                    "a, d, c = 1, 2, 3", "a, _, c = 1, 2, 3"):
            with self.subTest(bad=bad):
                self.assertTrue(functions(code.replace("a, b, c = b, c, a+b+c", bad))["Window"].reason)
        bad_step = code.replace("i++", "x, y, z := 1, 2, 3")
        self.assertIn("cannot declare", functions(bad_step)["Window"].reason)

    def test_named_result_and_contextual_constants(self):
        code = """func Count(n uint32) (count int) {
    const step = 1
    for {
        if n == 0 { break }
        if n & low != 0 { count += step }
        n >>= step
    }
    return
}
func Low(x uint64) uint64 { return x & low }
const low = 1"""
        count = functions(code)["Count"]
        self.assertFalse(count.reason)
        self.assertEqual(count.body[0].target.id, "count")
        self.assertEqual(count.body[0].value.value, 0)
        self.assertEqual(count.body[-1].value.id, "count")
        generated = render(code)
        self.assertIn("1u32", generated["Count"])
        self.assertIn("1u64", generated["Low"])
        invalid = functions("func F() int { const k = 1; k++; return k }")
        self.assertIn("constant", invalid["F"].reason)

    def test_range_distinguishes_byte_values_indices_and_integer_counts(self):
        code = """func Sum(data []byte) uint64 {
    var s uint64
    for _, b := range data { s += uint64(b) }
    return s
}
func Weighted(data []uint8) int {
    s := 0
    for i, b := range data { s += (i+1)*int(b) }
    return s
}
func Count(data []byte) int {
    n := 0
    for i := range data { if data[i] == 'A' { n++ } }
    return n
}
func CountDown(n int) int {
    for range n { n-- }
    return n
}"""
        fns = functions(code)
        self.assertEqual(fns["Sum"].params, [("data", "bytes")])
        self.assertEqual(fns["Sum"].body[1].iter.id, "data")
        loop = fns["Weighted"].body[1]
        self.assertEqual(loop.target.id, "i")
        self.assertEqual(loop.iter.args[0].func.id, "len")
        self.assertEqual(loop.body[0].value.slice.id, "i")
        count = fns["Count"].body[1]
        self.assertEqual(count.iter.args[0].func.id, "len")
        self.assertEqual(count.body[0].test.comparators[0].value, ord("A"))
        self.assertEqual(fns["CountDown"].body[0].iter.args[0].id, "n")
        self.assertEqual(set(render(code)), set(fns))

    def test_byte_arithmetic_wraps_before_conversion(self):
        code = """func Wrap(data []byte) int { return int((data[0]+1)/2) }
func Widen(data []byte) int { return int(data[0])+1 }
func Invert(data []byte) int { x := data[0]; return int(^x) }
func Ranged(data []byte) int {
    var count int
    for _, b := range data { count += int(b+1) }
    return count
}"""
        divide = functions(code)["Wrap"].body[0].value.args[0]
        self.assertIsInstance(divide.op, ast.Div)
        self.assertIsInstance(divide.left.op, ast.BitAnd)
        self.assertEqual(divide.left.right.value, 255)
        generated = render(code)
        self.assertNotIn("255", generated["Widen"])
        for name in ("Wrap", "Invert", "Ranged"):
            self.assertIn("& 255", generated[name])
        update = functions("func F(d []byte) int { b := d[0]; b++; return int(b) }")
        self.assertIn("wider integer", update["F"].reason)

    def test_unsupported_functions_do_not_hide_supported_neighbors(self):
        code = '''import (
    "fmt"
)
type Point struct { x int }
var banner = "func decoy(x int) int {"
var f = func(n int) int { return n }
func (p Point) Value() int { return p.x }
func Pair(x int) (int, int) { return x, x }
func Generic[T any](x T) T { return x }
func Write(data []byte) int { data[0] = 7; return 0 }
func Pointer(x *int32) int32 { return *x }
func State() int { counter++; return counter }
func Show(n int) int { defer fmt.Println(n); return n }
func Shadow(x int) int { if x > 1 { x := 2; return x }; return x }
// func fake(n int) int { return 0 }
func Next(x int) int { return x+1 }'''
        fns = functions(code)
        self.assertEqual(list(fns), ["Value", "Pair", "Generic", "Write", "Pointer",
                                     "State", "Show", "Shadow", "Next"])
        for name, reason in {"Value": "receiver", "Pair": "multiple", "Generic": "generic",
                             "Write": "read-only", "Pointer": "type", "State": "non-local",
                             "Show": "defer", "Shadow": "shadowed"}.items():
            with self.subTest(name=name):
                self.assertIn(reason, fns[name].reason)
        self.assertFalse(fns["Next"].reason)

    def test_deeply_nested_expression_preserves_neighbor(self):
        expr = "(" * 1200 + "1" + ")" * 1200
        fns = functions(f"func Deep() int {{ return {expr} }}\nfunc Ok() int {{ return 1 }}")
        self.assertTrue(fns["Deep"].reason)
        self.assertFalse(fns["Ok"].reason)

    def test_bad_module_and_statement_boundaries(self):
        for source in ("func Invalid() int { return 1 }", "package x\nfunc F() int { return 1"):
            with self.subTest(source=source), self.assertRaises(Problem):
                parse(source, "bad.go")
        fns = functions("func F() int { return\n1 }\nfunc G() int { return 077 }")
        self.assertIn("return", fns["F"].reason)
        self.assertEqual(fns["G"].body[0].value.value, 63)


if __name__ == "__main__":
    unittest.main()
