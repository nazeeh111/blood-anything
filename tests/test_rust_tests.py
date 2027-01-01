"""Rust's test configuration supplies examples. Verification checks the ordinary build."""
from pathlib import Path
from shutil import which
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, file_hash, load
from blood_anything.rust_tests import _suite, _trace, capture
from blood_anything.status import inspect_status
from blood_anything.sync import sync
from blood_anything.sync_cases import replay_cases
from blood_anything.translate import lower, translate, verify_draft

SOURCE = """pub fn fee(n:i32) -> i32 { n + 4 }
#[cfg(test)]
mod tests {
    use super::fee;
    #[test] fn example() { assert_eq!(fee(92), 96); }
}
"""

EXPORTS = {"fee": {"params": ["i32"], "origin": "fee", "result": "i32"}}


class RustTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.src, self.out = self.root / "fee.rs", self.root / "draft"
        self.src.write_text(SOURCE)
        self.record = {"path": self.src.name, "sha256": file_hash(self.src)}

    def test_static_operations_and_invalid_selections_never_run_tests(self):
        with patch("blood_anything.rust_tests.capture") as observe:
            for options in ({}, dict(preview=True), dict(check=True), dict(verify=True, app=True),
                            dict(verify=True, functions=["missing"]), dict(verify=True, preview=True)):
                with self.subTest(options=options), self.assertRaises(Problem):
                    translate(self.src, self.out, rust_tests=True, **options)
                self.assertFalse(self.out.exists())
            self.out.mkdir()
            with self.assertRaises(Problem):
                translate(self.src, self.out, rust_tests=True, verify=True)
            observe.assert_not_called()

    def test_native_audit_requires_measured_returns_and_all_outer_calls(self):
        from types import SimpleNamespace
        from blood_anything.core import key
        from blood_anything.rust_tests import _check_returns, _known, audit_native, suite_receipt
        trace = b"BAfee [4]\nBAfee [3]\nBA-fee\nBA-fee\nBAfee [8]\nBA-fee\n"
        outer = []
        _trace(trace, b"BA", EXPORTS, boundary=outer)
        self.assertEqual(outer, [("fee", key([4])), ("fee", key([8]))])
        boundary = dict(calls=2, sha256=key(outer))
        policy = dict(boundary=boundary, passed=1, ignored=0, calls=3, tests_sha256="a" * 64)
        session = SimpleNamespace(plan=dict(rust_suite=policy), protocol="json", port=dict(calls="inputs"),
                                  original=["python3", "caller/call.py", "original", "../fee.rs"],
                                  sources=["caller/spec.json"])
        data = dict(targets=["native"], build=dict(artifacts={"bridge.rs": "b" * 64}, native=dict(sha256="c" * 64)),
                    observations=[dict(input=dict(function="fee", inputs=[[4], [3], [8]]),
                                       expected={"stdout": [5, 4, 9]})])
        lookup = _known(data["observations"])
        first, second = b"BAfee [4] 5\n", b"BAfee [8] 9\n"
        order, digest = _check_returns(first + second, b"BA", EXPORTS, lookup, boundary)
        self.assertEqual(order, [0, 2])
        for bad in (second + first, first, first + first, first + second.replace(b"9", b"4")):
            with self.subTest(trace=bad), self.assertRaises(Problem):
                _check_returns(bad, b"BA", EXPORTS, lookup, boundary)
        template = suite_receipt(session, data)
        live = dict(template, order=order, runs=[digest, digest])
        audit_native(session, dict(data, rust_suite=live))
        for bad in (None, template, dict(live, runs=[digest]), dict(live, runs=[digest, "d" * 64]),
                    dict(live, order=[2, 0]), dict(live, order=[False, 2])):
            with self.subTest(receipt=bad), self.assertRaises(Problem):
                audit_native(session, dict(data, rust_suite=bad))

    def test_incomplete_requests_stop_before_the_first_test(self):
        self.src.write_text(SOURCE + "pub fn tax(n: i32) -> i32 { n / 2 }\n"
                            + "pub fn blocked() -> String { String::new() }\n")
        path = self.root / "manual.jsonl"
        path.write_text('{"function":"fee","inputs":[[4]]}\n')
        with patch("blood_anything.rust_tests.capture") as observe:
            for options in (dict(functions=["fee", "blocked"]), dict(functions=["fee", "tax"], inputs=path)):
                with self.subTest(options=options), self.assertRaises(Problem):
                    translate(self.src, self.out, verify=True, rust_tests=True, **options)
            observe.assert_not_called()
            self.assertFalse(self.out.exists())

    def test_irregular_trace_missing_export_or_lossy_argument_is_not_a_pass(self):
        trace = b"BAfee [92]\n"
        self.assertEqual(_trace(trace * 2, b"BA", EXPORTS), [{"function": "fee", "inputs": [[92]]}])
        for bad in (b"", trace[:-1], b"BAfee [true]\n", b"BAfee [2147483648]\n", b"wrong [92]\n",
                    b"BAother [1]\n", b"BAfee []\n", trace * 10001):
            with self.subTest(size=len(bad)), self.assertRaises(Problem):
                _trace(bad, b"BA", EXPORTS)
        with self.assertRaisesRegex(Problem, "never called extra"):
            _trace(trace, b"BA", dict(EXPORTS, extra=EXPORTS["fee"]))

    def test_failing_empty_and_ignored_only_suites_block_capture(self):
        ignored = b"test fee ... ignored\ntest result: ok. 0 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out;\n"
        for out, code in [(b"", 0), (ignored, 0), (ignored, 101)]:
            with patch("blood_anything.rust_tests.spawn", return_value=(out, b"", code)), self.assertRaises(Problem):
                _suite(self.src, {})

    def test_drift_leaves_no_ordinary_draft_or_fallback(self):
        def compile_test(cmd, folder, **kwargs):
            (folder / "suite").write_bytes(b"stand-in")

        observed = [("suite", b""), ("suite", b"BAfee [92]\n"), ("suite", b"BAfee [93]\n")]
        with (patch("blood_anything.rust_tests.checked", side_effect=compile_test),
              patch("blood_anything.rust_tests._rust_compiler", return_value=["rustc"]),
              patch("blood_anything.rust_tests._suite", side_effect=observed),
              self.assertRaisesRegex(Problem, "call order changed")):
            translate(self.src, self.out, functions=["fee"], verify=True, rust_tests=True)
        self.assertFalse(self.out.exists())

    def test_captured_row_outside_the_generated_domain_is_isolated(self):
        from blood_anything.session import Session

        case = dict(function="fee", inputs=[[82], [92], [110]])
        domain = dict(type="calls", min=0, max=0, functions={"fee": ["i32"]})
        session = Session(self.root, dict(version=1, protocol="json", original=["original"],
                          cases=[case], domain=domain, port=dict(kind="library", dir="port", entry="fee",
                          calls="inputs", adapters={"native": ["adapter"]})))

        def run(runner, value):
            answers = [n + 4 + int(bool(runner) and n == 92) for n, in value["inputs"]]
            return dict(exit=0, stdout=answers, stderr=""), {}

        with patch.object(session, "execute", side_effect=run):
            diff = session._failure("native", "port", case, run(None, case)[0], run("port", case)[0], 40, domain)
        self.assertEqual(diff["reduced"]["input"], dict(function="fee", inputs=[[92]]))

    def test_source_replaced_after_capture_is_not_published(self):
        def replace(*_, **kwargs):
            self.src.write_text(SOURCE.replace("+ 4", "+ 5"))
            return [dict(function="fee", inputs=[[92]])], dict(source_sha256=self.record["sha256"])

        with patch("blood_anything.rust_tests.capture", side_effect=replace), self.assertRaisesRegex(Problem, "changed"):
            translate(self.src, self.out, functions=["fee"], verify=True, rust_tests=True)
        self.assertFalse(self.out.exists())

    def test_replay_survives_build_failure_and_sync_but_not_a_changed_pin(self):
        batches = [dict(function="fee", inputs=[[92], [0]])]
        info = dict(passed=1, ignored=0, calls=2, source_sha256=self.record["sha256"])
        with (patch("blood_anything.rust_tests.capture", return_value=(batches, info)),
              patch("blood_anything.translate._prepare_plans", side_effect=Problem("no compiler")),
              self.assertRaisesRegex(Problem, "no compiler")):
            translate(self.src, self.out, functions=["fee"], verify=True, rust_tests=True)
        rec, = load(self.out / "translation.json")["files"]
        merged = replay_cases(self.out, rec, [dict(function="fee", inputs=[[0]])],
                              protocol="json", functions=EXPORTS)
        self.assertEqual([row for b in merged for row in b["inputs"]], [[0], [92]])
        self.src.write_text(SOURCE.replace("+ 4", "+ 5").replace("96", "97"))
        new = self.root / "new"
        result = sync(self.out, destination=new)
        self.assertEqual((result["status"], result["replay_inputs"]), ("written", 2))
        carried = load(new / "translation.json")["files"][0]["replay"]
        self.assertNotIn("rust_tests", carried)  # These tests have not run against the edited source.
        pin, = (new / "synced-inputs").glob("*.json")
        pin.write_text("{}")
        self.assertEqual(inspect_status(self.root, new)["status"], "stale")
        with patch("blood_anything.translate._prepare_plans") as run:
            with self.assertRaisesRegex(Problem, "inputs changed"):
                verify_draft(new)
            run.assert_not_called()

    @unittest.skipUnless(which("rustc"), "requires Rust")
    def test_real_suite_preserves_original_and_argument_types(self):
        self.src.write_text(r'''pub fn accepts(text: &str, data: &[u8], allow: bool) -> bool {
    allow && data.len() == text.len()
}

#[test] fn unicode() { assert!(accepts("λ\0", &[0, 255, 127], true)); }
#[test] #[ignore] fn unused() { panic!(); }
#[test] #[should_panic] fn expected() { assert!(accepts("", &[], false)); }
''')
        _, units, _ = lower(self.src, self.out, functions=["accepts"], preview=True)
        (record, _, exports), = units
        before = self.src.read_bytes()
        batches, info = capture(self.src, record, exports)
        self.assertEqual(self.src.read_bytes(), before)
        self.assertEqual((info["passed"], info["ignored"], info["calls"]), (2, 1, 2))
        self.assertCountEqual(batches[0]["inputs"], [["λ\0", [0, 255, 127], True], ["", [], False]])
