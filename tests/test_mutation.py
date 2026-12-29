"""Real recordings, seals, plan audits and replay with an in-process compiler and bridge."""
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, blood_sources, file_hash, key, load, save
from blood_anything.mutation import _replay, mutate
from blood_anything.session import Session

BODY = "fn port_fee(x: i32) -> i32 { return x + 1 - 2 }\r\n"


class Replay(unittest.TestCase):
    def replay(self, program, requests):
        root = Path(self.enterContext(TemporaryDirectory(prefix="ba-replay-")))
        session = Session(root, {"version": 1, "original": ["/bin/cat"], "allowed": [0, 2],
                                 "port": {"kind": "app", "entry": "main", "dir": "port"}})
        runner = [sys.executable, "-c", program], {}, None
        observations = [{"source": "recorded", "input": value,
                         "expected": session.execute(None, value)[0]} for value in requests]
        witnesses, issues = [], []
        _replay(session, runner, observations, "example", "native", witnesses, issues)
        return witnesses, issues

    def test_allowed_error_exit_is_not_a_detection(self):
        found, issues = self.replay("print('private'); raise SystemExit(2)", ["request"])
        self.assertEqual(found, [])
        self.assertEqual(issues[0]["reason"], "nonzero_exit")
        self.assertNotIn("private", json.dumps(issues))

    def test_same_bytes_across_separate_observations_must_agree(self):
        script = """from pathlib import Path
counter = Path('counter')
n = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(n+1))
print(n // 2)
"""
        # The first pair agrees with the original, the next pair agrees with itself.
        found, issues = self.replay(script, ["0\n", {"base64": "MAo="}])
        self.assertEqual(found, [])
        self.assertEqual(issues[0]["reason"], "unstable")


class Mutation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba-test-"))).resolve()
        self.out = self.root / "translation"
        self.port = self.out / "port"
        self.port.mkdir(parents=True)
        (self.port / "package.blood").write_text('Package { name: "test" }')
        self.exe = self.root / "compiler"
        self.exe.write_bytes(b"fake")
        self.tool = {"version": "blood 0.0.1", "sha256": file_hash(self.exe)}
        self.compiler = self.enterContext(patch("blood_anything.mutation.compiler_info",
                                                 return_value=(self.exe, self.tool)))
        for module in ("session", "mutation"):
            self.enterContext(patch(f"blood_anything.{module}.targets", side_effect=self.targets))
        self.enterContext(patch("blood_anything.session.observe", side_effect=self.observe))
        self.built, self.calls = [], []
        self.failure = None
        self.variant = False

    def verify(self, names=("fee",), body=BODY, app=False):
        self.body = body.encode()
        (self.port / "body.blood").write_bytes(self.body)
        records = []
        for name in names:
            source = self.root / (name + ".py")
            source.write_text("def " + name + "(x): return x - 1\n")
            plan = name + ".json"
            records.append({"path": source.name, "language": "python", "sha256": file_hash(source), "plan": plan,
                                "functions": [{"status": "emitted", "exported": not app, "name": name,
                                                "symbol": "port_" + name}]})
            if app:
                port = {"kind": "app", "dir": "port", "entry": "main", "targets": ["native", "wasm"]}
                cases = ["private app input"]
            else:
                port = {"kind": "library", "dir": "port", "entry": "test", "calls": "inputs",
                            "adapters": {t: ["/bin/cat", name] for t in ("native", "wasm")}}
                cases = [{"function": name, "inputs": [[1], ["private request"]]}]
            save(self.out / plan, {"version": 1, "original": ["/bin/cat"], "port": port,
                                       "protocol": "stdio" if app else "json", "cases": cases})
            records[-1]["plan_sha256"] = file_hash(self.out / plan)
            Session.from_path(self.out / plan).verify()
        report = {"version": 1, "status": "sampled", "files": records, "source_root": "..", "blocked": 0,
                      "emitted": len(names), "exports": 0 if app else len(names), "kind": port["kind"],
                      "sources": blood_sources(self.port)}
        save(self.out / "translation.json", report)
        self.calls.clear()

    def targets(self, root, port, *, compiler, db=None, shared=None):
        body = (root / "port/body.blood").read_bytes()
        self.variant = body != self.body
        if shared is None:
            if root != self.out:
                self.assertEqual((root.parent, db, compiler), (self.out, root / "db", str(self.exe)))
                self.built.append(body)
                if self.variant and self.failure == "build":
                    raise Problem("private build diagnostic")
            folder = root / ("artifact-" + str(len(list(root.glob("artifact-*")))))
            folder.mkdir()
            (folder / "binary").write_bytes(body)
            abi = {"compiler": self.tool, "sources": blood_sources(root / "port"),
                       "artifacts": {"binary": file_hash(folder / "binary")}}
            for target in ("native", "wasm"):
                abi[target] = {"sha256": key([target, abi["sources"]])}
            save(folder / "abi.json", abi)
        else:
            folder, abi = shared
        self.artifact = folder / "binary"
        runners = {t: (port.get("adapters", {}).get(t, ["main"]), {"BA_TARGET": t},
                       abi[t]["sha256"] if port["kind"] == "library" else None)
                   for t in ("native", "wasm")}
        if self.variant and self.failure == "missing":
            del runners["wasm"]
        return runners, folder, abi

    def observe(self, cmd, root, value, protocol, *, extra, witness, **kwargs):
        self.assertEqual(root, self.out)
        self.calls.append((tuple(cmd), extra.get("BA_TARGET")))
        changed = self.variant and b"x - 1" in self.artifact.read_bytes()
        if self.variant and extra["BA_TARGET"] == "wasm":
            if self.failure == "artifact":
                self.artifact.write_bytes(b"tampered")
            elif self.failure == "compiler":
                self.exe.write_bytes(b"changed")
            elif self.failure == "evidence":
                (self.port / "body.blood").write_bytes(b"changed")
            elif self.failure == "unstable":
                changed = len(self.calls) % 2
            elif isinstance(self.failure, Problem):
                raise self.failure
        if self.failure == "control":
            changed = True
        output = [0, changed] if protocol == "json" else str(changed)
        return {"exit": 0, "stdout": output}, {"bridge": {"id": witness, "calls": 2, "traps": 0}}

    def snapshot(self):
        return {file: (file.stat().st_mtime_ns, file.read_bytes()) if file.is_file() else None
                for file in self.root.rglob("*")}

    def test_independent_variants_cover_all_callers_and_targets(self):
        self.verify(("fee", "tax"), BODY + "fn port_tax(x: i32) -> i32 { return x }")
        before = self.snapshot()
        report = mutate(self.out)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.built, [self.body, self.body.replace(b"+", b"-"),
                                      self.body.replace(b" - ", b" + ")])
        self.assertEqual(len(self.calls), 3 * 2 * 2 * 2)
        self.assertEqual((report["status"], report["tested"], report["detected"], report["survived"]),
                         ("survived", 2, 1, 1))
        self.assertNotIn("private", json.dumps(report))
        rows = report["mutants"][0]["witnesses"]
        self.assertEqual({(w["plan"], w["target"]) for w in rows},
                         {(p + ".json", t) for p in ("fee", "tax") for t in ("native", "wasm")})
        self.assertTrue(all(w["path"] == "/stdout/1" and w["sample"] == 2 for w in rows))

    def test_failed_build_or_incomplete_replay_never_scores(self):
        self.verify()
        for failure, reason in (("build", "build_failed"), ("missing", "missing_target"),
                                ("unstable", "unstable"), (Problem("timeout after 1s"), "timeout"),
                                (Problem("bridge trapped or ran the wrong artifact"), "trap_or_invalid_call"),
                                (Problem("node exited 1: wasm://wasm/123:1\nRuntimeError: unreachable"),
                                 "trap_or_invalid_call"),
                                (Problem("no Blood calls observed"), "invalid_bridge"),
                                (Problem("exited 1: private diagnostic"), "execution_failed")):
            with self.subTest(reason=reason):
                self.failure = failure
                report = mutate(self.out, limit=1)
                self.assertEqual((report["status"], report["detected"], report["inconclusive"]),
                                 ("inconclusive", 0, 1))
                self.assertEqual(report["mutants"][0]["issues"][0]["reason"], reason)
                self.assertNotIn("private", json.dumps(report))

    def test_verified_edits_are_used_and_app_witnesses_locate_the_request(self):
        self.verify(app=True)
        path = self.out / "translation.json"
        report = load(path)
        report["sources"]["body.blood"] = "before the verified edit"
        save(path, report)
        result = mutate(self.out, limit=1)
        self.assertEqual(self.built[0], self.body)
        self.assertEqual((result["status"], result["tested"], result["available"]), ("detected", 1, 2))
        rows = result["mutants"][0]["witnesses"]
        self.assertEqual([(w["path"], w["sample"]) for w in rows], [("/stdout", 1)] * 2)
        self.assertNotIn("private", json.dumps(result))
        save(path, {**report, "partial": True})
        with self.assertRaisesRegex(Problem, "partial"):
            mutate(self.out)

    def test_no_sites_in_emitted_body(self):
        self.verify(body="fn port_fee() { return 3 } fn main() { return 3 + 2 }", app=True)
        report = mutate(self.out)
        self.assertEqual((report["tested"], report["status"]), (0, "inconclusive"))

    def test_bad_limit_and_stale_source_stop_before_running(self):
        self.verify()
        for limit in (False, 0, 101, 1.2):
            with self.assertRaisesRegex(Problem, "limit"):
                mutate(self.out, limit=limit)
        (self.root / "fee.py").write_text("pass")
        with self.assertRaisesRegex(Problem, "verified"):
            mutate(self.out)
        self.compiler.assert_not_called()

    def test_wrong_compiler_or_control_stops_before_mutants(self):
        self.verify()
        with patch("blood_anything.mutation.compiler_info", return_value=(self.exe, {})), \
                self.assertRaisesRegex(Problem, "compiler"):
            mutate(self.out)
        self.failure = "control"
        with self.assertRaisesRegex(Problem, "control"):
            mutate(self.out)
        self.assertEqual(self.built, [self.body])

    def test_artifact_compiler_or_evidence_drift_invalidates_results(self):
        self.verify(app=True)
        for failure in ("artifact", "compiler", "evidence"):
            self.exe.write_bytes(b"fake")
            self.failure = failure
            with self.subTest(failure=failure), self.assertRaises(Problem):
                mutate(self.out, limit=1)
            self.assertFalse(list(self.out.glob(".mutation-*")))
