"""Static Cargo selection, alias resolution, topology and provenance."""
from __future__ import annotations

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.cargo_graph import cargo_graph
from blood_anything.core import Problem, file_hash
from blood_anything.translate import translate
from blood_anything.translate_links import resolve
from blood_anything.translate_tree import discover


class CargoGraph(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.workspace = self.write("Cargo.toml", """
            [workspace]
            members = ["crates/*"]
            [workspace.package]
            edition = "2024"
            [workspace.dependencies]
            fees = { path = "crates/mid", package = "sales-rates" }
        """)
        self.low = self.crate("low", "unit-cost", "", "pub fn price(n:i32)->i32{n+1}")
        self.mid = self.crate("mid", "sales-rates", 'unit-cost = { path = "../low" }',
                              "use unit_cost::price as add; pub fn adjust(n:i32)->i32{add(n)*2}")
        self.top = self.crate("top", "store", "fees.workspace = true",
                              "pub fn checkout(n:i32)->i32{ fees::adjust(n) - 1 }")
        self.other = self.crate("other", "invalid", 'external = "1.2.3"',
                                "pub fn extra(n:i32)->i32{n}")

    def write(self, rel, text):
        file = self.base / rel
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        return file

    def crate(self, folder, package, deps, source):
        root = f"crates/{folder}"
        self.write(root + "/Cargo.toml", f'[package]\nname="{package}"\nedition.workspace=true\n'
                                         f'[dependencies]\n{deps}\n')
        name = root + "/src/lib.rs"
        self.write(name, source)
        return name

    def snapshot(self):
        files = discover(self.workspace)
        sources = {p.relative_to(self.base).as_posix(): p.read_text() for p in files}
        records = {p: dict(path=p, language="rust", sha256=file_hash(self.base / p), functions=[])
                   for p in sources}
        graph = cargo_graph(self.base, list(records.values()))
        links = resolve(sources)
        errors = graph.link(sources, links)
        return graph, records, sources, links, errors

    def test_three_crates_select_only_transitive_requirements(self):
        graph, records, sources, links, errors = self.snapshot()
        order = graph.order(self.base / self.top)
        self.assertEqual([c.name for c in order], ["unit_cost", "sales_rates", "store"])
        self.assertEqual([c.edition for c in order], ["2024"] * 3)
        self.assertEqual(order[2].deps, {"fees": order[1].root})
        self.assertEqual(links, {self.mid: {"add": (self.low, "price")},
                                 self.top: {"fees__adjust": (self.mid, "adjust")}})
        self.assertEqual(set(errors), {self.other})
        self.assertIn("path dependency", errors[self.other])
        provenance = graph.provenance(self.top)
        paths = {"Cargo.toml", self.top, self.mid, self.low,
                 *(f"crates/{name}/Cargo.toml" for name in ("low", "mid", "top"))}
        self.assertEqual(provenance, {p: file_hash(self.base / p) for p in paths})
        draft = translate(self.workspace, self.base / "draft", functions=["checkout"])
        rows = draft["files"]
        records = {rec["path"]: rec for rec in rows}
        self.assertEqual((draft["emitted"], draft["exports"]), (3, 1))
        self.assertTrue(draft["partial"])  # The unrelated registry dependency remains visible.
        self.assertEqual(records[self.top]["functions"][0]["calls"], [self.mid + ":adjust"])
        self.assertEqual(records[self.mid]["functions"][0]["calls"], [self.low + ":price"])
        self.assertTrue(all(row["status"] == "emitted" for f in rows for row in f["functions"]))
        self.workspace.write_text(self.workspace.read_text().replace("2024", "2021"))
        amended, *_ = self.snapshot()
        self.assertNotEqual(amended.provenance(self.top), provenance)
        self.assertEqual(amended.order(self.top)[-1].edition, "2021")

    def test_reject_build_features_and_external_edges_without_losing_sibling(self):
        good = self.crate("unrelated", "ok", "", "pub fn answer()->i32 { 4 }")
        manifest = self.base / "crates/low/Cargo.toml"
        original = manifest.read_text()
        for extra, reason in [
            ('[features]\ndefault = ["fast"]\nfast = []', "default Cargo features"),
            ('[lib]\nproc-macro = true', "proc-macro"),
            ('[lib]\nproc_macro = true', "proc-macro"),
            ('[lib]\ncrate-type = 3', "proc-macro"),
            ('[build_dependencies]\nhelper = "1"', "build dependencies"),
            ('[lib]\npath = "../mid/src/lib.rs"', "escapes the package"),
            ('outside = {path = "../../../other"}', "escapes the project"),
            ('missing = {path = "../missing"}', "Cargo dependency"),
            ('alias = {path = "../mid"}', "name mismatch"),
            ('sales-rates = {path = "../mid"}', "cyclic"),
            ('[target.x.dependencies]\nx = "1"', "conditional"),
            ('foo = {workspace = true}', "path dependency"),
            ('priv = {path = "../.env/hidden"}', "hidden"),
        ]:
            with self.subTest(extra=extra):
                manifest.write_text(original + extra + "\n")
                graph, _, _, links, errors = self.snapshot()
                self.assertIn(reason, errors[self.top])
                self.assertNotIn(self.top, links)
                self.assertEqual(graph.order(good)[0].name, "ok")
                with self.assertRaisesRegex(Problem, reason):
                    graph.provenance(self.top)
        manifest.write_text(original)
        self.write("crates/low/build.rs", "not Rust")
        self.assertIn("build scripts", self.snapshot()[-1][self.top])
        manifest.write_text(original.replace("[package]", "[package]\nbuild=false"))
        self.assertNotIn(self.top, self.snapshot()[-1])

    def test_crate_visibility_and_shadowing(self):
        for prefix in ("pub(crate)", "pub(super)", "", "#[cfg(test)] pub"):
            with self.subTest(prefix=prefix):
                self.write(self.low, f"{prefix} fn price(n:i32)->i32{{n+1}}")
                self.assertNotIn(self.mid, self.snapshot()[3])
        self.write(self.low, "pub fn price(x:i32)->u8{1}")
        self.assertNotIn(self.mid, self.snapshot()[3])
        self.write(self.low, "pub fn price(n:i32)->i32{n}")
        for source in [
            "use unit_cost::price; use unit_cost::price;",
            "mod unit_cost; pub fn cost(n:i32)->i32{unit_cost::price(n)}",
            "use unit_cost::price; fn price(n:i32)->i32{n}",
            "fn price(n:i32)->i32{n} use unit_cost::price;",
            "use unit_cost::*;",
            "#[cfg(test)] use unit_cost::price;",
        ]:
            with self.subTest(source=source):
                self.write(self.mid, source)
                _, _, _, links, errors = self.snapshot()
                self.assertIn(self.mid, errors)
                self.assertNotIn(self.mid, links)

    def test_grouped_imports_use_the_same_workspace_edges_and_visibility(self):
        self.write(self.mid, """pub fn amount(n:i32)->i32{n*2}
            pub fn tax(n:i32)->i32{n+1}
            pub(crate) fn private(n:i32)->i32{n}""")
        caller = "pub fn checkout(n:i32)->i32{amount(n)+levy(n)}"
        self.write(self.top, "use fees::amount; use fees::tax as levy; " + caller)
        expected = self.snapshot()[3][self.top]
        self.write(self.top, "use fees::{amount, /* renamed */ tax as levy,}; " + caller)
        self.assertEqual(self.snapshot()[3][self.top], expected)
        report = translate(self.workspace, self.base / "draft", functions=["checkout"])
        self.assertEqual((report["emitted"], report["exports"]), (3, 1))
        rows = {r["path"]: r["functions"] for r in report["files"]}
        self.assertEqual(rows[self.top][0]["calls"], [self.mid + ":amount", self.mid + ":tax"])
        self.write(self.top, "use fees::{amount, private as levy}; " + caller)
        self.assertEqual(self.snapshot()[3][self.top], {"amount": (self.mid, "amount")})

    def test_unsupported_or_ambiguous_group_never_publishes_partial_imports(self):
        for statement, reason in [
            ("use fees::{adjust, *};", "glob"),
            ("use fees::{adjust, nested::{helper}};", "flat Rust import"),
            ("use fees::{self, adjust};", "named leaves"),
            ("use fees::{adjust as _};", "named leaves"),
            ("use fees::{adjust} as other;", "expected ';'"),
            ("use fees::{adjust}", "expected ';'"),
            ("#[cfg(test)] use fees::{adjust};", "unconditional"),
            ("use fees::{adjust, item as adjust};", "ambiguous Rust alias"),
            ("use fees::{adjust}; use fees::adjust;", "ambiguous Rust alias"),
            ("use fees::{adjust as fees};", "shadows a Cargo dependency"),
        ]:
            with self.subTest(statement=statement):
                self.write(self.top, statement)
                _, _, _, links, errors = self.snapshot()
                self.assertIn(reason, errors[self.top])
                self.assertNotIn(self.top, links)

    def test_one_pass_for_shared_and_transitive_imports(self):
        from unittest.mock import patch
        from blood_anything import cargo_graph as graph_module

        self.crate("other", "shop", 'fees.workspace=true',
                   "use fees::adjust; pub fn bill(n:i32)->i32{adjust(n)}")
        with patch.object(graph_module, "_module", wraps=graph_module._module) as inspect:
            _, _, _, links, errors = self.snapshot()
        self.assertEqual(errors, {})
        self.assertEqual(len(links), 3)
        self.assertEqual(inspect.call_count, 4)  # The shared middle crate was scanned once.

    def test_workspace_source_overrides_refused_even_in_a_virtual_root(self):
        original = self.workspace.read_text()
        for override in ("patch.crates-io", "replace"):
            self.workspace.write_text(original + f'\n[{override}]\nfoo={{path="crates/low"}}')
            self.assertIn("workspace dependencies", self.snapshot()[-1][self.top])

    def test_declaration_rename_and_module_alias(self):
        self.write(self.mid, "use unit_cost as costs; pub fn adjust(n:i32)->i32{costs::price(n)}")
        self.assertEqual(self.snapshot()[3][self.mid], {"costs__price": (self.low, "price")})
        self.write(self.mid, "pub fn adjust(n:i32)->i32{unit_cost::price(n)}")
        self.assertEqual(self.snapshot()[3][self.mid], {"unit_cost__price": (self.low, "price")})
        self.write(self.mid, "pub fn adjust(n:i32)->i32{crate::unit_cost::price(n)}")
        self.assertNotIn(self.mid, self.snapshot()[3])

    def test_dependency_symlinks_and_unselected_crates(self):
        alias = self.base / "crates/alias"
        alias.symlink_to(self.base / "crates/low", target_is_directory=True)
        manifest = self.base / "crates/mid/Cargo.toml"
        manifest.write_text(manifest.read_text().replace("../low", "../alias"))
        self.assertIn("symlinked", self.snapshot()[-1][self.mid])
        manifest.write_text(manifest.read_text().replace("../alias", "../low"))
        self.workspace.write_text(self.workspace.read_text().replace('["crates/*"]',
                                                                     '["crates/top", "crates/mid"]'))
        self.assertIn("not a selected", self.snapshot()[-1][self.top])


if __name__ == "__main__":
    unittest.main()
