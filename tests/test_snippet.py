"""Exercise snippet translation with actual frontends and no compiler."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, digest, wire
from blood_anything.snippet import LANGUAGES, MAX_SOURCE_BYTES, snippet


SOURCES = {
    "python": "def square(x: int) -> int: return x * x",
    "ruby": "def square(x); x * x; end",
    "bash": 'square() { echo "$(($1 * $1))"; }',
    "javascript": "export function square(x) { return x * x; }",
    "typescript": "export function square(x: number): number { return x * x; }",
    "rust": "pub fn square(x: i32) -> i32 { x * x }",
    "go": "package demo\nfunc Square(x int32) int32 { return x * x }",
    "c": "int square(int x) { return x * x; }",
    "cpp": "int square(int x) { return x * x; }",
}


class Snippet(unittest.TestCase):
    def test_all_languages_return_exact_files(self):
        self.assertEqual(set(SOURCES), set(LANGUAGES))
        for language, source in SOURCES.items():
            with self.subTest(language=language):
                result = snippet(source, language)
                self.assertEqual(result["status"], "emitted")
                self.assertEqual(result["exports"], 1)
                self.assertEqual(set(result["code"]), {"package.blood", "port.blood"})
                self.assertIn("port_square", result["code"]["port.blood"].lower())
                self.assertNotIn("source_root", result)
                self.assertNotIn(b"ba-snippet-", wire(result))
                self.assertEqual(result["files"][0]["sha256"], digest(source.encode()))
                for file, text in result["code"].items():
                    self.assertTrue(text.endswith("\n"))
                    self.assertEqual(digest(text.encode()), result["sources"][file])

    def test_partial_missing_and_unsupported(self):
        source = ("def twice(x): return x + x\n"
                  "def price(x): return twice(x) + 1\n"
                  "def upper(x): return x.upper()\n")
        report = snippet(source, "python")
        self.assertTrue(report["partial"])
        self.assertEqual((report["blocked"], report["emitted"]), (1, 2))
        self.assertNotIn("port_upper", report["code"]["port.blood"])
        selected = snippet(source, "python", functions=["price"])
        self.assertFalse(selected["partial"])
        self.assertEqual((selected["exports"], selected["emitted"]), (1, 2))
        self.assertIn("port_twice", selected["code"]["port.blood"])
        missing = snippet(source, "python", functions=["absent"])
        self.assertEqual(missing["missing"], ["absent"])
        self.assertEqual(missing["code"], {})
        for bad in ("def x(:", "def f(x): return x.upper()"):
            blocked = snippet(bad, "python")
            self.assertEqual(blocked["status"], "blocked")
            self.assertEqual(blocked["code"], {})
            self.assertTrue(blocked["unreadable"] or blocked["blocked"])

    def test_examples_specialize_untyped_inputs_without_echoing_values(self):
        private = "沙漠🦀-not-in-the-result"
        batches = [{"function": "lengthIf", "inputs": [[private, True], ["", False]]}]
        js = "export function lengthIf(label, active) { return active ? label.length : 0; }"
        result = snippet(js, "javascript", examples=batches)
        self.assertEqual(result["status"], "emitted")
        self.assertEqual(result["files"][0]["functions"][0]["params"], ["utf16", "bool"])
        self.assertIn("UTF-16LE", result["code"]["port.blood"])
        self.assertNotIn(private.encode(), wire(result))
        self.assertNotIn("examples", result)
        py = snippet("def lengthIf(label, active): return len(label) if active else 0",
                     "python", examples=batches)
        self.assertEqual(py["files"][0]["functions"][0]["params"], ["str", "bool"])
        self.assertIn("UTF-32LE", py["code"]["port.blood"])
        self.assertNotIn(private.encode(), wire(py))

    def test_example_batch_validation(self):
        source = "def price(n: int): return n * 2"
        good = {"function": "price", "inputs": [[3]]}
        for examples in ([], {}, [None], [dict(good, path="test.py")], [dict(good, inputs=[])],
                         [dict(good, inputs=[3])], [dict(good, inputs=[[]])],
                         [dict(good, function="missing")], [dict(good, inputs=[[True]])],
                         [good, dict(good, inputs=[["private-example"]])],
                         [dict(good, inputs=[[None]])], [dict(good, inputs=[[float("nan")]])],
                         [dict(good, inputs=[["\ud800"]])], [dict(good, inputs=[[[256]]])]):
            with self.subTest(examples=examples), self.assertRaises(Problem) as error:
                snippet(source, "python", examples=examples)
            self.assertNotIn("private-example", str(error.exception))
        with self.assertRaisesRegex(Problem, "library"):
            snippet(source + "\nprint(price(int(input())))", "python", app=True, examples=[good])
        with self.assertRaisesRegex(Problem, "64 KiB"):
            snippet("def size(s): return len(s)", "python",
                    examples=[{"function": "size", "inputs": [["é" * 32768]]}])
        with self.assertRaises(Problem):
            snippet(source + "\ndef other(): return 1", "python", functions=["other"], examples=[good])
        empty = snippet("def zero(): return 0", "python",
                        examples=[{"function": "zero", "inputs": [[]]}])
        self.assertEqual(empty["emitted"], 1)

    def test_application(self):
        report = snippet(SOURCES["python"] + "\nprint(square(int(input())))", "python", app=True)
        self.assertEqual(report["kind"], "app")
        self.assertEqual(report["entry"], "square")
        self.assertIn("pub fn main()", report["code"]["port.blood"])
        with self.assertRaises(Problem):
            snippet(SOURCES["go"], "go", app=True)

    def test_does_not_execute_or_leave_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp):
            flag = Path(tmp) / "unexpected"
            source = (f"open({str(flag)!r}, 'w').close()\n"
                      "raise RuntimeError('never import the snippet')\n" + SOURCES["python"])
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")):
                first = snippet(source, "python")
                second = snippet(source, "python")
                self.assertEqual(first["emitted"], 1)
                self.assertEqual(first, second)
                with self.assertRaises(Problem):
                    snippet(source, "python", app=True)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_validation_and_wire_limits(self):
        for language in ("Python", "../python", "rb", None, []):
            with self.subTest(language=language), self.assertRaises(Problem):
                snippet(SOURCES["python"], language)
        for source in ("", "   ", "\0", "\ud800", 12, b"binary"):
            with self.subTest(source=source), self.assertRaises(Problem):
                snippet(source, "python")
        for options in ({"functions": "square"}, {"functions": [[]]}, {"functions": [""]},
                        {"functions": ["../x"]}, {"functions": None}, {"app": 1}):
            with self.subTest(options=options), self.assertRaises(Problem):
                snippet(SOURCES["python"], "python", **options)
        with self.assertRaisesRegex(Problem, "selection exceeds"):
            snippet(SOURCES["python"], "python", functions=["x" * MAX_SOURCE_BYTES])
        prefix = SOURCES["python"] + "\n#"
        exact = prefix.ljust(MAX_SOURCE_BYTES - 2) + "é"
        self.assertEqual(snippet(exact, "python")["emitted"], 1)
        with self.assertRaisesRegex(Problem, "64 KiB"):
            snippet(exact + "!", "python")
        source = "".join(f"def f{i}(x): return x + 1\n" for i in range(1250))
        with self.assertRaisesRegex(Problem, "256 KiB"):
            snippet(source, "python")


if __name__ == "__main__":
    unittest.main()
