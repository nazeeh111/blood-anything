"""Inspect generated source and verify header evidence against local Clang builds."""
import ctypes
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything import translate_c, translate_go, translate_rust
from blood_anything.core import Problem, file_hash
from blood_anything.translate_oracle import (_crate_units, _header_hashes, _units,
                                             checked, compile_oracle, crate_sources)


def render(language, text):
    frontend = {"c": translate_c, "cpp": translate_c,
                "go": translate_go, "rust": translate_rust}[language]
    functions = {
        f.name: {"symbol": "ba_" + f.name, "origin": f.origin or f.name,
                 "params": [kind for _, kind in f.params], "result": f.result}
        for f in frontend.parse(text, "sample." + language) if f.public and not f.reason
    }
    return {k: v.decode() for k, v in _units(text.encode(), language, functions).items()}


class OriginalWrappers(unittest.TestCase):
    def test_rust_str_checked_utf8_including_null_empty_input(self):
        source = "pub fn size(s: &str, b: &[u8]) -> usize { s.len() + b.len() }"
        unit = render("rust", source)["caller.rs"]
        self.assertIn("a0: *const u8, n0: usize, a1: *const u8, n1: usize", unit)
        self.assertIn("::core::str::from_utf8(if n0 == 0 { &[] } else { unsafe { "
                      "::core::slice::from_raw_parts(a0, n0) } }).expect(", unit)
        self.assertEqual(unit.count("from_utf8"), 1)
        self.assertNotIn("unchecked", unit)
        self.assertIn("::core::slice::from_raw_parts(a1, n1)", unit)

    def test_go_string_takes_a_length_delimited_copy(self):
        source = "package text\nfunc Size(s string) int { return len(s) }"
        unit = render("go", source)["caller.go"]
        self.assertIn('import "unsafe"', unit)
        self.assertIn("a0 *C.uint8_t, n0 C.size_t", unit)
        self.assertIn("string(unsafe.Slice((*byte)(unsafe.Pointer(a0)), int(n0)))", unit)

    def test_c_multiple_original_functions_and_name_collision(self):
        source = """#include <stdint.h>
static int twice(int x) { return x + x; }
int a0(int x) { return twice(x); }
uint64_t large(void) { return 10000; } // no trailing newline"""
        unit = render("c", source)["caller.c"]
        self.assertTrue(unit.startswith(source + "\n"))
        self.assertNotIn("oracle_ba_twice", unit)
        self.assertIn("int32_t oracle_ba_a0(int32_t a0_)", unit)
        self.assertIn("return a0(a0_);", unit)
        self.assertIn("uint64_t oracle_ba_large(void)", unit)
        self.assertIn("return large();", unit)

    def test_cpp_exports_plain_c_symbols_and_scalar_widths(self):
        source = """#include <cstdint>
bool Ready(std::int64_t t, unsigned n, bool ok) { return ok && t > n; }
double half(double x) { return x * 0.5; }"""
        unit = render("cpp", source)["caller.cpp"]
        self.assertIn('extern "C" bool oracle_ba_Ready(int64_t a0, uint32_t a1, bool a2)', unit)
        self.assertIn('extern "C" double oracle_ba_half(double a0)', unit)

    def test_rust_module_paths_empty_slices_and_native_sizes(self):
        source = """pub mod metrics {
    pub fn score(x: &[u8], start: usize, y: &[u8]) -> usize {
        x.len() + start + y.len()
    }
}
pub fn positive(x: i32) -> bool { x > 0 }"""
        unit = render("rust", source)["caller.rs"]
        self.assertEqual(unit.count("#[no_mangle]"), 2)
        self.assertIn('extern "C" fn oracle_ba_metrics__score(a0: *const u8, n0: usize, '
                      'a1: u64, a2: *const u8, n2: usize) -> u64', unit)
        self.assertIn("crate::metrics::score(", unit)
        self.assertIn("a1 as _", unit)
        self.assertIn(") as u64", unit)
        for i in (0, 2):
            self.assertIn(f"if n{i} == 0 {{ &[] }} else", unit)
            self.assertIn(f"from_raw_parts(a{i}, n{i})", unit)

    def test_go_declared_types_and_package_copy(self):
        source = """// package main and func main() {} in comments must be ignored.
package /* original */ sample
func Score(x int, y int64, b []byte) uint { return uint(x) + uint(y) + uint(len(b)) }
func Enabled(b bool) bool { return b }"""
        units = render("go", source)
        self.assertEqual(units["source.go"], source.replace("*/ sample", "*/ main"))
        caller = units["caller.go"]
        self.assertIn("func main() {}", caller)
        self.assertIn("//export oracle_ba_Score\nfunc oracle_ba_Score(a0 C.int64_t, "
                      "a1 C.int64_t, a2 *C.uint8_t, n2 C.size_t) C.uint64_t", caller)
        self.assertIn("reflect.ValueOf(Score)", caller)
        for i in (0, 1):
            self.assertIn(f"int64(a{i})).Convert(fn.Type().In({i}))", caller)
        self.assertIn("unsafe.Slice((*byte)(unsafe.Pointer(a2)), int(n2))", caller)
        self.assertIn("return C.uint64_t(result.Uint())", caller)
        self.assertIn("return C.bool(result.Bool())", caller)

    def test_rust_narrow_returns_widen_without_rewriting_the_function(self):
        signum = """pub fn signum(x: f64) -> i8 {
    if x < 0.0 { -1 } else if x > 0.0 { 1 } else { 0 }
}"""
        signed = render("rust", signum)["caller.rs"]
        self.assertIn("oracle_ba_signum(a0: f64) -> i32", signed)
        self.assertIn("crate::signum(a0).into()", signed)
        for kind, result in (("i8", "i32"), ("i16", "i32"), ("u8", "u32"), ("u16", "u32")):
            with self.subTest(kind=kind):
                source = f"pub fn small() -> {kind} {{ 1 }}"
                unit = render("rust", source)["caller.rs"]
                self.assertTrue(unit.startswith(source + "\n"))
                self.assertIn(f"oracle_ba_small() -> {result}", unit)
                self.assertIn("crate::small().into()", unit)

    def test_go_existing_main_and_no_bytes(self):
        source = "package main\nfunc Zero() int32 { return 0 }\nfunc main() {}\n"
        units = render("go", source)
        self.assertEqual(units["source.go"], source)
        self.assertNotIn("func main()", units["caller.go"])
        self.assertNotIn('import "unsafe"', units["caller.go"])
        self.assertIn("func oracle_ba_Zero() C.int32_t", units["caller.go"])

    def test_invalid_or_ambiguous_metadata_fails_before_generation(self):
        spec = {"symbol": "ba_x", "origin": "x", "params": [], "result": "i32"}
        for change in ({"origin": "x(); other"}, {"symbol": "a!"}, {"result": "bytes"},
                       {"params": ["void"]}, {"params": ["utf8"]}, {"origin": "module::x"}):
            with self.subTest(change=change), self.assertRaises(Problem):
                _units(b"", "c", {"x": {**spec, **change}})
        with self.assertRaisesRegex(Problem, "duplicate"):
            _units(b"", "rust", {"one": spec, "two": spec})
        with self.assertRaisesRegex(Problem, "package"):
            _units(b"// package sample\n", "go", {"x": spec})
        with self.assertRaisesRegex(Problem, "no functions"):
            _units(b"", "go", {})


class HeaderEvidence(unittest.TestCase):
    functions = {"score": {"params": ["i32"], "symbol": "ba_score", "result": "i32"}}

    def setUp(self):
        folder = TemporaryDirectory(prefix="oracle path #$ ")
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.src = self.base / "src"
        self.src.mkdir()
        self.header = self.src / "local scores.h"
        self.nested = self.base / "weight #$.h"
        self.header.write_text('#include "../weight #$.h"\n')
        self.nested.write_text("#define WEIGHT 7\n")

    def build(self, language, dependencies):
        compiler = shutil.which("clang++" if language == "cpp" else "clang")
        if not compiler:
            self.skipTest(f"no Clang compiler for {language}")
        source = self.src / ("score." + language)
        source.write_text('#include <stdint.h>\n#include "local scores.h"\n'
                          '#if 0\n#include "inactive.h"\n#endif\n'
                          'int32_t score(int32_t x) { return x * WEIGHT; }\n')
        with patch.dict(os.environ, CC=compiler, CXX=compiler):
            return compile_oracle(source, self.base / language, language, self.functions,
                                  dependencies=dependencies)

    def test_actual_nested_headers_and_no_sdk_entries(self):
        for language in ("c", "cpp"):
            with self.subTest(language=language):
                dependencies = {}
                library = self.build(language, dependencies)
                self.assertEqual(dependencies, {p: file_hash(p) for p in (self.header, self.nested)})
                self.assertEqual(ctypes.CDLL(str(library)).oracle_ba_score(6), 42)

    def test_drift_between_preflight_and_compile_discards_library(self):
        def change_header(cmd, *args, **kwargs):
            if "-MMD" in cmd:
                self.nested.write_text("#define WEIGHT 9\n")
            return checked(cmd, *args, **kwargs)

        dependencies = {}
        with patch("blood_anything.translate_oracle.checked", side_effect=change_header):
            with self.assertRaisesRegex(Problem, "header dependencies changed"):
                self.build("c", dependencies)
        self.assertEqual(dependencies, {})
        self.assertEqual(list((self.base / "c").iterdir()), [])

    def test_malformed_and_private_paths_are_not_hashed(self):
        dep = self.base / "test.d"
        for rule in ("oracle: caller.c ../.env.local", "oracle: caller.c .env/header.h",
                     "oracle: caller.c bad\\q.h", "oracle: caller.c foo\nextra: bar",
                     "oracle: caller.c path\tname.h", "other: caller.c", "oracle: "):
            dep.write_text(rule + "\n")
            with self.subTest(rule=rule), self.assertRaises(Problem):
                _header_hashes(dep, "caller.c")
        source = self.src / "score.c"
        source.write_text('#include "../.env.secret"\n')
        with patch("blood_anything.translate_oracle.checked") as check:
            with self.assertRaisesRegex(Problem, "private"):
                compile_oracle(source, self.base / "caller", "c", self.functions)
            check.assert_not_called()


class RustCrate(unittest.TestCase):
    functions = {"score": {"params": ["i32"], "symbol": "ba_score", "result": "i32"}}

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.records = []

    def write(self, name, text):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if name.endswith(".rs"):
            self.records.append(dict(path=name, language="rust", sha256=file_hash(path)))
        return path

    def test_workspace_edition_module_tree_and_unmodified_source(self):
        workspace = self.write("Cargo.toml", '[workspace]\nmembers=["a", "b"]\n'
                               '[workspace.package]\nedition="2024"\n')
        manifest = self.write("a/Cargo.toml", '[package]\nname="a"\nedition.workspace=true\n')
        root = self.write("a/src/lib.rs", "mod scores;\npub use scores::score;")
        source = self.write("a/src/scores.rs", "pub fn score(x:i32) -> i32 { x + 1 }")
        self.write("b/Cargo.toml", '[package]\nname="b"')
        self.write("b/src/lib.rs", "compile_error!(\"unrelated\");")
        hashes = crate_sources(self.base, source, self.records)
        self.assertEqual(set(hashes), {workspace, manifest, source, root})
        units, entry, edition = _crate_units(source, hashes, self.functions)
        self.assertEqual((entry, edition), ("src/lib.rs", "2024"))
        self.assertEqual(set(units), {"src/lib.rs", "src/scores.rs"})
        self.assertEqual(units[entry], root.read_bytes())
        self.assertTrue(units["src/scores.rs"].startswith(source.read_bytes() + b"\n"))
        self.assertIn(b"#[unsafe(no_mangle)]", units["src/scores.rs"])
        self.assertIn(b"self::score(a0).into()", units["src/scores.rs"])
        self.assertEqual({path: file_hash(path) for path in hashes}, hashes)
        root.write_text("mod scores;")
        with self.assertRaisesRegex(Problem, "changed since translation"):
            _crate_units(source, hashes, self.functions)

    def test_configured_root_and_edition_are_preserved(self):
        self.write("Cargo.toml", '[package]\nname="a"\nedition="2018"\n[lib]\npath="core/root.rs"')
        root = self.write("core/root.rs", "mod other;\npub fn score(x:i32) -> i32 { x }")
        self.write("core/other.rs", "// sibling")
        hashes = crate_sources(self.base, root, self.records)
        units, entry, edition = _crate_units(root, hashes, self.functions)
        self.assertEqual((entry, edition), ("core/root.rs", "2018"))
        self.assertIn(b"#[no_mangle]", units[entry])
        self.assertEqual(units["core/other.rs"], b"// sibling")

    def test_standalone_and_unknown_build_requirements(self):
        source = self.write("src/main.rs", "pub fn score(x:i32) -> i32 { x }")
        self.assertIsNone(crate_sources(self.base, source, self.records))
        self.write("Cargo.toml", '[package]\nname="a"\nedition.workspace=true\n'
                   '[workspace.package]\nedition="2021"')
        hashes = crate_sources(self.base, source, self.records)
        _, entry, edition = _crate_units(source, hashes, self.functions)
        self.assertEqual((entry, edition), ("src/main.rs", "2021"))
        self.write("Cargo.toml", '[package]\nname="a"\n[features]\ndefault=["alt"]\nalt=[]')
        hashes = crate_sources(self.base, source, self.records)
        with self.assertRaisesRegex(Problem, "default Cargo features"):
            _crate_units(source, hashes, self.functions)

    def test_reject_outside_manifest_paths_and_extra_inputs(self):
        source = self.write("src/lib.rs", "pub fn score(x:i32) -> i32 { x }")
        manifest = self.write("Cargo.toml", '[package]\nname="a"\n[lib]\npath="../lib.rs"')
        with self.assertRaisesRegex(Problem, "escapes the package"):
            crate_sources(self.base, source, self.records)
        manifest.write_text('[package]\nname="a"')
        hashes = crate_sources(self.base, source, self.records)
        hashes[self.base.parent / "outside.rs"] = ""
        with self.assertRaisesRegex(Problem, "unexpected Rust package input"):
            _crate_units(source, hashes, self.functions)


if __name__ == "__main__":
    unittest.main()
