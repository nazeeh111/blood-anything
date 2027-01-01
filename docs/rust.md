# Translate Rust to Blood

Use `translate` with a standalone Rust file to port concrete data types and
methods. Use `Cargo.toml` for a workspace of scalar functions. Both paths
write editable Blood with source locations, and verification runs Rust as the
reference. Drafting reads source without running Cargo or the compiler.

## Check a method that changes state

Save as `meter.rs`.

```rust
pub struct Meter {
    pub units: i64,
    pub visits: u64,
}

impl Meter {
    pub fn record(&mut self, change: i64) {
        self.units += change;
        self.visits += 1;
    }

    pub fn mean(&self) -> Option<i64> {
        if self.visits == 0 { None } else { Some(self.units / self.visits as i64) }
    }
}
```

```sh
blood-anything translate meter.rs draft --strict
cat draft/port/port.blood
blood-anything verify draft --target both
blood-anything status draft --agent
```

Install [Blood, Clang, Node and the Wasm tools](install.md#compile-ports)
and `rustc` for verification. Select `--target native` to omit Wasm.
The two implementations receive the same typed calls. `record` returns
nothing, so the check includes **every field after the call**. The result
of `mean` distinguishes `None` from `Some(0)`.

To specify the receiver and arguments yourself, supply a new draft with
one batch per selected operation. A record uses a JSON object with all fields.
An enum accepts a variant name or its discriminant. Byte and integer slices
use arrays. Use `Owner__method` for associated functions.

```sh
cat > calls.jsonl <<'JSONL'
{"function":"Meter__record","inputs":[[{"units":10,"visits":4},-7]]}
{"function":"Meter__mean","inputs":[[{"units":0,"visits":0}],[{"units":-7,"visits":2}]]}
JSONL
blood-anything translate meter.rs tested --verify --cases calls.jsonl
```

### What changes when a method takes ownership?

With `mut self`, the method updates its local value. With `&mut self`, the
caller observes the changed fields. For example, a consuming builder can
call a borrowing helper before returning the updated record.

```rust
#[derive(Copy, Clone)]
pub struct Quote { pub cents: i64, pub active: bool }

impl Quote {
    pub fn adjust(&mut self, fee: i64) {
        self.cents = self.cents.wrapping_add(fee);
    }

    pub fn with_fee(mut self, fee: i64) -> Self {
        self.adjust(fee);
        self.active = true;
        self
    }
}
```

Structured modules also accept `mut` on named, by-value parameters. Mutable
slice bindings are still unsupported. Run `python3 scripts/check_migration.py builders`
to check the return, the caller's original copy and wraparound on both targets.

### Keep tuple structs and newtypes

Tuple fields keep their position. For example, a call to `price` below
accepts `[[[-3],false]]` as its single argument row and returns `-3`.

```rust
pub struct Cents(pub i64);
pub struct Quote(pub Cents, pub bool);

pub fn price(q: Quote) -> i64 { q.0.0 }
```

Blood uses named fields such as `field0`. The replay interface uses arrays in
Rust declaration order. Constructors, updates and mutable receivers are
covered by `python3 scripts/check_migration.py tuples`. Generic tuple structs,
tuple destructuring and unnamed tuple types remain unsupported.

### Inspect generated files

In a `module` draft, `types.blood` contains declarations, `port.blood` holds
the editable operations, and `wire.blood` handles calls. Each line starts
with a numeric operation ID from `translation.json`. Arguments follow in
declaration order. Slices start with a length and floats travel as IEEE bit
patterns. The observers preserve full-width integers. One process can handle
many calls. The reported sample count checks one response per operation
invocation. Module operations use this command interface, separate from
the scalar library's C exports.

Try a [replay of nested data and mutations](../scripts/check_migration.py)
with `python3 scripts/check_migration.py module`. Only execute trusted sources.

## Translate a Cargo workspace

```sh
blood-anything translate Cargo.toml draft -f total --strict
blood-anything verify draft
blood-anything sync draft --out updated
```

The [three-crate example](../tests/test_cargo_oracle.py) follows a renamed
dependency to a helper that imports its own path dependency. Selecting `total`
brings in all three bodies. Only `total` is exposed to callers. Verification
builds local Rust libraries in dependency order with `rustc --extern`.
Manifests and source hashes protect the replay. After a source change, `sync`
reports affected callers and can write a new, unverified draft while preserving
nonconflicting edits. If nothing changed, the original draft remains current.

The [workspace replay](../scripts/check_migration.py) also tests a flat
group of named imports across crates. The call to `adjust` reaches both
`price` and `tax`, including the local alias.

```rust
use unit_cost::{price, tax as levy};

pub fn adjust(x: i32) -> i32 { price(x) + levy(x) }
```

## Iterate over borrowed integers

```rust
pub fn total(xs: &[i64]) -> i64 {
    let mut n: i64 = 0;
    for x in xs.iter().copied() {
        n = n.wrapping_add(x);
    }
    n
}
```

For a shared slice, `iter()` and `into_iter()` yield references. Use
`*x` to read the value or `for &x` to bind it directly. Adding `.copied()`
or `.cloned()` yields the integer itself. Mutable iterators and custom
iterator methods are outside this subset.

Use `.enumerate()` for byte positions. This example returns the first colon's
offset, or the length if there is no colon.

```rust
pub fn position(data: &[u8]) -> usize {
    for (i, &b) in data.iter().enumerate() {
        if b == b':' { return i; }
    }
    data.len()
}
```

`text.bytes().enumerate()` counts UTF-8 bytes. The colon in `"λ:a"` is
at byte offset 2. A `continue` still advances the index.

Run `python3 scripts/check_migration.py slices workspace sequences` to compare
Rust with native and WebAssembly builds. The slice tests include empty
input and wraparound at both signed 64-bit limits.

## Keep the magnitude of a signed minimum

Rust's `i32::MIN.unsigned_abs()` is `2147483648u32`. Negating the signed
value directly would overflow. Blood Anything translates `unsigned_abs()`
on known `i32` and `i64` receivers, evaluates the receiver once and finishes
the calculation in the unsigned type. Both widths accept `MIN` and `MAX`.

To check the [iterative and recursive digit sums from TheAlgorithms/Rust](https://github.com/TheAlgorithms/Rust/blob/976f1cdcdab3fab85301c38b28c28e6c5c503e9a/src/math/sum_of_digits.rs),
run this in a checkout with a fresh output path.

```sh
python3 scripts/verify_translations.py --rust-digits --out digit-check
```

The command fetches the pinned MIT source, checks its digest, then compares
Rust, native Blood and WebAssembly on 256 signed values per function. An
independent decimal calculation checks the answers. For example, the digits
of `-2147483648` sum to `47`. Separate probes check the unsigned magnitude
and the 64-bit limit. Inspect `digit-check/results.json` for counts and hashes.

## Call a generic helper from concrete Rust

Select the public, concrete wrapper. Blood Anything can specialize a single
integer type parameter when argument types or an explicit `::<i64>` fix the
width. For example, save the following as `discount.rs`.

```rust
fn clamp<T: Ord + Copy>(x: T, low: T, high: T) -> T {
    if x < low { low } else if x > high { high } else { x }
}

pub fn discount(n: i32) -> i32 { clamp(n, -5, 9) }
```

```sh
blood-anything translate discount.rs checked -f discount --strict --verify
```

The resulting package exports `port_discount`. The comparison runs the
original Rust wrapper, including its generic call. Standalone generic exports
remain unsupported. Specialization accepts simple value arguments and pure
expressions using selected comparison or arithmetic bounds. Ambiguous types,
effectful arguments and arbitrary trait implementations need separate work.
[Concrete examples and refusal tests](../tests/test_rust_generics.py)

## What translates automatically?

- Standalone modules support concrete records, nested value fields, fieldless
  enums, inherent methods, shared and mutable receivers, selected slices,
  matches, and selected `Option` and `Result` returns.
- Record updates can inherit fields from a named value, as in
  `State { visits, ..old }`, or use `..self` on a by-value receiver.
  For `..*self` on a shared receiver, inherited fields must be numeric or
  boolean. Computed update bases and moving borrowed records are unsupported.
  Run `python3 scripts/check_migration.py records` to replay all three forms
  against Rust on native Blood and WebAssembly.
- Scalar functions support fixed-width numbers, byte iterators, supported
  `filter`, `map` and `sum` chains, and explicit wrapping addition,
  subtraction and multiplication. Checked Rust builds enable overflow checks.
- Workspace imports cover supported local modules and selected in-tree Cargo
  path dependencies. See [selection rules](translation.md#select-files-and-functions).
- Generic data types, broad trait dispatch, procedural macros, arbitrary borrowed
  graphs, registry resolution and build scripts need separate work. Select
  specific functions with `-f` and inspect every refusal.

Generated probes exercise a bounded set of values. They cannot establish
equivalence over a Rust API or guarantee identical panic behavior. Include your
own boundary cases and the source project's tests before switching callers.
