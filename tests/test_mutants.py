"""Check source coordinates and which Blood edits are eligible."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.mutants import Site, sites
from blood_anything.translate_argv import main_function


def operators(source, **kwargs):
    return [s.before for s in sites(source, **kwargs)]


class Mutants(unittest.TestCase):
    def test_real_programs_and_probes(self):
        for path, expected in [
            ("tests/probe/port.blood", ["!=", "-", "+"]),
            ("examples/cli/port/main.blood", ["=="]),
            ("examples/boundary/port/score.blood", ["*", "%"]),
            ("examples/boundary/standalone/port.blood", ["*", "+"]),
            ("examples/boundary/port/package.blood", []),
        ]:
            with self.subTest(path=path):
                self.assertEqual(operators((ROOT / path).read_text()), expected)

    def test_function_selection_is_by_blood_name(self):
        app = main_function("score", ["utf16", "i32"], "i32")
        code = 'pub fn score(t: [u8], n: i32) -> i32 { n + 2 }\n' + app
        self.assertEqual(operators(code, symbols={"score"}), ["+"])
        self.assertEqual(operators(code, symbols={"main"}), [">", ">"])
        self.assertEqual(operators(code, symbols=set()), [])
        self.assertEqual(operators(code, symbols={"scor"}), [])

    def test_comments_literals_and_original_offsets(self):
        body = r'''pub fn example() -> bool {
            /* outer { /* false */ true } */ // + 1
            let msg = "escaped \" == true + - { }"
            let bytes = b"+ false"
            let quote = '\''
            let n = -1.2e-5f64
            let m = 10E+2
            /* 🩸 */ true != false
        }'''.replace("\n", "\r\n")
        p = body.index("true !=")
        self.assertEqual(list(sites(body)), [
            Site(p, 8, 21, "true", "false"),
            Site(p + 5, 8, 26, "!=", "=="),
            Site(p + 8, 8, 29, "false", "true"),
        ])

    def test_skip_metadata_generics_and_loop_control(self):
        source = """@some(true)
        priv fn f<T>(n: i32) -> Vec<T> needs { IO } fails { Error } {
            @metadata(false)
            let v: Vec<Vec<T>> = Vec.with_capacity<Vec<T>>(n)
            assert(n > 0 && (n - 2) != 0)
            while n > 0 { n = n - 1 }
            loop { if true { break } }
            for i in 0..(n + 1) { if i < n { v.push(i + 1) } }
            v
        }
        test "helper" { if true { assert(f(1) == 0) } }
        """
        self.assertEqual(operators(source), ["<", "+"])

    def test_binary_tokens(self):
        source = """fn f(x: i32, y: i32) -> i32 {
            let a = x << 1
            let b = x >> 1
            x += 1
            if x<=y || x>=y || x==y || x!=y { return -1 }
            if x<y || x>y { return x*-y }
            x + (x - y) / 2 % 3
        }"""
        expected = [("<=", ">"), (">=", "<"), ("==", "!="), ("!=", "=="),
                    ("<", ">="), (">", "<="), ("*", "+"), ("+", "-"),
                    ("-", "+"), ("/", "*"), ("%", "/")]
        self.assertEqual([(s.before, s.after) for s in sites(source)], expected)

    def test_multiline_literals_compact_types_and_unary_sign(self):
        code = '''fn choose(x: i32) -> i32 {
            let literal = """ " + true "
            false >= """
            let v: Vec<Vec<i32>>=Vec.new<Vec<i32>>()
            let f = build<fn(i32) -> i32>()
            let n = value(x)
            -n + 1
        }'''
        for newline in ("\n", "\r", "\r\n"):
            source = code.replace("\n", newline)
            self.assertEqual(list(sites(source)), [Site(source.index("+ 1"), 7, 16, "+", "-")])

    def test_deterministic_splices_on_handwritten_ports(self):
        for path in (ROOT / "examples/pixelmatch/port").glob("*.blood"):
            source = path.read_text()
            found = list(sites(source))
            self.assertEqual(found, sorted(sites(source)))
            for s in found:
                self.assertTrue(source.startswith(s.before, s.offset))
                line = source.splitlines()[s.line - 1]
                self.assertTrue(line.startswith(s.before, s.column - 1))
                self.assertNotEqual(s.before, s.after)
