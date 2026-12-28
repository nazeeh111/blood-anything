"""Exercise the integer command boundary and the shared Python translator."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_app import main_function, parse_app


IDENTITY = "def keep(x: int) -> int: return x\n"
CALL = "print(keep(int(input())))"


class CommandTranslation(unittest.TestCase):
    def test_direct_and_guarded_commands(self):
        guarded = '''"""An integer filter."""
from __future__ import annotations
def _helper(n): return n
def keep(n): return _helper(n)
if __name__ == "__main__":
    value: int = int(input())
    print(keep(value))
'''
        for source in (IDENTITY + CALL, guarded, IDENTITY + "n = int(input())\nprint(keep(n))"):
            self.assertEqual(parse_app(source), "keep")
            for data, expected in (("-2147483648\n", "-2147483648\n"),
                                   ("+2147483647", "2147483647\n"),
                                   ("  -0007 \r\n99\n", "-7\n")):
                with patch.object(sys, "stdin", StringIO(data)), redirect_stdout(StringIO()) as output:
                    exec(source, {"__name__": "__main__"})
                self.assertEqual(output.getvalue(), expected)

    def test_no_input_or_multiple_input_lines(self):
        calc = "def cost(qty, price): return qty * price\n"
        self.assertEqual(parse_app("def work(): return 2\nprint(work())"), "work")
        self.assertNotIn("reader", main_function("port_work", 0))
        for call in ("print(cost(int(input()), int(input())))",
                     "n=int(input())\np=int(input())\nprint(cost(n,p))"):
            self.assertEqual(parse_app(calc + call), "cost")
        body = main_function("port_cost", 2)
        self.assertIn("port_cost(value0, value1)", body)
        self.assertEqual(body.count("reader.next_line()"), 2)
        for args in ("p,n", "n,n", "n", "n,0"):
            with self.assertRaises(Problem):
                parse_app(calc + f"n=int(input())\np=int(input())\nprint(cost({args}))")

    def test_reject_partial_or_different_commands(self):
        for command in ("", "print(keep(1))", "print(other(int(input())))",
                        "print(keep(int(input('prompt'))))", "print(keep(int(input())), end='')",
                        "print(keep(int(input(), 16)))", "print(keep(int(input())) + 1)",
                        "x = int(input())\nprint(keep(y))", "print = int(input())\nprint(keep(print))",
                        f"if __name__ != '__main__': {CALL}", f"if __name__ == '__main__': {CALL}\nelse: pass",
                        f"{CALL}\n{CALL}", f"raise Exception()\n{CALL}", f"import os\n{CALL}"):
            with self.subTest(command=command), self.assertRaises(Problem):
                parse_app(IDENTITY + command)

    def test_require_pure_emittable_integer_function(self):
        for definition in ("def keep(:", "def keep(x, y): return x + y",
                           "def keep(x: float): return 3", "def keep(x): return x > 0",
                           "def keep(x): return x / 2", "def keep(x):\n if x: return 1",
                           "def keep(x): return input()", "def keep(x): return x ** 3",
                           "def keep(x): return bad(x)\ndef bad(x): print(x)",
                           IDENTITY + IDENTITY):
            with self.subTest(definition=definition), self.assertRaises(Problem):
                parse_app(definition + "\n" + CALL)
        for name in ("input", "int", "print", "__name__"):
            with self.subTest(name=name), self.assertRaises(Problem):
                parse_app(f"def {name}(x): return x\n" + IDENTITY + CALL)

    def test_entry_uses_the_translated_symbol_and_line_io(self):
        body = main_function("port_keep")
        self.assertIn("reader.next_line()?", body)
        self.assertIn("std.num.parse_i32(line.trim())?", body)
        self.assertIn("let answer = port_keep(value)", body)
        self.assertIn('std.sys.Stdio.write_out("$answer\\n")?', body)
        with self.assertRaises(Problem):
            main_function("port_keep(value) //")


if __name__ == "__main__":
    unittest.main()
