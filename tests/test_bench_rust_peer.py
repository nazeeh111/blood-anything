"""Guard the medium-module denominator, CLI counts and shared replay observations."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import bench_rust_peer as bench


def verification_sample(name, i):
    symbol = name.replace("::", "__")
    original = f"original::{name}(0)"
    checked = f"bindings::{symbol}(0).unwrap()"
    if name in {"Vec2::new", "Vec2::scale", "Accumulator::new"}:
        original = "{ let __s = " + original + "; (__s.x, __s.y) }"
        checked = "{ let __t = " + checked + "; (__t.0, __t.1) }"
    prefix = f"    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {original})) {{\n"
    if name == "Accumulator::push":
        fields = "".join(f'        assert_eq!(__orig_s0.{field}, __bind_s0_f{j}, '
                         f'"{symbol} mut struct arg 0 field {field} sample {i}");\n'
                         for j, field in enumerate(("sum", "count", "max_val")))
        return (prefix + "    Ok(__orig_v) => {\n"
                f"        let __bind_v = {checked};\n"
                f'        assert_eq!(__orig_v, __bind_v, "{symbol} sample {i}");\n'
                + fields + "    }\n"
                f'    Err(_) => assert!(bindings::{symbol}(0).is_err(), "{symbol} trap parity sample {i}"),\n}}\n')
    return (prefix + f'    Ok(__orig_v) => assert_eq!(__orig_v, {checked}, "{symbol} sample {i}"),\n'
            f'    Err(_) => assert!(bindings::{symbol}(0).is_err(), "{symbol} sample {i} expected trap"),\n}}\n')


class RustComparison(unittest.TestCase):
    def test_shapes_are_fixed_and_unique(self):
        data = bench.inputs()
        self.assertEqual(len(data), 15)
        self.assertEqual(sum(batch.count(b"\n") for batch in data.values()), 386)
        for i, (name, batch) in enumerate(data.items()):
            with self.subTest(name=name):
                rows = batch.splitlines()
                self.assertTrue(rows and all(int(r.split()[0]) == i for r in rows))
                self.assertEqual(len(rows), len(set(rows)))
        self.assertEqual([int(r.split()[1]) for r in data["classify_byte"].splitlines()], list(range(256)))

    def test_two_constructors_are_distinct_and_stubs_do_not_count(self):
        peer = """pub fn Vec2.new(x: f64, y: f64) -> Vec2 { Vec2 { x, y } }
pub fn Accumulator.new() -> Accumulator {
    assert(false) // TODO(rust2blood): unsupported
}
pub fn Mode.to_i64(m: Mode) -> i64 { 1 }
"""
        report = bench.inventory(peer, bench.PEER_NAME)
        self.assertEqual(report["Vec2::new"], "emitted")
        self.assertEqual(report["Accumulator::new"], "stub")
        self.assertNotIn("Mode::to_i64", report)
        self.assertEqual(report["Accumulator::average"], "missing")
        self.assertEqual(bench.inventory("pub fn port_Vec2__dot(x: Vec2) {}", bench.OURS)["Vec2::dot"],
                         "emitted")
        with self.assertRaisesRegex(bench.Problem, "duplicate"):
            bench.inventory(peer + peer, bench.PEER_NAME)

    def test_no_verification_credit_for_missing_harness_or_changed_count(self):
        harness = "".join(verification_sample("hash_step", i) for i in range(32))
        good = dict(passed=True, verified_fns=1, total_samples=32)
        self.assertEqual(bench.verified_calls(good, harness), {"hash_step": 32})
        for report, calls in ((good, ""), (good, harness * 2), (dict(good, verified_fns=15), harness),
                              (dict(good, passed=False), harness), (good, harness.replace("hash_step", "noop")),
                              (dict(good, verified_fns=True), harness), (dict(good, total_samples=32.), harness),
                              (good, harness.replace("sample 21", "sample 20")),
                              (good, harness.replace(".is_err()", ".is_ok()", 1)),
                              (good, harness.replace("bindings::hash_step", "bindings::fnv1a"))):
            with self.assertRaisesRegex(bench.Problem, "count"):
                bench.verified_calls(report, calls)

    def test_methods_struct_returns_and_receiver_checks(self):
        report = dict(passed=True, verified_fns=15, total_samples=480)
        harness = "".join(verification_sample(name, i) for name in bench.vectors() for i in range(32))
        self.assertEqual(bench.verified_calls(report, harness), dict.fromkeys(bench.vectors(), 32))
        for old, new in (("__orig_s0.max_val", "__orig_s0.sum"), ("__bind_s0_f0", "__bind_s0_f1"),
                         ("__orig_v, __bind_v", "__orig_v, __orig_v"), ("let __t =", "let discard ="),
                         ("bindings::Vec2__new", "bindings::Accumulator__new")):
            with self.subTest(old=old), self.assertRaisesRegex(bench.Problem, "count"):
                bench.verified_calls(report, harness.replace(old, new, 1))

    def test_cli_status_requires_source_and_harness_provenance(self):
        cli = b'{"passed":true,"verified_fns":1,"total_samples":32}'
        harness = ("mod bindings;\nmod original {\nsrc\n}\nfn main() {\n" +
                   "".join(verification_sample("Accumulator::push", i) for i in range(32)) + "}\n").encode()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "peer" / bench.SOURCE
            src.parent.mkdir(parents=True)
            src.write_bytes(b"src")
            folder = root / "verify"
            folder.mkdir()
            (folder / "port.blood").write_bytes(b"implementation")
            (folder / "verify.rs").write_bytes(harness)
            with patch.object(bench, "timed", return_value=(cli, b"", dict(exit=0))):
                result = bench.peer_verify(root, {}, b"implementation")
                self.assertEqual(result["status"], "sampled")
                self.assertEqual(result["calls"], {"Accumulator::push": 32})
                self.assertEqual(result["harness_sha256"], bench.digest(harness))
                for text in (b"unknown", harness.replace(b"src", b"other"),
                             harness.replace(b"__orig_s0.count", b"__orig_s0.sum")):
                    (folder / "verify.rs").write_bytes(text)
                    invalid = bench.peer_verify(root, {}, b"implementation")
                    self.assertEqual(invalid["status"], "unverified")
                    self.assertNotIn("calls", invalid)
                    self.assertNotIn("cli", invalid)
            err = b"error: verification command failed\nprivate path"
            with patch.object(bench, "timed", return_value=(cli, err, dict(exit=1))):
                rejected = bench.peer_verify(root, {}, b"implementation")
                self.assertEqual(rejected["status"], "failed")
                self.assertEqual(rejected["error"], "verification command failed")
                self.assertNotIn("private", str(rejected))
                self.assertNotIn("calls", rejected)

    def test_post_call_state_and_stdout_length_matter(self):
        expected = b"Accumulator__push () self Accumulator sum= i64 5 count= u64 1 max_val= i64 5\n"
        for bad in (b"", expected * 2, expected.replace(b"u64 1", b"u64 0")):
            row = bench.observe("Accumulator::push", b"5 0 0 0 5\n", expected, {"good": expected, "bad": bad})
            self.assertEqual(row["good"]["matched"], 1)
            self.assertTrue(row["bad"]["mismatch"])
        for invalid in (b"", expected.replace(b"push", b"average"), expected * 2):
            with self.assertRaisesRegex(bench.Problem, "misrouted"):
                bench.observe("Accumulator::push", b"5 0 0 0 5\n", invalid, {})

    def test_driver_rejects_unexpected_calls(self):
        with self.assertRaisesRegex(bench.Problem, "unexpected replay call"):
            bench.peer_driver("pub fn main() {}")

    def test_process_reports_cpu_wall_and_peak_rss(self):
        out, err, stats = bench.timed([sys.executable, "-B", "-c", "print(42)"], bench.ROOT, None)
        self.assertEqual((out, err, stats["exit"]), (b"42\n", b"", 0))
        self.assertGreater(stats["wall_ns"], 0)
        self.assertGreater(stats["max_rss_bytes"], 0)
        self.assertGreaterEqual(stats["cpu_ns"], 0)

    def test_reused_binary_is_digest_checked_and_never_claims_a_clean_build(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "local"
            binary.write_bytes(b"fixture")
            with self.assertRaisesRegex(bench.Problem, "digest mismatch"):
                bench.build_peer(root, {}, binary, "0" * 64)
            stats = bench.build_peer(root, {}, binary, bench.file_hash(binary))
            self.assertEqual(stats["kind"], "local-reuse")
            self.assertIs(stats["source_revision_verified"], False)

    @patch.object(bench, "SHA256", bench.digest(b"fixture"))
    def test_pairs_exclude_warmup_and_refuse_nondeterministic_packages(self):
        def run(cmd, root, env):
            peer = cmd[0] == "./rust2blood"
            stats = dict(exit=0, wall_ns=10 if peer else 20, max_rss_bytes=4)
            if cmd[:2] != ["blood", "check"]:
                path = root / cmd[cmd.index("translate") + 2]
                pkg = path if peer else path / "port"
                code = pkg / ("src/port.blood" if peer else "port.blood")
                code.parent.mkdir(parents=True)
                names = (name.replace("::", ".") if peer else "port_" + name.replace("::", "__")
                         for name in bench.vectors())
                content = "".join(f"pub fn {name}() {{}}\n" for name in names)
                code.write_text(content if stable or path.name.endswith("-0") else "changed")
                (pkg / "package.blood").write_text("Package {}")
            return b"{}", b"", stats

        tools = (bench.PEER_NAME, bench.OURS)
        for stable in (True, False):
            with TemporaryDirectory() as tmp, patch.object(bench, "timed", run):
                root = Path(tmp)
                fixture = root / "peer" / bench.SOURCE
                fixture.parent.mkdir(parents=True)
                fixture.write_bytes(b"fixture")
                if not stable:
                    with self.assertRaisesRegex(bench.Problem, "changed across runs"):
                        bench.drafts(root, {}, tools, 1)
                    continue
                report, _ = bench.drafts(root, {}, tools, 3)
                self.assertEqual(len(report["warmup"]), 2)
                self.assertEqual([r["first"] for r in report["pairs"]], [tools[0], tools[1], tools[0]])
                self.assertEqual(report["summary"]["blood_anything_ns_over_rust2blood_ns"],
                                 {"median": 2., "interval": None})


if __name__ == "__main__":
    unittest.main()
