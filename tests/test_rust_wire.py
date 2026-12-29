"""Exercise the Rust/Blood stdio protocol on independent source examples."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem
from blood_anything.process import payload
from blood_anything.rust_model import Method, Model, lower_records
from blood_anything.rust_wire import blood_program, encode, probes, rust_program
from blood_anything.translate_emit import emit
from blood_anything.translate_rust import parse

SOURCE = """
enum Route { Tram = 7, Rail = 19 }
struct Meter { units: i64, visits: u64 }
impl Meter {
    fn empty() -> Self { Self { units: 0, visits: 0 } }
    fn record(&mut self, change: i64) {
        self.units += change;
        self.visits += 1;
    }
    fn mean(&self) -> Option<i64> {
        if self.visits == 0 { None } else { Some(self.units / self.visits as i64) }
    }
}
fn toll(fares: &[i64], route: Route) -> Result<i64, i64> {
    let mut total: i64 = 0;
    for fare in fares { total += *fare; }
    match route { Route::Tram => Ok(total), Route::Rail => Err(total) }
}
fn direction(route: Route) -> Route { route }
"""


class RustWire(unittest.TestCase):
    def setUp(self):
        self.model = lower_records(SOURCE, "fares.rs")
        self.assertEqual([fn.reason for fn in self.model.functions], [""] * 5)

    def test_full_width_fields_in_declaration_order(self):
        meter = {"visits": 2**64 - 1, "units": -(2**63)}
        call = encode(self.model, "Meter__record", [meter, 2**63 - 1])
        self.assertEqual(payload(call, "stdio"),
                         b"1 -9223372036854775808 18446744073709551615 9223372036854775807\n")
        self.assertEqual(encode(self.model, "Meter__empty", []), "0\n")
        self.assertEqual(encode(self.model, "toll", [[], "Rail"]), "3 0 19\n")
        self.assertEqual(encode(self.model, "toll", [[-1, 2, 0], 7]), "3 3 -1 2 0 7\n")

    def test_records_variants_and_mutations_observe_the_actual_call(self):
        blood = blood_program(self.model)
        rust = rust_program(self.model, SOURCE)
        self.assertTrue(rust.startswith(SOURCE))
        self.assertTrue(blood.startswith(self.model.declarations))
        for call in ("crate::Meter::empty()", "arg0.record(arg1)", "arg0.mean()",
                     "crate::toll(&arg0, arg1)", "crate::direction(arg0)"):
            self.assertEqual(rust.count(call), 1)
        for call in ("port_Meter__empty()", "port_Meter__record(mut arg0, arg1)",
                     "port_Meter__mean(arg0)", "port_toll(arg0.view_of(), arg1)", "port_direction(arg0)"):
            self.assertIn(call, blood)
        for program, call in ((blood, "port_Meter__record(mut arg0, arg1)"), (rust, "arg0.record(arg1)")):
            start = program.index(call)
            self.assertLess(start, program.index('" self"', start))
            self.assertLess(program.index("arg0.units", start), program.index("arg0.visits", start))
            for tag in (" Some", " None", " Ok", " Err", " Route.Tram", " Route.Rail"):
                self.assertIn(f'"{tag}"', program)
        self.assertIn("7 => Route.Tram", blood)
        self.assertIn("19 => Route::Rail", rust)
        self.assertIn("std.text.push_u64(mut out, arg0.visits)", blood)
        self.assertIn("std.text.push_i64(mut out, arg0.units)", blood)
        self.assertIn("std.sys.Stdio.write_out", blood)

    def test_float_record_and_bool_keep_signed_zero_and_exact_bits(self):
        source = """
            struct Signal { voltage: f64, enabled: bool }
            impl Signal { fn copy(self) -> Self { self } }
        """
        model = lower_records(source, "signal.rs")
        self.assertEqual(encode(model, "Signal__copy", [{"voltage": -0.0, "enabled": True}]),
                         "0 9223372036854775808 1\n")
        self.assertEqual(encode(model, "Signal__copy", [{"voltage": 1.0, "enabled": False}]),
                         "0 4607182418800017408 0\n")
        for program in (rust_program(model, source), blood_program(model)):
            self.assertIn("from_bits(", program)
            self.assertIn("result.voltage.to_bits()", program)
            self.assertIn("if result.enabled", program)

    def test_scalar_byte_and_slice_keep_distinct_blood_types(self):
        source = "fn pick(xs: &[u8], x: u8) -> u8 { x }"
        fn, = parse(source, "selection.rs")
        body = emit(fn, {fn.name: fn}, {fn.name: "port_pick"}, "rust")
        model = Model(functions=[Method("pick", [("xs", "bytes"), ("x", "u8")], "", "u8", 1, body)])
        self.assertEqual(encode(model, "pick", [b"\x00\xff", 128]), "0 2 0 255 128\n")
        self.assertIn("port_pick(arg0.view_of(), arg1.to_u32())", blood_program(model))
        self.assertIn("Vec.with_capacity<u8>", blood_program(model))
        self.assertIn("crate::pick(&arg0, arg1)", rust_program(model, source))

    def test_probes_are_reproducible_bounded_and_skip_refusals(self):
        self.model.functions.insert(0, Method("rejected", [], "", "()", 1, reason="unsupported"))
        calls = probes(self.model, 20, seed=12)
        self.assertNotIn("rejected", calls)
        self.assertEqual(calls, probes(self.model, 20, seed=12))
        self.assertNotEqual(calls, probes(self.model, 20, seed=13))
        self.assertEqual(calls["Meter__empty"], ["0\n"])
        self.assertEqual(calls["Meter__mean"][0], "2 0 0\n")
        self.assertEqual(calls["toll"][:2], ["3 0 7\n", "3 1 1 19\n"])
        self.assertCountEqual(calls["direction"], ["4 7\n", "4 19\n"])
        self.assertNotIn("rejected", blood_program(self.model))
        for i, lines in enumerate(calls.values()):
            self.assertEqual(len(lines), len(set(lines)))
            for line in lines:
                self.assertTrue(line.startswith(str(i)))
                self.assertTrue(line.endswith("\n"))
                self.assertTrue(all(abs(int(word)) <= 31 for word in line.split()))

    def test_invalid_calls_do_not_become_zero_or_the_first_variant(self):
        for name, args in [
            ("missing", []), ("Meter__empty", [1]), ("Meter__mean", [{"units": 1}]),
            ("Meter__mean", [{"units": 1, "visits": -1}]),
            ("Meter__mean", [{"units": 1, "visits": 2**64}]),
            ("Meter__mean", [{"units": -(2**63) - 1, "visits": 1}]),
            ("toll", [[True], "Rail"]), ("toll", [[], "Ferry"]), ("direction", [0]),
        ]:
            with self.subTest(name=name, args=args), self.assertRaises(Problem):
                encode(self.model, name, args)
        with self.assertRaises(Problem):
            blood_program(Model())
        self.assertIn("if cursor != tokens.len()", blood_program(self.model))
        self.assertIn("if tokens.next().is_some()", rust_program(self.model, SOURCE))


if __name__ == "__main__":
    unittest.main()
