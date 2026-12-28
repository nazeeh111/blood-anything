"""Sampling tests run without a compiler or external adapters."""
from itertools import product
import math
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, parse, wire
from blood_anything.translate_cases import cases, input_hints


def sample(params, count=64, seed=17, low=-20, high=20):
    batch, = cases({"score": {"params": params}}, count, seed, low, high)
    return batch["inputs"]


class TranslationCases(unittest.TestCase):
    def test_infer_argument_types_across_functions_and_batches(self):
        batches = [
            {"function": "shipping", "inputs": [[4999, False], [7500, False], [0, True]]},
            {"function": "blend", "inputs": [[[], "", 2**32], [[0, 255], "🐟", 0]]},
            {"function": "unit", "inputs": [[]]},
            {"function": "blend", "inputs": [[[128], "e\u0301", -0.0]]},
        ]
        original = wire(batches)
        expected = {"shipping": ["i32", "bool"], "blend": ["bytes", "str", "f64"], "unit": []}
        self.assertEqual(input_hints(batches), expected)
        self.assertEqual(input_hints(batches[::-1]), expected)
        self.assertEqual(wire(batches), original)
        self.assertEqual(input_hints(None), {})
        self.assertEqual(input_hints([{"function": "f", "inputs": [[-2**31], [2**31 - 1]]}]), {"f": ["i32"]})

    def test_inference_rejects_ambiguity_and_invalid_argument_values(self):
        for batches in ([], {}, [None], [{"function": "", "inputs": [[]]}], [{"function": "f"}],
                        [{"function": "f", "inputs": [], "result": 0}],
                        [{"function": "f", "inputs": [[1]]}, {"function": "f", "inputs": [[]]}]):
            with self.subTest(batches=batches), self.assertRaises(Problem):
                input_hints(batches)
        for rows in ([], [0], [[None]], [[{}]], [[1], [True]], [[0.5], ["0.5"]], [[], [1]], [[[]], [""]],
                     [[2**31]], [[-2**31 - 1]], [[float("nan")]], [[float("inf")]], [[2.0**53]],
                     [[[-1]]], [[[256]]], [[[1.5]]], [[[False]]], [["\ud800"]], [[1] * 257]):
            with self.subTest(rows=rows), self.assertRaises(Problem):
                input_hints([{"function": "f", "inputs": rows}])
        with self.assertRaisesRegex(Problem, "f batch 1 row 2 argument 2: inconsistent"):
            input_hints([{"function": "f", "inputs": [[0, True], [0, 1]]}])

    def test_text_encodings_share_unicode_domains_and_probes(self):
        from blood_anything.cases import generate, valid

        expected = sample(["str", "bytes", "str"])
        for kinds in (["utf8", "bytes", "utf16"], ["utf16", "bytes", "str"], ["utf8", "bytes", "utf8"]):
            with self.subTest(kinds=kinds):
                self.assertEqual(sample(kinds), expected)
                domain = dict(type="calls", functions={"score": kinds}, min=-20, max=20)
                prior = {"function": "score", "inputs": expected}
                self.assertTrue(valid(prior, domain))
                new, = generate(domain, 8, 731, [prior])
                self.assertTrue(valid(new, domain))
                self.assertTrue(all(row not in expected for row in new["inputs"]))
                for bad in (True, 42, [12], "\ud800"):
                    self.assertFalse(valid({"function": "score", "inputs": [[bad, [], ""]]}, domain))

    def test_fresh_rows_exclude_recordings_and_regressions_per_function(self):
        from blood_anything.cases import generate, valid

        signatures = {"add": ["i32", "i32"], "distance": ["str", "str"], "weight": ["bytes"]}
        domain = dict(type="calls", functions=signatures, min=-16, max=16)
        prior = cases({name: {"params": types} for name, types in signatures.items()}, 32, 42, -16, 16)
        prior.append({"function": "add", "inputs": [[-5, 12]]})
        fresh = generate(domain, 48, 87, prior)
        self.assertEqual(generate(domain, 48, 87, prior), fresh)
        self.assertNotEqual(generate(domain, 48, 88, prior), fresh)
        self.assertEqual({record["function"] for record in fresh}, signatures.keys())
        for record in fresh:
            self.assertTrue(valid(record, domain))
            known = {wire(row) for group in prior if group["function"] == record["function"]
                     for row in group["inputs"]}
            observed = {wire(row) for row in record["inputs"]}
            self.assertEqual(len(observed), 48)
            self.assertFalse(known.intersection(observed))
        for function, inputs in (("weight", [[[256]]]), ("add", [[True, 4]]), ("add", [[0, 19]]),
                                 ("distance", [["a", 1]]), ("absent", [[]])):
            self.assertFalse(valid(dict(function=function, inputs=inputs), domain))

    def test_no_fresh_claim_when_domain_exhausted(self):
        from blood_anything.cases import generate
        spec = dict(type="calls", functions={"id": ["i32"]}, min=0, max=3)
        prior = [{"function": "id", "inputs": [[1], [2], [0]]}]
        self.assertEqual(generate(spec, 1, 42, prior), [{"function": "id", "inputs": [[3]]}])
        with self.assertRaisesRegex(Problem, "too few unseen rows"):
            generate(spec, 2, 43, prior)

    def test_batch_shape_and_exhaustive_finite_grids(self):
        functions = {"constant": {"params": []}, "score": {"params": ["i32", "u64", "bool"]}}
        first, second = cases(functions, 100, 17, -1, 1)
        self.assertEqual(first, {"function": "constant", "inputs": [[]]})
        self.assertEqual(second["function"], "score")
        grid = product((-1, 0, 1), (0, 1), (False, True))
        self.assertCountEqual(second["inputs"], [list(row) for row in grid])
        self.assertTrue(all(type(row[2]) is bool for row in second["inputs"]))
        self.assertEqual(sample(["bool"]), [[False], [True]])
        self.assertEqual(sample(["i32", "u32"], low=3, high=3), [[3, 3]])

    def test_signed_edges_and_asymmetric_probes(self):
        rows = sample(["i32", "i32"], count=16)
        for pair in [(-20, -20), (20, 20), (-20, 20), (20, -20), (0, 0), (-1, -1), (1, 1)]:
            self.assertIn(list(pair), rows)
        self.assertEqual(len({wire(row) for row in rows}), 16)
        self.assertTrue(all(2 <= n <= 9 for row in sample(["i32", "i64"], low=2, high=9)
                            for n in row))

    def test_json_and_integer_width_limits(self):
        safe = 2**53 - 1
        rows = sample(["i32", "u32", "i64", "u64"], low=-safe, high=safe)
        widths = [(-2**31, 2**31 - 1), (0, 2**32 - 1), (-safe, safe), (0, safe)]
        for column, limits in zip(zip(*rows), widths):
            self.assertTrue(all(type(v) is int for v in column))
            self.assertEqual((min(column), max(column)), limits)
        with self.assertRaisesRegex(Problem, "u32"):
            sample(["u32"], low=-8, high=-1)

    def test_reproducible_mixed_inputs_roundtrip(self):
        kinds = ["bool", "bytes", "f64", "u32"]
        rows = sample(kinds)
        self.assertEqual(wire(rows), wire(parse(wire(rows))))
        self.assertEqual(len({wire(row) for row in rows}), 64)
        self.assertEqual(wire(rows), wire(sample(kinds)))
        self.assertNotEqual(wire(rows), wire(sample(kinds, seed=18)))
        _, more = cases({"other": {"params": ["i32"]}, "score": {"params": kinds}},
                        64, 17, -20, 20)
        self.assertEqual(wire(rows), wire(more["inputs"]))
        flags, buffers, numbers, _ = zip(*rows)
        self.assertTrue(all(type(v) is bool for v in flags))
        self.assertIn([], buffers)
        self.assertIn([255], buffers)
        self.assertTrue(any(0 in buf and 255 in buf for buf in buffers))
        self.assertTrue(all(type(n) is int and 0 <= n <= 255 for buf in buffers for n in buf))
        self.assertTrue(all(type(v) is float and math.isfinite(v) and -20 <= v <= 20 for v in numbers))
        self.assertTrue(any(not v.is_integer() for v in numbers))
        self.assertEqual({math.copysign(1, v) for v in numbers if v == 0}, {-1, 1})

    def test_near_exhaustion_and_singletons(self):
        self.assertEqual(len(set(map(tuple, sample(["i32"], count=999, low=1, high=1000)))), 999)
        self.assertEqual({wire(row) for row in sample(["f64"], low=0, high=0)}, {b"[0.0]", b"[-0.0]"})
        safe = 2**53 - 1
        self.assertEqual(sample(["f64"], low=safe - 1, high=safe), [[float(safe - 1)], [float(safe)]])

    def test_raw_text_and_asymmetric_unicode_pairs(self):
        rows = sample(["str", "str"], count=32)
        for pair in (["", ""], ["", "a"], ["a", ""], ["a\0b", "ab"],
                     ["é", "e\u0301"], ["e\u0301", "é"], ["😀", "😀x"]):
            self.assertIn(pair, rows)
        self.assertEqual(len({wire(row) for row in rows}), 32)
        self.assertEqual(rows, parse(wire(rows)))
        self.assertEqual(rows, sample(["str", "str"], count=32))
        self.assertNotEqual(rows, sample(["str", "str"], count=32, seed=18))
        texts = [s for row in rows for s in row]
        self.assertIn(" \t\r\n", texts)
        self.assertTrue({0, 1, 31, 32, 33, 64} <= {len(s) for s in texts})
        self.assertTrue(all(len(s.encode("utf-32-le")) == len(s) * 4 <= 256 for s in texts))

    def test_text_with_other_arguments_and_exact_wire_budget(self):
        args = {"score": {"params": ["str", "bytes", "str", "i32"]}}, 32, 17, 0, 0
        batch, = cases(*args)
        rows = batch["inputs"]
        self.assertTrue(all(type(a) is type(b) is str and isinstance(buf, list) and n == 0
                            for a, buf, b, n in rows))
        self.assertIn(("é", "e\u0301"), [(a, b) for a, _, b, _ in rows])
        size = len(wire([batch]))
        with patch("blood_anything.translate_cases.LIMIT", size):
            self.assertEqual(cases(*args), [batch])
        with patch("blood_anything.translate_cases.LIMIT", size - 1), self.assertRaises(Problem):
            cases(*args)

    def test_wire_budget_includes_all_batches(self):
        functions = {"one": {"params": ["bytes"]}, "two": {"params": ["bool"]}}
        args = functions, 8, 17, -1, 1
        size = len(wire(cases(*args)))
        with patch("blood_anything.translate_cases.LIMIT", size):
            self.assertEqual(len(cases(*args)), 2)
        with patch("blood_anything.translate_cases.LIMIT", size - 1), self.assertRaises(Problem):
            cases(*args)

    def test_reject_invalid_specs_counts_and_bounds(self):
        for spec in ({}, {"f": {}}, {"f": {"params": ["object"]}}, {"f": {"params": [{}]}},
                     {"f": {"params": ["bool"] * 257}}):
            with self.subTest(spec=spec), self.assertRaises(Problem):
                cases(spec, 8, 0, -1, 1)
        for options in (dict(count=0), dict(count=True), dict(count=10001), dict(seed=1.5),
                        dict(low=22), dict(high=2**53), dict(low=False)):
            with self.subTest(options=options), self.assertRaises(Problem):
                sample(["i32"], **options)
