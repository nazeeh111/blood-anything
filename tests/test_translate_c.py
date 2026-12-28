"""Check C and C++ lowering without running the input or invoking a compiler."""
import ast
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_c import parse
from blood_anything.translate_emit import emit
from blood_anything.translate_oracle import _units


class CTranslation(unittest.TestCase):
    def test_c_byte_sum_uses_one_checked_slice_in_both_signatures(self):
        source = """#include <stdint.h>
#include <stddef.h>
uint64_t weight(const uint8_t *data, size_t size) {
    uint64_t total = 0;
    for (size_t i = 0; i < size; ++i) {
        if (data[i] == 0) continue;
        total += data[i];
    }
    return total;
}
"""
        fn, = parse(source, "weight.c")
        self.assertFalse(fn.reason, fn.reason)
        self.assertEqual(fn.params, [("data", "bytes")])
        code = emit(fn, {}, {"weight": "weigh"}, "c")
        self.assertIn("fn weigh(v_data: [u8]) -> u64", code)
        self.assertIn("let v_size: u64 = v_data.len()", code)
        self.assertIn("while (v_i < v_size)", code)
        self.assertIn("v_data[v_i].to_i32()", code)
        self.assertEqual(code.count("v_i = (v_i).wrapping_add"), 2)
        spec = {"weight": {"symbol": "weigh", "params": [t for _, t in fn.params],
                           "result": fn.result}}
        caller = _units(source.encode(), "c", spec)["caller.c"]
        self.assertIn(b"oracle_weigh(const uint8_t *a0, size_t n0)", caller)
        self.assertIn(b"return weight(a0, n0);", caller)

    def test_cpp_independent_lengths_and_integer_promotion(self):
        fn, = parse("""#include <cstdint>
#include <cstddef>
double delta(int fallback, std::uint8_t const *const a, const std::size_t n,
             const unsigned char *b, std::size_t m) {
    for (std::size_t i = 0; i < n && i < m; ++i) {
        if (a[i] != b[i]) return (a[i] - b[i]) / 2;
    }
    return fallback;
}
""", "delta.cpp")
        self.assertFalse(fn.reason, fn.reason)
        self.assertEqual(fn.params, [("fallback", "i32"), ("a", "bytes"), ("b", "bytes")])
        code = emit(fn, {}, {"delta": "delta"}, "cpp")
        self.assertIn("let v_n: u64 = v_a.len()", code)
        self.assertIn("let v_m: u64 = v_b.len()", code)
        self.assertIn("(v_a[v_i].to_i32() - v_b[v_i].to_i32()) / 2i32", code)

    def test_guards_short_circuit_and_length_alias(self):
        for body in ("return len ? p[0] : -1;",
                     "if (!len) return -1; return p[len - 1];",
                     "if (len < 2) return 0; return p[1] - p[0];",
                     "return len && p[0] == 255;",
                     "return index >= len || p[index] == 0;",
                     "size_t end = len; return end ? p[end - 1] : -1;",
                     "const size_t end = len; return index < end ? p[index] : -1;",
                     "int sum = 0; while (index < len) { sum += p[index]; index++; } return sum;"):
            with self.subTest(body=body):
                fn, = parse("int read(const unsigned char *p, size_t len, unsigned index) {"
                            + body + "}", "data.c")
                self.assertFalse(fn.reason, fn.reason)
                code = emit(fn, {}, {"read": "read"}, "c")
                self.assertIn("let v_len: u64 = v_p.len()", code)
                self.assertIn("v_p[", code)

    def test_invalid_pair_and_pointer_escape_are_local_refusals(self):
        for args in ("uint8_t *p, size_t n", "const char *p, size_t n",
                     "uint8_t *const p, size_t n", "const uint8_t **p, size_t n",
                     "const uint8_t *p", "const uint8_t *p, unsigned n",
                     "const uint8_t *p, size_t n, size_t width",
                     "const uint8_t *p, const uint8_t *b, size_t n",
                     "const uint8_t *p, size_t p", "const uint8_t p[], size_t n"):
            with self.subTest(args=args):
                fn, = parse(f"int f({args}) {{ return 0; }}", "pairs.c")
                self.assertTrue(fn.reason)
        for body in ("p++;", "n--;", "p = 0;", "n = 0;", "p[0] = 0;", "return *p;",
                     "return other(p, n);", "return p + n;", "return p == 0;", "return p;"):
            with self.subTest(body=body):
                bad, good = parse("int bad(const uint8_t *p, size_t n) {" + body + " return 0; }"
                                  "int good(int n) { return n; }", "pointer.c")
                self.assertTrue(bad.reason)
                self.assertFalse(good.reason)

    def test_mismatched_and_invalidated_guards_are_refused_before_compilation(self):
        for body in ("return p[0];", "return n ? p[1] : -1;", "return p[n - 1];",
                     "if (i <= n) return p[i];", "if (i < m) return p[i];",
                     "if (i < n) return p[i + 1];", "if (i < n) { ++i; return p[i]; }",
                     "if (i < n) { if (m) i++; return p[i]; }",
                     "if (i < n) while (m) { if (p[i]) break; ++i; }",
                     "size_t k = n; k++; if (i < k) return p[i];",
                     "size_t k = m; if (i < k) return p[i];",
                     "return i < n || p[i];", "if (n || m) return p[0];",
                     "if (i < n && i < m) return q[n];", "if (n) return p[n];"):
            with self.subTest(body=body):
                fn, = parse("int f(const uint8_t *p, size_t n, const uint8_t *q, size_t m,"
                            " unsigned i) {" + body + " return 0; }", "data.c")
                self.assertIn("guard the index", fn.reason)

    def test_guarded_header_with_private_helper(self):
        functions = parse("""#ifndef SCORE_H
#define SCORE_H
#include <stdint.h>
#include <stdbool.h>
int32_t score(int32_t x, bool invert);
static inline int32_t twice(const int32_t x) { return 2 * x; }
inline int32_t score(int32_t x, bool invert) {
    int32_t y = twice(x);
    if (invert) return -y;
    return y;
}
#endif // SCORE_H
""", "math/score.h")
        self.assertEqual([f.reason for f in functions], ["", ""])
        helper, score = functions
        self.assertEqual((helper.name, helper.line, helper.public), ("twice", 6, False))
        self.assertEqual((score.name, score.line, score.public), ("score", 7, True))
        self.assertEqual(score.params, [("x", "i32"), ("invert", "bool")])
        self.assertEqual(score.result, "i32")
        self.assertEqual(ast.unparse(score.body[0]), "y: i32 = twice(x)")
        self.assertIsInstance(score.body[1], ast.If)

    def test_cpp_types_casts_linkage_and_operators(self):
        functions = parse("""#pragma once
#include <cstdint>
#include <algorithm>
extern "C" {
    std::uint64_t widen(std::uint32_t x) {
        return static_cast<std::uint64_t>(x) << 2;
    }
}
constexpr double half(const int value) noexcept { return (double)value / 2.0; }
extern "C" bool positive(long long x) { return x > 0; }
inline unsigned clamp(unsigned int x) { return std::min(x, 100u); }
""", "ops.hpp")
        self.assertEqual([f.reason for f in functions], [""] * 4)
        widen, half, positive, clamp = functions
        self.assertEqual((widen.params, widen.result), ([("x", "u32")], "u64"))
        self.assertEqual(ast.unparse(widen.body[0]), "return u64(x) << 2")
        self.assertEqual(half.result, "f64")
        self.assertEqual(ast.unparse(half.body[0]), "return f64(value) / 2.0")
        self.assertEqual((positive.params, positive.result), ([("x", "i64")], "bool"))
        self.assertEqual(clamp.result, "u32")
        self.assertEqual(clamp.body[0].value.func.id, "min")
        self.assertTrue(clamp.body[0].value.func.builtin)
        self.assertTrue(widen.body[0].value.left.func.builtin)

    def test_unsupported_cpp_scopes_and_defaults_leave_free_functions(self):
        scoped, defaulted, free = parse("""namespace geometry { int area(int x) { return x * x; } }
int init(int n = {}) { return n; }
[[nodiscard]] auto area(int x) noexcept -> int { return x * x; }
""", "geometry.cc")
        self.assertEqual(scoped.name, "geometry::area")
        self.assertIn("namespace", scoped.reason)
        self.assertIn("default", defaulted.reason)
        self.assertEqual((free.name, free.result, free.reason), ("area", "i32", ""))

    def test_for_preserves_continue_and_bound_changes(self):
        fn, = parse("""int score(int n) {
    int total = 0;
    for (int i = 0; i < n; ++i) {
        if (i % 2 == 0) continue;
        while (n > 10) { --n; continue; }
        if (i == 7) break;
        total += i;
    }
    return total;
}""", "score.c")
        self.assertFalse(fn.reason, fn.reason)
        self.assertEqual(ast.unparse(fn.body[1]), "i: i32 = 0")
        loop = fn.body[2]
        self.assertIsInstance(loop, ast.While)
        self.assertEqual(ast.unparse(loop.test), "i < n")
        self.assertEqual([ast.unparse(x) for x in loop.body[0].body], ["i += 1", "continue"])
        self.assertEqual([ast.unparse(x) for x in loop.body[1].body], ["n -= 1", "continue"])
        self.assertEqual(ast.unparse(loop.body[2].body[0]), "break")
        self.assertEqual(ast.unparse(loop.body[-1]), "i += 1")

    def test_decreasing_unbraced_loop_and_empty_parameter_list(self):
        fn, = parse("""int total(void) {
    int i = 4, s = 0;
    for (; i > 0; i -= 2) s += i;
    return s;
}""", "total.c")
        self.assertFalse(fn.reason, fn.reason)
        self.assertEqual(fn.params, [])
        self.assertEqual([ast.unparse(x) for x in fn.body[2].body], ["s += i", "i -= 2"])

    def test_integer_arithmetic_has_source_types_before_conversion(self):
        half, mask, wide = parse("""double half(void) { return 1 / 2; }
uint32_t mask(void) { return 0xffffffff; }
uint64_t wide(void) { return 4294967296u; }""", "constants.c")
        self.assertEqual([f.reason for f in (half, mask, wide)], ["", "", ""])
        division = half.body[0].value
        self.assertIsInstance(division.op, ast.Div)
        self.assertEqual((division.left.kind, division.right.kind), ("i32", "i32"))
        self.assertEqual(mask.body[0].value.kind, "u32")
        self.assertEqual(wide.body[0].value.kind, "u64")

    def test_c_linkage_guard_and_directive_inside_a_body(self):
        bad, good = parse("""#ifndef API_H
#define API_H
#ifdef __cplusplus
extern "C" {
#endif
int bad(int x) {
#include "effects.h"
    return x;
}
int good(int x) { return x + 1; }
#ifdef __cplusplus
}
#endif
#endif
""", "api.h")
        self.assertIn("directive", bad.reason)
        self.assertEqual((good.name, good.reason, good.line), ("good", "", 10))

    def test_global_and_expired_locals_cannot_be_read(self):
        functions = parse("""int sum;
int global(void) { return sum; }
int branch(int n) { if (n) { int x = n; } return x; }
int loop(int n) { for (int i = 0; i < n; ++i) n--; return i; }
""", "scope.c")
        self.assertEqual(len(functions), 3)
        self.assertTrue(all("out-of-scope" in f.reason for f in functions))

    def test_per_function_refusals_keep_neighbors(self):
        functions = parse("""#define TWICE(x) ((x) + (x))
int pointer(int *x) { return *x; }
float narrow(float x) { return x; }
long width(long x) { return x; }
int defaulted(int x = 0) { return x; }
int state(int x) { static int count = 0; return count + x; }
int mutate(int x) { global = x; return global; }
int shadow(int x) { if (x) { int x = 2; return x; } return 1; }
int constant(const int x) { x++; return x; }
int macro(int x) { return TWICE(x); }
int good(int x) { return x * x; }
""", "partial.cpp")
        self.assertEqual([f.name for f in functions],
                         "pointer narrow width defaulted state mutate shadow constant macro good".split())
        for fn in functions[:-1]:
            self.assertTrue(fn.reason, fn.name)
            self.assertEqual(fn.body, [])
        self.assertFalse(functions[-1].reason)

    def test_overloads_and_conditional_source(self):
        functions = parse("int f(int x){return x;} double f(double x){return x;}", "api.cc")
        self.assertEqual(len(functions), 2)
        self.assertTrue(all("overload" in f.reason for f in functions))
        with self.assertRaises(Problem):
            parse("#if SPECIAL\nint value(void){return 1;}\n#endif", "api.h")
        with self.assertRaises(Problem):
            parse("int value(int x) { return x;", "api.c")
