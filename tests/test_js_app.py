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
from blood_anything.translate_js_app import check_args, parse_command, sample_args, validate_helper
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
SHOP = """const args = process.argv.slice(2)
const label = args[0] || ''
const units = Number(args[1] ?? 0)
console.log(label.length + units)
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

    def test_named_arrows_keep_comments_and_source_positions(self):
        from blood_anything.translate import lower_snippet
        prefix = """// Arrow bodies can span lines and omit a final semicolon.
const cap = n => Math.min(120,
                           Math.max(0, n)) // clamp before pricing
const price = (n, code) => {
    const units = cap(n)
    return code.startsWith('VIP') ? units * 3 : units * 5
}
"""
        source = prefix + """const count = Number(process.argv[2] ?? 0)
const promo = process.argv[3] ?? ''
console.log(price(count, promo))
"""
        cmd = parse_command(source, "shop.mjs")
        self.assertTrue(cmd.source.startswith(prefix))
        self.assertEqual(cmd.params, ["i32", "utf16"])
        _, report, files = lower_snippet("shop.mjs", source.encode(), app=True)
        rows = report["files"][0]["functions"]
        self.assertEqual([(row["name"], row["line"]) for row in rows],
                         [("cap", 2), ("price", 4), (cmd.name, 10)])
        self.assertEqual((report["kind"], report["emitted"], report["partial"]), ("app", 3, False))
        self.assertIn("port_cap(", files["port.blood"])

    def test_sliced_argv_and_full_destructuring_share_the_same_entry(self):
        from blood_anything.translate import lower_snippet
        typed = """const argv: string[] = process.argv.slice(2);
const [label = ""] = argv;
const units: number = Number(argv[1] || '0');
console.log(label.length + units)"""
        direct = """const [, , label = ''] = process.argv
const units = Number(process.argv[3] || 0)
console.log(label.length + units)"""
        bodies = []
        for path, source in (("shop.mjs", SHOP), ("shop.mts", typed), ("shop.js", direct)):
            _, report, files = lower_snippet(path, source.encode(), app=True)
            self.assertEqual(report["node_args"], ["utf16", "i32"])
            line = source.count("\n", 0, source.index("console")) + 1
            self.assertEqual(report["files"][0]["functions"][0]["line"], line)
            bodies.append(files["port.blood"].partition("\n")[2])
        self.assertEqual(len(set(bodies)), 1)

    def test_argv_alias_is_a_read_only_sequence_of_ordered_slots(self):
        for change in ("const x = args[1] ?? ''", "const x = args[0]", "const x = args.shift() ?? ''",
                       "const x = args[0] || 'extra'", "const x = Number(args[0] || 5)",
                       "const x = Number(args[0]) || 0", "const x = args[-1] || ''", "args.reverse()",
                       "const [,,x = ''] = args", "const [x = ''] = args.slice(2)",
                       "const args = args[0] || ''", "const more = process.argv.slice(2)"):
            with self.subTest(binding=change), self.assertRaises(Problem):
                parse_command("const args = process.argv.slice(2)\n" + change + "\nconsole.log(1)", "main.mjs")
        for binding in ("args = process.argv.slice(1)", "args = process.argv.slice(2, 3)",
                        "args = Number(process.argv.slice(2))", "args: string = process.argv.slice(2)",
                        "args: string[] = process.argv[2] || ''", "[,x=''] = process.argv",
                        "[,,,x=''] = process.argv", "[,,x=''] = process.argv.slice(2)",
                        "[,,x] = process.argv", "[,,x='x'] = process.argv"):
            with self.subTest(binding=binding), self.assertRaises(Problem):
                parse_command(f"const {binding}; console.log(1)", "main.mts")
        with self.assertRaises(Problem):
            parse_command("const args = process.argv.slice(2); console.log(args.length)", "main.mjs")

    def test_i32_argv_does_not_erase_negative_zero(self):
        check_args(["i32"], [[], [""], ["0"], ["+00"], ["-002"]])
        for value in ("-0", "-000"):
            with self.assertRaisesRegex(Problem, "negative zero"):
                check_args(["i32"], [[value]])

    def test_typed_arrows_and_aliased_exports_lower_as_one_command(self):
        from blood_anything.translate import lower
        with tempfile.TemporaryDirectory(prefix="ba-ts-arrow-") as tmp:
            root = Path(tmp)
            helper = root / "pricing.mts"
            helper.write_text("""const rate: number = 3
export const price = (n: number): number => n * rate
""")
            entry = root / "main.mts"
            entry.write_text("""import {price as total} from './pricing.mts'
const quote = (n: number): number => total(n) + 5
const n: number = Number(process.argv[2] ?? 0)
console.log(quote(n))
""")
            _, _, report = lower(entry, root / "unused", app=True, preview=True)
            self.assertEqual((report["emitted"], report["node_args"]), (3, ["i32"]))
            self.assertIn("pricing.mts", report["dependencies"])
            self.assertFalse((root / "unused").exists())

    def test_arrows_preserve_declaration_and_argv_boundaries(self):
        for bad in ("const f = x => x\naudit()", "const f = x => x; audit()",
                    "const f = x => x, leak = audit()", "const f = x => x\nconsole.error(2)",
                    "const f = x => x\nprocess.exit(4)", "const f = x => {return x} audit()",
                    "const f = (x => x)(audit())", "const f = async x => x", "let f = x => x",
                    "const f = (x = audit()) => x", "const f = (x, x) => x", "const f = x\n=> x",
                    "const f = (x) /*\n*/ => x", "const process = x => x", "const Math = x => x",
                    "const f = x => x; const f = y => y", "const f = x => console.log(x)"):
            with self.subTest(bad=bad), self.assertRaises(Problem):
                parse_command(bad + "\nconsole.log(1)", "cli.mjs")
            with self.subTest(module=bad), self.assertRaises(Problem):
                validate_helper(bad, "util.mjs")
        for argv in ("f = Number(process.argv[2] ?? 0)", "v = Number(process.argv[3] ?? 0)",
                     "v = process.argv[2] ?? 'changed'", "v = process.argv[2]"):
            with self.subTest(argv=argv), self.assertRaises(Problem):
                parse_command(f"const f = x => x; const {argv}; console.log(1)", "cli.mjs")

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
        self.compare_outputs(COMMAND, RULES)
        arrows = COMMAND.replace("function increase(x) { return x + 2 }", "const increase = x => x + 2")
        rules = """export const large = label => label.length >= 4
export const points = (ok, key) => ok && key === 'go' ? 10 : 0
"""
        self.compare_outputs(arrows, rules)

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_sliced_argv_against_node(self):
        self.compare_outputs(SHOP, "", (([], 0), (["🙂", "-4"], -2), (["a", ""], 1),
                                       (["ν", "+19", "ignored"], 20)))

    def compare_outputs(self, source, rules, examples=None):
        cmd = parse_command(source, "main.mjs")
        with tempfile.TemporaryDirectory(prefix="ba-js-cli-") as tmp:
            root = Path(tmp)
            (root / "rules.mjs").write_text(rules)
            (root / "main.mjs").write_text(source)
            (root / "entry.mjs").write_text(cmd.source + f"""
const args = process.argv.slice(2)
const types = {json.dumps(cmd.params)}
console.log({cmd.name}(...types.map((kind, i) =>
    kind === 'utf16' ? (args[i] ?? '') : Number(args[i] ?? 0))))
""")
            for argv, expected in examples or (([], 2), (["abc", "go"], 2), (["🙂🙂", "go", "-4"], 8),
                                               (["--long\n", " ", "9", "extra"], 11)):
                check_args(cmd.params, [argv])
                for file in ("main.mjs", "entry.mjs"):
                    with self.subTest(file=file, argv=argv):
                        run = subprocess.run(["node", file, *argv], cwd=root, capture_output=True, timeout=60, check=False)
                        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, f"{expected}\n".encode(), b""))
