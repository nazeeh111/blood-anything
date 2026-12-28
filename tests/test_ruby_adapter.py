"""Run the original Ruby adapter without a compiler or project imports."""
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

ADAPTER = Path(__file__).resolve().parents[1] / "src/blood_anything/runtime/call.rb"
RUBY = shutil.which("ruby")


@unittest.skipUnless(RUBY, "Ruby unavailable")
class RubyAdapter(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="ba-ruby-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.caller = self.root / "caller"
        self.caller.mkdir()
        self.source = self.root / 'cost "price": #1.rb'
        shutil.copyfile(ADAPTER, self.caller / "call.rb")

    def spec(self, source, params=(), result="i32", origin=""):
        self.source.write_text(source)
        fn = dict(params=params, result=result, origin=origin, symbol="port_f")
        spec = dict(functions={"f": fn}, language="ruby", source="../" + self.source.name,
                    source_sha256=hashlib.sha256(self.source.read_bytes()).hexdigest())
        (self.caller / "spec.json").write_text(json.dumps(spec))

    def invoke(self, inputs, error=None, *, mode="original", source=None):
        raw = inputs if isinstance(inputs, str) else json.dumps(dict(function="f", inputs=inputs))
        proc = subprocess.run([RUBY, "caller/call.rb", mode, source or self.source.name],
                              cwd=self.root, input=raw, capture_output=True, text=True, timeout=60)
        if error:
            self.assertNotEqual(proc.returncode, 0, raw)
            self.assertEqual(proc.stdout, "")
            self.assertIn(error, proc.stderr)
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)

    def test_helper_calls_boolean_branch_and_renamed_export(self):
        self.spec("""
def discount(n)
  n > 100 ? 12 : 0
end

def total(n, member)
  member ? n - discount(n) : n
end
""", ["i32", "bool"], origin="total")
        self.assertEqual(self.invoke([[100, True], [101, True], [101, False], [-2**31, False]]),
                         [100, 89, 101, -2**31])
        self.spec("def f(); true; end\n", result="bool")
        self.assertIs(self.invoke([[]])[0], True)

    def test_float_contract_keeps_negative_zero_and_rejects_rounded_arguments(self):
        self.spec("def f(x); x; end\n", ["f64"], "f64")
        numbers = self.invoke('{"function":"f","inputs":[[-0],[-0.0],[2.0],[0.125],[2e-0]]}')
        self.assertEqual([math.copysign(1, v) for v in numbers[:2]], [-1, -1])
        self.assertEqual(numbers[2:], [2, 0.125, 2])
        self.assertIs(type(numbers[2]), int)
        for literal in ("0.10000000000000001", "1e-500", "1e500"):
            with self.subTest(literal=literal):
                self.invoke('{"function":"f","inputs":[[' + literal + ']]}', "round-trip")
        self.invoke([[2**53]], "lossless JSON f64")

    def test_source_and_mode_checks_precede_execution(self):
        self.spec("def f(); 0; end\n")
        moved = self.source.rename(self.root / "moved.rb")
        self.invoke([[]], "recorded Ruby source")
        self.source.symlink_to(moved.name)
        self.invoke([[]], "recorded Ruby source")
        self.source.unlink()
        moved.rename(self.source)
        self.invoke([[]], "recorded Ruby source", source="another.rb")
        self.source.write_text("raise 'changed source executed'\n")
        self.invoke([[]], "original source changed")
        self.invoke([[]], "original Ruby mode", mode="blood")

    def test_no_inherited_method_or_implicit_receiver_initialization(self):
        self.spec("def helper(); 3; end\n", origin="exit")
        self.invoke([[]], "missing original Ruby method")
        self.spec("def initialize(); raise 'unexpected constructor'; end\ndef f(); 4; end\n")
        self.assertEqual(self.invoke([[]]), [4])
        self.spec("def f(n = 1); n; end\n", ["i32"])
        self.invoke([[2]], "positional arguments")

    def test_each_row_is_validated_before_loading_the_source(self):
        self.spec("raise 'source should not execute'\n", ["i32"])
        for row in ([True], [1.0], [2**31], [-2**31 - 1], [[]]):
            with self.subTest(row=row):
                self.invoke([[1], row], "lossless JSON i32")
        self.invoke('{"function":"f","inputs":[[-0]]}', "lossless JSON i32")
        self.invoke([[]], "row of 1 arguments")
        self.invoke('{"function":"f","function":"f","inputs":[[1]]}', "duplicate JSON key")
        self.invoke(r'{"function":"f","inputs":[[1]],"inpu\u0074s":[[1]]}', "duplicate JSON key")
        for raw in ('{"function":"f","inputs":[[1]],"other":true}', '{"function":"exit","inputs":[[]]}', '[]'):
            self.invoke(raw, "known function")
        self.spec("raise 'source should not execute'\n", ["bool"])
        self.invoke([[1]], "lossless JSON bool")
        self.spec("raise 'source should not execute'\n", result="str")
        self.invoke([[]], "scalar Ruby signature")

    def test_result_is_validated_before_returning_any_rows(self):
        self.spec("def f(n); n + 1; end\n", ["i32"])
        self.invoke([[2], [2**31 - 1]], "lossless JSON i32")
        self.spec("def f(); 1; end\n", result="bool")
        self.invoke([[]], "lossless JSON bool")
        self.spec("def f(); Float::INFINITY; end\n", result="f64")
        self.invoke([[]], "lossless JSON f64")


if __name__ == "__main__":
    unittest.main()
