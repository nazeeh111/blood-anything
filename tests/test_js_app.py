"""Exercise the boundary between JS command input, parsing and graph lowering."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_js import parse
from blood_anything.translate_js_app import parse_command, sample_args, validate_helper
from blood_anything.translate_links import resolve

HEADER = """import { large as enough, points } from './rules.mjs'
// Preserve local helper positions.
function increase(x) { return x + 2 }
"""
COMMAND = HEADER + r"""const [label = '', key = ""] = process.argv.slice(2)
const base = Number(process.argv[4] ?? 0)
process.stdout.write(String(increase(base) + points(enough(label), key)) + "\n")
"""
RULES = """export function large(label) { return label.length >= 4 }
export function points(ok, key) { return ok && key === 'go' ? 10 : 0 }
"""


class JSCommand(unittest.TestCase):
    def test_complete_sample_has_no_repeated_or_unrepresentable_arguments(self):
        self.assertEqual(sample_args([], 32, 42, -16, 16), [[]])
        for kinds in (["utf16"], ["utf16", "utf16"], ["utf16", "i32"]):
            rows = sample_args(kinds, 32, 42, -16, 16)
            self.assertEqual(rows[0], [])
            self.assertEqual(len(set(map(tuple, rows))), 32)
            self.assertFalse(any("\0" in s for row in rows for s in row))

    def test_sample_respects_numeric_bounds_even_for_missing_arguments(self):
        cmd = parse_command("const n = Number(process.argv[2] ?? 0); console.log(n)", "main.mjs")
        self.assertEqual(sample_args(cmd.params, 1, 42, 7, 7), [["7"]])
        self.assertEqual(sample_args(cmd.params, 1, 42, 0, 0), [["0"]])
        self.assertEqual(sample_args(cmd.params, 8, 42, -3, -2), [["-3"], ["-2"]])
        self.assertEqual(sample_args(cmd.params, 2, 42, 0, 0), [[], ["0"]])
        mixed = sample_args(parse_command(COMMAND, "main.mjs").params, 8, 42, 7, 7)
        self.assertEqual(len(mixed), 8)
        self.assertTrue(all(len(row) == 3 and row[2] == "7" for row in mixed))

    def test_entry_keeps_bindings_signatures_and_line_numbers(self):
        cmd = parse_command(COMMAND, "main.mjs")
        self.assertTrue(cmd.source.startswith(HEADER))
        self.assertEqual(cmd.params, ["utf16", "utf16", "i32"])
        self.assertNotIn("process", cmd.source)
        self.assertEqual(resolve({"main.mjs": cmd.source, "rules.mjs": RULES})["main.mjs"],
                         {"enough": ("rules.mjs", "large"), "points": ("rules.mjs", "points")})
        helper, fn = parse(cmd.source, "main.mjs", imported={"enough": "bool", "points": "i32"},
                           hints={cmd.name: cmd.params})
        self.assertEqual((helper.name, helper.line), ("increase", 3))
        self.assertEqual((fn.name, fn.result, fn.reason, fn.line), (cmd.name, "i32", "", 6))
        self.assertEqual(fn.params, [("label", "utf16"), ("key", "utf16"), ("base", "i32")])

    def test_individual_typescript_arguments_and_no_arguments(self):
        cmd = parse_command("""#!/usr/bin/env node
export function limit(n: number): number { return Math.min(n, 9); }
const s: string = process.argv[2] ?? ''
const n: number = Number(process.argv[3] ?? '0')
console.log(s.length + limit(n))""", "cli.mts")
        self.assertEqual(cmd.params, ["utf16", "i32"])
        _, fn = parse(cmd.source, "cli.mts", hints={cmd.name: cmd.params})
        self.assertEqual((fn.result, fn.reason, fn.line), ("i32", "", 5))
        self.assertEqual(parse_command("console.log(12 * 3);", "count.js").params, [])
        self.assertEqual(parse_command("const x = process.argv[2] ?? ''; console.log(x === 'yes')",
                                       "accept.js").params, ["utf16"])

    def test_helper_top_level_cannot_run_unrelated_effects(self):
        validate_helper(RULES, "rules.mjs")
        validate_helper(HEADER + "const base: number = 3;", "rules.mts")
        for source in ("globalThis.ready = true;", "import './setup.mjs'", "const n = readFile()",
                       "export const n = 1, x = write()", "let n = 3", "export default function f() {}",
                       "function f() {} f()", "import { y as process } from './x.mjs';",
                       "import { p as x } from './x.mjs'; function x() {}"):
            with self.subTest(source=source), self.assertRaises(Problem):
                validate_helper(source, "rules.mjs")

    def test_effects_and_shadowed_operations_cannot_be_silently_removed(self):
        for source in ("", "console.log()", "console.log(1, 2)", "console.log('hello')",
                       "console.log(2); console.error(3)", "audit(); console.log(2)",
                       "console.log(process.env.VALUE)", "console.log(Math.random())",
                       "process.stdout.write(String(2))", r"process.stdout.write(String(2) + '\r\n')",
                       "console.log(1); process.exit(4)", "console.log(ba_command_entry())",
                       "function console(n) { return n } console.log(1)",
                       "import { foo as String } from './a.mjs'; console.log(1)",
                       "import 'node:fs'; console.log(1)", "import { x } from 'lib'; console.log(x())",
                       "import { x } from '../other.mjs'; console.log(x())",
                       "import { x } from './x.js'; const x = process.argv[2] ?? ''; console.log(x.length)"):
            with self.subTest(source=source), self.assertRaises(Problem):
                parse_command(source, "main.mjs")

    def test_binding_defaults_and_positions_are_part_of_the_contract(self):
        for binding in ("[x] = process.argv.slice(2)", "[x='other'] = process.argv.slice(2)",
                        "[x='', x=''] = process.argv.slice(2)", "[x=''] = process.argv.slice(1)",
                        "x = process.argv[3] ?? ''", "x = process.argv[2]",
                        "x = Number(process.argv[2])", "x = Number(process.argv[2] ?? 1)",
                        "x: string = Number(process.argv[2] ?? 0)", "process = process.argv[2] ?? ''"):
            with self.subTest(binding=binding), self.assertRaises(Problem):
                parse_command(f"const {binding}; console.log(1)", "main.mts")

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_original_and_synthetic_have_the_same_observable_output(self):
        cmd = parse_command(COMMAND, "main.mjs")
        with tempfile.TemporaryDirectory(prefix="ba-js-cli-") as tmp:
            root = Path(tmp)
            (root / "rules.mjs").write_text(RULES)
            (root / "main.mjs").write_text(COMMAND)
            (root / "entry.mjs").write_text(cmd.source + f"""
const args = process.argv.slice(2)
const types = {json.dumps(cmd.params)}
console.log({cmd.name}(...types.map((kind, i) =>
    kind === 'utf16' ? (args[i] ?? '') : Number(args[i] ?? 0))))
""")
            for argv, expected in (([], 2), (["abc", "go"], 2), (["🙂🙂", "go", "-4"], 8),
                                   (["--long\n", " ", "9", "extra"], 11)):
                for file in ("main.mjs", "entry.mjs"):
                    with self.subTest(file=file, argv=argv):
                        run = subprocess.run(["node", file, *argv], cwd=root, capture_output=True, timeout=60, check=False)
                        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, f"{expected}\n".encode(), b""))
