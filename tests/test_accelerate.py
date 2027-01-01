"""Exercise the public gate, real launch processes, input pinning, and evidence checks."""
from contextlib import chdir
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from blood_anything.accelerate import (_check_timings, _guard, _present, accelerate,
                                       describe_acceleration)
from blood_anything.bench import measure
from blood_anything.command import go
from blood_anything.core import STATE, Problem, key, open_seal, save, seal
from blood_anything.session import Session


class Acceleration(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory(prefix="ba launcher ' "))
        self.root = Path(folder).resolve()
        self.enterContext(chdir(self.root))
        self.script = self.root / "work' load.py"
        self.script.write_text("def work(): return 123\nprint(work())\n")
        self.cmd = ["python3", self.script.name]
        self.launcher = self.root / "run"

    def guard(self, args=(), stdin=None, target=None):
        cmd = [*self.cmd, *args]
        source = _guard(self.root, cmd, {self.script}, {self.root / "package.json"},
                        stdin, target or ["/bin/echo", *args], {})
        self.launcher.write_bytes(source)
        self.launcher.chmod(0o700)

    def run_launcher(self, *args, stdin=b"", code=0):
        run = subprocess.run([self.launcher, *args], input=stdin, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, code, run.stderr)
        return run

    def test_args_are_literal_and_unmeasured_workloads_fail_closed(self):
        args = ["", "two words", "$(touch surprise)", "'quoted'", "a\nb", "β"]
        self.guard(args)
        self.assertEqual(self.run_launcher(*args).stdout, (" ".join(args) + "\n").encode())
        self.assertFalse(Path("surprise").exists())
        self.assertIn(b"unmeasured", self.run_launcher(*args[:-1], code=125).stderr)
        self.assertIn(b"unmeasured", self.run_launcher(*args, stdin=b"x", code=125).stderr)
        self.assertIn(b"unmeasured", self.run_launcher("extra", *args[1:], code=125).stderr)

    def test_nested_script_is_still_the_entry_on_repeated_trials(self):
        from unittest.mock import patch
        nested = self.root / "src"
        nested.mkdir()
        (nested / "score.py").write_text("def work(): return 7\nprint(work())\n")
        cmd = ["python3", "src/score.py"]
        args = SimpleNamespace(cases=None, stdin=None, timeout=60, kernel=4, boundary_us=1.0,
                               plain=True, profile_only=True, pairs=0)
        go(args, cmd)
        with patch("blood_anything.accelerate.verify_draft", side_effect=Problem("entered verifier")) as verify:
            for _ in range(2):
                with self.assertRaisesRegex(Problem, "entered verifier"):
                    accelerate(cmd, plain=True)
            self.assertEqual(verify.call_count, 2)

    def test_python_argv_trial_preserves_exact_values_and_original_response(self):
        from unittest.mock import patch
        from blood_anything.core import un64
        from blood_anything.workloads import read_workloads, trial_session
        from test_python_args import DIRECT

        self.script.write_text(DIRECT)
        cmd = self.cmd + ["-7", "a🚆", "ignored"]
        sizes = self.root / "sizes.jsonl"
        sizes.write_text('{"label":"zero","args":["-0",""]}\n')
        with patch("blood_anything.accelerate.verify_draft", side_effect=Problem("entered verifier")):
            for _ in range(2):
                with self.assertRaisesRegex(Problem, "entered verifier"):
                    accelerate(cmd, workloads=sizes, plain=True)
        base = Session(self.root)
        self.assertEqual((base.protocol, base.original, base.cases), ("argv", self.cmd, [cmd[2:]]))
        self.assertEqual(base.port["python_args"], ["i32", "str"])
        first = open_seal(base.work / "first.json")
        self.assertEqual(un64(first["outcome"]["stdout"]), b"-5\n")
        self.assertEqual(first["input"], cmd[2:])
        self.assertEqual(self.script.read_text(), DIRECT)
        tasks, files = read_workloads(self.root, sizes, cmd, None)
        session = trial_session(base, tasks, files)
        self.assertEqual(session.sizes(), [("profile", cmd[2:]), ("zero", ["-0", ""])])
        self.assertEqual(un64(session.execute(None, session.cases[1])[0]["stdout"]), b"0\n")
        with self.assertRaisesRegex(Problem, "changed"):
            accelerate(self.cmd + ["-7", "a🚆"], plain=True)

    def test_python_argv_refuses_unmeasurable_inputs_before_profiling(self):
        from unittest.mock import patch
        from test_python_args import DIRECT
        self.script.write_text(DIRECT)
        sizes = self.root / "sizes.jsonl"
        sizes.write_text('{"label":"bad","args":["1.5","ok"]}\n')
        stdin = self.root / "input.txt"
        stdin.write_text("ignored input")
        with patch("blood_anything.accelerate.go") as run:
            for words, opts in ((["5"], {}), (["1e2", ""], {}), (["1", ""], dict(workloads=sizes)),
                                (["2", "text"], dict(stdin="input.txt"))):
                with self.subTest(words=words), self.assertRaises(Problem):
                    accelerate(self.cmd + words, **opts)
            run.assert_not_called()
        self.assertFalse((self.root / STATE).exists())

    def test_nested_imported_cli_keeps_the_driver_as_the_replay_entry(self):
        from unittest.mock import patch
        from blood_anything.core import un64
        project = self.root / "shop"
        project.mkdir()
        (project / "bill.py").write_text("import sys\nfrom prices import fee as total\n"
                                        "print(total(int(sys.argv[1])))\n")
        library = project / "prices.py"
        library.write_text("def fee(n): return n + 1\n")
        cmd = ["python3", "shop/bill.py", "19"]
        with patch("blood_anything.accelerate.verify_draft", side_effect=Problem("entered verifier")):
            for _ in range(2):
                with self.assertRaisesRegex(Problem, "entered verifier"):
                    accelerate(cmd, plain=True)
                base = Session(self.root)
                self.assertEqual(base.original, cmd[:2])
                self.assertEqual(base.port["python_module"], "prices")
                self.assertEqual(un64(open_seal(base.work / "first.json")["outcome"]["stdout"]), b"20\n")
            library.write_text("def fee(n): return n + 3\n")
            with self.assertRaisesRegex(Problem, "stale"):
                accelerate(cmd, plain=True)

    def test_input_replaced_while_reading_stdin(self):
        from threading import Timer
        from blood_anything.process import _stop

        measured, newer = Path("input file"), Path("next input")
        data = b"a" * (2 * 1024 * 1024)
        measured.write_bytes(data)
        newer.write_bytes(b"b" * len(data))
        self.guard(stdin=str(measured), target=["/bin/cat"])
        self.assertEqual(self.run_launcher(stdin=data).stdout, data)

        with subprocess.Popen([self.launcher], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as child:
            timer = Timer(30, _stop, args=(child.pid,))
            timer.start()
            try:
                # Exceed the pipe capacity so the reader has started. Hold
                # back the final byte to keep it blocked across an atomic save.
                child.stdin.write(data[:-1])
                child.stdin.flush()
                newer.replace(measured)
                out, err = child.communicate(data[-1:], timeout=30)
            finally:
                timer.cancel()
                if child.poll() is None:
                    _stop(child.pid)
            self.assertEqual(child.returncode, 125, err)
            self.assertFalse(out)

    def test_new_regression_or_tampered_decision_disables_the_launcher(self):
        from blood_anything.core import file_hash
        fixtures = self.root / "regressions"
        fixtures.mkdir()
        decision = self.root / "decision.json"
        decision.write_text("measured")
        self.launcher = self.root / ("run-" + file_hash(decision))
        script = _guard(self.root, self.cmd, {self.script}, set(), None, ["/bin/echo", "ok"], {},
                        directories=[fixtures], decision=decision.name)
        self.launcher.write_bytes(script)
        self.launcher.chmod(0o700)
        self.assertEqual(self.run_launcher().stdout, b"ok\n")
        unexpected = fixtures / "ba-1.json"
        unexpected.write_text("new case")
        self.assertIn(b"stale", self.run_launcher(code=125).stderr)
        unexpected.unlink()
        self.assertEqual(self.run_launcher().stdout, b"ok\n")
        decision.write_text("changed")
        self.assertIn(b"stale", self.run_launcher(code=125).stderr)
        decision.unlink()
        self.assertIn(b"stale", self.run_launcher(code=125).stderr)

    def test_bytes_are_checked_and_replayed_exactly(self):
        data = b"\0\xff\n\r"
        path = Path("input file")
        path.write_bytes(data)
        self.guard(stdin=str(path), target=["/bin/cat"])
        self.assertEqual(self.run_launcher(stdin=data).stdout, data)
        for changed in (data[:-1], data + b"\x00", data + b"x" * 8192, b"x" + data[1:]):
            self.assertIn(b"unmeasured", self.run_launcher(stdin=changed, code=125).stderr)
        path.write_bytes(b"new input")
        self.assertIn(b"stale", self.run_launcher(stdin=b"new input", code=125).stderr)

    def test_stale_sources_or_new_package_scopes_block_before_launch(self):
        self.guard()
        package = Path("package.json")
        package.write_text("{}")
        self.assertIn(b"stale", self.run_launcher(code=125).stderr)
        package.unlink()
        moved = self.script.rename("saved.py")
        self.script.symlink_to(moved)
        self.assertIn(b"stale", self.run_launcher(code=125).stderr)
        self.script.unlink()
        moved.rename(self.script)
        self.script.write_text("def work(): return 789\nprint(work())\n")
        self.assertIn(b"stale", self.run_launcher(code=125).stderr)
        self.assertEqual(subprocess.check_output(self.cmd), b"789\n")

    def test_bad_options_abort_before_running(self):
        for options in ({"pairs": 0}, {"pairs": True}, {"pairs": 201}, {"threshold": .99},
                        {"threshold": float("nan")}, {"threshold": True}):
            with self.subTest(options=options), self.assertRaises(Problem):
                accelerate(self.cmd, **options)
        self.assertFalse(Path(STATE).exists())

    def test_custom_plan_does_not_run_or_get_rewritten(self):
        self.script.write_text("open('unexpected', 'w').close()\n")
        path = Path("blood-anything.json")
        save(path, {"version": 1, "original": self.cmd})
        original = path.read_bytes()
        with self.assertRaisesRegex(Problem, "generated"):
            accelerate(self.cmd)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(Path("unexpected").exists())
        self.assertFalse(Path(STATE).exists())

    def test_original_kept_for_unsupported_workload(self):
        command = ["/bin/echo", "private-workload-argument"]
        result = accelerate(command, plain=True)
        self.assertEqual(result["status"], "kept")
        self.assertIsNone(result["launcher"])
        self.assertIn("Keep", describe_acceleration(result))
        self.assertFalse(list(Path(STATE).glob("run-*")))
        response = subprocess.check_output([ROOT / "bin/blood-anything", "go", "--accelerate",
                                            "--agent", "--plain", "--", *command])
        self.assertEqual(json.loads(response)["status"], "kept")
        self.assertNotIn(command[1].encode(), response)

    def test_incomplete_source_coverage_is_visible_without_exporting_names(self):
        from blood_anything.accelerate import _coverage
        from blood_anything.agent import acceleration_summary
        translation = {"partial": True, "missing": ["sensitive_function"]}
        report = _coverage(translation, {"build": {"compiler": {"version": "blood 1.2.3"}}})
        summary = acceleration_summary(dict(status="kept", **report))
        self.assertTrue(summary["partial"])
        self.assertEqual(summary["missing_count"], 1)
        self.assertNotIn("sensitive_function", json.dumps(summary))

    def test_edited_port_and_stale_recording_stop_before_profile(self):
        args = SimpleNamespace(cases=None, stdin=None, timeout=15, kernel=4, boundary_us=1.0,
                               plain=True, profile_only=False, pairs=0)
        go(args, self.cmd)
        session = Session(self.root)
        session.record()
        path = session.work / "draft/port/port.blood"
        initial = path.read_bytes()
        profile = (session.work / "profile.json").read_bytes()
        path.write_bytes(initial + b"// my edit\n")
        with self.assertRaisesRegex(Problem, "edited"):
            accelerate(self.cmd, plain=True)
        self.assertTrue(path.read_bytes().endswith(b"// my edit\n"))
        path.write_bytes(initial)
        first = session.work / "first.json"
        record = open_seal(first)
        seal(first, {**record, "input": "different"})
        with self.assertRaisesRegex(Problem, "stale"):
            accelerate(self.cmd, plain=True)
        seal(first, record)
        self.script.write_text("open('unexpected', 'w').close()\n")
        with self.assertRaisesRegex(Problem, "stale"):
            accelerate(self.cmd, plain=True)
        self.assertFalse(Path("unexpected").exists())
        self.assertEqual((session.work / "profile.json").read_bytes(), profile)

    def test_large_stdin_trial_remains_auditable(self):
        from unittest.mock import patch
        from blood_anything.accelerate import audit_acceleration
        from blood_anything.core import blood_sources, file_hash

        def targets(root, config, *, shared=None, **kwargs):
            if shared:
                out, abi = shared
            else:
                out = root / "mock-build"
                out.mkdir()
                app = out / "app"
                app.write_text("#!/bin/sh\necho 123\n")
                app.chmod(0o700)
                abi = dict(compiler={"version": "mock"}, sources=blood_sources(root / config["dir"]),
                           artifacts={"app": file_hash(app)})
                save(out / "abi.json", abi)
            return {"native": ([str(out / "app")], {}, None)}, out, abi

        path = Path("large.txt")
        path.write_bytes(b"x" * 65536)
        with patch("blood_anything.session.targets", targets):
            result = accelerate(self.cmd, stdin=path.name, plain=True, pairs=1)
        self.assertEqual(result["status"], "kept")
        self.assertEqual(result["original"]["input_bytes"], path.stat().st_size)
        receipt = Path(result["benchmark"])
        self.assertLess(receipt.stat().st_size, path.stat().st_size)
        self.assertEqual(audit_acceleration(receipt), result)
        record = open_seal(receipt)
        bucket, = record["benchmark"]["results"]["native"]["buckets"]
        self.assertNotIn("input", bucket)
        fingerprint = bucket["input_sha256"]
        bucket["input_sha256"] = "0" * 64
        seal(receipt, record)
        with self.assertRaisesRegex(Problem, "benchmark sizes differ"):
            audit_acceleration(receipt)
        bucket["input_sha256"] = fingerprint
        seal(receipt, record)
        path.write_bytes(b"y" * 65536)
        with self.assertRaises(Problem):
            audit_acceleration(receipt)

    def test_unchanged_output_required_for_every_real_timing(self):
        self.guard(target=["/bin/cat"])
        session = Session(self.root, {"version": 1, "original": ["/bin/cat"], "cases": [""]})
        expected = session.execute(None, "")[0]
        data = {"observations": [{"input": "", "expected": expected}]}
        benchmark = measure(session.sizes(), {"native": ([str(self.launcher)], {}, None)},
                            session.execute, {key(""): expected}, pairs=1)
        bucket = _check_timings(session, data, benchmark, 1.1, None, None)
        self.assertEqual(bucket["decision"], "inconclusive")
        record = dict(command=self.cmd, evidence=key(data), threshold=1.1, samples=1,
                      kind="app", calls=None, stdin=None)
        info = _present(self.root, self.root / "benchmark", session.latest, record, bucket)
        self.assertEqual(info["status"], "kept")
        self.assertIsNone(info["launch"])
        self.assertIn("--pairs 11", describe_acceleration(info))
        with self.assertRaisesRegex(Problem, "missed"):
            _check_timings(session, data, benchmark, 1.1, "required-receipt", 1)
        bucket["raw"][0]["candidate"]["observed"] = "tampered"
        with self.assertRaisesRegex(Problem, "differ"):
            _check_timings(session, data, benchmark, 1.1, None, None)
        self.guard(target=["/bin/echo", "wrong"])
        with self.assertRaisesRegex(Problem, "warmup"):
            measure(session.sizes(), {"native": ([str(self.launcher)], {}, None)},
                    session.execute, {key(""): expected}, pairs=1)


if __name__ == "__main__":
    unittest.main()
