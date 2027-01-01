"""Admission checks for replaying a trusted Node driver without compiling the driver."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, file_hash
from blood_anything.hot_js import check_node_runtime, preflight_node_workload


DRIVER = """import {report as quote} from './lib/cart.mjs'
const n = Number(process.argv[2] ?? 0)
console.log(JSON.stringify(quote(n)))
"""
MODULE = """import {tax} from './rate.mjs'
function cost(n) {
    let sum = 0
    for (let i=0; i<n; i++) sum += i % 7
    return tax(sum)
}
export function report(n) { return {value: cost(n)} }
"""
RATE = "export const tax = n => n + 2;"


@unittest.skipUnless(shutil.which("node"), "Node required")
class HotNode(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, NODE_OPTIONS=""))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "lib").mkdir()
        self.app = self.root / "app.mjs"
        self.module = self.root / "lib/cart.mjs"
        self.rate = self.root / "lib/rate.mjs"
        self.app.write_text(DRIVER)
        self.module.write_text(MODULE)
        self.rate.write_text(RATE)
        self.cmd = ["node", "app.mjs", "35"]

    def screen(self, cmd=None, **options):
        return preflight_node_workload(self.root, cmd or self.cmd, **options)

    def test_static_screen_tracks_complete_graph_and_missing_package_scopes(self):
        package = self.root / "package.json"
        package.write_text('{"type":"module"}')
        absent = set()
        with patch("subprocess.Popen", side_effect=AssertionError("screen executed code")):
            files = self.screen(absent=absent)
        self.assertEqual(files, {p: file_hash(p) for p in (self.app, self.module, self.rate, package)})
        self.assertEqual(absent, {self.root / "lib/package.json"})
        self.rate.write_text(RATE.replace("+ 2", "+ 3"))
        self.assertNotEqual(self.screen(), files)

    def test_lexical_parent_cannot_hide_a_symlink_before_profiling(self):
        from contextlib import chdir
        from blood_anything.accelerate import accelerate

        (self.root / "alias").symlink_to(self.root / "lib", target_is_directory=True)
        with chdir(self.root), patch("blood_anything.accelerate.go") as profile:
            with self.assertRaisesRegex(Problem, "symlink"):
                accelerate(["node", "alias/../app.mjs", "35"])
            profile.assert_not_called()
        self.assertFalse((self.root / ".blood-anything").exists())

    def test_supported_commands_match_real_node(self):
        check_node_runtime(self.root, self.cmd)
        for expression, expected in (
            ("JSON.stringify(quote(n))", '{"value":107}'),
            ("quote(8)", "{ value: 23 }"),
            ("quote(8).value", "23"),
            ("JSON.stringify([quote(n).value, quote(8).value])", "[107,23]"),
            ("JSON.stringify({n, result: Math.max(0, quote(n).value)})", '{"n":35,"result":107}'),
        ):
            with self.subTest(expression=expression):
                self.app.write_text(DRIVER.replace("JSON.stringify(quote(n))", expression))
                self.screen()
                self.assertEqual(subprocess.check_output(self.cmd, cwd=self.root, timeout=10).decode(), expected + "\n")

    def test_strings_and_private_fields_stay_in_the_untranslated_wrapper(self):
        self.module.write_text(MODULE.replace("{value: cost(n)}", "{unit: '€', value: cost(n)}"))
        self.screen()
        self.assertEqual(subprocess.check_output(self.cmd, cwd=self.root, timeout=10).decode(),
                         '{"unit":"€","value":107}\n')

    def test_typescript_named_imports_and_multi_call_loop(self):
        self.cmd[1] = "run.mts"
        (self.root / self.cmd[1]).write_text("""import {score as grade} from './lib/test.mts';
const n: number = Number(process.argv[2]);
let sum = 0;
for (let i=0; i<n; i++) sum += grade(i);
console.log(sum);
""")
        (self.root / "lib/test.mts").write_text("""export function score(x: number): number {
    if (x < 2) return 0;
    return Math.floor(x / 2);
}""")
        self.screen()
        self.assertEqual(subprocess.check_output(self.cmd, cwd=self.root, timeout=10), b"289\n")

    def test_dynamic_driver_effects_and_shadowed_bindings_are_refused(self):
        for fragment in (
            "Date.now()", "Math.random()", "process.argv[n]", "process.argv[0]", "process.env.HOME",
            "quote.constructor('return 0')()", "quote(n)[field]", "JSON.parse('{}')",
            "quote(n).valueOf()", "import('node:fs')", "eval('1')", "`now=${Date.now()}`",
            "quote(n)); process.exit(0); console.log(1", "quote(n)); quote = 5; console.log(1",
        ):
            with self.subTest(fragment=fragment), self.assertRaises(Problem):
                self.app.write_text(DRIVER.replace("JSON.stringify(quote(n))", fragment))
                self.screen()
        for name in ("quote", "JSON", "process", "globalThis", "Math"):
            with self.subTest(name=name), self.assertRaises(Problem):
                self.app.write_text(DRIVER.replace("const n", f"const {name} = 0;\nconst n"))
                self.screen()

    def test_transitive_inputs_must_be_replayable_including_unselected_bodies(self):
        for extra in (
            "console.log(3)", "import 'node:fs'", "class A {}", "const globalThis = 1",
            "function x() { return Math.random() }", "function x() { return Date.now() }",
            "function x() { import('node:fs'); return 0 }", "function x() { return process.argv[2] }",
            "function x() { tax = 2; return tax(0) }", "function x(tax) { return tax(0) }",
            "function x(v) { return v['call']() }", "function x() { return `bad${process.pid}` }",
        ):
            with self.subTest(extra=extra), self.assertRaises(Problem):
                self.rate.write_text(RATE + "\n" + extra)
                self.screen()

    def test_unresolved_imports_symlinks_and_hidden_sources(self):
        for name in (".secret.mjs", "from.js", "link.mjs"):
            p = self.root / "lib" / name
            if name == "link.mjs":
                p.symlink_to(self.rate)
            else:
                p.write_text(RATE)
            self.module.write_text(MODULE.replace("rate.mjs", name))
            with self.subTest(name=name), self.assertRaises(Problem):
                self.screen()
        self.module.write_text(MODULE.replace("{tax}", "{missing as tax}"))
        with self.assertRaisesRegex(Problem, "unresolved"):
            self.screen()

    def test_unexpected_runtime_cannot_start_the_driver(self):
        for command in (["node", "--eval", "1"], ["node"], ["node", "-r", "hook"], ["deno", "app.mjs"]):
            with self.subTest(command=command), self.assertRaises(Problem):
                self.screen(command)
        with patch.dict(os.environ, NODE_OPTIONS="--import ./setup.mjs"), patch("subprocess.Popen") as start:
            with self.assertRaisesRegex(Problem, "NODE_OPTIONS"):
                check_node_runtime(self.root, self.cmd)
            with self.assertRaisesRegex(Problem, "NODE_OPTIONS"):
                self.screen()
            start.assert_not_called()
        with patch("blood_anything.hot_js.checked", return_value="v22.7.0"), self.assertRaisesRegex(Problem, "24"):
            check_node_runtime(self.root, self.cmd)
