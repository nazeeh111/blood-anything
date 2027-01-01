"""Compare static Python command signatures with the original positional calls."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_app import check_args, parse_app, parse_command, sample_args


PRICE = """import sys
def quote(n, text):
    return n + len(text)
"""
DIRECT = PRICE + "print(quote(int(sys.argv[1]), sys.argv[2]))\n"


class PositionalCommands(unittest.TestCase):
    def test_argv_forms_draw_exact_positions_in_python(self):
        guarded = PRICE + """if __name__ == "__main__":
    n: int = int(sys.argv[1])
    text: str = sys.argv[2]
    print(quote(n, text))
"""
        alias = '"""Example command."""\nfrom __future__ import annotations\n' + (
            PRICE.replace("import sys", "from sys import argv")
            + "n = int(argv[1])\nprint(quote(n, argv[2]))\n")
        for source in (DIRECT, guarded, alias):
            with self.subTest(source=source):
                self.assertEqual(parse_command(source), ("quote", ["i32", "str"], True))
                with self.assertRaises(Problem):
                    parse_app(source)
                for args, expected in ((["-0", ""], 0), (["+0002", "é🚆", "ignored"], 4),
                                       (["-4", "e\u0301\n"], -1), (["-2147483648", ""], -2147483648),
                                       (["2147483647", ""], 2147483647)):
                    check_args(["i32", "str"], [args])
                    with patch.object(sys, "argv", ["rates.py", *args]), redirect_stdout(StringIO()) as out:
                        exec(source, {"__name__": "__main__"})
                    self.assertEqual(out.getvalue(), f"{expected}\n")

    def test_stdin_and_boolean_signatures(self):
        source = "def fits(s: str, limit: int): return len(s) <= limit\n"
        stdin = source + "print(fits(input(), int(input())))"
        self.assertEqual(parse_command(stdin), (*parse_app(stdin), False))
        argv = "import sys\n" + source + "print(fits(sys.argv[1], int(sys.argv[2])))"
        self.assertEqual(parse_command(argv), ("fits", ["str", "i32"], True))
        self.assertEqual(parse_command("def ok(): return True\nprint(ok())"), ("ok", [], False))

    def test_command_arity_matches_the_argv_bridge(self):
        for count in (0, 257):
            params = ", ".join(f"n{i}" for i in range(count))
            args = ", ".join(f"sys.argv[{i+1}]" for i in range(count))
            source = f"import sys\ndef answer({params}): return 1\nprint(answer({args}))\n"
            with self.subTest(count=count), self.assertRaisesRegex(Problem, "required positional"):
                parse_command(source)

    def test_no_gaps_reordering_mutation_or_mixed_sources(self):
        for changed in ("argv[0]", "argv[True]", "argv[-1]", "argv[2]", "argv[1.0]",
                        "argv[1:]", "argv[1+0]", "argv.pop(1)", "stdin.readline()"):
            with self.subTest(changed=changed), self.assertRaises(Problem):
                parse_command(DIRECT.replace("argv[1]", changed))
        for statement in ("print(quote(int(input()), sys.argv[2]))",
                          "print(quote(int(sys.argv[1]), input()))",
                          "print(quote(int(sys.argv[1], 16), sys.argv[2]))",
                          "print(quote(int(sys.argv[1]), sys.argv[1]))",
                          "print(quote(int(sys.argv[1]), sys.argv[3]))",
                          "print(quote(int(sys.argv[1]), sys.argv[2].strip()))",
                          "print(quote(int(sys.argv[1]), argv[2]))",
                          "n = int(sys.argv[1])\ntext = sys.argv[2]\nprint(quote(text, n))",
                          "n: str = int(sys.argv[1])\nprint(quote(n, sys.argv[2]))",
                          "sys = int(sys.argv[1])\nprint(quote(sys, sys.argv[2]))",
                          "int = int(sys.argv[1])\nprint(quote(int, sys.argv[2]))"):
            with self.subTest(statement=statement), self.assertRaises(Problem):
                parse_command(PRICE + statement)

    def test_unsupported_bindings_and_extra_statements_are_never_executed(self):
        for header in ("", "import sys as other", "from sys import argv", "import os, sys",
                       "import sys\nimport sys", "import sys\ndef sys(): return 1",
                       "import sys\nraise RuntimeError('never execute')"):
            with self.subTest(header=header), self.assertRaises(Problem):
                parse_command(DIRECT.replace("import sys", header))
        with self.assertRaises(Problem):
            parse_command("from sys import argv\ndef echo(x): return x\nargv = int(argv[1])\nprint(echo(argv))")

    def test_annotation_storage_cannot_be_replaced_by_an_argument(self):
        code = ("from __future__ import annotations\nimport sys\n"
                "def cost(x, y): return len(x) + y\n"
                "__annotations__ = sys.argv[1]\ny: int = int(sys.argv[2])\n"
                "print(cost(__annotations__, y))\n")
        with self.assertRaisesRegex(Problem, "shadows"):
            parse_command(code)
        with self.assertRaisesRegex(Problem, "shadowed"):
            parse_command(DIRECT.replace("quote", "__annotations__"))

    def test_sibling_command_requires_a_real_source_path_and_an_unambiguous_binding(self):
        from tempfile import TemporaryDirectory
        from blood_anything.translate import translate
        from blood_anything.snippet import snippet
        import os

        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source, library = root / "app.py", root / "fee.py"
            command = "import sys\nfrom fee import fee as total\nprint(total(int(sys.argv[1])))\n"
            pure = "def fee(n): return n + 1\n"
            source.write_text(command)
            library.write_text(pure)
            with self.assertRaises(Problem):
                snippet(command, "python", app=True)
            dest = root / "draft"
            def preview():
                return translate(source, dest, app=True, preview=True)
            report = preview()
            self.assertEqual((report["entry"], report["selected"]), ("fee", ["fee"]))
            self.assertEqual(report["files"][0]["imports"], ["fee.py"])
            self.assertIn("port_fee", report["code"]["port.blood"])
            for env in (dict(PYTHONSAFEPATH="1"), dict(PYTHONPYCACHEPREFIX=str(root / "cache"))):
                with patch.dict(os.environ, env), self.assertRaisesRegex(Problem, "default Python"):
                    preview()
            for alias in ("int", "print", "input", "argv", "sys"):
                source.write_text(command.replace("total", alias))
                with self.subTest(alias=alias), self.assertRaises(Problem):
                    preview()
            source.write_text(command)
            for invalid in ("print('extra output')\n" + pure, "def fee(n: str): return len(n)\n",
                            pure + "def fee(x): return 42\n", pure + "from unknown import inc\n",
                            "def fee(n): return n / 3\n", pure + "fee = 5\n"):
                library.write_text(invalid)
                with self.subTest(invalid=invalid), self.assertRaises(Problem):
                    preview()
                self.assertFalse(dest.exists())

    def test_argv_is_required_and_bounded_to_signed_ascii_i32(self):
        for value in ("", " ", "1 ", "1_2", "1.0", "٣", "-1\n", "+", "0x10",
                      "00000000001", "2147483648", "-2147483649"):
            with self.subTest(value=value), self.assertRaisesRegex(Problem, r"row 2 argv\[1\]"):
                check_args(["i32"], [["7"], [value]])
        for rows in (None, [], [[]], [["2"]], [["1", 3]], ["12"], [["0", "a\0b"]],
                     [["0", "ok", "\0"]], [["0", "\ud800"]]):
            with self.subTest(rows=rows), self.assertRaises(Problem):
                check_args(["i32", "str"], rows)
        for signature in (None, [], ["bytes"], ["i32"] * 257):
            with self.assertRaises(Problem):
                check_args(signature, [["1"]])

    def test_generated_argv_samples_keep_unicode_and_required_arguments(self):
        rows = sample_args(["i32", "str"], 32, 99, -3, 8)
        self.assertEqual(rows, sample_args(["i32", "str"], 32, 99, -3, 8))
        self.assertEqual(len(set(map(tuple, rows))), 32)
        self.assertTrue(all(-3 <= int(n) <= 8 and "\0" not in s for n, s in rows))
        self.assertTrue({"", "é", "e\u0301", "😀", " \t\r\n"} <= {s for _, s in rows})
        self.assertEqual(sample_args(["i32"], 4, 5, 9, 9), [["9"]])


if __name__ == "__main__":
    unittest.main()
