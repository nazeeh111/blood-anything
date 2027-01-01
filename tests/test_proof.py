"""Exercise the checker on actual translations and hand-edited Blood."""
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, digest, load, save
from blood_anything import proof
from blood_anything.proof import MAX, MIN, prove
from blood_anything.sync import sync
from blood_anything.translate import lower


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="ba-proof-"))).resolve()
        self.source = self.root / "fees.py"
        self.out = self.root / "output"
        self.port = self.out / "port" / "port.blood"

    def translate(self, code):
        self.source.write_text(code)
        lower(self.source, self.out)
        return self.port.read_text()

    def check(self, status, **options):
        report = prove(self.out, **options)
        self.assertEqual(report["status"], status, report)
        self.assertEqual(json.loads(json.dumps(report)), report)
        if status != "proved":
            self.assertTrue(report["reason"])
        return report

    def test_edited_identity_and_inputs_are_bound_to_current_files(self):
        source = "def fee(x: int, y: int) -> int:\n    return x*x + 2*x*y + y*y\n"
        old = self.translate(source)
        generated = self.check("proved")
        self.port.write_text(old[:old.index("    return")] +
                             "    let v_total = (v_x + v_y)\n    return v_total * v_total\n}\n")
        report = self.check("proved", low=-1000, high=1000)
        self.assertEqual(report["domain"], {"min": -1000, "max": 1000})
        self.assertNotEqual(report["blood_sources"], generated["blood_sources"])
        self.assertEqual(report["blood_sources"]["port.blood"], digest(self.port.read_bytes()))
        row, = report["functions"]
        self.assertEqual(row["source_sha256"], digest(source.encode()))
        self.assertEqual(row["parameters"], ["x", "y"])
        self.assertEqual(row["python"]["normal_form"], row["blood"]["normal_form"])
        self.assertEqual(row["blood"]["terms"], 3)
        self.assertEqual(row["blood"]["checked_operations"], 2)
        self.assertEqual(row["blood"]["result_interval"], [-4000000, 4000000])

    def test_straight_line_integer_subset(self):
        self.translate('def net(x, y):\n    """Fee."""\n    a = b = x - y\n'
                       '    x += a\n    z: int = -x * 2\n    return +z - b\n'
                       'def fixed(): return -2147483648\n')
        report = self.check("proved")
        self.assertEqual([r["name"] for r in report["functions"]], ["net", "fixed"])
        self.assertEqual(report["functions"][-1]["blood"]["result_interval"], [MIN, MIN])

    def test_counterexample_checks_precedence_and_offset(self):
        old = self.translate("def fee(x, y): return (x + y) * 3\n")
        self.port.write_text(old.replace("((v_x + v_y) * 3i32)", "v_x + v_y * 3i32"))
        row, = self.check("counterexample", low=2, high=42)["functions"]
        example = row["counterexample"]
        x, y = example["inputs"]
        self.assertTrue(2 <= x <= 42 and 2 <= y <= 42)
        self.assertEqual(example["python"], (x + y) * 3)
        self.assertEqual(example["blood"], x + y * 3)
        self.assertNotEqual(example["python"], example["blood"])
        self.port.write_text(old.replace("3i32)", "3i32) + 1i32"))
        row, = self.check("counterexample")["functions"]
        self.assertEqual(row["counterexample"]["blood"], row["counterexample"]["python"] + 1)

    def test_difference_vanishing_at_first_inputs(self):
        old = self.translate("def fee(x, y): return 0\n")
        self.port.write_text(old.replace("0i32", "v_x * (v_x - 1i32) * v_y"))
        row, = self.check("counterexample", low=0, high=5)["functions"]
        self.assertEqual(row["counterexample"], {"inputs": [2, 1], "python": 0, "blood": 2})
        self.check("inconclusive", low=0, high=1)

    def test_intermediate_overflow_even_when_cancelled_or_unused(self):
        old = self.translate("def fee(x): return x\n")
        self.check("proved", low=MIN, high=MAX)
        for body in ("return (v_x + 1i32) - 1i32", "let v_tmp = -v_x\n    return v_x",
                     "let v_tmp = v_x * v_x\n    return v_x"):
            with self.subTest(body=body):
                self.port.write_text(old.replace("return v_x", body))
                self.assertIn("overflow", self.check("inconclusive", low=MIN, high=MAX)["reason"])
                self.check("proved")

    def test_source_overflow_and_bad_domains(self):
        self.translate("def fee(x): return x * x\n")
        self.check("proved", low=0, high=46340)
        self.check("inconclusive", low=0, high=46341)
        for low, high in ((1, 0), (MIN-1, 0), (0, MAX+1), (False, True), (0, 1.5)):
            with self.subTest(low=low, high=high), self.assertRaises(Problem):
                prove(self.out, low=low, high=high)

    def test_affine_bounds_preserve_correlations_without_losing_intermediate_checks(self):
        old = self.translate("def f(x,y): return y - (x - x)\n")
        self.port.write_text(old.replace("(v_y - (v_x - v_x))", "v_y"))
        row, = self.check("proved", low=MIN, high=MAX)["functions"]
        self.assertEqual(row["python"]["result_interval"], [MIN, MAX])
        self.port.write_text(old.replace("(v_x - v_x)", "((v_x + 1i32) - (v_x + 1i32))"))
        self.check("inconclusive", low=MIN, high=MAX)
        self.port.write_text(old.replace("(v_x - v_x)", "(v_y - v_x)"))
        self.check("inconclusive", low=MIN, high=MAX)

    def test_never_ignore_extra_statements_or_unknown_grammar(self):
        old = self.translate("def fee(x): return x\n")
        for change in ("v_x +", "v_x#", "v_x // extra", "v_x; return 1i32", "v_x 1i32",
                       "v_x) + (1i32", "v_x << 0i32", "v_x + 0i64", "v_x + 0.0",
                       "v_x + 2147483648i32", "v_x + 00i32", "v_x + v_missing", "v_x()",
                       "v_x\n    assert(false)", "v_x\rreturn 1i32", "v_x\u2028return 1i32"):
            with self.subTest(change=change):
                self.port.write_text(old.replace("return v_x", "return " + change))
                self.check("unsupported")
        for change in ("return 2i32", "let v_x = 42i32", "v_x = 3i32", "assert(false)", "/*"):
            with self.subTest(change=change):
                self.port.write_text(old.replace("return v_x", change + "\n    return v_x"))
                self.check("unsupported")
        self.port.write_text(old + old)
        self.check("unsupported")

    def test_corrupt_blood_still_returns_a_complete_row(self):
        self.translate("def fee(x): return x\n")
        self.port.write_bytes(b"\xff")
        row, = self.check("unsupported")["functions"]
        self.assertEqual(row["status"], "unsupported")
        self.assertTrue(row["reason"])

    def test_signature_and_package_are_checked(self):
        old = self.translate("def fee(x, y): return x+y\n")
        for token, change in (("v_x: i32", "v_x: i64"), ("-> i32", "-> f64"),
                              ("v_x: i32, v_y: i32", "v_y: i32, v_x: i32"),
                              ('"port_fee"', '"port_other"'), ("fn port_fee", "fn port_missing")):
            with self.subTest(change=change):
                self.port.write_text(old.replace(token, change))
                self.check("unsupported")
        self.port.write_text(old)
        (self.port.parent / "package.blood").write_text('Package { name: "changed" }\n')
        self.check("unsupported")

    def test_edited_blood_cannot_retype_an_example_driven_export(self):
        self.source.write_text("def fee(n, flag): return flag if n < 4 else flag\n")
        lower(self.source, self.out, custom=[dict(function="fee", inputs=[[3, True], [5, False]])])
        original = self.port.read_text()
        self.assertIn("v_flag: bool", original)
        edited = original.replace("bool", "i32")
        for alternative in ("v_flag", "v_flag + 1i32"):
            with self.subTest(alternative=alternative):
                self.port.write_text(edited.replace("else { v_flag }", "else { " + alternative + " }"))
                report = self.check("unsupported")
                self.assertIn("recorded i32 signature", report["reason"])
                self.assertNotIn("case", report)
                self.assertNotIn("counterexample", report["functions"][0])

    def test_recorded_signature_must_match_arity_result_and_examples(self):
        self.source.write_text("def fee(n): return n + 1\n")
        lower(self.source, self.out, custom=[dict(function="fee", inputs=[[3], [5]])])
        self.check("proved")
        manifest = self.out / "translation.json"
        for params, result, hints in (([], "i32", ["i32"]), (["i32"], "bool", ["i32"]),
                                      (["i32"], "i32", ["bool"]), (["bool"], "i32", ["i32"])):
            with self.subTest(params=params, result=result, hints=hints):
                draft = load(manifest)
                draft.pop("generator", None)  # Also check older, unsealed reports.
                draft["files"][0]["functions"][0].update(params=params, result=result)
                draft["hints"]["fee"] = hints
                save(manifest, draft)
                self.assertIn("recorded i32 signature", self.check("unsupported")["reason"])

    def test_check_original_without_running_it(self):
        marker = self.root / "unexpected"
        self.translate(f'open({str(marker)!r}, "w").close()\ndef f(n): return n+2\n')
        self.check("proved")
        self.assertFalse(marker.exists())
        self.source.write_text("def f(n): return n+1\n")
        self.check("stale")
        self.source.unlink()
        self.check("stale")

    def test_selection_does_not_prove_unrelated_functions(self):
        self.translate("def a(x): return x << 1\ndef b(x): return x + 1\n")
        report = self.check("unsupported")
        self.assertEqual([r["status"] for r in report["functions"]], ["unsupported", "proved"])
        self.assertEqual(len(self.check("proved", function="b")["functions"]), 1)
        self.check("unsupported", function="missing")

    def test_specialization_backtracks_for_small_domains(self):
        old = self.translate("def f(x,y): return 0\n")
        self.port.write_text(old.replace("0i32", "v_y * (v_y - 1i32) + v_x"))
        row, = self.check("counterexample", low=0, high=1)["functions"]
        self.assertEqual(row["counterexample"], {"inputs": [1, 0], "python": 0, "blood": 1})

    def test_simultaneous_assignment_uses_previous_values(self):
        old = self.translate("def f(x,y):\n    x,y = y,x\n    return x-y\n")
        self.check("proved")
        self.port.write_text(old.replace("v_y = next_y", "v_y = next_x"))
        row, = self.check("counterexample")["functions"]
        x, y = row["counterexample"]["inputs"]
        self.assertEqual(row["counterexample"]["python"], y-x)
        self.assertEqual(row["counterexample"]["blood"], 0)

    def test_selection_in_a_module_with_other_control_flow(self):
        old = self.translate("def choose(x):\n    if x:\n        return 7\n    return 0\n"
                             "def fee(x): return 2*x\n")
        self.check("proved", function="fee")
        self.check("unsupported", function="choose")
        self.port.write_text(old.replace('"port_choose"', '"port_fee"'))
        self.check("unsupported", function="fee")

    def test_multiple_files_and_stale_sibling(self):
        self.source.write_text("def fee(n): return n+1\n")
        second = self.root / "rates.py"
        second.write_text("def rate(x): return 2*x\n")
        lower(self.root, self.out)
        self.assertEqual(len(self.check("proved")["functions"]), 2)
        self.check("proved", function="rate")
        self.source.write_text("def fee(n): return n+2\n")
        self.check("stale", function="rate")

    def test_missing_or_duplicated_exports_cannot_hide_a_difference(self):
        old = self.translate("def a(n): return n+1\ndef b(n): return n+2\n")
        self.port.write_text(old.replace("2i32", "3i32"))
        self.check("counterexample")
        path = self.out / "translation.json"
        draft = load(path)
        # Legacy drafts lack the generator fingerprint. Check the package too.
        draft.pop("generator", None)
        rows = draft["files"][0]["functions"]
        rows[1] = rows[0]
        save(path, draft)
        self.check("unsupported")
        rows.pop()
        draft["exports"] = draft["emitted"] = 1
        save(path, draft)
        self.check("unsupported")

    def test_preserve_primary_symbol_after_directory_grows(self):
        self.source.write_text("def fee(n): return n+1\n")
        first = self.root / "first"
        lower(self.root, first)
        (self.root / "rates.py").write_text("def rate(n): return 2*n\n")
        self.assertEqual(sync(first, destination=self.out)["status"], "written")
        report = self.check("proved")
        self.assertIn("port_fee", [row["symbol"] for row in report["functions"]])

    def test_incomplete_selection_requires_explicit_scope(self):
        self.source.write_text("def fee(n): return n+1\n")
        lower(self.source, self.out, functions=("fee", "missing"))
        self.check("unsupported")
        self.check("proved", function="fee")

    def test_replacement_during_proof_is_stale(self):
        old = self.translate("def fee(n): return n+1\n")
        compare = proof._compare
        manifest = self.out / "translation.json"
        for path in (self.source, manifest, self.port, self.port.parent / "package.blood"):
            for delete in (True, False):
                with self.subTest(file=path.name, delete=delete):
                    self.port.write_text(old if delete else old.replace("1i32", "2i32"))
                    before = path.read_bytes()

                    def edit(*args):
                        compare(*args)
                        self.assertEqual(args[0]["status"], "proved" if delete else "counterexample")
                        if delete:
                            path.unlink()
                        else:
                            path.write_bytes(b"corrupt")

                    with patch.object(proof, "_compare", edit):
                        report = self.check("stale")
                    self.assertEqual(report["functions"], [])
                    self.assertNotIn("case", report)
                    path.write_bytes(before)

    def test_legacy_paths_must_be_relative_and_canonical(self):
        self.translate("def fee(n): return n+1\n")
        manifest = self.out / "translation.json"
        draft = load(manifest)
        draft.pop("generator", None)
        for name in (str(self.source), "subfolder/../fees.py", "./fees.py"):
            with self.subTest(name=name):
                draft["files"][0]["path"] = name
                save(manifest, draft)
                self.check("unsupported")

    def test_symlinked_manifest_or_input_cannot_redirect_proof(self):
        self.translate("def fee(n): return n+1\n")
        for path in (self.source, self.out / "translation.json", self.port):
            with self.subTest(path=path):
                other = path.rename(path.with_suffix(".other"))
                path.symlink_to(other)
                self.check("unsupported")
                path.unlink()
                other.rename(path)

    def test_one_wrong_input_in_the_entire_i32_domain(self):
        old = self.translate("def charge(n):\n    if n < 1000003:\n        return 9\n    return 23\n")
        row, = self.check("proved", low=MIN, high=MAX)["functions"]
        self.assertEqual(row["region_count"], 2)
        self.port.write_text(old.replace(" < ", " <= "))
        failure = self.check("counterexample", low=MIN, high=MAX)
        self.assertEqual(failure["case"], {"function": "charge", "inputs": [[1000003]]})
        row, = failure["functions"]
        self.assertEqual(row["counterexample"], {"inputs": [1000003], "python": 23, "blood": 9})
        self.assertEqual(row["region_count"], 3)
        self.assertEqual(row["regions"][-1]["bounds"], {"n": [1000003, 1000003]})
        self.check("proved", low=MIN, high=1000002)
        self.check("proved", low=1000004, high=MAX)

    def test_split_at_thresholds_from_both_sources_and_both_parameters(self):
        old = self.translate("def cost(n,zone):\n    if n == 0:\n        return 0\n"
                             "    elif zone != 2:\n        return n\n    else:\n        return n+n\n")
        # Different guard order. At n == 0 the two polynomials agree only there.
        self.port.write_text(old[:old.index("    if ")] +
                             "    if (2i32 == v_zone) {\n        return v_n * 2i32\n    }\n    return v_n\n}\n")
        row, = self.check("proved", low=-4, high=4)["functions"]
        self.assertEqual(row["region_count"], 9)
        for n in range(-4, 5):
            for zone in range(-4, 5):
                boxes = [r["bounds"] for r in row["regions"]]
                self.assertEqual(sum(b["n"][0] <= n <= b["n"][1] and
                                     b["zone"][0] <= zone <= b["zone"][1] for b in boxes), 1)
        with patch.object(proof, "_MAX_REGIONS", 8):
            self.assertIn("regions", self.check("inconclusive")["reason"])
        self.port.write_text(old.replace("v_zone != 2i32", "v_zone != 3i32"))
        failure = self.check("counterexample", low=-4, high=4)
        example = failure["functions"][0]["counterexample"]
        n, zone = example["inputs"]
        self.assertNotEqual(n, 0)
        self.assertIn(zone, (2, 3))
        self.assertEqual(example["python"], n * (2 if zone == 2 else 1))
        self.assertEqual(example["blood"], n * (2 if zone == 3 else 1))

    def test_threshold_partitions_cover_i32_once_for_both_operand_orders(self):
        import ast
        import operator

        ops = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
               ">": operator.gt, ">=": operator.ge}
        for token, predicate in ops.items():
            for k in (MIN, MIN+1, -1, 0, 1, MAX-1, MAX):
                for reverse in (False, True):
                    with self.subTest(token=token, k=k, reverse=reverse):
                        literal = "std.i32.MIN" if k == MIN else f"{k}i32"
                        cond = f"{k} {token} x" if reverse else f"x {token} {k}"
                        guard = f"{literal} {token} v_x" if reverse else f"v_x {token} {literal}"
                        block = ast.parse(f"def f(x): return 1 if {cond} else 0").body[0].body
                        port = ["if (" + guard + ") {", "return 1i32", "}", "return 0i32"]
                        pieces = proof.regions(block, port, ["v_x"], {"x": (MIN, MAX)}, proof._expression)
                        cursor = MIN
                        for box, py, blood in pieces:
                            a, b = box["x"]
                            self.assertEqual(a, cursor)
                            self.assertLessEqual(a, b)
                            for x in {a, b, min(b, max(a, k))}:
                                expected = int(predicate(k, x) if reverse else predicate(x, k))
                                self.assertEqual((py.value, blood.value), (expected, expected))
                            cursor = b+1
                        self.assertEqual(cursor, MAX+1)

    def test_guarded_overflow_and_fallthrough(self):
        old = self.translate("def safe(n):\n    if n == -2147483648:\n        return 42\n    return -n\n"
                             "def narrow(n):\n    if n >= -46340:\n        if n <= 46340:\n"
                             "            return n*n\n        return 0\n    return 1\n"
                             "def tier(n):\n    if n < -2:\n        return -5\n    elif n > 4:\n"
                             "        return 7\n    return n+1\n")
        self.check("proved", low=MIN, high=MAX)
        self.port.write_text(old.replace("== std.i32.MIN", "< std.i32.MIN"))
        self.assertIn("overflow", self.check("inconclusive", low=MIN, high=MAX)["reason"])
        self.port.write_text(old.replace("<= 46340i32", "<= 46341i32"))
        self.assertIn("overflow", self.check("inconclusive", low=MIN, high=MAX)["reason"])
        self.port.write_text(old.replace("-5i32", "-4i32"))
        self.assertNotIn("case", self.check("counterexample", function="tier"))

    def test_guarded_inline_and_unsupported_branches(self):
        old = self.translate("def special(n): return n if 0 >= n else 2\n")
        self.check("proved", low=MIN, high=MAX)
        self.port.write_text(old.replace("0i32 >= v_n", "0i32 > v_n"))
        self.assertEqual(self.check("counterexample")["case"]["inputs"], [[0]])
        for before, after in (
                ("0i32 >= v_n", "v_n > v_n"), ("0i32 >=", "v_n * 2i32 >="),
                ("{ 2i32 }", "{ v_bad }"), ("{ 2i32 }", "{ extra() }"),
                ("{ 2i32 }", "{ 2i32 } + 5i32"), ("{ 2i32 }", "{ 2i32 } else { 3i32 }"),
                ("{ 2i32 }", "{ 2i32 } //"), ("{ 2i32 }", "{ 2i32 } ) (")):
            with self.subTest(after=after):
                self.port.write_text(old.replace(before, after))
                self.check("unsupported", low=-10, high=-1)

    def test_do_not_ignore_missing_or_extra_guarded_statements(self):
        old = self.translate("def f(x):\n    if x == 0:\n        return 1\n    return x\n")
        for replacement in ("", "    return v_x\n    return 0i32\n", "    assert(true)\n    return v_x\n",
                            "    if (v_x > 7i32) {\n        return v_x\n    }\n"):
            self.port.write_text(old.replace("    return v_x\n", replacement))
            self.check("unsupported")
        self.port.write_text(old.replace("    }\n    return v_x",
                                         "    } else {\n        return v_x\n    }\n    return v_x"))
        self.check("unsupported")

    def test_inconclusive_region_cannot_hide_a_later_counterexample(self):
        old = self.translate("def f(x): return x*(x-1) if x < 2 else 1\n")
        self.port.write_text(old[:old.index("    return")] + "    return 0i32\n}\n")
        self.check("inconclusive", low=0, high=1)
        self.assertEqual(self.check("counterexample", low=0, high=2)["case"]["inputs"], [[2]])

    def test_zero_argument_witness(self):
        old = self.translate("def f(): return 0\n")
        self.port.write_text(old.replace("0i32", "-3i32"))
        row, = self.check("counterexample")["functions"]
        self.assertEqual(row["counterexample"], {"inputs": [], "python": 0, "blood": -3})

    def test_no_unbounded_polynomial_expansion(self):
        self.translate("def f(x):\n" + "    x *= x\n" * 9 + "    return x\n")
        self.assertIn("degree", self.check("inconclusive", low=0, high=1)["reason"])


if __name__ == "__main__":
    unittest.main()
