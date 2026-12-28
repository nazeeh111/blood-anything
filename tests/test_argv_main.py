"""Check the JS command wrapper independently of argument discovery."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_argv import main_function


class ArgumentMain(unittest.TestCase):
    def test_mixed_arguments_preserve_order_defaults_and_encoding(self):
        source = main_function("port_cost", ["utf16", "i32", "utf16"], "i32")
        self.assertEqual(source.count("std.os.args()"), 1)
        self.assertEqual(source.count("std.utf16.utf8_to_utf16(text)"), 1)
        self.assertIn("bytes.push_u16_le(unit)", source)
        for i in (0, 2):
            self.assertIn(f"if args.len() > {i} {{ ba_argv_utf16le(args[{i}]) }} else {{ [] }}", source)
        self.assertIn("if args.len() > 1 && !args[1].is_empty()", source)
        self.assertIn("std.num.parse_i32(args[1])? } else { 0 }", source)
        self.assertIn("let answer: i32 = port_cost(value0.view_of(), value1, value2.view_of())", source)
        self.assertIn(r'std.sys.Stdio.write_out("$answer\n")?', source)

    def test_include_only_required_dependencies(self):
        none = main_function("port_ok", [], "bool")
        self.assertIn("let answer: bool = port_ok()", none)
        self.assertNotIn("args", none)
        text = main_function("port_empty", ["utf16"], "bool")
        self.assertIn("let answer: bool = port_empty(value0.view_of())", text)
        self.assertIn("fails { std.sys.IoError }", none)
        self.assertIn("std.os.target() is .Wasm", text)
        self.assertIn("std.json.decode", text)
        self.assertNotIn("parse_i32", text)
        number = main_function("port_double", ["i32"], "i32")
        self.assertIn("std.Overflow", number)
        for body in (number, none):
            self.assertNotIn("utf16", body)
            self.assertNotIn("Vec<u8>", body)

    def test_decline_bad_names_and_contracts(self):
        for name in ("", "main", "ba_argv_utf16le", "4abc", "f()\n}", "valid.name", None):
            with self.subTest(name=name), self.assertRaises(Problem):
                main_function(name, ["utf16"], "i32")
        for params in ("i32", ["string"], ["bool"], ["i32"] * 257, None):
            with self.subTest(params=params), self.assertRaises(Problem):
                main_function("port_run", params, "i32")
        for result in ("utf16", "u32", None):
            with self.subTest(result=result), self.assertRaises(Problem):
                main_function("port_run", ["i32"], result)
