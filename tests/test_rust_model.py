"""Record lowering is independent of field names and declaration order."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.rust_model import lower_records
from blood_anything.translate_rust import parse


BUILDER = """#[derive(Copy, Clone)]
pub struct Quote { pub cents: i64, pub active: bool }
impl Quote {
    pub fn adjust(&mut self, fee: i64) { self.cents = self.cents.wrapping_add(fee); }
    pub fn with_fee(mut self, mut fee: i64) -> Self {
        fee = fee.wrapping_add(1);
        self.adjust(fee);
        self.active = true;
        self
    }
}
pub fn checkout(mut quote: Quote, fee: i64) -> i64 {
    quote = quote.with_fee(fee);
    quote.cents
}
pub fn changed(quote: Quote, fee: i64) -> bool {
    let active = quote.with_fee(fee).active;
    active && !quote.active
}
"""


def methods(source):
    return {f.name: f for f in lower_records(source, "state.rs").functions}


class RustModel(unittest.TestCase):
    def test_consuming_builder_mutates_copies_and_keeps_the_callers_receiver(self):
        from blood_anything.rust_wire import blood_dispatch, rust_program

        source = BUILDER
        model = lower_records(source, "price.rs")
        self.assertEqual([f.reason for f in model.functions], [""] * 4)
        adjust, builder, checkout, changed = model.functions
        self.assertEqual((adjust.receiver, builder.receiver), ("&mut self", "mut self"))
        self.assertIn("port_Quote__with_fee(arg_self: Quote, arg_fee: i64) -> Quote", builder.code)
        self.assertIn("let v_self: Quote = arg_self", builder.code)
        self.assertIn("let v_fee: i64 = arg_fee", builder.code)
        self.assertIn("port_Quote__adjust(mut v_self, v_fee)", builder.code)
        self.assertIn("let v_quote: Quote = arg_quote", checkout.code)
        self.assertIn("v_quote = port_Quote__with_fee(v_quote, v_fee)", checkout.code)
        self.assertIn("port_Quote__with_fee(v_quote, v_fee).active", changed.code)
        rust, blood = rust_program(model, source), blood_dispatch(model)
        self.assertIn("let result = arg0.with_fee(arg1)", rust)
        self.assertIn("let result = port_Quote__with_fee(arg0, arg1)", blood)
        # Only adjust borrows the original record mutably.
        self.assertEqual((rust.count('" self"'), blood.count('" self"')), (1, 1))

    def test_mutable_parameter_scope_and_refusals(self):
        fns = methods("""
            struct Meter { value: i64 }
            impl Meter {
                fn wrong(&self) { self.value = 1; }
                fn reused(mut self, n: i64) -> Self { self = Self { value: n }; self }
                fn local(mut self, mut q: i64) -> i64 {
                    let q = self.value;
                    q = 9;
                    q
                }
                fn slice(mut self, mut rows: &[i64]) -> Self { self }
                fn invalid(n: i64, mut self) -> i64 { n }
                fn duplicate(mut self, mut mut q: i64) -> Self { self }
                fn borrowed(mut &self) -> i64 { self.value }
            }
        """)
        self.assertEqual({n for n, f in fns.items() if f.code}, {"Meter__reused"})
        self.assertIn("v_self = Meter { value: v_n }", fns["Meter__reused"].code)
        self.assertIn("mutable", fns["Meter__local"].reason)
        self.assertIn("mutable slice", fns["Meter__slice"].reason)

    def test_immutable_slice_iterators_share_the_direct_value_loop(self):
        for binding, source, item in (
                ("x", "xs", "*x"), ("&x", "xs.iter()", "x"), ("x", "xs.iter()", "*x"),
                ("x", "xs.into_iter()", "*x"), ("x", "xs.iter().copied()", "x"),
                ("x", "xs.iter().cloned()", "x"), ("x", "xs.into_iter().copied()", "x")):
            with self.subTest(binding=binding, source=source):
                fn = methods(f"""
                    pub fn sum(xs: &[i64]) -> i64 {{
                        let mut n: i64 = 0;
                        for {binding} in {source} {{ n = n.wrapping_add({item}); }}
                        n
                    }}
                """)["sum"]
                self.assertFalse(fn.reason, fn.reason)
                self.assertIn("for v_x in v_xs {", fn.code)
                self.assertIn("v_n = (v_n).wrapping_add(v_x)", fn.code)
                self.assertFalse(fn.calls)

    def test_slice_loop_does_not_elide_invalid_or_effectful_methods(self):
        for binding, source, item in (
                ("x", "xs.iter()", "x"), ("&x", "xs.iter()", "*x"),
                ("x", "xs.iter().cloned()", "*x"), ("&x", "xs.iter().copied()", "x"),
                ("x", "xs.iter().copied().cloned()", "x"), ("x", "xs.copied()", "x"),
                ("x", "xs.iter_mut()", "*x"), ("x", "xs.iter(1)", "*x"),
                ("x", "xs.iter().copied(1)", "x"), ("x", "xs.iter().rev()", "*x"),
                ("x", "n.iter()", "*x")):
            with self.subTest(binding=binding, source=source, item=item):
                fns = methods(f"""
                    fn bad(xs: &[i64]) -> i64 {{
                        let mut n: i64 = 0;
                        for {binding} in {source} {{ n = n.wrapping_add({item}); }}
                        n
                    }}
                    fn sibling(xs: &[i64]) -> i64 {{ 1 }}
                """)
                self.assertTrue(fns["bad"].reason, fns["bad"].code)
                self.assertFalse(fns["bad"].code)
                self.assertTrue(fns["sibling"].code)

    def test_local_trait_can_change_slice_iteration(self):
        fns = methods("""
            mod ext {
                pub trait Head<'a> { fn iter(self) -> std::slice::Iter<'a, i64>; }
                impl<'a> Head<'a> for &'a [i64] {
                    fn iter(self) -> std::slice::Iter<'a, i64> { self[..1].iter() }
                }
            }
            use ext::Head;
            fn ambiguous(xs: &[i64]) -> i64 {
                let mut n: i64 = 0;
                for x in xs.iter() { n += *x; }
                n
            }
            fn direct(xs: &[i64]) -> i64 {
                let mut n: i64 = 0;
                for x in xs { n += *x; }
                n
            }
        """)
        self.assertIn("ambiguous Rust slice iterator", fns["ambiguous"].reason)
        self.assertTrue(fns["direct"].code)

    def test_record_updates_inherit_in_order_from_the_right_binding(self):
        fns = methods("""
            pub struct State { pub hits: i64, pub visits: u64, pub active: bool }
            impl State {
                pub fn bump(self, delta: i64) -> Self {
                    Self { hits: self.hits.wrapping_add(delta), ..self }
                }
                pub fn disable(&self) -> Self { Self { active: false, ..*self } }
            }
            pub fn update(old: State, visits: u64) -> State { State { visits, ..old } }
            fn reset(old: State) -> State {
                let old = State { active: true, ..old };
                State { visits: 0, hits: 2, ..old }
            }
        """)
        self.assertEqual([f.reason for f in fns.values()], [""] * 4)
        self.assertIn("hits: (v_self.hits).wrapping_add(v_delta), visits: v_self.visits, active: v_self.active",
                      fns["State__bump"].code)
        self.assertIn("State { active: false, hits: v_self.hits, visits: v_self.visits }",
                      fns["State__disable"].code)
        self.assertIn("State { visits: v_visits, hits: v_old.hits, active: v_old.active }", fns["update"].code)
        self.assertIn("State { visits: 0u64, hits: 2i64, active: v_old_2.active }", fns["reset"].code)

    def test_record_updates_refuse_effects_wrong_types_and_borrowed_moves(self):
        fns = methods("""
            struct Point { x: i64, y: i64 }
            struct Pair { x: i64, y: i64 }
            struct Boxed { point: Point, flag: bool }
            impl Boxed {
                fn duplicate(&self) -> Self { Self { flag: true, ..*self } }
            }
            impl Point {
                fn borrowed(&self) -> Self { Self { x: 0, ..self } }
                fn mutable(&mut self) -> Self { Self { x: 0, ..*self } }
            }
            fn wrong(old: Pair) -> Point { Point { x: 1, ..old } }
            fn unknown(old: Point) -> Point { Point { z: 1, ..old } }
            fn computed(old: Point) -> Point { Point { x: 1, ..make(old) } }
            fn trailing(old: Point) -> Point { Point { ..old, x: 1 } }
            fn repeated(old: Point) -> Point { Point { x: 1, x: 2, ..old } }
            fn deref(old: Point) -> Point { Point { x: 1, ..*old } }
            fn caller(old: Pair) -> Point { wrong(old) }
            fn valid(old: Boxed) -> Boxed { Boxed { flag: false, ..old } }
        """)
        self.assertEqual([name for name, fn in fns.items() if fn.code], ["valid"])
        self.assertEqual(len(fns), 11)
        self.assertIn("inherited scalar", fns["Boxed__duplicate"].reason)
        self.assertIn("dependency", fns["caller"].reason)
        self.assertIn("point: v_old.point", fns["valid"].code)

    def test_struct_paths_fields_and_forward_calls(self):
        source = """
            pub fn sample(a: f64, b: f64) -> f64 { Ray::from(a, b).energy() }
            #[derive(Clone, Copy)]
            struct Ray { pub amplitude: f64, phase: f64 }
            impl Ray {
                fn from(phase: f64, amplitude: f64) -> Self { Self { phase, amplitude } }
                fn energy(self) -> f64 { self.project(self) }
                fn project(self, r: Self) -> f64 {
                    self.amplitude * r.amplitude - self.phase * r.phase
                }
                fn shift(&self, by: f64) -> Ray {
                    Ray { amplitude: self.amplitude, phase: self.phase + by }
                }
            }
            fn unrelated(v: i32) -> i32 { v / 2 }
        """
        model = lower_records(source, "state.rs")
        self.assertEqual(list(model.records["Ray"].items()), [("amplitude", "f64"), ("phase", "f64")])
        self.assertIn("pub struct Ray", model.declarations)
        self.assertEqual([f.reason for f in model.functions], [""] * 5)
        sample, make, energy, project, shift = model.functions
        self.assertIn("port_Ray__energy(port_Ray__from(v_a, v_b))", sample.code)
        self.assertEqual(sample.calls, {"Ray__from", "Ray__energy"})
        self.assertEqual(energy.calls, {"Ray__project"})
        self.assertEqual((project.calls, project.origin, project.scalar), (set(), "", False))
        self.assertEqual((make.owner, make.receiver, make.result, make.line), ("Ray", "", "Ray", 6))
        self.assertIn("Ray { phase: v_phase, amplitude: v_amplitude }", make.code)
        self.assertEqual(project.params, [("self", "Ray"), ("r", "Ray")])
        self.assertEqual((project.receiver, shift.receiver), ("self", "&self"))
        self.assertIn("port_Ray__project(v_self, v_self)", energy.code)
        self.assertIn("v_self.phase + v_by", shift.code)

    def test_mutable_receiver_and_slice_loop(self):
        source = """
            struct Ledger { net: i64, seen: u64 }
            impl Ledger {
                fn empty() -> Self { Self { net: i64::MAX, seen: 0 } }
                fn record(&mut self, amount: i64) {
                    if amount < self.net { self.net = amount; }
                    self.seen += 1;
                }
                fn value(&self) -> Option<i64> {
                    if self.seen == 0 { None } else { Some(self.net / self.seen as i64) }
                }
            }
            fn total(rows: &[i64]) -> i64 {
                let mut state = Ledger::empty();
                for row in rows { state.record(*row); }
                state.value().unwrap_or(-4)
            }
            fn signed(rows: &[i64]) -> i64 {
                let mut net: i64 = 0;
                for &row in rows { net -= row; }
                net
            }
            fn unsafe_ratio(a: i64, b: i64) -> Result<i64, i64> {
                if b == 0 { Err(-10) } else { Ok(a / b) }
            }
        """
        fns = methods(source)
        self.assertEqual([f.reason for f in fns.values()], [""] * 6)
        self.assertIn("9223372036854775807i64", fns["Ledger__empty"].code)
        record = fns["Ledger__record"]
        self.assertEqual((record.params[0], record.receiver, record.result),
                         (("self", "Ledger"), "&mut self", "()"))
        self.assertIn("mut v_self: Ledger", record.code)
        self.assertIn("v_self.net = v_amount", record.code)
        self.assertIn("v_self.seen + 1u64", record.code)
        self.assertIn("return .None", fns["Ledger__value"].code)
        self.assertIn("return .Some((v_self.net / (v_self.seen).to_i64()))", fns["Ledger__value"].code)
        total = fns["total"]
        self.assertEqual(total.params, [("rows", "&[i64]")])
        self.assertIn("v_rows: [i64]", total.code)
        self.assertIn("port_Ledger__record(mut v_state, v_row)", total.code)
        self.assertIn("port_Ledger__value(v_state).unwrap_or(-4i64)", total.code)
        self.assertIn("v_net - v_row", fns["signed"].code)
        ratio = fns["unsafe_ratio"]
        self.assertEqual(ratio.result, "Result<i64,i64>")
        self.assertIn(".Err(-10i64)", ratio.code)
        self.assertIn(".Ok((v_a / v_b))", ratio.code)

    def test_enum_discriminants_and_exhaustive_match(self):
        source = """
            enum Phase { Cold = -3, Warm, Hot = 0x10, Done }
            impl Phase {
                fn start() -> Self { Self::Cold }
                fn rank(&self, k: i64) -> i64 {
                    match self {
                        Self::Cold => 0,
                        Phase::Warm => { k }
                        Phase::Hot => 2 * k,
                        _ => 5,
                    }
                }
            }
            fn incomplete(p: Phase) -> i64 { match p { Phase::Cold => 1 } }
            fn wrong(p: Phase) -> i64 { match p { Phase::Nope => 1, _ => 2 } }
            fn repeated(p: Phase) -> i64 { match p { Phase::Hot => 1, Phase::Hot => 2, _ => 3 } }
        """
        model = lower_records(source, "phase.rs")
        self.assertEqual(model.enums, {"Phase": {"Cold": -3, "Warm": -2, "Hot": 16, "Done": 17}})
        start, rank, *blocked = model.functions
        self.assertIn("return Phase.Cold", start.code)
        self.assertIn("match v_self", rank.code)
        self.assertIn(".Hot => (2i64 * v_k)", rank.code)
        self.assertTrue(all(f.reason and not f.code for f in blocked))
        self.assertEqual(len(blocked), 3)

    def test_unit_calls_in_loops_and_nonfinal_branches_fall_through(self):
        fns = methods("""
            struct Bank { units: i64 }
            impl Bank {
                fn add(&mut self, k: i64) { self.units += k; }
                fn ingest(&mut self, seed: bool, xs: &[i64]) {
                    if seed { self.add(1) }
                    for x in xs { self.add(*x) }
                    self.add(-1);
                }
            }
            fn sum(xs: &[i64]) -> i64 {
                let mut total = 0;
                for &x in xs { total += x; }
                total
            }
        """)
        self.assertEqual([f.reason for f in fns.values()], [""] * 3)
        code = fns["Bank__ingest"].code
        self.assertEqual(code.count("port_Bank__add(mut v_self,"), 3)
        self.assertNotIn("return", code)
        self.assertIn("let v_total: i64 = 0i64", fns["sum"].code)

    def test_refusals_are_local_and_propagate_to_callers(self):
        source = """
            struct Stamp { sec: i64 }
            impl Stamp {
                fn read(&self) -> i64 { self.sec }
                fn wrong_field(&self) -> i64 { self.units }
                fn wrong_type(self) -> bool { self.sec }
                fn missing() -> Self { Stamp {} }
                fn extra() -> Self { Stamp { sec: 1, ns: 3 } }
                fn duplicate() -> Self { Stamp { sec: 1, sec: 2 } }
                fn add(&mut self, n: i64) { self.sec += n; }
                fn immutable(&self) { self.sec = 1; }
                fn bad_call(&self) { self.add(1); }
                fn bad_args(&mut self) { self.add(false); }
                fn wrong_count(&mut self) { self.add(); }
                #[cfg(unix)] fn conditional(self) -> i64 { 4 }
            }
            fn chain(s: Stamp) -> i64 { s.wrong_field() }
            fn bad_slice(xs: &[i64]) -> i64 {
                let mut s = Stamp { sec: 0 };
                for x in xs { s.add(x); }
                s.sec
            }
            fn caller() -> i64 { chain(Stamp { sec: 1 }) }
            fn indirect() -> i64 { caller() }
            fn ok(s: Stamp) -> i64 { s.read().wrapping_add(2) }
        """
        fns = methods(source)
        self.assertEqual({name for name, f in fns.items() if not f.reason},
                         {"Stamp__read", "Stamp__add", "ok"})
        self.assertTrue(all(bool(f.reason) != bool(f.code) for f in fns.values()))
        self.assertIn("mutable", fns["Stamp__immutable"].reason)
        self.assertIn("expected i64", fns["bad_slice"].reason)
        self.assertIn("dependency", fns["indirect"].reason)
        self.assertIn("wrapping_add(2i64)", fns["ok"].code)

    def test_unsupported_types_and_shadowed_tags_are_not_reinterpreted(self):
        source = """
            struct Crate<T> { inner: T }
            enum Count { One(i64), Many }
            struct Lock { key: String }
            struct Clock { hour: u32 }
            fn stale(c: Count) -> i64 { 1 }
            fn generic(c: Crate<i64>) -> i64 { c.inner }
            fn unsupported(k: Lock) -> i64 { 0 }
            fn current(c: Clock) -> u32 { c.hour }
            fn tag() -> Option<i64> { Some(1) }
            use other::Some;
        """
        model = lower_records(source, "lock.rs")
        self.assertEqual(model.records, {"Clock": {"hour": "u32"}})
        self.assertFalse(model.enums)
        self.assertEqual([f.name for f in model.functions if f.code], ["current"])
        self.assertIn("shadowed", model.functions[-1].reason)

    def test_no_model_domains_do_not_replace_scalar_lowering(self):
        model = lower_records(r"""
            // struct Fake { x: i64 }
            const DATA: &str = r#"impl Fake { fn test() {} }"#;
            fn double(x: i32) -> i32 { x * 2 }
            fn opt(x: i32) -> Option<i32> { Some(x) }
            fn digest(data: &[u8]) -> u64 { data.len() as u64 }
        """, "scalar.rs")
        self.assertEqual((model.functions, model.declarations), ([], ""))

    def test_compound_update_reads_the_field_after_rhs_effects(self):
        fns = methods("""
            struct Foo { x: i64 }
            enum Action { Run, Skip }
            impl Foo {
                fn inc(&mut self) -> i64 { self.x += 1; 2 }
                fn bumped(&mut self, a: Action) {
                    self.x += self.inc();
                    self.x -= match a { Action::Run => self.inc(), _ => 0 };
                }
            }
        """)
        code = fns["Foo__bumped"].code
        self.assertIn("let rhs: i64 = port_Foo__inc(mut v_self)\n    v_self.x = (v_self.x + rhs)", code)
        self.assertIn("let rhs_2: i64 = (match v_a", code)
        self.assertEqual(code.count("port_Foo__inc("), 2)
        self.assertIn("v_self.x = (v_self.x - rhs_2)", code)

    def test_no_copy_of_a_borrowed_mutable_receiver(self):
        fns = methods("""
            struct Meter { n: i64 }
            enum Action { Run, Skip }
            impl Meter {
                fn bump(&mut self) { let mut alias = self; alias.n += 1; }
                fn route(&mut self, a: Action) {
                    let mut alias = match a { Action::Run => self, _ => self };
                    alias.n = 0;
                }
                fn valid(&mut self) { let mut other = Meter { n: self.n }; other.n += 1; }
            }
        """)
        for name in ("Meter__bump", "Meter__route"):
            self.assertIn("alias", fns[name].reason)
            self.assertFalse(fns[name].code)
        self.assertTrue(fns["Meter__valid"].code)

    def test_unrelated_bindings_never_receive_a_returned_names_width(self):
        fn = methods("fn f(xs: &[i64]) -> i64 { let n = 1 << 31; let n = n as i64; n }")["f"]
        self.assertIn("let v_n: i32 =", fn.code)
        self.assertIn("let v_n_2: i64 =", fn.code)

    def test_shadowed_types_and_globs_block_only_untrusted_shapes(self):
        source = """
            struct Count { n: i64 }
            impl Count { fn inc(&self) -> i64 { self.n.wrapping_add(1) } }
            struct Other { n: u32 }
            fn value(v: Other) -> u32 { v.n }
        """
        for suffix in ("type i64 = i8;", "type r#i64 = i8;", "use small::i8 as i64;",
                       "use small::{nested::{i8 as i64}};", "use {small::i64};", "use small::*;"):
            with self.subTest(suffix=suffix):
                fns = methods(source + suffix)
                self.assertIn("shadowed Rust type i64", fns["Count__inc"].reason)
                self.assertEqual(bool(fns["value"].code), "*" not in suffix)
        self.assertTrue(methods(source + "use small::i64 as width;")["Count__inc"].code)

    def test_drop_stops_copy_lowering_and_propagates(self):
        for trait in ("Drop", "std::ops::Drop", "Custom"):
            source = """
                struct Log { value: i64 }
                struct Pure { value: i64 }
                fn consume(log: Log) -> i64 { log.value }
                fn entry() -> i64 { consume(Log { value: 1 }) }
                fn read(p: Pure) -> i64 { p.value }
                impl TRAIT for Log { fn drop(&mut self) { println!("bye"); } }
            """.replace("TRAIT", trait)
            model = lower_records(source, "sample.rs")
            self.assertNotIn("Log", model.records)
            self.assertEqual([f.name for f in model.functions if f.code], ["read"])
            self.assertIn("Drop", model.functions[0].reason)

    def test_record_can_call_an_available_scalar_helper(self):
        source = """
            struct Cost { n: i32 }
            fn output(v: Cost) -> i32 { inc(v.n) }
            fn inc(t: i32) -> i32 { t + 1 }
        """
        model = lower_records(source, "cost.rs", scalars=parse(source, "cost.rs"))
        self.assertEqual([f.name for f in model.functions], ["output"])
        self.assertIn("port_inc(v_v.n)", model.functions[0].code)
        self.assertEqual(model.functions[0].calls, {"inc"})
        self.assertIn("unknown Rust function", methods(source)["output"].reason)

    def test_narrow_helper_result_is_not_a_wide_integer_operand(self):
        for narrow in ("i8", "u8", "i16", "u16"):
            source = """
                struct Cost { n: i32 }
                fn output(v: Cost) -> i64 { (!byte(v.n)) as i64 }
                fn byte(t: i32) -> BYTE { 1 }
            """.replace("BYTE", narrow)
            model = lower_records(source, "cost.rs", scalars=parse(source, "cost.rs"))
            self.assertFalse(model.functions[0].code)

    def test_nested_destructor_is_still_global(self):
        for wrapper in ("mod nested { IMPL }", "fn nested() { IMPL }",
                        "macro_rules! lifecycle { () => { IMPL }; }"):
            source = "struct Log { x:i64 } fn consume(v: Log) -> i64 { v.x }" + wrapper.replace(
                "IMPL", 'impl Drop for Log { fn drop(&mut self) { println!("bye"); } }')
            self.assertIn("Drop", methods(source)["consume"].reason)

    def test_record_fields_resolve_forward_and_reject_cycles(self):
        model = lower_records("""
            #[derive(Copy,Clone)]
            struct Reading { p: Point, k: Kind }
            #[derive(Copy,Clone)]
            enum Kind { Cold, Hot }
            #[derive(Copy,Clone)]
            struct Point { x: i64, y: i64 }
            fn read(r: Reading) -> i64 {
                match r.k { Kind::Cold => r.p.x, Kind::Hot => r.p.y }
            }
            fn make(p: Point, k: Kind) -> Reading { Reading { p, k } }
            struct A { b: B }
            struct B { a: A }
            struct Wrapper { inner: A }
            fn cycle(w: Wrapper) -> i32 { 1 }
        """, "sample.rs")
        self.assertEqual(model.records["Reading"], {"p": "Point", "k": "Kind"})
        self.assertEqual(set(model.records), {"Reading", "Point"})
        read, make, cycle = model.functions
        self.assertIn("v_r.p.x", read.code)
        self.assertIn("Reading { p: v_p, k: v_k }", make.code)
        self.assertFalse(cycle.code)
        self.assertNotIn("Wrapper", model.declarations)

    def test_bound_expanded_fields_before_building_recursive_probes(self):
        source = "struct N0 { value: i64 }" + "".join(
            f"struct N{i} {{ a: N{i-1}, b: N{i-1} }}" for i in range(1, 50))
        model = lower_records(source + "fn oversized(v: N49) -> i64 { 1 }", "large.rs")
        self.assertIn("N8", model.records)
        self.assertNotIn("N9", model.records)
        self.assertFalse(model.functions[0].code)
