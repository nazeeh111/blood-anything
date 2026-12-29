"""Behavioral tests exercise actual commands. No helper pretends to be a Blood build."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.bench import interval, summary
from blood_anything.build import read_abi
from blood_anything.cases import generate, shrink, valid
from blood_anything.core import Problem, difference, key, open_seal, parse, save, seal, un64
from blood_anything.lift import extract, expression
from blood_anything.process import checked, observe, spawn
from blood_anything.profile import inventory, profile, rank
from blood_anything.command import recommendations
from blood_anything.session import Failure, Session


class Algebra(unittest.TestCase):
    def test_blood_workspace_conflicts_are_actionable_even_when_the_compiler_succeeds(self):
        message = "BLOOD_DB 'private-store' belongs to workspace 'other' (running in 'here')"
        code = "import sys; print(sys.argv[1], file=sys.stderr); sys.exit(int(sys.argv[2]))"
        for level, status in (("warning", "0"), ("error", "2")):
            with self.subTest(level=level), self.assertRaisesRegex(Problem, "another workspace") as error:
                checked([sys.executable, "-c", code, f"{level}: {message}", status], ROOT)
            self.assertIn("Unset", str(error.exception))
            self.assertNotIn("private-store", str(error.exception))

    def test_strict_json(self):
        for value in ('{"x":2,"x":2}', 'Infinity', 'NaN', '1e400', '1e-400',
                      '1.000000000000000001', '"\\ud800"', '{"x":3}{"y":4}'):
            with self.subTest(value=value), self.assertRaises(Problem):
                parse(value)
        self.assertIsNotNone(difference(parse("-0"), parse("0")))
        self.assertIsNotNone(difference([1], [True]))
        self.assertIsNotNone(difference(0.0, -0.0))
        self.assertIsNotNone(difference(1, 1.0))
        self.assertEqual(parse("18446744073709551616"), 2**64)
        self.assertEqual(difference({"a/b": 0}, {"a/b": 1})["path"], "/a~1b")
        self.assertIsNone(difference({"y": True, "x": []}, {"x": [], "y": True}))

    def test_reducer_and_domain(self):
        domain = {"type": "object", "fields": {
            "name": {"type": "text", "max": 10},
            "input": {"type": "list", "min": 1, "max": 8,
                      "items": {"type": "int", "min": 0, "max": 255}}}}
        reserved = {"name": "", "input": [0]}
        a = generate(domain, 64, 329, [reserved])
        self.assertEqual(a, generate(domain, 64, 329, [reserved]))
        self.assertNotEqual(a, generate(domain, 64, 331, [reserved]))
        self.assertEqual(len({key(v) for v in a}), 64)
        self.assertTrue(all(valid(v, domain) and v != reserved for v in a))
        small, count = shrink({"name": "unnecessary", "input": [0, 2, 5, 0]},
                              lambda v: 5 in v["input"], domain=domain)
        self.assertEqual(small, {"name": "", "input": [5]})
        self.assertLessEqual(count, 40)
        with self.assertRaises(Problem):
            generate({"type": "bool"}, 3, 17, [])

    def test_costed_cluster(self):
        nodes = {key: dict(ms=40, calls=n, line=1, file="demo.py")
                 for key, n in [("score", 1), ("twice", 100000)]}
        files = {"demo.py": {"lines": 30, "spans": {}, "effects": []}}
        rows = rank(nodes, {("score", "twice"): 100000}, 100, files)
        self.assertEqual(rows[0]["members"], ["score", "twice"])
        self.assertEqual(rows[0]["crossings"], 1)
        self.assertAlmostEqual(rows[0]["share"], .8)
        self.assertTrue(rows[0]["clears_target"])
        helper = next(r for r in rows if r["members"] == ["twice"])
        self.assertAlmostEqual(helper["max_crossing_us"], (30 - 100*(1-1/1.1))/100)
        self.assertFalse(helper["clears_target"])
        strict = rank(nodes, {("score", "twice"): 100000}, 100, files, target=3)
        report = dict(candidates=strict, assumptions=dict(min_speedup=3))
        self.assertIn("Keep the original", recommendations(report))
        self.assertTrue(all(r["max_crossing_us"] == 0 for r in strict))
        self.assertLess(rows[1]["modeled_speedup"], 1)
        nodes["twice"]["calls"] = None
        self.assertIsNone(next(r for r in rank(nodes, {}, 100, files)
                               if r["members"] == ["twice"])["modeled_speedup"])

    def test_shared_sampled_callback_does_not_get_a_free_boundary(self):
        nodes = {key: dict(ms=20, calls=n, line=1, file="demo.js")
                 for key, n in [("first", 1), ("second", 2), ("helper", 300)]}
        files = {"demo.js": {"lines": 3, "spans": {}, "effects": []}}
        rows = rank(nodes, {("first", "helper"): 1, ("second", "helper"): 3},
                    100, files, sampled=True)
        first = next(r for r in rows if r["members"] == ["first"])
        self.assertIsNone(first["crossings"])
        self.assertIsNone(first["max_crossing_us"])
        self.assertIsNone(first["modeled_speedup"])

    def test_interval_and_gate(self):
        self.assertIsNone(interval([2.] * 5))
        self.assertEqual(interval([1, 2, 3, 4, 5, 6]), [1, 6])
        self.assertEqual(interval(list(range(11))), [1, 9])
        def row(a, b):
            return {side: dict(wall_ns=ms, cpu_ns=ms, max_rss_bytes=0, encode_ns=0,
                               decode_ns=0, input_bytes=0, output_bytes=0) for side, ms in
                    (("original", a), ("candidate", b))}
        self.assertEqual(summary([row(110, 100)] * 11, 1.10)["decision"], "keep")
        self.assertEqual(summary([row(2, 1)] * 9, 1.1)["decision"], "migrate")
        self.assertEqual(summary([row(1, 2), row(2, 1)] * 5, 1.1)["decision"], "inconclusive")

    def test_header_fails_closed(self):
        name = "extern uint32_t f(const uint8_t *data_ptr, size_t data_len, int32_t a);"
        self.assertEqual(read_abi(name)["f"], {"args": ["bytes", "i32"], "result": "u32"})
        for header in ("", name.replace("data_len", "foo"), "extern void foo(void);",
                       "extern int32_t bar(char *arg);", "extern int32_t __proto__(void);"):
            with self.assertRaises(Problem):
                read_abi(header)


class Live(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="ba-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = {"version": 1, "protocol": "json", "original": ["/bin/sh", "o.sh"],
                       "cases": [1], "port": {"kind": "command", "command": ["/bin/sh", "c.sh"]}}
        self.scripts("cat", "cat")

    def scripts(self, original, port):
        for name, code in (("o.sh", original), ("c.sh", port)):
            (self.root / name).write_text(code + "\n")
        save(self.root / "blood-anything.json", self.config)

    def cli(self, *args, status=0):
        result = subprocess.run([str(ROOT / "bin" / "blood-anything"), *args], cwd=self.root,
                                capture_output=True, text=True, timeout=150)
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        return result

    def test_recursive_call_counts(self):
        (self.root / "recursive.py").write_text(
            "def inner(n):\n    if n: inner(n-1)\ndef outer():\n    inner(7)\nouter()\n")
        # Hosted macOS exposes a logical temp path while profiler data can
        # use its physical /private counterpart. Exercise both spellings.
        alias = self.root / "logical"
        alias.symlink_to(self.root, target_is_directory=True)
        report, _ = profile(["python3", "recursive.py"], alias, "", "stdio", timeout=120)
        self.assertEqual(report["method"], "cProfile")
        ident = "recursive.py:1:inner"
        self.assertEqual(report["nodes"][ident]["calls"], 8)
        self.assertIn(dict(caller=ident, callee=ident, weight=7), report["edges"])
        inner = next(r for r in report["candidates"] if r["members"] == [ident])
        self.assertEqual((inner["internal_calls"], inner["crossings"]), (7, 1))

    def test_first_response(self):
        self.scripts("if test -e ready; then echo 2; else touch ready; echo 1; fi", "echo 2")
        res = self.cli("go", "--plain", "--", "/bin/sh", "o.sh", status=2)
        self.assertIn("first response", res.stderr)
        with self.assertRaises(Problem):
            Session(self.root).audit()
        self.assertFalse((self.root / ".blood-anything/recording.json").exists())
        session = Session(self.root)
        session.record(refresh=True)
        self.assertEqual(session.verify()["status"], "sampled")

    def test_change_after_verification(self):
        script = 'echo x >> LOG; if [ "$(wc -l < LOG)" -gt 2 ]; then echo 2; else echo 1; fi'
        self.scripts(script.replace("LOG", "one"), script.replace("LOG", "two"))
        session = Session(self.root)
        with self.assertRaisesRegex(Problem, "drift between verification"):
            session.verify(pairs=6)
        with self.assertRaises(Problem):
            session.audit()

    def test_repeat_and_drift(self):
        self.scripts("echo $$", "echo 1")
        with self.assertRaisesRegex(Problem, "unstable"):
            Session(self.root).record()
        self.scripts("echo 1", "echo 1")
        session = Session(self.root)
        session.verify()
        self.scripts("echo 2", "echo 1")
        with self.assertRaisesRegex(Problem, "stale"):
            session.verify()
        with self.assertRaises(Problem):
            session.audit()

    def test_mutations_shrink_and_persist(self):
        self.config["cases"] = [[1, 2, 3, 4, 5, 6]]
        self.scripts("""echo '{"return":1,"mutations":{"buffer":[255]}}'""",
                     """echo '{"return":1,"mutations":{"buffer":[0]}}'""")
        s = Session(self.root)
        with self.assertRaises(Failure) as result:
            s.verify(budget=6)
        failure = result.exception.report
        self.assertEqual(failure["difference"]["path"], "/stdout/mutations/buffer/0")
        self.assertEqual(failure["reduced"]["input"], [])
        shutil.copyfile(self.root / "o.sh", self.root / "c.sh")
        after = s.verify()
        self.assertEqual([r["source"] for r in after["observations"]], ["recorded", "regression"])
        self.assertEqual(s.audit(), after)
        (self.root / failure["regression"]).write_text("{}")
        with self.assertRaises(Problem):
            s.audit()

    def test_side_effects(self):
        for thing in ('mkdir -m MODE "$BA_EFFECTS/out"', 'echo MODE > "$BA_EFFECTS/report"'):
            self.scripts(thing.replace("MODE", "700") + "; echo 1", thing.replace("MODE", "755") + "; echo 1")
            s = Session(self.root, self.config, tag=key(thing)[:8])
            with self.assertRaises(Failure) as caught:
                s.verify(budget=0)
            self.assertTrue(caught.exception.report["difference"]["path"].startswith("/files/"))

    def test_error_and_stderr(self):
        self.config.update(allowed=[0, 7], cases=[1, 2])
        script = 'read n; if [ "$n" = 1 ]; then echo 1; else echo null; echo error >&2; exit 7; fi'
        self.scripts(script, script)
        s = Session(self.root)
        s.verify()
        self.scripts(script, script.replace("error", "oops"))
        with self.assertRaises(Failure) as failure:
            s.verify(budget=0)
        self.assertEqual(failure.exception.report["difference"]["path"], "/stderr")

    def test_timeout_crash_overflow_invalid_and_silent_fallback(self):
        for command, message, kwargs in [
            ("sleep 3", "timeout", {"timeout": .05}), ("kill -TERM $$", "signal", {}),
            ("printf xxxxxxxxxxxx", "output limit", {"limit": 4})]:
            with self.subTest(command=command), self.assertRaisesRegex(Problem, message):
                spawn(["/bin/sh", "-c", command], self.root, **kwargs)
        with self.assertRaisesRegex(Problem, "silent fallback"):
            observe(["/bin/cat"], self.root, "abc", "stdio", witness="wrong")
        with self.assertRaisesRegex(Problem, "stdout"):
            observe(["/bin/echo", "NaN"], self.root, {}, "json")

    def test_replay_executable_bytes(self):
        data = {"base64": "AP8K"}
        output, numbers = observe(["/bin/cat"], self.root, data, "stdio")
        self.assertEqual(un64(output["stdout"]), bytes([0, 255, 10]))
        self.assertGreater(numbers["wall_ns"], 0)
        self.assertGreater(numbers["max_rss_bytes"], 0)
        self.assertEqual(numbers["input_bytes"], 3)

    def test_benchmark_audit(self):
        s = Session(self.root)
        data = s.verify(pairs=2)
        bucket = data["benchmark"]["results"]["command"]["buckets"][0]
        self.assertEqual(bucket["decision"], "inconclusive")
        self.assertEqual([r["first"] for r in bucket["raw"]], ["original", "candidate"])
        bucket["raw"][0]["candidate"]["observed"] = "wrong"
        seal(s.latest, data)
        with self.assertRaisesRegex(Problem, "timed results"):
            s.audit()

    def test_go_native_and_semantic_inputs(self):
        # This uses a system executable and no language plugin.
        other = self.root / "other"
        other.mkdir()
        (other / "cases.jsonl").write_text('{"k":2}\n[true,3]\n')
        p = subprocess.run([str(ROOT / "bin/blood-anything"), "go", "--json", "--cases", "cases.jsonl",
                            "--", "/bin/cat"], capture_output=True, text=True, cwd=other, check=True)
        self.assertEqual(json.loads(p.stdout)["method"], "process")
        self.assertEqual(open_seal(other / ".blood-anything/first.json")["outcome"]["stdout"], {"k": 2})

    def test_inventory_and_lift_limits(self):
        p = self.root / "scores.py"
        p.write_text("import item\ndef sample(x):\n    return x*x + 3\n")
        (self.root / "item.py").write_text("pass\n")
        self.assertEqual(inventory(self.root)["files"]["scores.py"]["local"], ["item.py"])
        args, node = extract(p, "sample")
        self.assertEqual(args, ["x"])
        self.assertEqual(expression(node, {"x": "x0"}, (-2, 2))[1], (-1, 7))
        with self.assertRaisesRegex(Problem, "overflow"):
            expression(node, {"x": "x0"}, (-100000, 100000))
        p.write_text("def sample(x): return eval(x)\n")
        with self.assertRaises(Problem):
            expression(extract(p, "sample")[1], {"x": "x0"}, (-10, 10))


if __name__ == "__main__":
    unittest.main()
