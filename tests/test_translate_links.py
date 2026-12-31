"""Resolve only explicit, unambiguous imports in selected source snapshots."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem, file_hash
from blood_anything.translate_links import js_dependencies, resolve
from blood_anything.translate_js import parse
from blood_anything.translate_emit import emit


class StaticLinks(unittest.TestCase):
    def test_resolved_alias_in_parser_and_emitter(self):
        files = {
            "lib.mjs": "export const positive = x => x > 0",
            "main.mjs": """import { positive as ok } from './lib.mjs';
                export const check = x => ok(x);
                export const shadow = ok => ok(1);
            """,
        }
        alias, (target, name) = next(iter(resolve(files)["main.mjs"].items()))
        helper, = parse(files[target], target)
        self.assertEqual(name, helper.name)
        check, shadow = parse(files["main.mjs"], "main.mjs", imported={alias: helper.result})
        self.assertEqual(check.result, "bool")
        self.assertTrue(shadow.reason)
        text = emit(check, {alias: helper, "check": check},
                    {alias: "lib_positive", "check": "main_check"}, "javascript")
        self.assertIn("lib_positive(", text)

    def test_relative_js_aliases_and_ts_export_list(self):
        files = {
            "pkg/src/main.mts": """#!/usr/bin/env node
                import { step as next, /* docs */ even, } from '../helpers.ts'
                import { inc } from "./more.mjs";
                export const twice = (x: number) => inc(next(x))
            """,
            "pkg/helpers.ts": """
                function add(x: number) { return x + 1 }
                const even = (x: number) => x % 2 === 0
                export { add as step, even };
            """,
            "pkg/src/more.mjs": "export const inc = x => x + 1",
            "other/more.mjs": "export const inc = x => x - 1",
        }
        self.assertEqual(resolve(files), {"pkg/src/main.mts": {
            "next": ("pkg/helpers.ts", "add"), "even": ("pkg/helpers.ts", "even"),
            "inc": ("pkg/src/more.mjs", "inc")}})

    def test_js_rejects_nonlocal_dynamic_and_hidden_symbols(self):
        files = {
            "main.js": """
                // import { f as fake } from './lib.js'
                const text = `import { f } from './lib.js'`;
                import { privateFn, absent } from './lib.js'
                import { f as external } from 'lib.js'
                import { f as indirect } from './lib'
                import { f as abs } from '/lib.js'
                import { f as parent } from '../lib.js'
                import { f as encoded } from './%6cib.js'
                import * as ns from './lib.js'
                import('./lib.js')
            """,
            "lib.js": "export function f(x){return x} function privateFn(x){return x}",
        }
        self.assertEqual(resolve(files), {})

    def test_js_conflicts_never_choose_a_winner(self):
        for clash in ["function run(x){return 4}", "const run = 23;",
                      "import { f as run } from './other.js';",
                      "import run from 'unselected';", "run = x => x + 1;"]:
            with self.subTest(clash=clash):
                files = {"a.js": "import { f as run } from './lib.js'; " + clash,
                         "lib.js": "export function f(x){return x}",
                         "other.js": "export function f(x){return x+1}"}
                self.assertEqual(resolve(files), {})
        for definitions in ["export const f=x=>x; export const f=x=>0;",
                            "export function f(x){return x} f=x=>0;",
                            "export function f(x){return x} export {other as f};",
                            "export function f(x){return x", "export default function f(x){return x}"]:
            with self.subTest(definitions=definitions):
                self.assertEqual(resolve({"a.js": "import { f } from './lib.js'",
                                          "lib.js": definitions}), {})

    def test_rust_crate_siblings_and_explicit_calls(self):
        files = {
            "src/lib.rs": """pub mod score; mod math; pub use score::cost;
                pub fn run(x:i32)->i32{score::cost(x) + score::cost(x)}""",
            "src/score.rs": """
                use crate::math::increment as add;
                use crate::math::secret;
                use crate::math::small;
                pub fn cost(x:i32)->i32{crate::math::increment(add(x))}
            """,
            "src/math/mod.rs": """
                #[inline] pub(crate) fn increment(x:i32)->i32{x+1}
                fn secret(x:i32)->i32{x-1}
                pub fn small()->u8{1}
            """,
            "other/math.rs": "pub fn increment(x:i32)->i32{0}",
        }
        self.assertEqual(resolve(files), {
            "src/lib.rs": {"cost": ("src/score.rs", "cost"),
                           "score__cost": ("src/score.rs", "cost")},
            "src/score.rs": {"add": ("src/math/mod.rs", "increment"),
                             "math__increment": ("src/math/mod.rs", "increment")}})

    def test_rust_grouped_siblings_and_root_aliases(self):
        files = {"lib.rs": "mod fees; mod cart; use fees::{price, tax as levy};",
                 "fees.rs": "pub fn price(n:i32)->i32{n*2} pub(crate) fn tax(n:i32)->i32{n+1}",
                 "cart.rs": "use crate::fees::{price, tax as levy,};"}
        expected = {"price": ("fees.rs", "price"), "levy": ("fees.rs", "tax")}
        self.assertEqual(resolve(files), {"lib.rs": expected, "cart.rs": expected})
        for statement in ("use fees::{price, tax};", "#[cfg(test)] use crate::fees::{price};",
                          "use crate::fees::{price, *};", "use crate::fees::{price} as other;",
                          "use crate::fees::{price, tax as price};",
                          "use crate::fees::{price}; fn price(n:i32)->i32{n}"):
            with self.subTest(statement=statement):
                self.assertNotIn("cart.rs", resolve(files | {"cart.rs": statement}))

    def test_rust_refuses_guessed_or_conditional_modules(self):
        files = {"lib.rs": "mod math; mod score;",
                 "score.rs": "use crate::math::add;",
                 "math.rs": "pub fn add(x:i32)->i32{x+1}"}
        self.assertEqual(resolve(files), {"score.rs": {"add": ("math.rs", "add")}})
        for change in [{"lib.rs": "mod score;"}, {"lib.rs": "mod math;"},
                       {"lib.rs": '#[path="alt.rs"] mod math; mod score;'},
                       {"lib.rs": "mod math {} mod score;"}, {"math/mod.rs": files["math.rs"]},
                       {"main.rs": files["lib.rs"]}, {"math.rs": "#[cfg(test)] " + files["math.rs"]},
                       {"score.rs": files["score.rs"] + "fn add()->i32{1}"},
                       {"score.rs": files["score.rs"] + "use crate::absent::add;"},
                       {"score.rs": files["score.rs"] * 2},
                       {"score.rs": "// use crate::math::add;"},
                       {"score.rs": "fn local(){use crate::math::add;}"}]:
            with self.subTest(change=change):
                self.assertEqual(resolve(files | change), {})


class RuntimeDependencies(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def write(self, name, body):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def test_side_effects_reexports_require_cycles_and_package_scopes(self):
        source = self.write("main.ts", """#!/usr/bin/env node
            import type { Config } from 'erased'
            import { readFile } from 'node:fs/promises'
            import './setup.js'
            import Default, * as helper from './lib/helpers.mjs'
            export {something as value} from './lib/entry.ts'
            export * as data from './lib/features.mts'
            export default function run() { return import('./startup.cjs') }
        """)
        expected = [
            self.write("package.json", '{"type":"module"}'),
            self.write("setup.js", "import './main.ts'; throw Error('do not execute');"),
            self.write("lib/package.json", '{"type":"module"}'),
            self.write("lib/helpers.mjs", "export * from '../setup.js'"),
            self.write("lib/entry.ts", "export { value } from './leaf.ts'"),
            self.write("lib/leaf.ts", "export const value:number = 1"),
            self.write("lib/features.mts", "import './leaf.ts'"),
            self.write("startup.cjs", "function nested(){ return require('./lib/sub.cjs') }"),
            self.write("lib/sub.cjs", "require('path'); require('../startup.cjs');"),
        ]
        self.write("unused.js", "require(process.argv[1]);")
        self.write("unrelated/package.json", "not scanned")
        for records in ([], [{"path": "main.ts", "sha256": file_hash(source)}]):
            self.assertEqual(js_dependencies(self.root, source, records),
                             {path: file_hash(path) for path in expected})

    def test_comments_strings_and_commonjs_are_not_imports(self):
        source = self.write("main.cjs", """'use strict';
            // require('absent')
            const text = "import './not-real.js'";
            const regex = /require('fake')/;
            const template = `import('ignored')`;
            module.exports = function predict(x) { return Math.abs(x); };
        """)
        self.assertEqual(js_dependencies(self.root, source, []), {})

    def test_stale_source_or_dependency_stops_verification(self):
        source = self.write("main.js", "import './other.js'")
        other = self.write("other.js", "export const value=1")
        files = (source, other, self.write("package.json", '{"type":"module"}'))
        records = [{"path": path.name, "sha256": file_hash(path)} for path in files]
        for path in files:
            original = path.read_text()
            path.write_text(original + ";")
            with self.assertRaisesRegex(Problem, "changed since translation"):
                js_dependencies(self.root, source, records)
            path.write_text(original)

    def test_unsupported_or_unresolved_requests_fail_before_execution(self):
        for code in [
            "import('./' + name)", "import(path)", "require(name)", "const loader=require",
            "import {createRequire as load} from 'node:module'; const f=load(import.meta.url)",
            "module['require'](path)",
            "import 'some-package'", "export * from './missing.js'", "import '../outside.mjs'",
            "import './.hidden/file.js'", "import './node_modules/dep/file.js'",
            "import './%2e%2e/escaped.js'", "import '/absolute.js'", "require('./missing')",
            "import './module.js?custom'", "require('./notes.txt')", "const s=`${import(toLoad)}`",
        ]:
            with self.subTest(code=code), self.assertRaises(Problem):
                js_dependencies(self.root, self.write("main.js", code), [])

    def test_transitive_error_names_the_importer(self):
        source = self.write("main.js", "import './lib/index.js'")
        self.write("lib/index.js", "require(process.argv[2]);")
        with self.assertRaisesRegex(Problem, "lib/index.js:.*dynamic require"):
            js_dependencies(self.root, source, [])

    def test_symlinked_files_directories_and_manifests_are_rejected(self):
        target = self.write("target/file.js", "export const x=1")
        (self.root / "dir").symlink_to(target.parent)
        (self.root / "alias.js").symlink_to(target)
        for request in ("./alias.js", "./dir/file.js", "./dir/../target/file.js"):
            source = self.write("main.js", f"import '{request}'")
            with self.subTest(request=request), self.assertRaisesRegex(Problem, "symlink"):
                js_dependencies(self.root, source, [])
        (self.root / "package.json").symlink_to(target)
        with self.assertRaisesRegex(Problem, "symlink"):
            js_dependencies(self.root, self.write("main.js", ""), [])


if __name__ == "__main__":
    unittest.main()
