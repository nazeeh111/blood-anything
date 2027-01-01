"""Use generated callers and Node 24 hooks with a stand-in for the native addon."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem, digest, file_hash, load, save, wire
from blood_anything.hot_patch import library_port
from blood_anything.session import Session
from blood_anything.translate import _manifest, lower

RUNTIME = ROOT / "src/blood_anything/runtime"
MOCK = """
import {bind} from './web.mjs';
import {readFileSync, writeFileSync} from 'node:fs';
const abi = JSON.parse(readFileSync(new URL('./abi.json', import.meta.url)));
const receipt = {calls: 0, traps: 0};
if (process.env.BA_WITNESS) process.on('exit', () =>
    writeFileSync(process.env.BA_WITNESS, JSON.stringify(receipt), {flag: 'wx'}));
export default bind(abi, null, receipt, {EXPORT: BODY});
"""


def stream(calls):
    sha = hashlib.sha256()
    for row in calls:
        sha.update(wire(row) + b"\n")
    return sha.hexdigest()


@unittest.skipUnless(shutil.which("node"), "requires Node 24")
class NodeRuntime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if int(subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"])) < 24:
            raise unittest.SkipTest("requires Node 24")

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba hot #"))).resolve()
        self.out, self.app = self.root / "draft", self.root / "app.mjs"
        self.build, self.spec = self.out / "build", self.out / "caller/spec.json"
        self.inputs = [self.app, self.spec, self.spec.with_name("call.mjs")]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BA_")}
        self.report = self.root / "report.json"
        self.receipt = self.root / "receipt.json"

    def plan(self, source="export function fee(n) {return n + 1;}", *, ts=False):
        self.source = self.root / ("math.mts" if ts else "math.mjs")
        self.source.write_text(source)
        self.app.write_text("import {fee} from './" + self.source.name + "';\nconsole.log(fee(3));\n")
        paths = [p.name for p in self.root.iterdir() if p != self.app]
        base, units, summary = lower(self.root, self.out, functions=["fee"], paths=paths,
                                     entry_file=self.source.name)
        self.assertEqual(summary["exports"], 1, summary)
        record, _, exports = next(unit for unit in units if unit[2])
        _manifest(base, self.out, record, exports, label="caller", target="native", custom=None,
                  count=3, seed=42, low=0, high=3, node=True, records=summary["files"])

    def native(self, body):
        self.build.mkdir()
        fn = load(self.spec)["functions"]["fee"]
        bridge, web = self.build / "bridge.mjs", self.build / "web.mjs"
        shutil.copyfile(RUNTIME / "web.mjs", web)
        bridge.write_text(MOCK.replace("EXPORT", fn["symbol"]).replace("BODY", body))
        params = ["bytes" if t == "utf16" else t for t in fn["params"]]
        save(self.build / "abi.json", dict(exports={fn["symbol"]: dict(args=params, result=fn["result"])},
                                           artifacts={p.name: file_hash(p) for p in (web, bridge)}))

    def invoke(self, mode="trace", *args, fail=False, pin=None, **env):
        inputs = [*self.inputs]
        if mode != "trace":
            inputs.append(self.build / "abi.json")
            env.update(BA_TARGET="native", BA_MODE="blood", BA_BUILD=str(self.build), BA_WITNESS=str(self.receipt))
        if mode != "native":
            env["BA_" + mode.upper() + "_PATH"] = str(self.report)
        pin = pin or digest("".join(map(file_hash, inputs)).encode())
        proc = subprocess.run(["node", RUNTIME / "hot_patch.mjs", self.spec, pin, self.app.name, *args],
                              cwd=self.root, capture_output=True, timeout=30, env={**self.env, **env})
        if fail:
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
        else:
            self.assertEqual((proc.returncode, proc.stderr), (0, b""))
        return proc

    def test_private_recursive_binding_preserves_argv_and_exports(self):
        self.plan("function fee(n) {return n > 1 ? n * fee(n - 1) : 1;}\n"
                  "export function total(n) {return fee(n);}\n")
        self.app.write_text("import * as lib from './math.mjs';\n"
                            "console.log(Object.keys(lib), process.argv, lib.total(5), lib.total(3));\n")
        args = ["two words", "", "🌊", "-v"]
        normal = subprocess.check_output(["node", self.app.name, *args], cwd=self.root)
        original = self.source.read_bytes()
        self.assertEqual(self.invoke("trace", *args).stdout, normal)
        report = load(self.report)
        self.assertEqual(report["calls"], 2)
        self.assertEqual(report["rows"], [dict(args=[5], value=120), dict(args=[3], value=6)])
        self.assertEqual(report["stream_sha256"], stream([[[5], 120], [[3], 6]]))
        self.assertFalse(self.report.stat().st_mode & 0o077)
        self.native("n => n * 100")
        patched = self.invoke("native", *args, BA_EXPECT_CALLS="2").stdout
        self.assertEqual(patched, normal.replace(b"120 6\n", b"500 300\n"))
        self.assertEqual(load(self.receipt), {"calls": 2, "traps": 0})
        self.assertEqual(self.source.read_bytes(), original)

    def test_driver_only_dependency_must_match_the_bytes_node_actually_loads(self):
        self.plan()
        formatter = self.root / "format.mjs"
        formatter.write_text("export function format(n) { return {value:n}; }")
        self.app.write_text("import {fee} from './math.mjs';\nimport {format} from './format.mjs';\n"
                            "console.log(JSON.stringify(format(fee(3))));\n")
        # Change an import after preflight, as the stand-in addon initializes.
        self.native("""(() => {
          writeFileSync("format.mjs", "export function format(n) {return {value:0};}");
          return n => n + 1;
        })()""")
        abi = load(self.build / "abi.json")
        abi["artifacts"]["addon.node"] = "0" * 64
        evidence = dict(targets=["native"], directory="build", build=abi,
                        observations=[dict(input=dict(function="fee"), expected=dict(exit=0))])
        cmd = ["node", "app.mjs"]
        with patch.object(Session, "audit", return_value=evidence):
            with self.assertRaisesRegex(Problem, "missing or changed"):
                library_port(self.root, cmd, self.out, read_only=True)
            self.assertFalse(list(self.spec.parent.glob("workload-*.json")))
            port = library_port(self.root, cmd, self.out)
            self.assertEqual(library_port(self.root, cmd, self.out, read_only=True), port)
        runner = port["adapters"]["native"]
        self.assertNotEqual(self.root / runner[2], self.spec)
        self.assertIn("format.mjs", port["sources"])
        env = dict(self.env, BA_BUILD=str(self.build), BA_TARGET="native", BA_MODE="blood")
        proc = subprocess.run(runner, cwd=self.root, env=env, capture_output=True, timeout=30)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"loaded Node module changed", proc.stderr)
        self.assertFalse(proc.stdout)

    def test_shadow_finds_one_masked_error_outside_the_sample(self):
        self.plan()
        self.app.write_text("import {fee} from './math.mjs';\n"
                            "let ok = fee(900) > 0; for(let i=0; i<10000; i++) ok &&= fee(i) > 0;\n"
                            "console.log(ok, fee(-4), fee(9));\n")
        answer = self.invoke().stdout
        report = load(self.report)
        self.report.unlink()
        inputs = {r["args"][0] for r in report["rows"]}
        self.assertTrue({900, 9999, -4, 9} <= inputs)
        self.assertTrue(report["truncated"])
        self.assertEqual((report["calls"], len(inputs), report["distinct_lower_bound"]), (10003, 32, 33))
        order = [900, *range(10000), -4, 9]
        self.assertEqual(report["stream_sha256"], stream(([[n], n + 1] for n in order)))
        missed = next(n for n in range(7000, 7100) if n not in inputs)
        self.native(f"n => n === {missed} ? 99 : n + 1")
        self.assertEqual(self.invoke("shadow").stdout, answer)
        self.assertEqual(load(self.report), dict(version=1, calls=len(order), stream_sha256=report["stream_sha256"],
                                                 mismatch=dict(args=[missed], value=missed + 1)))
        self.assertEqual(load(self.receipt)["calls"], len(order))

    def test_typescript_uses_utf16_code_units(self):
        self.plan("export function fee(text: string, ok: boolean): number {return ok ? text.length : 0;}", ts=True)
        self.app.write_text("import {fee} from './math.mts';\nconsole.log(fee('🐋é',true),fee('',false));\n")
        self.native("(bytes, ok) => ok ? bytes.length / 2 : 0")
        self.assertEqual(self.invoke("shadow").stdout, b"3 0\n")
        self.assertEqual(load(self.report), dict(version=1, calls=2, mismatch=None,
                         stream_sha256=stream([[["🐋é", True], 3], [["", False], 0]])))
        self.report.unlink()
        self.app.write_text("import {fee} from './math.mts';\nfee('\\ud800',true);\n")
        self.invoke(fail=True)
        self.assertFalse(self.report.exists())

    def test_no_hidden_fallback_on_bad_inputs_missing_calls_or_caught_trap(self):
        self.plan()
        self.native("n => { if (n === 9) throw Error('trap'); return n + 1; }")
        self.invoke("native", fail=True, BA_EXPECT_CALLS="2")
        self.receipt.unlink()
        for body in ("", "process.exit(0)", "new fee(1)", "fee(1);try {fee(9)} catch {}"):
            with self.subTest(body=body):
                self.app.write_text("import {fee} from './math.mjs';\n" + body)
                self.invoke("native", fail=True)
                self.receipt.unlink()
        for value in ("", "1, 2", "-0", "3.1", "true", "'private-value'", "2**31"):
            with self.subTest(value=value):
                self.app.write_text("import {fee} from './math.mjs';\nfee(" + value + ");\n")
                proc = self.invoke(fail=True)
                self.assertNotIn(b"private-value", proc.stderr)
                self.assertFalse(self.report.exists())

    def test_refuses_mixed_modes_and_prior_recording_before_running_app(self):
        self.plan()
        self.native("n => n + 1")
        for mode, kwargs in [("trace", dict(BA_TARGET="native")),
                             ("shadow", dict(BA_EXPECT_CALLS="1")),
                             ("native", dict(BA_TRACE_PATH=str(self.report)))]:
            self.assertEqual(self.invoke(mode, fail=True, **kwargs).stdout, b"")
        self.assertFalse(self.report.exists())
        self.report.write_bytes(b"keep")
        self.assertEqual(self.invoke(fail=True).stdout, b"")
        self.assertEqual(self.report.read_bytes(), b"keep")
        (self.root / "linked").symlink_to(self.root, target_is_directory=True)
        self.report = self.root / "linked/fresh.json"
        self.assertEqual(self.invoke(fail=True).stdout, b"")
        self.assertFalse(self.report.exists())

    def test_never_publish_an_unstable_or_stale_trace(self):
        self.plan()
        # Isolate the observer from the separate static effect screen.
        self.app.write_text("import {fee} from './math.mjs'; import {appendFileSync} from 'node:fs';\n"
                            "fee(1); appendFileSync('math.mjs', '//changed');\n")
        self.invoke(fail=True)
        self.assertFalse(self.report.exists())
        self.source.write_text("export function fee(n) { return globalThis.tick++; }")
        spec = load(self.spec)
        save(self.spec, {**spec, "source_sha256": file_hash(self.source)})
        self.app.write_text("import {fee} from './math.mjs'; globalThis.tick=1; fee(1); fee(1);\n")
        self.assertIn(b"unstable", self.invoke(fail=True).stderr)
        self.assertFalse(self.report.exists())

    def test_rejects_stale_inputs_and_bridges_before_replay(self):
        dep = self.root / "tax.mjs"
        dep.write_text("export function tax(n){ return n+1; }\n")
        self.plan("import {tax} from './tax.mjs';\nexport function fee(n){return tax(n);}\n")
        self.native("n => n + 1")
        self.assertEqual(self.invoke().stdout, b"4\n")
        self.report.unlink()
        self.assertEqual(self.invoke(fail=True, pin="0" * 64).stdout, b"")
        for file in (self.source, dep, self.build / "bridge.mjs", self.build / "web.mjs"):
            with self.subTest(file=file):
                data = file.read_bytes()
                file.write_bytes(data + b"// drift\n")
                self.assertEqual(self.invoke("native", fail=True).stdout, b"")
                file.write_bytes(data)
        (self.root / "package.json").write_text("{}")
        self.assertEqual(self.invoke(fail=True).stdout, b"")
        self.assertFalse(self.report.exists())


if __name__ == "__main__":
    unittest.main()
