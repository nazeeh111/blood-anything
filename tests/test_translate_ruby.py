"""Static Ruby lowering. Only the fixed test program is run by the optional oracle."""
import ast
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_emit import emit
from blood_anything.translate_ruby import parse


def render(source, hints=None):
    functions = parse(source, "math.rb", hints=hints)
    table = {f.name: f for f in functions}
    return {f.name: emit(f, table, {n: "port_" + n for n in table}, "ruby") for f in functions}


PROGRAM = """# Tiered pricing, in whole units
def cost(n, waived)
  return 0 if waived
  adjusted = n - 4
  if adjusted.negative?
    adjusted / 3
  elsif adjusted.zero?
    1
  else
    extra(adjusted)
  end
end
def extra(n)
  n.odd? && n > 3 ? n % -5 : 2 * n
end
"""
HINTS = {"cost": ["i32", "bool"]}


class Ruby(unittest.TestCase):
    def test_branch_completion_forward_call_and_floor_arithmetic(self):
        code = render(PROGRAM, HINTS)
        self.assertIn("v_waived: bool", code["cost"])
        self.assertIn("port_extra(v_adjusted)", code["cost"])
        self.assertIn("std.i64.div_floor", code["cost"])
        self.assertIn("std.i64.rem_floor", code["extra"])
        self.assertEqual(code["cost"].count("return "), 4)

    def test_guarded_return_and_boolean_precedence(self):
        source = "def choose(x, b); return 0 unless b || x >= 3 && !x.even?; x.abs; end"
        result = render(source, {"choose": ["i32", "bool"]})["choose"]
        self.assertIn("v_b || ((v_x >= 3i32) && ", result)
        self.assertIn("(v_x).abs()", result)

    def test_assignments_return_the_updated_value(self):
        code = render("def adjust(n)\n  x = n * 3 # unit conversion\n  x += 7\nend\n")
        self.assertIn("v_x = (v_x + 7i32)", code["adjust"])
        self.assertIn("return v_x", code["adjust"])
        code = render("def scale(n); n * 0.25; end", {"scale": ["f64"]})
        self.assertIn("v_n: f64) -> f64", code["scale"])

    def test_truthy_numbers_never_turn_into_boolean_false(self):
        for term in ("x || false", "true && x", "!x", "x ? 0 : 1", "if x then 1 else 3 end"):
            with self.subTest(term=term), self.assertRaisesRegex(Problem, "boolean condition"):
                render(f"def trial(x); {term}; end")

    def test_deep_or_malformed_sources_cannot_forge_helpers(self):
        for source in ("=begin\ndef hidden(); 1; end\n=end", "def f(x); x << 2; end", "def ext(x); 'x; end",
                       "def f(x); " + "(" * 1000 + "x" + ")" * 1000 + "; end"):
            with self.subTest(prefix=source[:32]), self.assertRaises(Problem):
                render(source)

    def test_non_scalar_and_unknown_methods_are_refused_without_running_them(self):
        source = """def bad(x)
  system("exit 1")
end
def ok(x); x + 3; end
"""
        with patch("subprocess.Popen", side_effect=AssertionError("executed Ruby")):
            bad, ok = parse(source, "math.rb")
        self.assertTrue(bad.reason)
        self.assertEqual((ok.name, ok.line, ok.result, ok.reason), ("ok", 4, "i32", ""))
        for body in ("foobar(x)", "abs(x)", "x[0]", "if x > 0; 1; end", "x.to_s",
                     "x // 2", "x &&= 0", "x | 1", "x ** 2", "x or true"):
            with self.subTest(body=body), self.assertRaises(Problem):
                render(f"def f(x); {body}; end")

    def test_unsupported_signatures_and_top_level_execution(self):
        for args in ("x=1", "x, x", "&block", "x:", "*args"):
            with self.subTest(args=args), self.assertRaises(Problem):
                render(f"def f({args}); 0; end")
        for hints in ([], ["str"], ["bytes"], ["bool", "i32"]):
            with self.subTest(hints=hints), self.assertRaises(Problem):
                render("def f(x); 0; end", {"f": hints})
        for source in ("class Box; def f(x); x; end; end", "def f(x); x", "exit; def f(); 0; end",
                       "def f(x); x; end; def f(x); 4; end"):
            with self.subTest(source=source), self.assertRaises(Problem):
                render(source)

    @unittest.skipUnless(shutil.which("ruby"), "Ruby is optional for static translation")
    def test_normalized_ast_matches_ruby(self):
        # Evaluate only this test's fixed arithmetic AST. Ruby and Python both floor integer division.
        module = ast.parse("def cost(n, waived): pass\ndef extra(n): pass\n")
        for fn, parsed in zip(module.body, parse(PROGRAM, "math.rb", hints=HINTS), strict=True):
            self.assertEqual(fn.name, parsed.name)
            fn.body = parsed.body
        ast.fix_missing_locations(module)
        for node in ast.walk(module):
            if hasattr(node, "lineno"):
                node.end_lineno = node.lineno
        env = {"__builtins__": {}}
        exec(compile(module, "<ruby-fixture>", "exec"), env)  # noqa: S102 - fixed fixture above only
        rows = [[n, b] for n in range(-12, 33) for b in (True, False)]
        actual = subprocess.check_output(
            ["ruby", "-rjson", "-e", PROGRAM + "puts JSON.generate(JSON.parse(STDIN.read).map { |a| cost(*a) })"],
            input=json.dumps(rows), text=True, timeout=30)
        self.assertEqual([env["cost"](*args) for args in rows], json.loads(actual))
