"""Guard the medium-module denominator, CLI counts and shared replay observations."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import bench_rust_peer as bench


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
        harness = ("    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| "
                   "original::hash_step(0u64, 0u8))) {\n"
                   "        Ok(__orig_v) => assert_eq!(__orig_v, bindings::hash_step(0u64, 0u8).unwrap()),\n"
                   "        Err(_) => assert!(bindings::hash_step(0u64, 0u8).is_err()),\n    }\n") * 32
        good = dict(passed=True, verified_fns=1, total_samples=32)
        self.assertEqual(bench.verified_calls(good, harness), {"hash_step": 32})
        for report, calls in ((good, ""), (good, harness * 2), (dict(good, verified_fns=15), harness),
                              (dict(good, passed=False), harness), (good, harness.replace("hash_step", "noop")),
                              (good, harness.replace("bindings::hash_step", "bindings::fnv1a"))):
            with self.assertRaisesRegex(bench.Problem, "count"):
                bench.verified_calls(report, calls)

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
