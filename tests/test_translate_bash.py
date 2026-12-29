"""Exercise static Bash lowering and its real, byte-checked interpreter adapter."""
import ast
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, load
from blood_anything.snippet import snippet
from blood_anything.translate import _prepare, lower
from blood_anything.translate_bash import parse


PROGRAM = r"""#!/usr/bin/env bash
# Daily fee with a capped discount.
fee() {
    local units="$1" rate="$2"
    local discount=$((units > 10 ? rate * 2 : 0))
    printf '%d\n' "$((units * rate - discount))"
}
function rebate {
    echo "$(( $1 > 0 && $2 <= 10 ? $1 / 3 : $2 % 5 ))"
}
square() { echo "$(($1 * $1))"; }
window() { echo "$((($1 << 2) & 255))"; }
bit() { echo "$((!($1 & 1)))"; }
"""


class Bash(unittest.TestCase):
    def test_arithmetic_and_local_values(self):
        with patch("subprocess.Popen", side_effect=AssertionError("executed Bash")):
            result = snippet(PROGRAM, "bash")
        self.assertEqual(result["exports"], 5)
        code = result["code"]["port.blood"]
        for fragment in ("// snippet.bash:3", "v_arg1: i64", ".wrapping_mul(", ".wrapping_sub(",
                         "if ((v_arg1 > 0i64) && (v_arg2 <= 10i64))", "/ 3i64", "% 5i64",
                         "v_arg1 << 2i64", "{ 0i64 } else { 1i64 }"):
            self.assertIn(fragment, code)
        self.assertNotIn("rem_floor", code)

    def test_positional_arity_and_truth_values(self):
        result = snippet('rank()\n{\n  local -i value="${10}"\n  value=$((value < 0))\n  echo "$value"\n}', "bash")
        code = result["code"]["port.blood"]
        self.assertIn("v_arg10: i64", code)
        self.assertIn("if (v_local_value < 0i64) { 1i64 } else { 0i64 }", code)
        with self.assertRaises(Problem):
            snippet(PROGRAM, "bash", examples=[{"function": "fee", "inputs": [[3, "4"]]}])

    @unittest.skipUnless(shutil.which("bash"), "Bash is optional for static translation")
    def test_generated_arithmetic_against_bash(self):
        # The grammar below only generates bounded integer arithmetic and
        # predicates, so Python can independently evaluate the normalized AST.
        rng = random.Random(577)

        def expression(depth):
            if not depth:
                return rng.choice(["$1", "$2", "$3", "0", "1", "5", "8"])
            if rng.randrange(7) == 0:
                return f'{rng.choice(["!", "-", "~", "+"])} ({expression(depth - 1)})'
            op = rng.choice("== < <= > >= != + - * & ^ | && || ?".split())
            left, right = expression(depth - 1), expression(depth - 1)
            tail = f" : {expression(depth - 1)}" if op == "?" else ""
            return f"({left} {op} {right}{tail})"

        source = "\n".join(f'f{i}() {{ echo "$(({expression(3)}))"; }}' for i in range(300))
        calls, results = [], []
        for fn in parse(source, "generated.bash"):
            tree = ast.fix_missing_locations(ast.Expression(fn.body[0].value))
            body = compile(tree, "<generated integers>", "eval")
            for _ in range(7):
                x, y, z = (rng.randint(-17, 17) for _ in range(3))
                calls.append(f"{fn.name} {x} {y} {z}")
                results.append(eval(body, {"__builtins__": {}}, {"arg1": x, "arg2": y, "arg3": z}))
        proc = subprocess.run(["bash", "--noprofile", "--norc"], input=source + "\n" + "\n".join(calls) + "\n",
                              capture_output=True, text=True, env={"LC_ALL": "C"}, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(list(map(int, proc.stdout.splitlines())), results)
        self.assertEqual(len(results), 2100)

    def test_ambiguous_shell_files_and_non_declarations(self):
        simple = "square() { echo $(($1*$1)); }"
        self.assertEqual(snippet("\ufeff" + simple, "bash")["status"], "blocked")
        self.assertEqual(len(parse("#!/bin/bash\n" + simple, "task.sh")), 1)
        for source, name in [(simple, "task.sh"), ("#!/bin/sh\n" + simple, "task.bash"),
                             ("#!/usr/bin/env bash -x\n" + simple, "task.sh"),
                             ("\ufeff" + simple, "task.bash"), (PROGRAM.replace("\n", "\r\n"), "task.sh"),
                             ("cat <<END\n" + simple + "\nEND", "task.bash"),
                             (simple + "\n" + simple, "task.bash"), ("echo() { echo 1; }", "task.bash"),
                             ("function f{ echo 1; }", "task.bash"),
                             (simple + "\nsquare 5", "task.bash"), ("# fake\nf() { echo 1 }", "task.bash")]:
            with self.subTest(source=source[:50]), self.assertRaises(Problem):
                parse(source, name)

    def test_reject_effects_non_integer_expansions_and_ambiguous_operations(self):
        commands = ["touch side-effect; echo 1", "echo 1; echo 2", "return 5", "echo $(date)", "echo $RANDOM",
                    "local PATH=$1; echo 1", "local x=$1 y=$x; echo $y", "x=$1; echo $x", "echo $1 > output",
                    "echo 1 # commented out end", "echo '$(($1))'", 'echo "$1 $2"', "echo $10", "echo $@",
                    "printf '%d' $1", "local x=$1; echo $((x-$2))", "echo $((++n))", "echo $((077))",
                    "echo $((42#1))", "echo $((1.2))",
                    "echo $((1 << $1))", "echo $((1 << 64))", "echo $((1 << -1))", "echo $((x))",
                    "echo $(( arr[0] ))", "echo $(( $1 = 42 ))", "echo $(( $1 // 2 ))", "echo $((1 ** 3))"]
        with patch("subprocess.Popen", side_effect=AssertionError("executed Bash")):
            for command in commands:
                with self.subTest(command=command):
                    result = snippet(f"f() {{ {command}; }}", "bash")
                    self.assertEqual(result["status"], "blocked")
                    self.assertEqual(result["code"], {})


@unittest.skipUnless(shutil.which("bash"), "Bash is optional for static translation")
class BashOracle(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.file, self.out = root / "maths.sh", root / "draft"
        self.file.write_text(PROGRAM + 'ratio() { echo "$(($1 / $2))"; }\n')
        base, units, report = lower(self.file, self.out)
        self.assertEqual(report["exports"], 6)
        _prepare(base, self.out, units, report, target="both", custom=None, count=8, seed=7, low=-5, high=5)
        self.plan = load(self.out / "blood-anything.json")

    def original(self, name, rows, **extra):
        return subprocess.run(self.plan["original"], cwd=self.out, capture_output=True, timeout=15,
                              env={**os.environ, **extra}, text=True,
                              input=json.dumps({"function": name, "inputs": rows}))

    def test_original_adapter(self):
        boot = self.out / "startup.bash"
        boot.write_text("echo unexpected startup\n")
        for name, rows, expected in (
            ("fee", [[0, 0], [16, 10], [-1, 3]], [0, 140, -3]),
            ("rebate", [[20, -3], [0, -8], [-9, 13]], [6, -3, 3]),
            ("window", [[-1], [1024], [85]], [252, 0, 84]),
            ("bit", [[-1], [0], [16]], [0, 1, 1]),
            ("square", [[-7], [2**32], [2**32 + 1]], [49, 0, 2**33 + 1]),
            ("ratio", [[-7, 2], [21, -4]], [-3, -5]),
        ):
            with self.subTest(name=name):
                proc = self.original(name, rows, BASH_ENV=str(boot))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), expected)

    def test_stale_failure_and_malformed_input(self):
        for name, rows in (("square", [["$(echo 3)"]]), ("ratio", [[42, 0], [1, 1]]),
                           ("square", [[True]]), ("square", [[2**27]])):
            with self.subTest(rows=rows):
                proc = self.original(name, rows)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")
        self.file.write_text(PROGRAM.replace("rate * 2", "rate * 3"))
        proc = self.original("fee", [[21, 7]])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("original source changed", proc.stderr)


if __name__ == "__main__":
    unittest.main()
