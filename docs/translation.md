# Translate source to Blood

`blood-anything translate` writes an editable Blood package without changing the
original. Start in a fresh directory with the [CLI on your PATH](install.md).
Save this as `maths.py`.

```python
def gcd(a: int, b: int) -> int:
    while b != 0:
        a, b = b, a % b
    return abs(a)
```

```sh
blood-anything translate maths.py draft
cat draft/port/port.blood
blood-anything translate maths.py tested --verify --target both --strict
```

The first command only reads and translates source. Add `--check` to run
`blood check` without calling the original. **Use `--verify` only on trusted
code.** It runs the original and the compiled port repeatedly. The default
target is `native`. Choose `wasm` or `both` with the [Wasm toolchain and
Node](install.md#compile-ports). Use `--compiler PATH` to select Blood.
Each translation needs a new destination, given positionally or with `--out`.
The default is `blood-port`.

## Select files and functions

```sh
blood-anything translate src draft-py --language python -f score -f normalize
blood-anything translate Cargo.toml draft-rs --json
```

A directory scan skips hidden entries, symlinks and common build and dependency
directories. Repeat `--language` to include several languages. Pass `Cargo.toml`
directly to select Rust sources in the root package and in-tree workspace
members, respecting `members` and `exclude` patterns. Discovery skips each
crate's root `build.rs` and never invokes Cargo. It does not resolve dependencies
or expand macros.

By default the translator considers every recognized function and exports public
ones. Repeat `-f` or `--function` to export specific source names and include
their local helpers. A blocked helper blocks its callers. Narrow the source to
one file if several modules define the same name.

## Read the result

Open `translation.json` for source hashes, locations, generated filenames,
symbols, calls and reasons for skipped bodies. `emitted` counts function bodies,
including helpers. `exports` counts callable entry points. Check `partial`,
`blocked`, `unreadable` and `missing` even when a comparison passed.

* `emitted` means Blood source was written. `checked` means Blood accepted it.
* `sampled` means the selected exports agreed on the recorded inputs for each
  requested target. Untested inputs and unobserved effects remain unchecked.
* `blocked` means no body was emitted or a requested check failed.
  `incomplete` means verification or checking has no final verdict.

Partial output can exit successfully. Add `--strict` to exit 2 on any partial
result. A missing requested name, no emitted bodies or a setup error also exits
2. A comparison mismatch exits 1 and reports the reduced failing request.

## Choose inputs

Verification generates up to 32 distinct rows per export with seed 42.
`--count` accepts 1 through 10,000. Use `--seed`, `--min` and `--max` to change
the sample. Numeric bounds default to −16 through 16 inclusive. For functions
with input constraints, supply valid calls explicitly.

```sh
printf '%s\n' '{"function":"gcd","inputs":[[54,24],[-21,14],[0,0]]}' > cases.jsonl
blood-anything translate maths.py replay --verify --cases cases.jsonl
```

Each JSON Lines record names one unambiguous export and gives a nonempty batch
of positional argument lists. Include every selected export. The response is
one result per row in order, here `[6,7,0]`. A single byte-array argument uses
an extra level of nesting, as in `{"function":"weight","inputs":[[[0,255]],[[]]]}`.

## Edit and replay

After editing `tested/port/port.blood`, rebuild and compare against the saved
inputs. Keep the original source and generated caller in place.

```sh
plan=tested/blood-anything.json
blood-anything verify --plan "$plan"
blood-anything audit --plan "$plan"
request='{"function":"gcd","inputs":[[54,24],[-21,14],[0,0]]}'
printf '%s\n' "$request" | blood-anything run --plan "$plan" --mode shadow
printf '%s\n' "$request" | blood-anything run --plan "$plan" --mode blood --target wasm
printf '%s\n' "$request" | blood-anything run --plan "$plan" --mode original
```

`audit` checks saved evidence against current files without rerunning the code.
Use it for the latest result after edits. `translation.json` describes the
initial translation. For multiple callable modules, repeat verification and
audit for each `files[].plan` relative to the output directory.

Shadow mode runs both implementations and returns the original answer. Use it
only for pure calls. A discrepancy disables the port until verification passes
again. Switch back with `--mode original`, the default for each request.

## What fits

Start with functions that return one scalar and use local arithmetic, branches,
loops and direct helper calls. The common types are `i32`, `u32`, `i64`, `u64`,
`bool` and `f64`, plus read-only byte inputs where supported. Keep intermediates
within their types, indices in bounds and divisors nonzero. JSON calls need
finite numbers with magnitude at most 2⁵³ − 1 and byte values from 0 to 255.

| Language | Useful inputs | Examples outside the subset |
| --- | --- | --- |
| Python | `int` and untyped parameters default to `i32`, `float`, `bytes` | Decorators, default arguments, comprehensions |
| JavaScript | Named exports, integer parameters, byte loops | Async functions, dynamic property calls |
| TypeScript | `number` parameters use `i32`, `boolean`, `Uint8Array` | Union parameters, generic functions |
| Go | `int` uses `i64`, `[]byte`, `range` | Maps, multiple return values |
| Rust | Fixed-width numbers, `&[u8]`, tail expressions | Generic functions, mutable slices |
| C | Integer functions, counted loops | Pointer parameters, conditional compilation inside a body |
| C++ | Free functions, fixed-width scalars | Overloads, default arguments |

To reproduce the [seven-module example](../scripts/translations.py) from a
checkout, run `python3 scripts/translations.py`. One shared build produced
12 bodies and 10 public exports. The 320 inputs matched on each of native
and Wasm. `--static` checks generation counts alone.
