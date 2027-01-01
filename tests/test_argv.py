"""Exercise literal application arguments independently of the compiler."""
import json
import shutil
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.build import application
from blood_anything.core import Problem, open_seal, un64, wire
from blood_anything.process import observe, payload
from blood_anything.session import Failure, Session
from blood_anything.translate_argv import main_function


class CommandEmitter(unittest.TestCase):
    def test_python_requires_positions_and_reads_codepoints_on_both_targets(self):
        main = main_function("port_fits", ["str", "i32", "str"], "bool", python=True)
        self.assertIn("std.json.decode(input.to_str()?)?", main)
        self.assertIn("} else { std.os.args() }", main)
        check = "if args.len() < 3 { fail std.Malformed { at: args.len() } }"
        self.assertLess(main.index(check), main.index("ba_codepoints(args[0])"))
        self.assertEqual(main.count("priv fn ba_codepoints"), 1)
        self.assertIn("bytes.push_u32_le(point)", main)
        self.assertIn("let value1: i32 = std.num.parse_i32(args[1])?", main)
        self.assertNotIn("is_empty()", main)
        self.assertIn("port_fits(value0.view_of(), value1, value2.view_of())", main)
        self.assertIn('write_out(if answer { "True\\n" } else { "False\\n" })?', main)

    def test_node_keeps_defaults_and_python_has_no_fallback(self):
        node = main_function("entry", ["utf16", "i32"], "bool")
        self.assertIn("if args.len() > 0 { ba_argv_utf16le(args[0]) } else { [] }", node)
        self.assertIn("if args.len() > 1 && !args[1].is_empty() { std.num.parse_i32(args[1])? } else { 0 }", node)
        self.assertIn('write_out("$answer\\n")?', node)
        py = main_function("entry", ["i32"], "i32", python=True)
        self.assertNotIn("else { 0 }", py)
        self.assertNotIn("priv fn", py)
        self.assertIn('write_out("$answer\\n")?', py)
        for python, kind in ((True, "utf16"), (False, "str")):
            with self.subTest(kind=kind), self.assertRaises(Problem):
                main_function("entry", [kind], "i32", python=python)


class Arguments(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="ba-argv-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.plan = {"version": 1, "original": ["/bin/echo"], "protocol": "argv",
                     "port": {"kind": "command", "command": ["/bin/echo"]}}

    def test_exact_words_and_empty_stdin(self):
        args = ["", "--help", "two words", '"quoted"', "$HOME", "$(touch bad)", "*", "雪\n🚀", ""]
        cmd = [sys.executable, "-c", "import json,sys; print(json.dumps([sys.argv[1:],sys.stdin.read()]))",
               "fixed"]
        output, metrics = observe(cmd, self.root, args, "argv")
        self.assertEqual(json.loads(un64(output["stdout"])), [["fixed", *args], ""])
        self.assertEqual(cmd[-1], "fixed")
        self.assertFalse((self.root / "bad").exists())
        self.assertEqual(metrics["input_bytes"], len(wire(args)))
        self.assertNotEqual(payload(["a b"], "argv"), payload(["a", "b"], "argv"))
        self.assertNotEqual(payload([""], "argv"), payload([], "argv"))
        with self.assertRaises(Problem):
            observe([], self.root, ["/bin/echo"], "argv")

    def test_binary_streams_and_allowed_exit(self):
        cmd = [sys.executable, "-c", ("import os,sys; os.write(1,b'\\xff'); os.write(2,b'\\0'); "
                                      "sys.exit(int(sys.argv[1]))")]
        result, _ = observe(cmd, self.root, ["7"], "argv", allowed=[0, 7])
        self.assertEqual(result["exit"], 7)
        self.assertEqual(un64(result["stdout"]), b"\xff")
        self.assertEqual(un64(result["stderr"]), b"\0")

    def test_invalid_corpus_never_starts_the_first_command(self):
        self.plan["original"] = [sys.executable, "-c", "open('started','w').close()"]
        for bad in (None, "arg", [0], [True], [["x"]], ["a\0b"], ["\ud800"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(Problem, "argv input"):
                Session(self.root, dict(self.plan, cases=[[], bad])).record()
        with self.assertRaisesRegex(Problem, "cases"):
            Session(self.root, dict(self.plan, cases=[])).record()
        self.assertFalse((self.root / "started").exists())
        self.assertEqual(Session(self.root, self.plan).cases, [[]])

    def test_recording_generation_timing_and_audit(self):
        path = self.root / "cases.jsonl"
        path.write_text('[]\n["two words"]\n')
        self.plan.update(cases=path.name, domain={"type": "choice", "values": [["a"], ["b"]]},
                         benchmark=[{"label": "pair", "input": ["two", "words"]}])
        session = Session(self.root, self.plan)
        data = session.verify(fresh=2, pairs=1)
        self.assertEqual([r["source"] for r in data["observations"]],
                         ["recorded", "recorded", "generated", "generated", "benchmark"])
        bucket, = data["benchmark"]["results"]["command"]["buckets"]
        self.assertEqual(bucket["input"], ["two", "words"])
        self.assertEqual(session.audit(), data)
        path.write_text('[]\n["two","words"]\n')
        with self.assertRaisesRegex(Problem, "stale"):
            session.audit()

    def test_shrink_and_replay_argument_regression(self):
        self.plan.update(cases=[["unneeded", "x"]], port={"kind": "command", "command": ["/bin/echo", "bad"]})
        with self.assertRaises(Failure) as caught:
            Session(self.root, self.plan).verify(budget=4)
        report = caught.exception.report
        self.assertEqual(report["reduced"]["input"], [])
        self.assertEqual(report["reduced"]["after_bytes"], len(b"[]"))
        fixture = open_seal(self.root / report["regression"])
        self.assertEqual((fixture["protocol"], fixture["input"]), ("argv", []))
        self.plan["port"]["command"] = ["/bin/echo"]
        rows = Session(self.root, self.plan).verify()["observations"]
        self.assertEqual([(r["source"], r["input"]) for r in rows],
                         [("recorded", ["unneeded", "x"]), ("regression", [])])

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_wasi_argument_table(self):
        # A WASI preview1 _start that calls args_sizes_get and args_get, then
        # fd_write on the contiguous NUL-terminated words, including argv[0].
        wasm = bytes.fromhex(
            "0061736d01000000 01120360027f7f017f60047f7f7f7f017f600000 026d03"
            "16776173695f736e617073686f745f7072657669657731 0e617267735f73697a65735f6765740000"
            "16776173695f736e617073686f745f7072657669657731 08617267735f6765740000"
            "16776173695f736e617073686f745f7072657669657731 0866645f77726974650001"
            "03020102 0503010001 071302066d656d6f72790200065f73746172740003"
            "0a260124004100410410001a411041800110011a4100418001360200410141004101410810021a0b")
        (self.root / "app.wasm").write_bytes(wasm)
        shutil.copyfile(ROOT / "src/blood_anything/runtime/wasi.mjs", self.root / "wasi.mjs")
        args = ["--flag", "", "😀", "x y"]
        output, _ = observe(application(self.root, "wasm"), self.root, args, "argv")
        self.assertEqual(un64(output["stdout"]), b"app.wasm\0--flag\0\0" + "😀\0x y\0".encode())
