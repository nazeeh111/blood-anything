"""A workload ranking can begin with an unsupported boundary."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.command import _draft_choice, draft_hot_module
from blood_anything.core import load
from blood_anything.profile import inventory, rank
from blood_anything.translate import _lower_modules


class Eligibility(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory(prefix="ba-choice-")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.work = self.root / ".blood-anything"
        self.draft = self.work / "draft"
        self.script = self.root / "app.py"

    def profile(self, nodes, edges=()):
        """Use deterministic profiler observations with the production ranking."""
        repo = inventory(self.root)
        calls = {(a, b): 1 for a, b in edges}
        graph = {name: dict(name=name, file=path, line=line, calls=1, ms=ms)
                 for name, path, line, ms in nodes}
        return dict(inventory=repo, nodes=graph, notes=[],
                    edges=[dict(caller=a, callee=b) for a, b in edges],
                    candidates=rank(graph, calls, 100, repo["files"]))

    def select(self, report):
        draft_hot_module(report, self.root, self.work, ["python3", "app.py"])
        return report.get("draft")

    def test_blocked_group_entry_then_measured_inner_loop(self):
        self.script.write_text(
            "def report(n): return {'charge': subtotal(n)}\n"
            "def subtotal(n):\n"
            "    total = 0\n"
            "    for i in range(n): total += i % 7\n"
            "    return total\n"
            "def unused(n): return n * 2\n"
            "raise RuntimeError('preflight must never import this script')\n")
        report = self.profile([("report", "app.py", 1, 45), ("subtotal", "app.py", 2, 50)],
                              [("report", "subtotal")])
        self.assertEqual(report["candidates"][0]["members"], ["report", "subtotal"])
        result = self.select(report)
        self.assertEqual((result["function"], result["exports"]), ("subtotal", 1))
        self.assertEqual(result["declined"][0]["function"], "report")
        self.assertTrue(result["declined"][0]["reason"])
        self.assertEqual(load(self.draft / "translation.json")["selected"], ["subtotal"])
        code = self.draft / "port/port.blood"
        self.assertNotIn("unused", code.read_text())
        self.assertIn('@export("port_subtotal")', code.read_text())
        code.write_text("// author changes\n")
        with patch("blood_anything.translate._lower_modules", side_effect=AssertionError("redrafted")):
            self.assertTrue(self.select(report)["kept"])
        self.assertEqual(code.read_text(), "// author changes\n")

    def test_blocked_dependency_then_different_source(self):
        self.script.write_text(
            "from pricing import fee\n"
            "def report(n): return fee(n) + bad(n)\n"
            "def bad(n): return open(n)\n")
        (self.root / "pricing.py").write_text("def fee(n): return n * 2\n")
        report = self.profile([("report", "app.py", 2, 50), ("fee", "pricing.py", 1, 40)])
        result = self.select(report)
        self.assertEqual((result["source"], result["function"]), ("pricing.py", "fee"))
        self.assertEqual(result["declined_count"], 1)
        self.assertEqual([r["path"] for r in load(self.draft / "translation.json")["files"]],
                         ["pricing.py"])

    def test_all_refused_preserves_diagnostic_without_unmeasured_substitute(self):
        self.script.write_text("def report(x): return {'x': x}\ndef unused(x): return x + 1\n")
        result = self.select(self.profile([("report", "app.py", 1, 90)]))
        self.assertEqual((result["emitted"], result["exports"]), (0, 0))
        self.assertEqual(load(self.draft / "translation.json")["selected"], ["report"])
        self.assertFalse((self.draft / "port").exists())

    def test_measured_method_does_not_select_unrelated_same_name(self):
        self.script.write_text("class C:\n    def fee(self, n): return n\ndef fee(n): return n + 1\n")
        report = self.profile([("fee", "app.py", 2, 90)])
        self.assertIsNone(self.select(report))
        self.assertFalse(self.draft.exists())
        self.assertIn("measured line", " ".join(report["notes"]))

    def test_javascript_prefers_a_measured_public_export(self):
        (self.root / "fees.mjs").write_text(
            "function privateFee(n) { return n * 2; }\n"
            "export function bill(n) { return privateFee(n) + 1; }\n")
        report = self.profile([("privateFee", "fees.mjs", 1, 60), ("bill", "fees.mjs", 2, 30)])
        draft_hot_module(report, self.root, self.work, ["node", "fees.mjs"])
        draft = report["draft"]
        self.assertEqual((draft["function"], draft["exports"], draft["emitted"]), ("bill", 1, 2))
        self.assertIn("not exported", draft["declined"][0]["reason"])
        self.assertNotIn("local_binding", draft)

    def test_measured_private_esm_helper_keeps_its_real_dependencies(self):
        (self.root / "rate.mjs").write_text("export const tax = n => n + 2;\n")
        source = ("import {tax} from './rate.mjs';\nfunction cost(n) { return tax(n * 3); }\n"
                  "export function report(n) { return {value: cost(n)}; }\n")
        (self.root / "cart.mjs").write_text(source)
        (self.root / "app.mjs").write_text("import {report} from './cart.mjs';\nconsole.log(report(8));\n")
        report = self.profile([("report", "cart.mjs", 3, 60), ("cost", "cart.mjs", 2, 35)])
        draft_hot_module(report, self.root, self.work, ["node", "app.mjs"])
        draft = report["draft"]
        self.assertEqual((draft["source"], draft["function"], draft["exports"], draft["emitted"]),
                         ("cart.mjs", "cost", 1, 2))
        self.assertTrue(draft["local_binding"])
        self.assertIn("Node 24", " ".join(report["notes"]))
        self.assertEqual([d["function"] for d in draft["declined"]], ["report"])
        self.assertEqual(draft["declined_count"], 1)
        saved = load(self.draft / "translation.json")
        self.assertEqual(saved["selected"], ["cost"])
        self.assertEqual({r["path"] for r in saved["files"]}, {"cart.mjs", "rate.mjs"})
        self.assertEqual((self.root / "cart.mjs").read_text(), source)

    def test_node_trial_can_skip_a_measured_public_arrow_for_a_replayable_function(self):
        (self.root / "rate.mjs").write_text("export const tax = n => n + 2;\n")
        (self.root / "cart.mjs").write_text(
            "import {tax} from './rate.mjs';\nfunction cost(n) { return tax(n * 3); }\n"
            "export function report(n) { return {value: cost(n)}; }\n")
        (self.root / "app.mjs").write_text("import {report} from './cart.mjs';\nconsole.log(report(8));\n")
        report = self.profile([("tax", "rate.mjs", 1, 50), ("cost", "cart.mjs", 2, 40)])
        cmd = ["node", "app.mjs"]
        self.assertEqual(_draft_choice(report, self.root, cmd), ("rate.mjs", "tax"))
        draft_hot_module(report, self.root, self.work, cmd, node_library=True)
        self.assertEqual(report["draft"]["function"], "cost")
        self.assertIn("declaration", report["draft"]["declined"][0]["reason"])

    def test_local_fallback_needs_a_unique_measured_node_declaration(self):
        source = "const cost = (n: number): number => n * 3;\n"
        helper = self.root / "cart.mts"
        helper.write_text(source)
        cmd = ["node", "app.mjs"]
        for line, elapsed, command in ((1, 40, cmd), (2, 40, cmd), (1, 0, cmd), (1, 40, ["python3", "app.py"])):
            with self.subTest(line=line, elapsed=elapsed, command=command):
                report = self.profile([("cost", "cart.mts", line, elapsed)])
                info = {}
                expected = ("cart.mts", "cost") if line == 1 and elapsed and command == cmd else (None, None)
                self.assertEqual(_draft_choice(report, self.root, command, info), expected)
                if expected[0]:
                    self.assertEqual(info, {"function": "cost", "local_binding": True})
        report = self.profile([("cost", "cart.mts", 1, 30)])
        helper.write_text(source.replace("* 3", "* 4"))
        self.assertEqual(_draft_choice(report, self.root, cmd), (None, None))

    def test_private_fallback_skips_methods_and_import_effects(self):
        local = "function cost(n) { return n + 2; }"
        for source in ("class Cart { cost(n) { return n; } }\n" + local,
                       local + " function other(n) { return {cost(x) { return x; }}.cost(n); }",
                       local + "\nconsole.log(cost(1));"):
            with self.subTest(source=source):
                (self.root / "cart.mjs").write_text(source)
                report = self.profile([("cost", "cart.mjs", 1, 60)])
                self.assertEqual(_draft_choice(report, self.root, ["node", "app.mjs"]), (None, None))
        (self.root / "setup.mjs").write_text("export const rate = n => n;\nconsole.log('setup');\n")
        for gap in ("", "/* skipped by the inventory scanner */"):
            (self.root / "cart.mjs").write_text(f"import {{rate}} from {gap} './setup.mjs';\n" + local)
            report = self.profile([("cost", "cart.mjs", 2, 60)])
            self.assertEqual(_draft_choice(report, self.root, ["node", "app.mjs"]), (None, None))
            self.assertIn("declaration-only", " ".join(report["notes"]))

    def test_preflight_batches_same_file_and_caps_diagnostics(self):
        self.script.write_text("".join(f"def f{i}(n): return {{'value': n}}\n" for i in range(10))
                               + "def last(n): return n + 1\n")
        report = self.profile([(f"f{i}", "app.py", i + 1, 9) for i in range(10)]
                              + [("last", "app.py", 11, 7)])
        with patch("blood_anything.translate._lower_modules", wraps=_lower_modules) as lower:
            result = self.select(report)
        self.assertEqual(lower.call_count, 2)  # One static check and one final draft.
        self.assertEqual((result["function"], result["declined_count"]), ("last", 10))
        self.assertEqual(len(result["declined"]), 3)
        self.assertEqual([p.name for p in self.work.iterdir()], ["draft"])
