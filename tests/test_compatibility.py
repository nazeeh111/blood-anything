"""Exercise the real parser, source adapter and evidence audit without an SDK."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything import compatibility as gate
from blood_anything.core import Problem, blood_sources, file_hash, save
from blood_anything.process import observe
from blood_anything.translate import translate


class Compatibility(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.exe = root / "blood"
        self.exe.write_bytes(b"#!/bin/sh\nexit 9\n")
        self.exe.chmod(0o700)
        self.bad = None
        self.banner = "blood 0.0.26 (#example, store vintage #abc)"
        self.work = []
        self.originals = {}

    def cli(self, cmd, cwd, *, env, timeout):
        self.assertEqual(env["BLOOD_TOOLCHAIN"], "local")
        self.assertEqual(env["BLOOD_DB"], str(cwd / "store"))
        self.assertEqual(env["HOME"], str(cwd))
        for name in ("BLOOD_STD_STORE", "BLOOD_CACHE_DIR", "BA_BUILD", "GITHUB_TOKEN", "PYTHONPATH"):
            self.assertNotIn(name, env)
        if cmd[1:] == ["--version"]:
            self.work.append(cwd)
            self.assertEqual(cmd[0], str(self.exe.resolve()))
            return self.banner
        self.assertIn("--verify", cmd)
        self.assertEqual(cmd[cmd.index("--compiler") + 1], str(self.exe.resolve()))
        target = cmd[cmd.index("--target") + 1]
        with patch("blood_anything.build.build", side_effect=self.build), \
             patch("blood_anything.session.observe", side_effect=self.execute):
            data = translate(cwd / "probe.py", cwd / "draft", target=target,
                             inputs=cwd / "cases.jsonl", verify=True)
        if self.bad == "count":
            data["verified_samples"] = 0
        if self.bad == "drift":
            self.exe.write_bytes(b"new compiler")
        if self.bad == "missing":
            (cwd / "draft" / data["directory"] / "native").unlink()
        return json.dumps(data)

    def build(self, root, config, **kwargs):
        folder = root / "build"
        folder.mkdir()
        abi = dict(compiler=dict(version=self.banner, sha256=file_hash(self.exe)),
                   sources=blood_sources(root / "port"), artifacts={})
        if self.bad == "compiler":
            abi["compiler"]["sha256"] = "e" * 64
        for target in config["adapters"]:
            binary = folder / target
            binary.write_bytes(target.encode())
            pin = abi["artifacts"][target] = file_hash(binary)
            abi[target] = dict(file=target, sha256=pin if self.bad != "partner" else "0" * 64)
        save(folder / "abi.json", abi)
        return folder, abi

    def execute(self, cmd, root, value, protocol, *, witness, **kwargs):
        if not witness and self.bad is None:
            # Exercise both real Python exports once. The fault matrix below
            # substitutes observations as well as the compiler.
            name = value["function"]
            if name not in self.originals:
                self.originals[name] = observe(cmd, root, value, protocol, witness=None, **kwargs)
            return self.originals[name]
        values = dict(price=[-5, -1, -1, 1, 2, 26], position=[2, 2, 1, 2, -1, 0])[value["function"]]
        if self.bad == "answer":
            values[2] = True
        metrics = {"bridge": dict(calls=len(values), traps=int(self.bad == "trap"), id=witness)}
        return dict(exit=0, files={}, stderr="", stdout=values), metrics

    def check(self, **options):
        with patch.object(gate, "checked", side_effect=self.cli):
            return gate.check_release(self.exe, "0.0.26", **options)

    def test_private_environment_and_full_output(self):
        with patch.dict(os.environ, BLOOD_DB="other-project", BLOOD_TOOLCHAIN="auto",
                        BLOOD_STD_STORE="old-stdlib", BA_BUILD="other", GITHUB_TOKEN="private"):
            before = dict(os.environ)
            native = self.check()
            both = self.check(wasm=True)
            self.assertEqual(os.environ, before)
        self.assertEqual(set(self.originals), {"price", "position"})
        self.assertEqual(native["checks"], 12)
        self.assertEqual(native["targets"], ["native"])
        self.assertEqual(both["targets"], ["native", "wasm"])
        self.assertEqual(set(both["artifacts"]), set(both["targets"]))
        self.assertEqual(both["output_sha256"], native["output_sha256"])
        self.assertEqual(both["sha256"], file_hash(self.exe))
        self.assertNotIn("/", json.dumps(both))
        self.assertEqual(len(set(self.work)), 2)
        self.assertTrue(all(not p.exists() for p in self.work))

    def test_version_is_exact_and_checked_before_work(self):
        for invalid in ("blood 0.0.260", "blood 0.0.26-rc1", "blood 0.0.25", "blood 0.0.26\nother"):
            with self.subTest(banner=invalid), self.assertRaisesRegex(Problem, "expected Blood"):
                self.banner = invalid
                self.check()
        self.assertTrue(all(not p.exists() for p in self.work))

    def test_reject_false_agreement_bad_coverage_traps_and_stale_artifacts(self):
        for self.bad in ("count", "answer", "partner", "compiler", "trap", "missing", "drift"):
            with self.subTest(problem=self.bad), self.assertRaises((Problem, OSError)):
                self.check(wasm=True)
        self.assertTrue(all(not p.exists() for p in self.work))

    def test_cli_fails_before_invoking_an_unrecognized_compiler(self):
        with self.assertRaisesRegex(Problem, "exited 9"):
            gate.check_release(self.exe, "0.0.26")
