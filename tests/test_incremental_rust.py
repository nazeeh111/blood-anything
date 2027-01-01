"""A Rust edit must exactly match full translation, including after changing calls."""
from collections import OrderedDict
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything import engine, translate_rust
from blood_anything.core import parse, wire
from blood_anything.incremental import MAX_FUNCTIONS, ModuleEdits

MODULE = """// Integer rates

pub fn base(x: i64) -> i64 { x * 7 }

pub fn fee(x: i64) -> i64 {
    let cost = x * 5;
    if cost > 30 { cost - 4 } else { cost }
}

pub fn debit(n: u32) -> u32 { n + 1 }
pub fn credit(n: i32) -> i32 { n - 1 }
"""


class RustEdits(unittest.TestCase):
    def setUp(self):
        self.edits = ModuleEdits()

    def compare(self, source, **options):
        frame = wire(dict(language="rust", source=source, id=2, **options))
        cold = engine._reply(frame, OrderedDict())
        with patch.object(translate_rust, "parse", wraps=translate_rust.parse) as parse_rust:
            actual = engine._reply(frame, OrderedDict(), self.edits)
        self.assertEqual(cold, actual)
        self.assertTrue(parse(actual)["ok"])
        return [call.args[0] for call in parse_rust.call_args_list]

    def test_declarations_are_read_once_and_never_kept_between_requests(self):
        ordinary = "pub fn amount(n:i64)->i64 {\n    n * 7\n}\n"
        for source in (ordinary, MODULE, MODULE.replace("x * 7", "x * 9")):
            frame = wire(dict(language="rust", source=source, id=1))
            expected = engine._reply(frame, OrderedDict())
            with patch.object(translate_rust, "_items", wraps=translate_rust._items) as scan:
                actual = engine._reply(frame, OrderedDict(), self.edits)
            self.assertEqual(expected, actual)
            self.assertEqual(scan.call_count, 1)
            self.assertNotIn("Token(", repr(vars(self.edits)))
            self.assertEqual(len(self.edits.entries), 0 if source == ordinary else 4)

    def test_single_and_multiple_edits_lower_only_changed_items(self):
        self.compare(MODULE)
        self.assertEqual(len(self.edits.entries), 4)
        first = MODULE.replace("x * 5", "x * 9")
        changed, = self.compare(first)
        self.assertIn("pub fn fee", changed)
        self.assertNotIn("pub fn debit", changed)
        self.assertNotIn("pub fn base", changed)
        second = first.replace("* 7", "* 2").replace("n - 1", "n + 5")
        changed, = self.compare(second)
        self.assertIn("pub fn base", changed)
        self.assertIn("pub fn credit", changed)
        self.assertNotIn("pub fn fee", changed)
        self.assertFalse(self.compare(second.replace("Integer rates", "PRIVATE COMMENT")))
        self.assertNotIn("PRIVATE COMMENT", repr(vars(self.edits)))

    def test_lookahead_comment_cannot_raise_the_expression_depth_limit(self):
        # Recursion headroom varies across versions and callers.
        for depth in range(222, 252):
            body = ("pub fn alpha(x:i64)->i64{x+1}\npub fn beta(x:i64)->i64{let y=x"
                    + "+1" * depth + "; y}\npub fn gamma(x:i64)->i64{x+3}\n")
            edits = ModuleEdits()
            for comment in ("struct", "marker"):
                frame = wire(dict(id=1, source="// " + comment + "\n" + body, language="rust"))
                self.assertEqual(engine._reply(frame, OrderedDict(), edits),
                                 engine._reply(frame, OrderedDict()), depth)

    def test_changes_to_layout_and_line_numbers(self):
        self.compare(MODULE)
        moved = MODULE.replace("x * 7", "x *\n        7")
        self.compare(moved)
        self.compare(moved.replace("x * 5", "x * 15"))
        for src in (MODULE[:-1], "\n\n" + MODULE, MODULE.replace("\n", "\r\n"),
                    MODULE.replace("pub fn debit", "pub\nfn debit"),
                    MODULE.replace("}\npub fn credit", "} pub fn credit"),
                    MODULE.replace("x * 7", "x * 7\n\n"),
                    MODULE + "pub fn extra(n:i64)->i64 { n-3 }\n"):
            self.compare(src)

    def test_new_and_removed_calls_resolve_against_exact_sibling_types(self):
        self.compare(MODULE)
        linked = MODULE.replace("x * 5", "base(x)")
        changed, = self.compare(linked)
        self.assertIn("pub fn fee", changed)
        self.assertNotIn("pub fn base", changed)
        self.assertNotIn("pub fn credit", changed)
        changed, = self.compare(linked.replace("base(x)", "x - 3"))
        self.assertIn("pub fn fee", changed)
        self.assertNotIn("pub fn base", changed)

    def test_private_helper_shared_by_forward_and_transitive_callers(self):
        linked = """pub fn cart(n:i64)->i64{tax(n)+1}
fn tax(n:i64)->i64{rate(n)*3}
pub fn total(n:i64)->i64{cart(n)+tax(n)}
fn rate(n:i64)->i64{n+2}
pub fn separate(n:i64)->i64{n-10}
pub fn other(n:i64)->i64{separate(n)*2}
"""
        self.compare(linked)
        self.assertEqual(len(self.edits.entries), 6)
        changed, = self.compare(linked.replace("n+2", "n-7"))
        self.assertEqual(changed.strip(), "fn rate(n:i64)->i64{n-7}")
        changed, = self.compare(linked.replace("n+2", "n-7").replace("cart(n)+tax(n)", "cart(n)-tax(n)"))
        self.assertEqual(changed.count("fn "), 1)
        self.assertIn("pub fn total", changed)
        for old, new in (("n+2", "n*2"), ("n+2", "total(n)"), ("n+2", "rate(n)"),
                         ("rate(n)*3", "separate(n)*3"), ("rate(n)*3", "bad(n)"),
                         ("rate(n)*3", "rate(n, n)"), ("fn rate", "pub fn rate"),
                         ("rate(n:i64)->i64", "rate(n:i64)->bool"), ("fn tax", "fn duplicate")):
            with self.subTest(edit=new):
                self.compare(linked)
                self.compare(linked.replace(old, new))
        self.compare(linked.replace("fn rate(n:i64)", "fn rate(n:i32)"))

    def test_shared_helper_reuses_179_callers_but_type_changes_force_a_full_pass(self):
        callers = "".join(f"pub fn price_{i}(n:i64)->i64{{rate(n)+{i}}}\n" for i in range(179))
        base = "fn rate(n:i64)->i64{n*5}\n" + callers
        self.compare(base)
        self.assertEqual(len(self.edits.entries), 180)
        updated = base.replace("n*5", "n*7")
        changed, = self.compare(updated)
        self.assertEqual(changed.strip(), "fn rate(n:i64)->i64{n*7}")
        for incompatible in (updated.replace("->i64", "->i32", 1), updated.replace("n*7", "missing(n)"),
                             updated.replace("fn rate", "pub fn rate")):
            self.assertIn(incompatible, self.compare(incompatible))
            self.compare(updated)

    def test_documented_rust_reuses_callers_without_treating_comments_as_code(self):
        callers = "".join(f"/// Invoice line {i}.\npub fn price_{i}(n:i64)->i64{{rate(n)+{i}}} // net\n"
                          for i in range(179))
        base = "//! Tax table.\n/// Apply `rate` once.\nfn rate(n:i64)->i64{n*5} // /* per unit\n" + callers
        self.compare(base)
        self.assertEqual(len(self.edits.entries), 180)
        updated = base.replace("n*5", "n*7").replace("\n", "\r\n")
        changed, = self.compare(updated)
        self.assertEqual(changed.strip(), "fn rate(n:i64)->i64{n*7}")
        self.assertFalse(self.compare(updated.replace("Invoice line", "Caller")))
        self.assertNotIn("Tax table", repr(vars(self.edits)))

    def test_comment_can_hide_a_delimiter_or_reveal_a_binding(self):
        base = "// fn extra(x:i64)->i64{x+7}\n" + MODULE
        self.compare(base)
        for old, new in (("// fn extra", "fn extra"), ("x * 7 }", "x * 7 // }"),
                         ("x * 5", '"//"'), ("x * 5", "/* // */ x * 5")):
            with self.subTest(change=new):
                changed = base.replace(old, new)
                self.assertIn(changed, self.compare(changed))
                self.compare(base)

    def test_large_caller_uses_declared_types_of_every_unchanged_helper(self):
        helpers = "".join(f"fn part_{i}(n:i64)->i64{{n+{i}}}\n" for i in range(179))
        body = "".join(f"    total += part_{i}(n);\n" for i in range(179))
        source = helpers + "pub fn sum(n:i64)->i64{\n    let mut total:i64=1;\n" + body + "    total\n}\n"
        self.compare(source)
        changed, = self.compare(source.replace("total:i64=1", "total:i64=3"))
        self.assertEqual(changed.count("fn "), 1)
        self.assertIn("pub fn sum", changed)
        for bad in ("part_0(true)", "part_0(n, n)", "part_0()"):
            altered = source.replace("part_0(n);", bad + ";")
            self.assertIn(altered, self.compare(altered))

    def test_ambiguous_inputs_and_dependencies_return_to_normal_translator(self):
        changes = [
            ("x * 5", "fee(x)"), ("x * 5", "unresolved(x)"),
            ("x * 5", "0; let cost = x"), ("x * 5", "0; let x = x"),
            ("x * 5", "i64::MAX"), ("x * 5", "3.5"), ("x * 5", "println!()"),
            ("x * 7", "x * 7 /*"), ("x * 7", "x /* test */ * 7"),
            ("x * 7", "x * 7 //"), ("x * 7", "x * 7 // 中文"),
            ("x * 7", r"b'\n' as i64"), ("x * 7", r'r#"test"#.len() as i64'),
            ("pub fn base", "#[inline]\npub fn base"), ("pub fn base", "fn base"),
            ("pub fn base", "pub const fn base"), ("pub fn base", "pub fn cost"),
            ("pub fn base", "pub fn base<T>"), ("pub fn base", "pub fn fee"),
            ("pub fn base", "pub fn i64"), ("pub fn base", "pub fn other"),
            ("pub fn base", "type i64=i8;\npub fn base"),
            ("pub fn base", "use super::*;\npub fn base"),
            ("pub fn base", "mod child;\npub fn base"),
            ("pub fn base", "const COST:i64=7;\npub fn base"),
            ("pub fn base", "extra!(); pub fn base"),
            ("pub fn base", "mod nested { pub fn t() -> i64 { 5 } }\npub fn base"),
            ("pub fn base", "pub struct Cost { n:i64 }\npub fn base"),
            ("pub fn base", "pub fn base(x: i64) -> i64 { x + 1 }\npub fn base"),
            ("pub fn credit", "pub fn credit_not"),
            ("}\npub fn credit", "\npub fn credit"),
        ]
        for old, new in changes:
            with self.subTest(edit=new):
                self.compare(MODULE)
                source = MODULE.replace(old, new)
                self.assertIn(source, self.compare(source))
                self.compare(MODULE.replace("x * 7", "x * 17"))

    def test_unsupported_shapes_never_enter_the_cache(self):
        for source in (MODULE.replace("x * 5", "fee(x)"), MODULE.replace("x * 5", "x; let cost = x"),
                       MODULE.replace("x * 5", "x; let x = x"), MODULE.replace("x * 5", "x /* local */"),
                       MODULE.replace("Integer rates", "Rátes"), MODULE + "const MAX: i64 = 8;\n",
                       MODULE.replace("pub fn fee", "#[inline] pub fn fee")):
            with self.subTest(module=source[:90]):
                self.compare(source)
                self.assertFalse(self.edits.entries)
        many = "".join(f"pub fn amount_{i}(x:i64)->i64{{x+{i}}}\n" for i in range(MAX_FUNCTIONS + 1))
        self.compare(many)
        self.assertFalse(self.edits.entries)

    def test_custom_selection_examples_and_language_switch(self):
        self.compare(MODULE)
        self.compare(MODULE, functions=["base"])
        self.compare(MODULE, functions=["base"], examples=[{"function": "base", "inputs": [[3]]}])
        frame = wire(dict(id=2, language="python", source="".join(
            f"def {name}(x): return x + 1\n" for name in self.edits.entries)))
        self.assertEqual(engine._reply(frame, OrderedDict(), self.edits), engine._reply(frame, OrderedDict()))
        self.compare(MODULE.replace("x * 5", "x + 9"))


if __name__ == "__main__":
    unittest.main()
