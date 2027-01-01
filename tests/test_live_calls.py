"""An application's stdout may conceal an incorrect translated return."""
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem, save
from blood_anything.live_calls import _cases, _check_shadow, check_crossings
from tempfile import TemporaryDirectory


class LiveCalls(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "caller").mkdir()
        self.draft = SimpleNamespace(root=self.root)

    def cases(self, runs, param="i32", result="i32"):
        save(self.root / "caller/spec.json", dict(functions={"score": dict(params=[param], result=result)}))
        return _cases(dict(function="score", runs=[
            dict(version=1, calls=len(rows), truncated=False, distinct_lower_bound=len(rows),
                 rows=[dict(args=[a], value=b) for a, b in rows]) for rows in runs]), self.draft)

    def test_distinct_observations_survive_even_when_final_outputs_match(self):
        batch, answers = self.cases([[(100, 9), (200, 3)], [(200, 3), (8, 9)]])
        self.assertEqual(batch, {"function": "score", "inputs": [[100], [200], [8]]})
        self.assertEqual(answers, [9, 3, 9])

    def test_hidden_state_and_lossy_contracts_are_refused(self):
        with self.assertRaisesRegex(Problem, "different results"):
            self.cases([[(3, 8)], [(3, 9)]])
        for case in ([[(3, 3.0)]], [[(False, 0)]], [[(2**32, 8)]]):
            with self.assertRaises(Problem):
                self.cases(case)
        with self.assertRaises(Problem):
            self.cases([[(8, 3)]], result="f64")

    def test_a_matching_aggregate_count_is_not_enough(self):
        data = {"observations": [dict(source="recorded",
                results={"native": {"metrics": {"bridge": {"calls": n}}}}) for n in (1, 9)]}
        check_crossings(dict(calls=[1, 9]), data)
        with self.assertRaisesRegex(Problem, "missed or added"):
            check_crossings(dict(calls=[2, 8]), data)

    def test_shadow_must_cover_the_exact_stream_and_build(self):
        native = "a" * 64
        stream = "7" * 64
        wrong = dict(args=[1002], value=1002)
        bridge = dict(id=native, calls=100, traps=0)
        shadow = dict(version=1, stream_sha256=stream, calls=100, mismatch=wrong, bridge=bridge)
        run = dict(stream_sha256=stream, calls=100, shadow=shadow)
        self.assertEqual(_check_shadow(run, native), wrong)
        for changed in (dict(stream_sha256="1" * 64), dict(calls=99),
                        dict(bridge=dict(bridge, traps=1)), dict(bridge=dict(bridge, calls=99)),
                        dict(bridge=dict(bridge, id="b" * 64)), dict(bridge=dict(bridge, traps=False))):
            with self.subTest(changed=changed), self.assertRaises(Problem):
                _check_shadow(dict(run, shadow=dict(shadow, **changed)), native)


if __name__ == "__main__":
    unittest.main()
