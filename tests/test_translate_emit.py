"""Check type, evaluation-order and control-flow rules of the shared emitter."""
import ast
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_emit import analyze_body, emit
from blood_anything.translation import Function


def render(body, params=(("x", "i32"),), result="i32", language="python", helpers=()):
    fn = Function("example", list(params), result, ast.parse(body).body, 1)
    symbols = {f.name: f for f in [fn, *helpers]}
    names = {key: "port_" + key for key in symbols}
    return emit(fn, symbols, names, language)


class Emit(unittest.TestCase):
    def test_selection_and_emission_share_the_same_binding_information(self):
        from blood_anything.translate_rust import parse

        helper, entry = parse("""
fn bump(x: u64) -> u64 { x + 1 }
pub fn run(mut n: u64) -> u64 {
    let a = 4;
    let b = a;
    if n > 0 { n = bump(n); } else { return b; }
    n
}
""", "calls.rs")
        symbols = {fn.name: fn for fn in (helper, entry)}
        names = {k: "port_" + k for k in symbols}
        info = analyze_body(entry, "rust")
        self.assertEqual(info.calls, {"bump"})
        self.assertEqual(info.written, {"a", "b", "n"})
        self.assertEqual(info.result_locals, {"a", "b", "n"})
        code = emit(entry, symbols, names, "rust", info=info)
        self.assertEqual(code, emit(entry, symbols, names, "rust"))
        self.assertIn("let v_n = arg_n", code)
        self.assertIn("4u64", code)
        self.assertIn("port_bump(v_n)", code)

    def test_tuple_update_uses_old_values(self):
        code = render("while y:\n x, y = y, x % y\nreturn abs(x)",
                      [("x", "i32"), ("y", "i32")])
        self.assertIn("let v_x = arg_x", code)
        self.assertIn("let v_y = arg_y", code)
        self.assertLess(code.index("let next_y"), code.index("v_x = next_x"))
        self.assertIn("std.i64.rem_floor((v_x).to_i64(), (v_y).to_i64())", code)
        self.assertIn("(v_x).abs()", code)

    def test_local_definite_assignment(self):
        code = render("if x:\n y = x + 1\nelse:\n y = -1\nreturn y")
        self.assertLess(code.index("let v_y"), code.index("if (v_x"))
        self.assertEqual(code.count("let v_y"), 1)
        self.assertIn("return v_y", code)
        self.assertIn("return v_y", render("if x:\n return 0\nelse:\n y = 4\nreturn y"))
        for body in ["if x:\n y = 1\nreturn y", "while x:\n y = x\n break\nreturn y",
                     "for y in range(x):\n pass\nreturn y"]:
            with self.subTest(body=body), self.assertRaisesRegex(Problem, "uninitialized"):
                render(body)

    def test_only_reachable_paths_must_return(self):
        code = render("if x > 0:\n return x\nelse:\n return -x")
        self.assertEqual(code.count("return "), 2)
        for body in ["if x:\n return 2", "while x:\n return 2", "pass", "return"]:
            with self.subTest(body=body), self.assertRaisesRegex(Problem, "return"):
                render(body)

    def test_bytes_are_widened_and_read_only(self):
        params = [("data", "bytes")]
        code = render("s = 0\nfor b in data:\n if not b:\n  continue\n s += b\n"
                      "if len(data):\n s += data[-1]\nreturn s", params)
        self.assertIn("v_data: [u8]", code)
        self.assertIn("for byte in v_data", code)
        self.assertIn("byte.to_i32()", code)
        self.assertIn("v_data[(v_data.len() - 1u64)]", code)
        dynamic = render("return data[i]", [*params, ("i", "i32")])
        self.assertIn("v_data.len().to_i64() + index", dynamic)
        self.assertIn("continue", code)
        for body in ["data = 3\nreturn data", "data[0] = 3\nreturn 3", "return data"]:
            with self.subTest(body=body), self.assertRaises(Problem):
                render(body, params)

    def test_ranges_early_exit_and_step_order(self):
        code = render("s = 0\nfor i in range(x, 0, -2):\n"
                      " if i == 7:\n  continue\n if i == 3:\n  break\n s += i\nreturn s")
        self.assertIn("cursor > bound", code)
        self.assertLess(code.index("cursor = cursor -"), code.index("continue"))
        self.assertIn("std.i32.MIN + 2i32", code)
        self.assertIn("break", code)
        code = render("for i in range_inclusive(1, x):\n x += i\nreturn x", language="rust")
        self.assertIn("1i32..=v_x", code)
        for step in ("0", "x"):
            with self.subTest(step=step), self.assertRaisesRegex(Problem, "step"):
                render(f"for i in range(0, x, {step}):\n pass\nreturn x")

    def test_comparisons_run_left_to_right_and_short_circuit(self):
        helpers = [Function(name, [("n", "i32")], "i32", [], 1) for name in ("a", "b", "c", "d")]
        code = render("return a(x) < b(x) < c(x) < d(x)", result="bool", helpers=helpers)
        calls = [f"port_{fn.name}(v_x)" for fn in helpers]
        self.assertTrue(all(code.count(c) == 1 for c in calls))
        positions = list(map(code.index, calls))
        self.assertEqual(positions, sorted(positions))
        self.assertLess(positions[1], code.index("&&"))
        self.assertLess(code.index("&&"), positions[2])
        self.assertLess(code.rindex("&&"), positions[3])

    def test_qualified_calls_and_single_evaluation(self):
        helper = Function("twice", [("x", "i32")], "i32", [], 1)
        for body, result in [("a = b = twice(x)\nreturn a + b", "i32"),
                             ("return 0 < twice(x) < 20", "bool"),
                             ("return twice(x) // 3", "i32")]:
            with self.subTest(body=body):
                code = render(body, result=result, helpers=[helper])
                self.assertEqual(code.count("port_twice(v_x)"), 1)
        with self.assertRaisesRegex(Problem, "argument count"):
            render("return twice(x, x)", helpers=[helper])
        with self.assertRaisesRegex(Problem, "cannot call"):
            render("return twice(x)", helpers=[Function.blocked("twice", 1, "unsupported")])

    def test_builtins_and_real_helpers_keep_separate_identities(self):
        fn = Function("abs", [("x", "i32")], "i32", ast.parse("return abs(x)").body, 1)
        target = {"abs": "absolute"}
        self.assertIn("return absolute(v_x)", emit(fn, {"abs": fn}, target, "javascript"))
        fn.body[0].value.func.builtin = True
        self.assertIn("(v_x).abs()", emit(fn, {"abs": fn}, target, "javascript"))
        with self.assertRaisesRegex(Problem, "unknown helper"):
            render("return abs(x)", language="javascript")

    def test_reused_declarations_are_fresh_bindings(self):
        body = ast.parse("n = 3\nn = True\nreturn n").body
        body[1].declare = True
        fn = Function("f", [], "bool", body, 1)
        code = emit(fn, {}, {"f": "check"}, "go")
        self.assertIn("let v_n: i64", code)
        self.assertIn("let v_n_2: bool", code)
        self.assertIn("return v_n_2", code)

    def test_source_specific_division_and_modulo(self):
        self.assertIn("std.i64.div_floor", render("return x // 3"))
        self.assertIn("std.i64.rem_floor", render("return x % -3"))
        self.assertIn("if divisor == -1", render("return x // -1"))
        self.assertIn("v_x % -3i32", render("return x % -3", language="c"))
        self.assertIn("v_x / 3i32", render("return x / 3", language="rust"))
        self.assertIn(".to_f64() / 3.0", render("return x / 3", result="f64"))
        for lang in ("python", "typescript", "javascript"):
            with self.subTest(language=lang), self.assertRaisesRegex(Problem, "expected i32"):
                render("return x / 3", language=lang)

    def test_widths_casts_and_explicit_literals(self):
        code = render("return x * 3 + 1", [("x", "u32")], "u32", "c")
        self.assertIn("wrapping_mul(3u32)", code)
        self.assertIn("wrapping_add(1u32)", code)
        code = render("return i64(x) + 3", result="i64", language="rust")
        self.assertIn(".to_i64() + 3i64", code)
        self.assertIn("std.i32.MIN", render("return -2147483648"))
        fn = Function("f", [], "f64", [ast.Return(ast.BinOp(ast.Constant(1, "i32"),
                      ast.Div(), ast.Constant(2, "i32")))], 1)
        self.assertIn("(1i32 / 2i32)).to_f64()", emit(fn, {}, {"f": "half"}, "c"))
        with self.assertRaisesRegex(Problem, "outside i32"):
            render("return 2147483648")

    def test_boolean_truth_and_bit_operations(self):
        code = render("return 1 if x and (x & 7) else 0")
        self.assertIn("&&", code)
        self.assertIn("v_x & 7i32", code)
        self.assertIn("~v_x", render("return not x", language="rust"))
        self.assertIn("if (v_x > 0i32)", render("return x > 0", language="c"))
        with self.assertRaisesRegex(Problem, "expected bool"):
            render("return x and 3")
        with self.assertRaisesRegex(Problem, "boolean condition"):
            render("if x:\n return 1\nreturn 0", language="rust")

    def test_shifts_respect_the_left_operand_width(self):
        for body in ("return 1 << 41", "return x >> 32", "return x << -1", "return 1 << 31"):
            with self.subTest(body=body), self.assertRaisesRegex(Problem, "outside i32"):
                render(body)
        self.assertIn("1i64 << 41i64", render("return 1 << 41", result="i64"))
        self.assertIn("& 31", render("return x << 41", language="javascript"))
        self.assertIn("if shift >= 32", render("return x << 41", language="go"))
        self.assertIn("v_x >> (v_y).to_i32()", render("return x >> y",
                      [("x", "i32"), ("y", "u64")], language="c"))

    def test_rust_copy_chain_propagates_unsigned_result(self):
        code = render("a = 2\nb = 1\nfor i in range(x):\n tmp = a\n a = b\n b += tmp\nreturn a",
                      [("x", "u32")], "u32", "rust")
        self.assertIn("let v_b: u32 = 1u32", code)
        self.assertIn("let v_tmp: u32 = v_a", code)
        with self.assertRaisesRegex(Problem, "expected u32"):
            render("a = 2\nb = i32(1)\na = b\nreturn a", [], "u32", "rust")

    def test_refuses_unsupported_constructs(self):
        for body in ["return unknown(x)", "return (x**2)", "return x.real", "return [x]",
                     "x += 1\nprint(x)\nreturn x", "break", "continue",
                     "while x:\n break\nelse:\n return x\nreturn 0", "return x[0]"]:
            with self.subTest(body=body), self.assertRaisesRegex(Problem, "line "):
                render(body)
