"""Exercise real processes while substituting only the compiler."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import (ROOT, STATE, Problem, blood_sources, file_hash, load,
                                 open_seal, save, seal)
from blood_anything.export import audit_export, describe_export, export
from blood_anything.translate import translate

# Two tiny hand-encoded modules. The first writes "42\n" to WASI fd 1.
# The second implements the pure function port_fee(i32) = input + 1.
WASI = bytes.fromhex("""
    0061736d01000000 010c0260047f7f7f7f017f600000
    02230116 776173695f736e617073686f745f7072657669657731 08 66645f7772697465 0000
    03020101 0503010001 07130206 6d656d6f7279 0200 06 5f7374617274 0001
    0a0f010d00410141004101411010001a0b 0b11010041000b0b080000000300000034320a
""")
WASM = bytes.fromhex("""
    0061736d01000000 01060160017f017f 03020100 070c0108 706f72745f666565 0000
    0a09010700200041016a0b
""")


class Export(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba-export-test-"))).resolve()
        self.project = self.root / "private project"
        self.project.mkdir()
        self.source = self.project / "confidential.py"
        self.draft = self.project / "draft"
        self.out = self.root / "package"
        self.work = self.draft / STATE
        self.build = self.work / "builds/port-example"

    def compile(self, root, config, **kwargs):
        folder = self.build
        folder.mkdir(parents=True)
        abi = dict(version=1, os=sys.platform, machine=platform.machine(), entry=config["entry"],
                   compiler={"version": "blood 0.0.0 (fixture)", "sha256": "9" * 64},
                   diagnostics=["private log"], sources=blood_sources(root / "port"))
        if config["kind"] == "app":
            (folder / "app").write_bytes(b"#!/bin/sh\nprintf '42\\n'\n")
            (folder / "app").chmod(0o700)
            abi["native"] = dict(file="app", sha256=file_hash(folder / "app"))
            if "wasm" in config["targets"]:
                (folder / "app.wasm").write_bytes(WASI)
                shutil.copyfile(ROOT / "runtime/wasi.mjs", folder / "wasi.mjs")
                abi["wasm"] = dict(file="app.wasm", sha256=file_hash(folder / "app.wasm"))
        else:
            abi["exports"] = {"port_fee": dict(args=["i32"], result="i32")}
            (folder / "port.h").write_text("extern int32_t port_fee(int32_t x);\n")
            (folder / "port.wasm").write_bytes(WASM)
            for name in ("bridge.mjs", "web.mjs"):
                shutil.copyfile(ROOT / "runtime" / name, folder / name)
            abi["wasm"] = dict(file="port.wasm", sha256=file_hash(folder / "port.wasm"))
        (folder / "private-build.log").write_text("private input")
        abi["artifacts"] = {p.name: file_hash(p) for p in folder.iterdir()}
        save(folder / "abi.json", abi)
        return folder, abi

    def fixture(self, *, app=True, target="native"):
        text = "def answer(): return 42\nprint(answer())\n" if app else "def fee(n): return n + 1\n"
        self.source.write_text(text)
        with patch("blood_anything.build.build", side_effect=self.compile):
            translate(self.source, self.draft, app=app, target=target, verify=True, count=4)

    def test_native_detached_and_private(self):
        self.fixture()
        with patch("subprocess.Popen", side_effect=AssertionError("executed command")):
            report = export(self.draft, self.out)
        self.assertEqual(report["status"], "exported")
        self.assertIn("sample", describe_export(report))
        self.assertEqual({p.name for p in self.out.iterdir()}, {"app", "manifest.json"})
        manifest = (self.out / "manifest.json").read_text()
        for text in (str(self.root), "confidential", "private", "stdout", "argv", "diagnostics"):
            self.assertNotIn(text, manifest)
        self.assertEqual(file_hash(self.out / "app"), file_hash(self.build / "app"))
        self.assertFalse((self.out / "app").samefile(self.build / "app"))
        shutil.rmtree(self.project)
        self.assertEqual(audit_export(self.out, sha256=report["manifest_sha256"]), {**report, "status": "intact"})
        self.assertEqual(subprocess.check_output([self.out / "app"], env={"PATH": ""}), b"42\n")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_wasi_command(self):
        self.fixture(target="both")
        result = export(self.draft, self.out, target="wasm")
        self.assertEqual(result["platform"], "wasm32-wasip1")
        self.assertEqual((self.out / "app.wasm").read_bytes(), WASI)
        self.assertFalse((self.out / "app").exists())
        shutil.rmtree(self.project)
        self.assertEqual(subprocess.check_output(["node", "--disable-warning=ExperimentalWarning", "wasi.mjs"],
                                                cwd=self.out), b"42\n")

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_detached_wasm_library(self):
        self.fixture(app=False, target="wasm")
        with self.assertRaises(Problem):
            export(self.draft, self.out, target="native")
        report = export(self.draft, self.out, target="wasm")
        self.assertEqual(report["verified_samples"], 4)
        self.assertEqual(set(load(self.out / "abi.json")), {"exports", "wasm"})
        shutil.rmtree(self.project)
        program = 'import port from "./bridge.mjs"; console.log(port.port_fee(41))'
        self.assertEqual(subprocess.check_output(["node", "--input-type=module", "-e", program],
                                                cwd=self.out), b"42\n")

    def test_changed_summary_or_missing_source_permission(self):
        self.fixture()
        source = self.build / "app"
        source.chmod(0o600)
        with self.assertRaises(Problem):
            export(self.draft, self.out)
        source.chmod(0o700)
        path = self.draft / "translation.json"
        summary = load(path)
        for edit in ({"status": "emitted"}, {"partial": True}, {"verified_samples": 500},
                     {"verified_sources": {}}, {"targets": ["native", "wasm"]}):
            save(path, {**summary, **edit})
            with self.assertRaises(Problem):
                export(self.draft, self.out)
            self.assertFalse(self.out.exists())
        save(path, summary)

    def test_changed_or_redirected_input_refused(self):
        self.fixture()
        for path in (self.source, self.work / "recording.json", self.work / "latest.json",
                     self.draft / "blood-anything.json", self.draft / "translation.json",
                     self.draft / "port/port.blood", self.build / "app", self.build / "abi.json"):
            with self.subTest(path.name):
                old = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaises((Problem, ValueError)):
                    export(self.draft, self.out)
                path.write_bytes(old)
                relocated = path.rename(self.root / "relocated")
                path.symlink_to(relocated)
                with self.assertRaises(Problem):
                    export(self.draft, self.out)
                path.unlink()
                relocated.rename(path)
                self.assertFalse(self.out.exists())
        seal(self.draft / "regressions/ba-extra.json", dict(protocol="stdio", input="", expected={}))
        with self.assertRaises(Problem):
            export(self.draft, self.out)

    def test_fresh_destination_and_copy_race(self):
        self.fixture()
        occupied = self.root / "occupied"
        occupied.mkdir()
        linked = self.root / "alias"
        linked.symlink_to(occupied)
        for path in (occupied, self.draft / "export", linked, linked / "export"):
            with self.assertRaises(Problem):
                export(self.draft, path)
        self.assertFalse(any(occupied.iterdir()))
        copy = shutil.copyfile

        def drift(src, dst):
            copy(src, dst)
            self.source.write_text("print(0)\n")
        with patch("shutil.copyfile", side_effect=drift), self.assertRaises(Problem):
            export(self.draft, self.out)
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob(".ba-export-*")))

    def test_offline_tampering(self):
        self.fixture()
        export(self.draft, self.out)
        app = self.out / "app"
        app.chmod(0o600)
        with self.assertRaises(Problem):
            audit_export(self.out)
        app.chmod(0o700)
        app.write_bytes(b"bad")
        with self.assertRaises(Problem):
            audit_export(self.out)
        app.unlink()
        app.symlink_to(self.build / "app")
        with self.assertRaises(Problem):
            audit_export(self.out)
        app.unlink()
        shutil.copy(self.build / "app", app)
        manifest = self.out / "manifest.json"
        data = open_seal(manifest)
        sha256 = file_hash(manifest)
        seal(manifest, {**data, "verified_samples": 999})
        with self.assertRaisesRegex(Problem, "SHA-256"):
            audit_export(self.out, sha256=sha256)
        save(manifest, {"data": {**data, "verified_samples": 1000}})
        with self.assertRaises(Problem):
            audit_export(self.out)


if __name__ == "__main__":
    unittest.main()
