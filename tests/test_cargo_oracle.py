"""Verify the original transitive dependency graph without Cargo or a registry."""
import ctypes
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, file_hash, load
from blood_anything.translate import _prepare, lower
from blood_anything.translate_oracle import _workspace_units, compile_oracle, crate_sources


WORKSPACE = {
    "Cargo.toml": '[workspace]\nmembers=["unit","rates","cart"]\nresolver="2"\n'
                  '[workspace.package]\nedition="2021"\n',
    "unit/Cargo.toml": '[package]\nname="unit-cost"\nversion="1.0.0"\nedition="2018"\n',
    "unit/src/lib.rs": 'pub fn price(x:i32) -> i32 { x * 2 }\n',
    "rates/Cargo.toml": '[package]\nname="sales-rates"\nversion="1.0.0"\nedition.workspace=true\n'
                        '[dependencies]\nunit-cost={path="../unit"}\n',
    "rates/src/lib.rs": 'use unit_cost::price;\npub fn adjust(x:i32) -> i32 { price(x) + 2 }\n',
    "cart/Cargo.toml": '[package]\nname="checkout"\nversion="1.0.0"\nedition="2021"\n'
                       '[dependencies]\nrates={path="../rates", package="sales-rates"}\n',
    "cart/src/lib.rs": 'use rates::adjust;\npub fn total(x:i32) -> i32 { adjust(x) + 3 }\n',
}


class CargoOracle(unittest.TestCase):
    functions = {"total": {"params": ["i32"], "symbol": "ba_total", "result": "i32"}}

    def setUp(self):
        folder = TemporaryDirectory(prefix="cargo proof ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.source = self.root / "cart/src/lib.rs"
        self.out = self.root / "caller"
        for name, text in WORKSPACE.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def snapshot(self):
        records = [dict(path=p.relative_to(self.root).as_posix(), language="rust", sha256=file_hash(p))
                   for p in sorted(self.root.glob("*/src/*.rs"))]
        return crate_sources(self.root, self.source, records)

    def build(self, hashes, cache=None):
        return compile_oracle(self.source, self.out, "rust", self.functions,
                              rust_crate=hashes, rust_cache=cache)

    def test_snapshot_and_commands(self):
        (self.root / "other/src").mkdir(parents=True)
        (self.root / "other/Cargo.toml").write_text('[package]\nname="other"\n')
        (self.root / "other/src/lib.rs").write_text('compile_error!("unrelated");')
        hashes = self.snapshot()
        self.assertEqual(hashes, {self.root / p: file_hash(self.root / p) for p in WORKSPACE})
        units, jobs = _workspace_units(self.source, hashes, self.functions)
        self.assertEqual(units["crate-0/src/lib.rs"], WORKSPACE["unit/src/lib.rs"].encode())
        self.assertEqual(units["crate-1/src/lib.rs"], WORKSPACE["rates/src/lib.rs"].encode())
        self.assertIn(b"self::total(a0)", units["crate-2/src/lib.rs"])
        self.assertEqual([cmd[0] for cmd in jobs], ["rustc"] * 3)
        self.assertEqual([cmd[1] for cmd in jobs], ["--edition=2018", "--edition=2021", "--edition=2021"])
        for cmd in jobs:
            self.assertIn("overflow-checks=yes", cmd)
        self.assertIn("--crate-type=rlib", jobs[0])
        self.assertIn("--crate-type=rlib", jobs[1])
        self.assertIn("--crate-type=cdylib", jobs[2])
        self.assertIn("dependency=deps", jobs[2])
        self.assertEqual(jobs[1][jobs[1].index("--extern") + 1], "unit_cost=" + jobs[0][-1])
        self.assertEqual(jobs[2][jobs[2].index("--extern") + 1], "rates=" + jobs[1][-1])
        self.assertEqual(jobs[2].count("--extern"), 1)

    def test_drift_blocks_compilation_before_first_command(self):
        hashes = self.snapshot()
        for name in ("unit/src/lib.rs", "rates/Cargo.toml", "Cargo.toml"):
            path = self.root / name
            path.write_text(WORKSPACE[name] + "\n")
            with self.subTest(name=name), patch("blood_anything.translate_oracle.checked") as run:
                with self.assertRaisesRegex(Problem, "changed since translation"):
                    self.build(hashes)
                run.assert_not_called()
            path.write_text(WORKSPACE[name])
        self.assertFalse(self.out.exists())

    def test_drift_during_compilation_discards_output_and_rlibs(self):
        def compile(cmd, cwd, **kwargs):
            (cwd / cmd[-1]).write_bytes(b"mock")
            if "--crate-type=cdylib" in cmd:
                (self.root / "unit/src/lib.rs").write_text(WORKSPACE["unit/src/lib.rs"] + "\n")

        with patch("blood_anything.translate_oracle.checked", side_effect=compile) as run:
            with self.assertRaisesRegex(Problem, "changed during compilation"):
                self.build(self.snapshot())
        self.assertEqual(run.call_count, 3)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_dependency_failure_stops_the_consumer(self):
        with patch("blood_anything.translate_oracle.checked", side_effect=Problem("bad crate")) as run:
            with self.assertRaisesRegex(Problem, "bad crate"):
                self.build(self.snapshot())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(list(self.out.iterdir()), [])

    @patch("blood_anything.translate_oracle._rust_compiler", return_value="compiler 1")
    def test_cache_only_reuses_unchanged_transitive_inputs(self, compiler):
        commands, cache = [], {}

        def compile(cmd, cwd, **kwargs):
            commands.append(cmd[cmd.index("--crate-name") + 1])
            for value in cmd:
                if "=deps/lib" in value:
                    self.assertEqual((cwd / value.split("=", 1)[1]).read_bytes(), b"rlib")
            (cwd / cmd[-1]).write_bytes(b"rlib")

        def run(turn):
            commands.clear()
            self.out = self.root / str(turn)
            with patch("blood_anything.translate_oracle.checked", side_effect=compile):
                self.build(self.snapshot(), cache)
            return commands

        all_crates = ["unit_cost", "sales_rates", "checkout"]
        self.assertEqual(run(1), all_crates)
        self.assertEqual(len(cache), 2)
        self.assertEqual(run(2), ["checkout"])
        self.source.write_text(WORKSPACE["cart/src/lib.rs"] + "\n")
        self.assertEqual(run(3), ["checkout"])
        leaf = self.root / "unit/src/lib.rs"
        leaf.write_text(WORKSPACE["unit/src/lib.rs"] + "\n")
        self.assertEqual(run(4), all_crates)
        compiler.return_value = "compiler 2"
        self.assertEqual(run(5), all_crates)
        for fingerprint, (sha, data) in cache.items():
            cache[fingerprint] = sha, data + b"tampered"
        with self.assertRaisesRegex(Problem, "cached Rust dependency changed"):
            run(6)
        self.assertFalse(commands)

    def test_new_build_script_or_identical_symlink_is_stale(self):
        hashes = self.snapshot()
        build = self.root / "unit/build.rs"
        build.write_text("fn main() {}")
        with patch("blood_anything.translate_oracle.checked") as run:
            with self.assertRaisesRegex(Problem, "build script"):
                self.build(hashes)
            build.unlink()
            source = self.root / "unit/src/lib.rs"
            original = source.rename(source.with_name("original.rs"))
            source.symlink_to(original)
            with self.assertRaisesRegex(Problem, "invalid Rust package input"):
                self.build(hashes)
            run.assert_not_called()

    def test_all_exports_share_unchanged_rlibs_and_track_transitive_manifests(self):
        draft = self.root / "draft"
        base, units, report = lower(self.root / "Cargo.toml", draft)
        self.assertEqual((report["emitted"], report["exports"]), (3, 3))
        commands = []

        def compile(cmd, cwd, **kwargs):
            commands.append(cmd)
            (cwd / cmd[-1]).write_bytes(b"mock library")

        with patch("blood_anything.translate_oracle._rust_compiler", return_value="compiler"), \
                patch("blood_anything.translate_oracle.checked", side_effect=compile):
            _prepare(base, draft, units, report, target="both", custom=None, count=3,
                     seed=2, low=-16, high=16)
        self.assertEqual(sum("--crate-type=rlib" in cmd for cmd in commands), 2)
        self.assertEqual(sum("--crate-type=cdylib" in cmd for cmd in commands), 3)
        cart = next(r for r in report["files"] if r["path"] == "cart/src/lib.rs")
        self.assertEqual(set(cart["crate"]), set(WORKSPACE))
        manifest = load(draft / cart["plan"])
        self.assertEqual({(draft / name).resolve() for name in manifest["original"][3:]},
                         {self.root / name for name in WORKSPACE})

    def test_implicit_inputs_are_declined(self):
        for extra in ('#[path = "/unknown.rs"] mod more;', 'const X:&str = env!("OTHER");',
                      'include_str!("../extra");', 'use std::include_bytes as read;'):
            (self.root / "unit/src/lib.rs").write_text(WORKSPACE["unit/src/lib.rs"] + extra)
            with self.subTest(extra=extra), patch("blood_anything.translate_oracle.checked") as run:
                with self.assertRaisesRegex(Problem, "untracked Rust compile-time input"):
                    self.build(self.snapshot())
                run.assert_not_called()

    def test_no_build_scripts_or_registry_dependencies(self):
        build = self.root / "unit/build.rs"
        build.write_text('fn main() { panic!("must not run"); }')
        with self.assertRaises(Problem):
            self.snapshot()
        build.unlink()
        (self.root / "rates/Cargo.toml").write_text(WORKSPACE["rates/Cargo.toml"] + 'other="2"\n')
        with self.assertRaises(Problem):
            self.snapshot()

    @unittest.skipUnless(shutil.which("rustc"), "requires rustc")
    def test_live_rustc_and_renamed_dependency(self):
        hashes = self.snapshot()
        library = self.build(hashes)
        total = ctypes.CDLL(str(library)).oracle_ba_total
        total.argtypes = [ctypes.c_int32]
        total.restype = ctypes.c_int32
        self.assertEqual([total(x) for x in (-20, 0, 2, 19)], [-35, 5, 9, 43])
        self.assertEqual(list(self.out.iterdir()), [library])
        self.assertEqual(hashes, self.snapshot())
