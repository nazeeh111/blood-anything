"""Rust tuple structs keep their positional shape across translation and replay."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.rust_model import lower_records
from blood_anything.rust_wire import blood_dispatch, encode, probes, rust_program
from blood_anything.translate import lower_snippet


QUOTES = """#[derive(Copy, Clone)]
pub struct Cents(pub i64);
#[derive(Copy, Clone)]
pub struct Quote(pub Cents, pub bool);
impl Cents {
    pub fn add(&mut self, delta: i64) {
        self.0 = self.0.wrapping_add(delta);
    }
}
impl Quote {
    pub fn new(cost: i64) -> Self { Self(Cents(cost), false) }
    pub fn amount(&self) -> i64 { self.0.0 }
    pub fn paid(self) -> Self { Self { 1: true, ..self } }
}
pub fn charge(mut total: Cents, delta: i64) -> Quote {
    total.add(delta);
    Quote(total, true)
}
"""
BATCHES = [
    dict(function="Cents__add", inputs=[[[2**63 - 1], 1], [[-2**63], -1], [[11], -9]]),
    dict(function="Quote__new", inputs=[[-3], [0], [2**63 - 1]]),
    dict(function="Quote__amount", inputs=[[[[-42], False]], [[[8], True]]]),
    dict(function="Quote__paid", inputs=[[[[3], False]], [[[-7], True]]]),
    dict(function="charge", inputs=[[[7], -8], [[2**63 - 1], 2]]),
]


class RustTupleRecords(unittest.TestCase):
    def test_constructor_receiver_and_nested_access(self):
        model = lower_records(QUOTES, "quotes.rs")
        self.assertEqual([f.reason for f in model.functions], [""] * 5)
        add, new, amount, paid, charge = model.functions
        self.assertIn("field0: Cents", model.declarations)
        self.assertIn("v_self.field0 = (v_self.field0).wrapping_add(v_delta)", add.code)
        self.assertIn("Quote { field0: Cents { field0: v_cost }, field1: false }", new.code)
        self.assertIn("v_self.field0.field0", amount.code)
        self.assertIn("Quote { field1: true, field0: v_self.field0 }", paid.code)
        self.assertIn("port_Cents__add(mut v_total, v_delta)", charge.code)
        self.assertEqual(charge.calls, {"Cents__add"})

    def test_selected_function_keeps_its_method_dependency(self):
        _, report, files = lower_snippet("quotes.rs", QUOTES.encode(), functions=["charge"], custom=BATCHES[-1:])
        self.assertEqual((report["kind"], report["emitted"], report["exports"]), ("module", 2, 1))
        self.assertFalse(report["partial"])
        self.assertIn("pub fn port_Cents__add", files["port.blood"])
        self.assertIn("let result = port_charge(arg0, arg1)", files["wire.blood"])
        self.assertNotIn('out.push("Cents__add")', files["wire.blood"])

    def test_replay_observes_positional_values_and_mutation(self):
        model = lower_records(QUOTES, "quotes.rs")
        self.assertEqual(encode(model, "Cents__add", [[2**63 - 1], 1]), "0 9223372036854775807 1\n")
        self.assertEqual(encode(model, "Quote__amount", [[[-42], False]]), "2 -42 0\n")
        self.assertEqual(probes(model)["Quote__paid"][0], "3 0 0\n")
        rust, blood = rust_program(model, QUOTES), blood_dispatch(model)
        for code in (rust, blood):
            self.assertIn('" 0="', code)
            self.assertIn('" 1="', code)
            self.assertEqual(code.count('" self"'), 1)
        self.assertIn("let arg0 = Quote(Cents(", rust)
        self.assertIn("result.0.0.to_string()", rust)
        self.assertIn("arg0.0.to_string()", rust)
        self.assertIn("std.text.push_i64(mut out, result.field0.field0)", blood)
        self.assertIn("std.text.push_i64(mut out, arg0.field0)", blood)

    def test_nested_named_and_tuple_fields_do_not_alias(self):
        model = lower_records("""
            pub struct Entry { field0: Tag, units: Count }
            struct Tag(pub(crate) bool);
            struct Count(pub u32, i64,);
            fn read(e: Entry) -> i64 { e.units . 1 }
            fn mark(e: Entry) -> bool { e.field0.0 }
            fn bad(e: Entry) -> bool { e.0.0 }
            fn wrong(e: Entry) -> bool { e.field0.field0 }
        """, "mixed.rs")
        read, mark, bad, wrong = model.functions
        self.assertIn("v_e.units.field1", read.code)
        self.assertIn("v_e.field0.field0", mark.code)
        self.assertIn("unknown Rust field Entry.0", bad.reason)
        self.assertIn("unknown Rust field Tag.field0", wrong.reason)
        self.assertEqual(encode(model, "read", [{"units": [2**32 - 1, -3], "field0": [True]}]),
                         "0 1 4294967295 -3\n")

    def test_reject_wrong_arity_and_nested_input_types(self):
        model = lower_records(QUOTES, "quotes.rs")
        for value in ([3, False], [[], False], [[1, 2], True], [[True], True], [[3], 0],
                      [[2**63], False], [[3]], [[3], True, False], {"field0": [3], "field1": False}):
            with self.subTest(value=value), self.assertRaises(Problem):
                encode(model, "Quote__paid", [value])

    def test_no_approximation_of_shadowed_unsupported_or_invalid_shapes(self):
        model = lower_records("""
            struct Price(i64);
            struct Unit();
            struct Generic<T>(T);
            struct Ref<'a>(&'a i64);
            struct Recursive(Recursive);
            struct Number { x: i64 }
            fn empty() -> Price { Price() }
            fn many() -> Price { Price(1, 2) }
            fn other() -> Price { Price(false) }
            fn shadow(Price: i64) -> Price { Price(4) }
            fn unknown(p: Price) -> i64 { p.1 }
            fn wrong(p: Price) -> i64 { p.00 }
            fn bad(p: Price) -> Price { Price { 0: 3, 0: 1 } }
            fn immutable(p: Price) -> Price { p.0 += 3; p }
            fn ctor() -> Number { Number(1) }
            fn unit() -> Unit { Unit() }
            fn recursive(x: Recursive) -> i64 { 0 }
            fn valid(x: i64) -> i64 { Price(x).0 }
        """, "shapes.rs")
        self.assertEqual(set(model.records), {"Price", "Number"})
        self.assertEqual([m.name for m in model.functions if m.code], ["valid"])
        self.assertTrue(all(m.reason for m in model.functions[:-1]))
        self.assertIn("wrong field count for Price (expected 1, got 0)", model.functions[0].reason)
        self.assertIn("shadow", model.functions[3].reason)

    def test_drop_and_conditional_fields_block_copying(self):
        model = lower_records("""
            struct Audit(i64);
            impl Drop for Audit { fn drop(&mut self) { println!("drop"); } }
            struct Vary(#[cfg(debug_assertions)] bool, i64);
            struct Parent(Audit);
            fn read(x: Parent) -> i64 { x.0.0 }
            fn other(x: Vary) -> i64 { x.0 }
        """, "conditions.rs")
        self.assertEqual(model.records, {})
        self.assertTrue(all(m.reason for m in model.functions))


if __name__ == "__main__":
    unittest.main()
