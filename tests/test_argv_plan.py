"""Check positional Python application plans without installing a compiler."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.build import targets
from blood_anything.core import Problem, un64
from blood_anything.session import Session


class PythonArgvPlan(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (self.root / "app.py").write_text("import sys\nprint(len(sys.argv[1]) + int(sys.argv[2]))\n")
        self.port = dict(kind="app", dir="port", entry="main", targets=["native", "wasm"],
                         python_args=["str", "i32"])
        self.plan = dict(version=1, original=["python3", "app.py"], protocol="argv",
                         cases=[["🚆", "-7"]], port=self.port)

    def session(self, **changes):
        return Session(self.root, {**self.plan, **changes})

    def test_rejects_mixed_and_invalid_signatures(self):
        for params in (None, [], "str", ["i32"] * 257, ["utf16"], ["str", 1], ["bool"]):
            with self.subTest(params=params), self.assertRaises(Problem):
                self.session(port=dict(self.port, python_args=params))
        for changes in (dict(protocol="stdio"), dict(protocol="json"),
                        dict(original=["node", "app.py"]), dict(original=["python3", "-c"]),
                        dict(original=["python3", "-i.py"]), dict(original=["python3", "app.py", "x"]),
                        dict(port=dict(self.port, node_args=[])), dict(port=dict(self.port, operations=["fn"]))):
            with self.subTest(changes=changes), self.assertRaises(Problem):
                self.session(**changes)

    def test_real_positional_call_and_input_identity(self):
        session = self.session()
        with patch("blood_anything.translate_links.js_dependencies", side_effect=AssertionError("JS resolver")):
            identity = session.inputs()
            result = session.record()
        self.assertEqual(un64(result["observed"][0]["stdout"]), b"-6\n")
        self.assertIn("app.py", identity["original"]["arguments"])
        self.assertNotIn("imports", identity["original"])
        (self.root / "app.py").write_text("print('changed')\n")
        self.assertNotEqual(identity, session.inputs())

    def test_all_inputs_checked_before_execution(self):
        case = self.plan["cases"][0]
        with patch("blood_anything.session.observe") as observe, patch("blood_anything.session.targets") as build:
            for bad in ([], ["label"], ["x", "3.3"], ["y", "2147483648"], ["a", "2", "\0"]):
                with self.subTest(bad=bad):
                    with self.assertRaises(Problem):
                        self.session(cases=[case, bad]).record()
                    with self.assertRaises(Problem):
                        self.session(workload=bad).record()
                    with self.assertRaises(Problem):
                        self.session(benchmark=[dict(label="bad", input=bad)]).verify(pairs=1)
                    with self.assertRaises(Problem):
                        self.session().execute(None, bad)
                    with self.assertRaises(Problem):
                        self.session().execute((["./app"], {}, None), bad)
            with self.assertRaises(Problem):
                self.session(domain=dict(type="choice", values=[["missing"]])).preflight_fresh(1)
            observe.assert_not_called()
            build.assert_not_called()

    def test_wasm_uses_json_argv_and_refuses_shared_stdin_builds(self):
        folder = self.root / "port"
        folder.mkdir()
        (folder / "package.blood").write_text('Package { name: "example" }\n')
        (folder / "main.blood").write_text("pub fn main() {}\n")

        def stub(cmd, *_args, **_kwargs):
            if "-o" in cmd:
                destination = Path(cmd[cmd.index("-o") + 1])
                destination.write_bytes(destination.name.encode())
            return ""

        stdin = {k: v for k, v in self.port.items() if k != "python_args"}
        with patch("blood_anything.build.compiler_info", return_value=("blood", {})), \
                patch("blood_anything.build.checked", side_effect=stub):
            _, out, abi = targets(self.root, self.port)
            self.assertEqual(abi["wasm"]["stdin"], "argv-json")
            self.assertIn("const argvAsStdin = true;", (out / "wasi.mjs").read_text())
            targets(self.root, self.port, shared=(out, abi))
            with self.assertRaisesRegex(Problem, "shared package changed"):
                targets(self.root, stdin, shared=(out, abi))
            _, out, abi = targets(self.root, stdin)
            self.assertNotIn("stdin", abi["wasm"])
            with self.assertRaisesRegex(Problem, "shared package changed"):
                targets(self.root, self.port, shared=(out, abi))
