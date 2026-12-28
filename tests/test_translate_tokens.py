"""Exercise the shared grammar without executing source or translated code."""
import ast
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_tokens import Cursor, Token, lex


def cursor(source, language):
    return Cursor(lex(source, language), language)


def expression(source, language):
    parser = cursor(source, language)
    value = parser.expr()
    if parser.peek():
        raise parser.error("unexpected trailing input")
    return value


class Tokens(unittest.TestCase):
    def test_opaque_literals_and_nested_groups(self):
        for language, literal in [
            ("rust", 'r###" } /* " {"###'),
            ("cpp", 'R"tag("} // )tag"'),
            ("javascript", r"/[{}()\\\]]+/g"),
            ("typescript", "`text ${a + b} }`"),
            ("javascript", "`outer ${` } ` + fn({x: '}'}) /* } */}`"),
            ("go", "`} /* \\`"),
            ("c", r'"text \" { // "'),
        ]:
            with self.subTest(language=language):
                c = cursor("{ f([1, (2)]); return " + literal + "; } next", language)
                body = c.group()
                self.assertEqual(body[-2].text, literal)
                self.assertEqual(c.take(), "next")
                self.assertEqual(c.peek(), "")
                self.assertEqual(c.peek(-1), "next")
                with self.assertRaises(Problem):
                    c.take()

    def test_rust_labels_comments_and_ranges(self):
        source = "/* /* nested */\n */ #[inline] fn sum<'a>(s: &'a [u8]) -> i32 { 0..=3 }"
        tokens = lex(source, "rust")
        self.assertEqual(tokens[0], Token("#", 2))
        self.assertEqual([t.text for t in tokens],
                         "# [ inline ] fn sum < 'a > ( s : & 'a [ u8 ] ) -> i32 { 0 ..= 3 }".split())

    def test_c_comments_preserve_line_numbers(self):
        tokens = lex("/* /*/ int a; // \\\n int b;\nint c;", "cpp")
        self.assertEqual([t.text for t in tokens], ["int", "a", ";", "int", "c", ";"])
        self.assertEqual(tokens[-1].line, 3)

    def test_refuse_unsupported_body_without_losing_next_function(self):
        c = cursor('{\n return "}" + x;\n} { return 7; }', "c")
        body = Cursor(c.group(), "c")
        with self.assertRaisesRegex(Problem, "line 2"):
            body.statement()
        self.assertEqual(c.block()[0].value.value, 7)
        self.assertEqual(c.peek(), "")

    def test_unbalanced_input(self):
        for source in ['{ "unterminated', "{ /* unclosed", "{ [1) }", "{ f()"]:
            with self.subTest(source=source), self.assertRaises(Problem):
                cursor(source, "javascript").group()

    def test_deep_nesting_is_a_local_refusal(self):
        deep = "(" * 1000 + "1" + ")" * 1000
        for language in ("rust", "go"):
            with self.subTest(language=language):
                c = cursor("{ " + deep + " } { return 1 }", language)
                with self.assertRaisesRegex(Problem, "nesting"):
                    Cursor(c.group(), language).expr()
                self.assertEqual(c.block()[0].value.value, 1)

    def test_language_precedence(self):
        for language, source, expected in [
            ("c", "a & b == c", "a & (b == c)"),
            ("rust", "a & b == c", "(a & b) == c"),
            ("go", "a + b << c | d", "(a + (b << c)) | d"),
            ("cpp", "a + b << c | d", "((a + b) << c) | d"),
            ("go", "x &^ mask ^ y", "(x & (~mask)) ^ y"),
            ("typescript", "a !== b && c || !d", "((a != b) and c) or (not d)"),
            ("javascript", "x ? a : y ? b : c", "a if x else (b if y else c)"),
            ("c", "a < b < c", "(a < b) < c"),
            ("cpp", "-std::abs(a[i]) * b + c", "(-abs(a[i])) * b + c"),
            ("javascript", "Math.max(a.length, 2)", "max(len(a), 2)"),
        ]:
            with self.subTest(language=language, source=source):
                self.assertEqual(ast.dump(expression(source, language)),
                                 ast.dump(ast.parse(expected, mode="eval").body))

    def test_numeric_types_and_bases(self):
        for language, source, value, kind in [
            ("c", "0xAbcU", 0xABC, "u32"),
            ("cpp", "50ULL", 50, "u64"),
            ("cpp", "1'000'000U", 1_000_000, "u32"),
            ("rust", "0xff_u64", 255, "u64"),
            ("rust", "0xf64", 0xf64, None),
            ("rust", "1_000i32", 1000, "i32"),
            ("rust", "2f64", 2.0, "f64"),
            ("rust", "1_usize", 1, "u64"),
            ("rust", "1isize", 1, "i64"),
            ("go", "077", 63, None),
            ("go", "0o77", 63, None),
            ("c", "010", 8, None),
            ("typescript", ".125e+1", 1.25, None),
        ]:
            with self.subTest(language=language, source=source):
                node = expression(source, language)
                self.assertEqual((node.value, node.kind), (value, kind))

    def test_reject_ambiguous_or_unsupported_forms(self):
        for language, source in [
            ("cpp", "5L"), ("c", "0x2p3"), ("c", "a === b"),
            ("rust", "a < b < c"), ("rust", "a ? b : c"), ("rust", "3u128"),
            ("javascript", "1n"), ("typescript", "1e9999"), ("javascript", "077"),
            ("go", "x++"), ("go", "~x"), ("go", "x\n+ y"),
            ("go", "f(x\n)"), ("go", "data[x\n]"), ("javascript", "(helper)(x)"),
        ]:
            with self.subTest(language=language, source=source), self.assertRaises(Problem):
                expression(source, language)

    def test_language_specific_statement_endings(self):
        js = cursor("{x++\n--y\nreturn x\n + y}", "javascript").block()
        self.assertEqual([ast.unparse(n) for n in js], ["x += 1", "y -= 1", "return x + y"])
        go = cursor("{x &^= 7\ny++\nreturn ^x}", "go").block()
        self.assertEqual([ast.unparse(n) for n in go], ["x &= ~7", "y += 1", "return ~x"])
        for language, source in [
            ("typescript", "{return /*\n*/ 5}"), ("javascript", "{return\u2028x}"),
            ("c", "{return 2}"), ("go", "{x\n++}"), ("go", "{if ok\n{return 1}}"),
            ("javascript", "{x = 1 y = 2}"), ("c", "{return y++;}"),
        ]:
            with self.subTest(language=language, source=source), self.assertRaises(Problem):
                cursor(source, language).block()

    def test_unbraced_control_flow(self):
        stmts = cursor("{while (a) if (b) { ++x; continue; } else break; return x;}", "c").block()
        self.assertEqual(ast.unparse(stmts[0]), "while a:\n    if b:\n        x += 1\n"
                         "        continue\n    else:\n        break")
        self.assertEqual(ast.unparse(stmts[1]), "return x")
