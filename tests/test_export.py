"""Exercise real processes while substituting only the compiler."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.bindings import typed
from blood_anything.cli import main
from blood_anything.core import (ROOT, STATE, Problem, blood_sources, file_hash, load,
                                 open_seal, save, seal)
from blood_anything.export import _npm, audit_export, describe_export, export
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
        self.declarations = True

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
            if self.declarations:
                # typed also writes go/, which a build folder's file hashes cannot include.
                with TemporaryDirectory(dir=self.root) as tmp:
                    typed(Path(tmp), abi["exports"])
                    shutil.copyfile(Path(tmp) / "bridge.d.mts", folder / "bridge.d.mts")
        (folder / "private-build.log").write_text("private input")
        abi["artifacts"] = {p.name: file_hash(p) for p in folder.iterdir()}
        save(folder / "abi.json", abi)
        return folder, abi

    def fixture(self, *, app=True, target="native"):
        text = "def answer(): return 42\nprint(answer())\n" if app else "def fee(n): return n + 1\n"
        self.source.write_text(text)
        with patch("blood_anything.build.build", side_effect=self.compile):
            translate(self.source, self.draft, app=app, target=target, verify=True, count=4)

    def package(self, spec="@scope/port-fee@1.2.3", text=b"Fixture license \xc2\xa9\r\nAll yours.\n"):
        license_file = self.root / "license.txt"
        license_file.write_bytes(text)
        return export(self.draft, self.out, target="wasm", npm=spec, license_file=license_file)

    def assertNothingWritten(self):
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob(".ba-export-*")))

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

    def test_npm_package(self):
        self.fixture(app=False, target="wasm")
        with patch("subprocess.Popen", side_effect=AssertionError("executed command")):
            report = self.package()
        self.assertEqual((report["status"], report["npm"]), ("exported", "@scope/port-fee@1.2.3"))
        names = {"port.wasm", "bridge.mjs", "web.mjs", "abi.json", "bridge.d.mts", "package.json", "LICENSE",
                 "manifest.json"}
        self.assertEqual({p.name for p in self.out.iterdir()}, names)
        self.assertEqual((self.out / "LICENSE").read_bytes(), (self.root / "license.txt").read_bytes())
        self.assertEqual((self.out / "bridge.d.mts").read_bytes(), (self.build / "bridge.d.mts").read_bytes())
        data = json.loads((self.out / "package.json").read_text())
        # npm always packs package.json, so "files" need not list it.
        self.assertEqual(data.pop("files"), sorted(names - {"package.json"}))
        self.assertEqual(data, {
            "name": "@scope/port-fee", "version": "1.2.3", "license": "SEE LICENSE IN LICENSE",
            "type": "module", "types": "./bridge.d.mts",
            "exports": {".": {"types": "./bridge.d.mts", "default": "./bridge.mjs"}, "./web.mjs": "./web.mjs",
                        "./port.wasm": "./port.wasm", "./abi.json": "./abi.json"}})
        # Dict equality ignores order, but resolvers take the first matching condition.
        self.assertEqual(list(data["exports"]["."]), ["types", "default"])
        self.assertEqual(open_seal(self.out / "manifest.json")["artifacts"],
                         {n: file_hash(self.out / n) for n in names - {"manifest.json"}})
        for name in ("package.json", "manifest.json"):
            content = (self.out / name).read_text()
            for text in (str(self.root), "confidential", "private", "stdout", "argv", "diagnostics"):
                self.assertNotIn(text, content)
        described = describe_export(report)
        self.assertIn("@scope/port-fee@1.2.3", described)
        self.assertIn("Nothing was published", described)
        shutil.rmtree(self.project)
        audited = audit_export(self.out, sha256=report["manifest_sha256"])
        self.assertEqual(audited, {**report, "status": "intact"})
        # An audited copy may already be published, so its description cannot say otherwise.
        described = describe_export(audited)
        self.assertIn("npm package @scope/port-fee@1.2.3", described)
        self.assertNotIn("published", described)
        self.assertNotIn("Review LICENSE", described)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_npm_package_consumer(self):
        self.fixture(app=False, target="wasm")
        self.package()
        consumer = self.root / "consumer"
        shutil.copytree(self.out, consumer / "node_modules/@scope/port-fee")
        (consumer / "main.mjs").write_text("""
import { readFile } from "node:fs/promises";
import port from "@scope/port-fee";
const resolve = name => new URL(import.meta.resolve("@scope/port-fee/" + name));
const { instantiate } = await import(resolve("web.mjs"));
const abi = JSON.parse(await readFile(resolve("abi.json"), "utf8"));
const web = instantiate(abi, await readFile(resolve("port.wasm")));
console.log(port.port_fee(41), web.port_fee(41));
await import("@scope/port-fee/manifest.json").then(
  () => console.log("exposed"), error => console.log(error.code));
""")
        env = {k: v for k, v in os.environ.items() if k != "BA_TARGET"}
        self.assertEqual(subprocess.check_output(["node", "main.mjs"], cwd=consumer, env=env),
                         b"42 42\nERR_PACKAGE_PATH_NOT_EXPORTED\n")

    @unittest.skipUnless(shutil.which("node") and shutil.which("npm"), "requires Node and npm")
    def test_npm_pack(self):
        self.fixture(app=False, target="wasm")
        self.package()
        env = {**os.environ, "npm_config_cache": str(self.root / "npm-cache"),
               "npm_config_update_notifier": "false"}
        packed = json.loads(subprocess.check_output(
            [shutil.which("npm"), "pack", "--dry-run", "--json", "--ignore-scripts"], cwd=self.out, env=env))
        (entry,) = packed if isinstance(packed, list) else packed.values()
        self.assertEqual((entry["name"], entry["version"]), ("@scope/port-fee", "1.2.3"))
        self.assertEqual(sorted(f["path"] for f in entry["files"]),
                         sorted(["port.wasm", "bridge.mjs", "web.mjs", "abi.json", "bridge.d.mts",
                                 "package.json", "LICENSE", "manifest.json"]))

    def test_npm_rejections(self):
        self.fixture(app=False, target="wasm")
        license_file, blank = self.root / "license.txt", self.root / "blank.txt"
        license_file.write_text("Fixture license\n")
        blank.write_text(" \r\n\t\n")
        linked = self.root / "linked.txt"
        linked.symlink_to(license_file)
        good = dict(target="wasm", npm="@scope/port-fee@1.2.3", license_file=license_file)
        cases = [({"target": "native"}, "--target wasm"),
                 ({"license_file": None}, "--license-file PATH"),
                 ({"npm": None}, "requires --npm"),
                 ({"license_file": self.root / "absent.txt"}, "regular file"),
                 ({"license_file": self.project}, "regular file"),
                 ({"license_file": blank}, "empty"),
                 ({"license_file": linked}, "symlink"),
                 ({"npm": "name"}, "NAME@VERSION")]
        for name in ("Name", "_x", ".x", "a b", "@scope", "@/x", "@scope/", "@a/b/c", "../x", "node_modules",
                     "fs", "x" * 215, ""):
            cases.append(({"npm": name + "@1.2.3"}, "NAME@VERSION"))
        for version in ("", "1", "1.2", "v1.2.3", "01.2.3", "1.2.3-01", "1.2.3-", "1.2.3+", "^1.2.3", "latest",
                        "1.2.3\n", "9007199254740992.0.0"):
            cases.append(({"npm": "name@" + version}, "semantic version"))
        for change, message in cases:
            with self.subTest(change=change):
                with self.assertRaisesRegex(Problem, message):
                    export(self.draft, self.out, **{**good, **change})
                self.assertNothingWritten()
        for spec in ("a@0.0.0", "@a/b@1.2.3-beta.1", "a@1.2.3-0a.x-y+build.01"):
            with self.subTest(spec):
                self.assertEqual(_npm(spec), tuple(spec.rsplit("@", 1)))

    def test_npm_refuses_command(self):
        self.fixture(target="both")
        with self.assertRaisesRegex(Problem, "is a command"):
            self.package()
        self.assertNothingWritten()

    def test_npm_needs_declarations_from_build(self):
        self.declarations = False
        self.fixture(app=False, target="wasm")
        with self.assertRaisesRegex(Problem, "missing build artifact"):
            self.package()
        self.assertNothingWritten()

    def test_npm_tampering(self):
        self.fixture(app=False, target="wasm")
        self.package()
        copy = self.root / "copy"
        for name in ("package.json", "LICENSE", "bridge.d.mts"):
            path = self.out / name
            old = path.read_bytes()
            copy.write_bytes(old)
            for change in ("changed", "deleted", "symlink"):
                with self.subTest(name=name, change=change):
                    if change == "changed":
                        path.write_bytes(old + b" ")
                    else:
                        path.unlink()
                        if change == "symlink":
                            path.symlink_to(copy)
                    with self.assertRaises(Problem):
                        audit_export(self.out)
                    path.unlink(missing_ok=True)
                    path.write_bytes(old)
                    self.assertEqual(audit_export(self.out)["status"], "intact")
        extra = self.out / "extra"
        extra.write_text("extra")
        with self.assertRaises(Problem):
            audit_export(self.out)
        extra.unlink()
        manifest = self.out / "manifest.json"
        data = open_seal(manifest)
        for edited in ({k: v for k, v in data.items() if k != "npm"}, {**data, "npm": "Bad@1.2.3"},
                       {**data, "npm": "name"}, {**data, "npm": ""}, {**data, "npm": None}):
            with self.subTest(npm=edited.get("npm", "absent")):
                seal(manifest, edited)
                with self.assertRaises(Problem):
                    audit_export(self.out)
        seal(manifest, data)
        self.assertEqual(audit_export(self.out)["status"], "intact")

    def test_library_layout_without_npm_unchanged(self):
        names = {"port.wasm", "bridge.mjs", "web.mjs", "abi.json"}
        fields = {"version", "kind", "target", "platform", "artifacts", "compiler", "compiler_sha256",
                  "verification", "verified_samples", "evidence_sha256", "blood_sha256"}
        # A bundle as earlier versions wrote it, built without export().
        old = self.root / "old"
        old.mkdir()
        (old / "port.wasm").write_bytes(WASM)
        for name in ("bridge.mjs", "web.mjs"):
            shutil.copyfile(ROOT / "runtime" / name, old / name)
        save(old / "abi.json", {"exports": {"port_fee": {"args": ["i32"], "result": "i32"}},
                                "wasm": {"file": "port.wasm", "sha256": file_hash(old / "port.wasm")}})
        data = dict(version=1, kind="library", target="wasm", platform="wasm32-unknown-unknown",
                    artifacts={n: file_hash(old / n) for n in names}, compiler="blood 0.0.0",
                    compiler_sha256="9" * 64, verification="sampled", verified_samples=4,
                    evidence_sha256="1" * 64, blood_sha256="2" * 64)
        self.assertEqual(set(data), fields)
        seal(old / "manifest.json", data)
        self.assertEqual(audit_export(old)["status"], "intact")
        self.fixture(app=False, target="wasm")
        report = export(self.draft, self.out, target="wasm")
        self.assertNotIn("npm", report)
        self.assertEqual({p.name for p in self.out.iterdir()}, names | {"manifest.json"})
        self.assertEqual(set(open_seal(self.out / "manifest.json")), fields)

    def test_npm_command_line(self):
        self.fixture(app=False, target="wasm")
        license_file = self.root / "license.txt"
        license_file.write_text("Fixture license\n")
        argv = ["export", str(self.draft), str(self.out), "--target", "wasm", "--npm", "@scope/port-fee@1.2.3",
                "--agent"]
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(argv), 2)
        self.assertIn("--license-file", stdout.getvalue())
        self.assertNothingWritten()
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main([*argv, "--license-file", str(license_file)]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["npm"], "@scope/port-fee@1.2.3")


if __name__ == "__main__":
    unittest.main()
