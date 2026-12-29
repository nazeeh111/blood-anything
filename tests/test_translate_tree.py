"""Translation inventories are static, untruncated and confined to the input tree."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.translate_tree import discover, language


class SourceTree(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "project"
        self.root.mkdir()

    def write(self, name, text=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_mixed_tree_and_filter(self):
        extensions = {
            "python": "py", "ruby": "rb", "bash": "sh bash", "javascript": "js mjs cjs", "typescript": "ts mts cts",
            "rust": "rs", "c": "c h", "cpp": "cc cpp cxx hh hpp hxx C H", "go": "go",
        }
        files = {self.write(f"{kind}/code.{ext}"): kind for kind, suffixes in extensions.items()
                 for ext in suffixes.split()}
        self.write("readme.txt")
        self.assertEqual(discover(self.root), sorted(files))
        self.assertEqual({p: language(p) for p in files}, files)
        selected = {"python", "go"}
        self.assertEqual(discover(self.root, languages=selected),
                         sorted(p for p in files if files[p] in selected))
        self.assertEqual(discover(self.root, languages=set()), [])

    def test_symlinks_output_and_artifacts(self):
        keep = self.write("src/util.py")
        for folder in (".git", ".cache", "target", "build", "dist", "node_modules", "vendor",
                       "venv", "__pycache__", "src/translated"):
            self.write(f"{folder}/skip.py")
        self.write("src/.private.py")
        outside = self.write("../outside/leak.py")
        (self.root / "file.py").symlink_to(outside)
        (self.root / "directory").symlink_to(outside.parent, target_is_directory=True)
        (self.root / "src/loop").symlink_to(self.root, target_is_directory=True)
        self.assertEqual(discover(self.root, exclude=self.root / "src/translated"), [keep])

    def test_explicit_file_and_errors(self):
        source = self.write("module.py")
        self.assertEqual(discover(source), [source])
        alias = self.root / "alias.py"
        alias.symlink_to(source)
        self.write(".hidden/private.py")
        for path in (alias, self.root / "missing.py", self.write("file.txt"),
                     self.write(".hidden.py"), self.root / ".hidden"):
            with self.subTest(path=path), self.assertRaises(Problem):
                discover(path)
        with self.assertRaises(Problem):
            discover(source, languages={"rust"})

    def test_cargo_library_and_workspace(self):
        manifest = self.write("Cargo.toml", '[workspace]\nmembers=["crates/*"]\nexclude=["crates/old"]')
        library = self.write("crates/a/Cargo.toml", '[package]\nname="a"\n[lib]\npath="code/root.rs"')
        rust = [self.write("crates/a/code/root.rs"), self.write("crates/a/code/util.rs")]
        self.write("crates/a/build.rs", 'fn main() { panic!() }')
        self.write("crates/a/code/tool.py")
        self.write("crates/a/target/generated.rs")
        self.assertEqual(discover(library), rust)
        for folder in ("crates/b", "crates/old", "other", "other/crates/c"):
            self.write(f"{folder}/Cargo.toml", '[package]\nname="b"')
            self.write(f"{folder}/src/lib.rs")
        self.assertEqual(discover(manifest), rust + [self.root / "crates/b/src/lib.rs"])
        with self.assertRaises(Problem):
            discover(manifest, languages={"python"})

    def test_invalid_or_outside_workspace(self):
        for config in ("[workspace", '[workspace]\nmembers=["../outside"]'):
            with self.subTest(config=config), self.assertRaises(Problem):
                discover(self.write("Cargo.toml", config))

    def test_no_file_count_or_size_cap(self):
        paths = [self.root / f"{i:04}.rs" for i in range(2001)]
        for path in paths:
            path.touch()
        paths.append(self.write("large.rs", " " * 1_000_001))
        self.assertEqual(discover(self.root), paths)


if __name__ == "__main__":
    unittest.main()
