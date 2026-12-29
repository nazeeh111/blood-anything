"""Exercise compound types through static translation and their actual wire adapters."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.runtime.call import invoke
from blood_anything.snippet import snippet
from blood_anything.translate_cases import cases, input_hints


class Structured(unittest.TestCase):
    def test_rust_keeps_fallible_helpers_and_only_exports_the_boundary(self):
        body = r'''
fn some(n: i32) -> Option<i32> {
    if n == 0 { return None; }
    Some(n)
}
pub fn get(n: i32) -> Result<i32, &'static str> {
    let x = some(n).ok_or("cost: $price")?;
    Ok(x)
}'''
        report = snippet(body, "rust")
        self.assertEqual(report["exports"], 1)
        code = report["code"]["port.blood"]
        self.assertIn("-> Option<i32>", code)
        self.assertIn("-> Result<i32, str>", code)
        self.assertIn('ok_or("cost: $$price")', code)
        self.assertIn("return .Err(", code)
        self.assertEqual(code.count("@export"), 1)
        self.assertIn('wire_port_get', code)
        self.assertNotIn("wire_port_some", code)

    def test_reject_unsupported_payload_and_wrong_propagation(self):
        for header, body in [
            ("Option<u64>", "Some(5)"),
            ("Result<i32, i32>", "Err(2)"),
            ("Option<i32>", "Ok(3)"),
            ("Option<i32>", 'let x = value(n).ok_or("missing")?; Some(x)'),
            ("Result<i32, &'static str>", 'Err("' + "😀" * 1025 + '")'),
            ("Result<i32, &'static str>", 'Err(message())'),
            ("i32", "value(n)?"),
        ]:
            with self.subTest(header=header, body=body[:24]):
                source = ("fn value(x: i32) -> Option<i32> { Some(x) }\n"
                          f"pub fn trial(n: i32) -> {header} {{ {body} }}")
                self.assertEqual(snippet(source, "rust")["exports"], 0)

    def test_no_payload_can_overlap_a_tag_or_invalid_length(self):
        opt = {"result": "option_i32"}
        res = {"result": "result_i32"}
        def fail(buf):
            buf[:4] = "🤔".encode()
            return 2**31 + 4
        self.assertEqual(invoke(res, fail, []), {"err": "🤔"})
        self.assertEqual(invoke(res, lambda b: 2**31, []), {"err": ""})
        self.assertEqual(invoke(opt, lambda: 2**31, []), {"none": True})
        for value in (-2**31, 0, 2**31 - 1):
            self.assertEqual(invoke(res, lambda b: value, []), {"ok": value})
            self.assertEqual(invoke(opt, lambda: value, []), {"some": value})
        for bad in (True, -2**31 - 1, 2**31 + 4097, 2.0):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                invoke(res, lambda b: bad, [])

    def test_string_arrays_are_distinct_from_bytes(self):
        for rows in ([[[]], [["", "🙂"]]], [[["a"]], [[]]]):
            self.assertEqual(input_hints([{"function": "f", "inputs": rows}]), {"f": ["strings"]})
        for rows in ([[[1]], [["a"]]], [[["a", False]]], [[["\ud800"]]]):
            with self.assertRaises(Problem):
                input_hints([{"function": "f", "inputs": rows}])
        batch, = cases({"f": {"params": ["strings"]}}, 120, 7, -1, 1)
        self.assertEqual(len(set(map(json.dumps, batch["inputs"]))), 120)
        self.assertEqual(input_hints([batch]), {"f": ["strings"]})

    def test_order_preserving_filter_forms(self):
        for source in (
            'export const f = (xs: string[]): string[] =>\n xs.filter(s => s === "X")',
            'export function f(xs: string[]) {return xs.filter((s: string) => !s.startsWith("#"))}',
            'export function f(xs: string[]) {let r: string[]=[];for (const x of xs){if (x.length) {r.push(x);}}return r;}',
            'export function f(xs: string[]) {let r=[]; for (const x of xs){if (!x.length) continue; r.push(x)}return r}',
        ):
            with self.subTest(source=source):
                report = snippet(source, "typescript")
                self.assertEqual(report["exports"], 1, report["files"])
                self.assertIn("mut output: [u8]", report["code"]["port.blood"])

    def test_untyped_wrapper_does_not_hide_a_supported_filter(self):
        source = ('export const visible = xs => xs.filter(x => x !== ""); '
                  'export const clean = xs => visible(xs)')
        examples = [{"function": "visible", "inputs": [[["a", ""]]]}]
        selected = snippet(source, "javascript", functions=["visible"], examples=examples)
        self.assertFalse(selected["partial"])
        self.assertIn('@export("port_visible")', selected["code"]["port.blood"])

        report = snippet(source, "javascript", examples=examples)
        self.assertEqual((report["exports"], report["blocked"]), (1, 1))
        _, wrapper = report["files"][0]["functions"]
        self.assertEqual((wrapper["name"], wrapper["status"]), ("clean", "blocked"))
        self.assertIn("string filter", wrapper["reason"])
        self.assertNotIn("port_clean", report["code"]["port.blood"])

    def test_reject_non_filter_semantics(self):
        for value in ("xs.map(x => x)", "xs.filter(x => xs.length > 1)",
                      "xs.filter(x => x.trim())", "xs.filter(x => x[0] === 'a')",
                      "xs.filter(x => x.length > 0).sort()", "xs.filter(x => x.length++)"):
            doc = snippet(f"export function f(xs: string[]) {{return {value}}}", "typescript")
            self.assertEqual(doc["exports"], 0, value)
        body = "let r=[];for(const x of xs){if (x.length<2) continue; r.push(x);r.push(x);}return r;"
        self.assertEqual(snippet("export function f(xs: string[]) {" + body + "}", "typescript")["exports"], 0)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_invalid_output_lengths_and_read_only_arrays(self):
        subprocess.run(["node", "--input-type=module", "-e", """
          import {stringFilter} from './src/blood_anything/runtime/port.mjs'
          import assert from 'node:assert/strict'
          const words = ["\\0", "", "🤔", "e\\u0301", "🧪"]
          const copy = stringFilter((data, out) => { out.set(data); return BigInt(data.length) }, true)
          assert.deepEqual(copy(words), words)
          for (const value of [-1n, 1n, 3n, 9n, 0]) {
            assert.throws(() => stringFilter(() => value, true)(["x"]), RangeError)
          }
          assert.throws(() => stringFilter(xs => xs.reverse(), false)(["x","y"]), /read-only/)
          for (const invalid of [[, "a"], ["\\ud800"], [1], new Uint8Array(5)]) {
            assert.throws(() => copy(invalid), TypeError)
          }
        """], cwd=ROOT, check=True, timeout=90)
