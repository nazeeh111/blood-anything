"""The public benchmark must be reproducible without installing either CLI."""
from pathlib import Path
import runpy
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import comparison_tasks as challenge


class ComparisonTasks(unittest.TestCase):
    def test_held_out_rows_are_distinct_and_in_order(self):
        seed = [[0], [1]]
        make = lambda inputs: challenge._task(
            "numbers", "external", {"n.py": "x"}, "n.py", "double", seed, inputs, lambda n: 2 * n
        )
        task = make([[i] for i in range(50) for _ in range(2)])
        self.assertEqual(task.probe, [[i] for i in range(2, 34)])
        self.assertEqual(task.expected, list(range(0, 68, 2)))
        self.assertEqual(seed, [[0], [1]])
        with self.assertRaisesRegex(ValueError, "insufficient distinct cases"):
            make([[3]] * 40)

    def test_error_precedence_and_priority(self):
        self.assertEqual(challenge._reserve(-1, 0, False), {"err": "missing stock"})
        self.assertEqual(challenge._reserve(0, -1, True), {"err": "invalid quantity"})
        self.assertEqual(challenge._reserve(10, 11, False), {"err": "out of stock"})
        self.assertEqual(challenge._reserve(11, 11, False), {"err": "quota"})
        self.assertEqual(challenge._reserve(11, 11, True), {"ok": 0})

    def test_shop_utf16_and_exact_cli_output(self):
        for args, amount in (([], 795), (["🙂🙂🙂a"], 795), (["🙂🙂🙂🙂"], 0),
                             (["guest", "freeship"], 795), (["guest", "FREESHIP"], 0)):
            self.assertEqual(challenge._shop(args), {"stdout": f"{amount}\n", "stderr": "", "exit": 0})

    def test_distance_counts_python_codepoints(self):
        path = challenge.ROOT / "examples/distance/upstream/levenshtein_distance.py"
        original = runpy.run_path(str(path))["levenshtein_distance_optimized"]
        for a, b in (("é", "e\u0301"), ("", "🙂"), ("kitten", "sitting"), ("🙂a", "a🙂")):
            self.assertEqual(challenge._distance(a, b), original(a, b))

    def test_c_signed_remainder_and_loop_increment(self):
        self.assertEqual(challenge._loop(0, 9), 0)
        self.assertEqual(challenge._loop(2, 9), -2)
        self.assertEqual(challenge._loop(3, 9), -2)
        self.assertEqual(challenge._loop(5, 9), -8)
