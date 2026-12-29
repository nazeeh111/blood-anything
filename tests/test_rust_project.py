"""A structured Rust module should lower and declare its coverage without compiling."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, b64
from blood_anything.rust_project import coverage
from blood_anything.snippet import snippet
from blood_anything.translate import translate

SENSOR = """
pub struct Reading { count: i64 }
impl Reading {
    pub fn advance(&mut self, extra: i64) { self.count += adjusted(extra); }
    pub fn value(&self) -> i64 { self.count }
}
fn adjusted(n: i64) -> i64 { n + 1 }
fn label(n: &str) -> usize { n.len() }
"""


class RustProject(unittest.TestCase):
    def test_typed_selection_retains_only_needed_dependencies(self):
        data = snippet(SENSOR, "rust", functions=["Reading__advance"])
        self.assertEqual((data["kind"], data["emitted"], data["exports"]), ("module", 2, 1))
        self.assertIn("pub fn port_adjusted", data["code"]["port.blood"])
        self.assertIn("port_Reading__advance(mut arg0, arg1)", data["code"]["wire.blood"])
        self.assertNotIn("port_Reading__value", data["code"]["port.blood"])
        scalar = snippet(SENSOR, "rust", functions=["label"])
        self.assertEqual(scalar["emitted"], 1)
        self.assertNotIn("wire.blood", scalar["code"])

    def test_one_unsupported_scalar_does_not_discard_methods(self):
        data = snippet(SENSOR, "rust")
        self.assertEqual(data["emitted"], 3)
        self.assertTrue(data["partial"])
        self.assertIn("select this function alone", data["files"][0]["functions"][-1]["reason"])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, out = root / "sensor.rs", root / "draft"
            src.write_text(SENSOR)
            report = translate(src, out)
            self.assertEqual(report["emitted"], data["emitted"])
            self.assertFalse((out / "caller").exists())
            for name, raw in data["code"].items():
                self.assertEqual((out / "port" / name).read_text(), raw.replace("snippet.rs", "sensor.rs"))

    def test_missing_scalar_cannot_leave_a_dangling_method(self):
        data = snippet(SENSOR.replace("n + 1", "n + unknown(n)"), "rust")
        self.assertNotIn("port_adjusted", data["code"]["port.blood"])
        self.assertNotIn("port_Reading__advance", data["code"]["port.blood"])
        self.assertEqual(data["emitted"], 1)

    def test_readback_checks_each_operation_in_every_batch(self):
        report = snippet(SENSOR, "rust", functions=["Reading__value"])
        record = report["files"][0]

        def count(data, source="0 8\n0 -1\n"):
            return coverage(record, [{"input": source, "expected": dict(exit=0, stdout=b64(data))}])

        result = b"Reading__value i64 8\nReading__value i64 -1\n"
        self.assertEqual(count(result), 2)
        for broken in (b"", result.splitlines(keepends=True)[0], result.replace(b"value", b"total")):
            with self.assertRaises(Problem):
                count(broken)
        with self.assertRaises(Problem):
            count(result, "1 8\n1 -1\n")

    def test_rust_examples_need_full_record_shape(self):
        selected = ["Reading__advance"]
        data = snippet(SENSOR, "rust", functions=selected, examples=[
            {"function": selected[0], "inputs": [[{"count": 3}, -1]]}])
        self.assertEqual(data["exports"], 1)
        with self.assertRaises(Problem):
            snippet(SENSOR, "rust", functions=selected, examples=[
                {"function": selected[0], "inputs": [[{"extra": 3}, -1]]}])

    def test_validate_wide_shift_count_before_narrowing(self):
        data = snippet("fn bits(x:u32, k:u64)->u32{x << k}", "rust", functions=["bits"])
        code = data["code"]["port.blood"]
        self.assertLess(code.index("assert("), code.index("to_u32()"))


if __name__ == "__main__":
    unittest.main()
