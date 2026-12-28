"""Exercise JS and TS parsing on source strings without executing project modules."""
import ast
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.translate_emit import emit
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

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_reductions_match_node_including_empty_and_shadowed_inputs(self):
        source = """
            export function score(data, bias) {
                const weighted = data.reduce((bias, data, i) => bias + data * (i + 1), bias)
                const peak = data.reduce((max, x) => { return Math.max(max, x) }, 0)
                return weighted + peak + bias
            }
        """
        fn, = self.accepted(source)
        self.assertEqual(fn.params, [("data", "bytes"), ("bias", "i32")])
        blood = emit(fn, {"score": fn}, {"score": "port_score"}, "javascript")
        self.assertIn("std.num.max(", blood)
        self.assertEqual(blood.count("for "), 2)
        self.assertNotIn("reduce(", blood)
        # Run the normalized loop IR from this trusted fixture on the same rows as Node.
        tree = ast.parse("def score(data, bias): pass")
        tree.body[0].body = fn.body
        namespace = {}
        exec(compile(ast.fix_missing_locations(tree), "<reducer fixture>", "exec"), namespace)
        inputs = [[], [0], [255], [0, 2, 127, 255], list(range(256))]
        rows = [[data, bias] for data in inputs for bias in (-5, 0, 8)]
        js = source + f"console.log(JSON.stringify({rows}.map(([a,b]) => score(Uint8Array.from(a),b))))"
        result = subprocess.check_output(["node", "--input-type=module", "-e", js], timeout=20)
        self.assertEqual([namespace["score"](bytes(a), b) for a, b in rows], json.loads(result))

    def test_typed_arrow_and_helper_reductions(self):
        count, step, total = self.accepted("""
            export const count = (data: Uint8Array, threshold: number): number =>
                data.reduce<number>((n: number, x: number): number => n + (x > threshold ? 1 : 0), 0)
            const step = (sum: number, b: number) => sum + b
            export function total(data: Uint8Array) {
                return data.reduce((sum, b) => step(sum, b), 0)
            }
        """, "stats.mts")
        symbols = {fn.name: fn for fn in (count, step, total)}
        names = {name: "port_" + name for name in symbols}
        self.assertEqual(count.result, "i32")
        self.assertIn("v_threshold", emit(count, symbols, names, "typescript"))
        self.assertIn("port_step(", emit(total, symbols, names, "typescript"))

    def test_block_unsupported_reducers_and_keep_neighbors(self):
        bad, = parse("export const f = (a: number) => a.reduce((n,b) => n+b, 0)", "bad.mts")
        self.assertIn("Uint8Array", bad.reason)
        for args in ["(a, x) => a + x", "(a) => a, 0", "(a, a) => a, 0",
                     "(a, x, i, data) => a + i, 0", "(a, x) => { x++; return a }, 0",
                     "(a, x) => {return\n x}, 0", "(a, x) => x++, 0", "(a, x) => a + x, 0, 1",
                     "(a, x) => a + x, x", "async (a, x) => a + x, 0"]:
            with self.subTest(args=args):
                bad, good = parse(f"export const bad = data => data.reduce({args}); "
                                  "export const good = data => data.length", "stats.mjs")
                self.assertTrue(bad.reason)
                self.assertFalse(good.reason)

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

    def test_immutable_module_literals_and_ratios(self):
        pixel, low, mask, local = self.accepted("""
            export const pitch: number = 420 / 255
            const epsilon = 0.001, MASK = 0x7f
            export const pixel = (n: number) => pitch * n + 4
            export const low = (x: number) => Math.abs(x) <= epsilon
            export const mask = (n: number) => n & MASK
            export const local = (pitch: number) => pitch + 1
        """, "numbers.ts")
        self.assertEqual((pixel.result, low.result, mask.result, local.result),
                         ("f64", "bool", "i32", "i32"))
        self.assertIn(repr(420 / 255), emit(pixel, {}, {"pixel": "port_pixel"}, "typescript"))
        self.assertEqual(ast.unparse(low.body[-1].value), "abs(x) <= 0.001")
        self.assertEqual(ast.unparse(mask.body[-1].value), "n & 127")
        self.assertEqual(ast.unparse(local.body[-1].value), "pitch + 1")

    def test_constants_do_not_evaluate_code_or_guess_at_shadowed_names(self):
        for declaration in ["let K = 7", "var K = 1", "const K = 2; K = 1", "const K = 3 / 0",
                            "const K = 3; const K = 2", "const K = f()", "const K = data[0]"]:
            with self.subTest(declaration=declaration):
                fn, = parse(declaration + "; export const score = x => K*x", "score.mjs")
                self.assertTrue(fn.reason)
        for body in ["return K; const K = 0", "if (x) {var K = 1} return K"]:
            fn, = parse("const K = 5; export function score(x) {" + body + "}", "score.mjs")
            self.assertTrue(fn.reason)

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

    def test_resolved_imports_preserve_alias_and_propagate_types(self):
        source = """
            import {ratio as portion, accepts as ok} from "./math.mts"
            export const scored = (x: number): number => adjust(x) + 1
            function adjust(x: number) { return portion(x) }
            export const eligible = (x: number) => ok(x)
        """
        imported = {"portion": "f64", "ok": "bool"}
        scored, adjust, eligible = parse(source, "score.mts", imported=imported)
        self.assertEqual([fn.result for fn in (scored, adjust, eligible)], ["f64", "f64", "bool"])
        self.assertEqual(adjust.body[0].value.func.id, "portion")
        self.assertEqual(imported, {"portion": "f64", "ok": "bool"})
        for fn in parse(source, "score.mts"):
            if fn.name in {"adjust", "eligible"}:
                self.assertTrue(fn.reason)

    def test_imported_helper_does_not_override_shadowing_or_math(self):
        source = """
            import {accepts as abs} from "./logic.mjs";
            export const check = x => abs(x)
            export const magnitude = x => Math.abs(x)
            export const shadow = abs => abs(3)
            export const unresolved = x => missing(x)
        """
        check, magnitude, shadow, unresolved = parse(source, "score.mjs", imported={"abs": "bool"})
        self.assertEqual((check.result, magnitude.result), ("bool", "i32"))
        self.assertTrue(shadow.reason)
        self.assertTrue(unresolved.reason)
