"""Exercise JS and TS parsing on source strings without executing project modules."""
import ast
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.translate_js import parse


class JavaScript(unittest.TestCase):
    def accepted(self, source, path="demo.mjs"):
        functions = parse(source, path)
        self.assertTrue(functions)
        for fn in functions:
            self.assertFalse(fn.reason, (fn.name, fn.reason))
        return functions

    def test_esm_helpers_and_return_types(self):
        module = """
        // export function imaginary() {}
        export const valid = x => allowed(x) && x !== 7
        const allowed = (n) => n >= 0 && n < 10
        export default function limit(n) {
            const safe = Math.min(100, Math.max(0, n))
            return valid(safe) ? safe : 0
        }
        """
        valid, allowed, limit = self.accepted(module)
        self.assertEqual([(f.name, f.result, f.public) for f in (valid, allowed, limit)],
                         [("valid", "bool", True), ("allowed", "bool", False), ("limit", "i32", True)])
        self.assertEqual((valid.line, limit.origin), (3, "default"))
        self.assertIsInstance(limit.body[-1].value, ast.IfExp)
        self.assertEqual(ast.unparse(limit.body[0].value), "min(100, max(0, n))")

    def test_cjs_and_separate_exports(self):
        predictor, = self.accepted('''"use strict";
            module.exports = function predict(x, y, z) {
                const d = x + y - z
                if (Math.abs(d - x) < Math.abs(d - y)) return x
                return y
            };''', "predict.cjs")
        self.assertEqual((predictor.name, predictor.public, predictor.origin),
                         ("predict", True, "default"))
        saved, = self.accepted("exports.saved = function (x) {return x*3;}", "data.cjs")
        self.assertEqual((saved.name, saved.public), ("saved", True))
        helper, arrow = self.accepted("""
            function left(x) { return x-1 }
            const right = x => x + 1;
            export {left as previous, right};
        """)
        self.assertEqual((helper.public, helper.origin, arrow.public), (True, "previous", True))

    def test_typescript_number_boolean_and_byte_indices(self):
        count, = self.accepted("""
            export const count = (data: Uint8Array, target: number, skip: boolean): number => {
                let hits: number = 0;
                for (let i: number = 0; i < data.length; ++i) {
                    if (skip && i === 0) continue;
                    if (data[i] === target) ++hits;
                }
                return hits;
            }
        """, "count.mts")
        self.assertEqual(count.params, [("data", "bytes"), ("target", "i32"), ("skip", "bool")])
        loop = count.body[1]
        self.assertIsInstance(loop, ast.For)
        self.assertEqual(ast.unparse(loop.iter), "range(0, len(data), 1)")
        self.assertIsInstance(loop.body[0].body[0], ast.Continue)
        self.assertIsInstance(loop.body[1].body[0], ast.AugAssign)

    def test_byte_for_of_and_descending_loop(self):
        total, = self.accepted("""
            export function sum(a) {
                let s = 0;
                for (const byte of a) s += byte;
                for (let i = a.length - 1; i >= 0; i -= 2) {
                    if (a[i] === 0) break;
                    s -= a[i];
                }
                while (s < 0) s++;
                return s;
            }
        """)
        self.assertEqual(total.params, [("a", "bytes")])
        self.assertEqual(ast.unparse(total.body[1].iter), "a")
        self.assertEqual(ast.unparse(total.body[2].iter), "range_inclusive(len(a) - 1, 0, -2)")
        self.assertIsInstance(total.body[3], ast.While)

    def test_math_and_number_division(self):
        floor, mean, abs_fn, size = self.accepted("""
            export const floor = (x: number) => Math.floor(x / 3)
            export const mean = (a: number, b: number): number => (a + b) / 2
            export function abs(x: number) { return Math.abs(x); }
            export const len = (b: Uint8Array) => b.length
        """, "math.ts")
        self.assertIsInstance(floor.body[0].value.op, ast.FloorDiv)
        self.assertEqual((floor.result, mean.result), ("i32", "f64"))
        for fn in (abs_fn, size):
            self.assertTrue(fn.body[0].value.func.builtin)

    def test_refuse_one_function_and_keep_neighbors(self):
        for body in [
            "return\n x + 1", "const k = 3; k++; return k", "missing = x; return x",
            "if (x) { let k = x; } return k", "if (x) { const x = 4; return x; } return 0",
            "for (let i = 0; i < x; ++i) { x--; } return x",
            "for (let i = 0; i < x; ++i) { ++i; } return x",
            "for (let i = 0; i < x; --i) {} return 0",
            "return Math.random()", "return abs(x)", "return Math.floor(x + 0.5)",
            "return x.map(y => y * 2)", "return `Hello ${x}`", "return /}/.test(x)",
        ]:
            with self.subTest(body=body):
                bad, good = parse(f"export function bad(x) {{ {body} }} export const good=x=>x;",
                                  "sample.js")
                self.assertTrue(bad.reason)
                self.assertFalse(good.reason)

    def test_fail_closed_on_unsupported_signatures(self):
        functions = parse("""
            export function one(x = 3) { return x; }
            export async function two(x) { return x; }
            export function* three(x) { yield x; }
            export const four = (x?: number) => x
            export const five = (s: string): number => s.length
            export function six(Math: number) { return Math.abs(0) }
            export const seven = (a: number, b: number) => a + b
        """, "input.ts")
        self.assertEqual(len(functions), 7)
        self.assertTrue(all(f.reason for f in functions[:-1]))
        self.assertFalse(functions[-1].reason)
        with self.assertRaises(Problem):
            parse("export const incomplete = x => {", "demo.mjs")

    def test_commonjs_mixed_exports_and_duplicate_definitions(self):
        a, b, hidden = self.accepted("""
            const a = n => n + 1, b = n => n - 1, hidden = n => n * 2
            module.exports = {list: [1, 2], nested: {a: 1, b:2}, a, subtract: b}
        """, "file.cjs")
        self.assertEqual((a.public, b.public, b.origin, hidden.public),
                         (True, True, "subtract", False))
        results = parse("function f(x:number):number; function f(x:number){return x}", "data.ts")
        self.assertEqual(len(results), 2)
        self.assertTrue(all(f.reason for f in results))

    def test_shadowing_reassignment_and_positions(self):
        f, g, h, safe = parse("""
            let f = n => n * 2
            f = n => n * 3
            export function g(x) { return Math.min(x, 0); let Math = 3; }
            export function h(x) { return safe(x); const safe = 0; }
            export function safe(x) {
                "use strict"
                return x
            }
        """, "input.mjs")
        self.assertTrue(all(fn.reason for fn in (f, g, h)))
        self.assertFalse(safe.reason)
        self.assertEqual((safe.line, safe.body[0].lineno, safe.body[0].end_lineno), (6, 8, 8))
        changed, = parse("Math.abs = x => -1; export function g(x){return Math.abs(x)}", "calc.js")
        self.assertTrue(changed.reason)
