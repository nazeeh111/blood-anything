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

The first command needs no compiler. Add `--check` to run `blood check`
without calling the original. **Use `--verify` only on trusted code.** It runs
both implementations repeatedly. Libraries target `native` by default. Choose
`wasm` or `both` with the [Wasm toolchain and Node](install.md#compile-ports).
Select Blood with `--compiler PATH`. Each output directory must be new.
Give it positionally or with `--out`. The default is `blood-port`.

## Preview a project

```sh
blood-anything translate . --preview
blood-anything translate src draft --preview --agent
blood-anything translate Cargo.toml --preview -f total --json
```

Preview runs the same translation pass as a draft. It reads source and
explicit example files locally without writing the destination, compiling,
or executing the project. It works with an existing destination too.
`--agent` lists up to five entry points with file, line, parameter types and
return type. `--json` includes every function record and the generated
package in `code`. A preview cannot establish that the program will compile,
match its original or run faster.

If a function looks useful, select it by name and drop `--preview` to write
the package. Add `--app` to preview a supported command. Use `--strict`
to make partial coverage exit 2. `--check` and `--verify` require a real draft.

## Translate a Python command

Save this as `fare.py`. The command reads one signed 32-bit decimal integer
and prints one integer followed by a newline.

```python
def fare(stops: int) -> int:
    if stops <= 0:
        return 0
    return 125 + 25 * (stops - 1)


if __name__ == "__main__":
    print(fare(int(input())))
```

```sh
blood-anything translate fare.py fares --app --verify --target both
printf '6\n' | blood-anything run --plan fares/blood-anything.json --mode blood
```

Expect `250`. Use `--app` on one Python file without `-f`. Define pure functions
before the command. The main guard is optional. Print a single integer or
boolean. Use `input()` for text and `int(input())` for signed 32-bit decimal
integers. Use ASCII digits and an optional sign. Pass each input once in read
order. Assigned names may be followed by direct reads. A zero-argument call
also works. Keep arithmetic in signed 32-bit range.

Try a label length check in a fresh project. Python counts `🎤` as one code
point and `👩‍💻` as three. A combining accent also counts separately.

```sh
cat > label.py <<'PY'
def fits(label, limit):
    return len(label) <= limit

print(fits(input(), int(input())))
PY
printf '🎤\n1\n' > trial
blood-anything go --stdin trial -- python3 label.py
blood-anything verify .blood-anything/draft --target both
printf '🎤\n1\n' | blood-anything run --plan .blood-anything/draft/blood-anything.json --mode blood --target wasm
```

Expect `True`. Change `1` to `0` to get `False`. The CLI infers the two argument
types from the input expressions. Use UTF-8 source and pipe UTF-8 text, up to 1 MiB per line.
The reader removes the line feed and keeps spaces, carriage returns and NULs.
Prompts, interactive editing, invalid integers and missing lines are outside
this example's input contract.

Choose `native` or `both` (native and WASI). Custom `--cases` use one JSON
string per run, such as `"🎤\n1\n"`. Apps have an entry point and zero library
exports. [The program tests](../scripts/check_programs.py) wrap an unchanged
[edit-distance function](../examples/distance/upstream/levenshtein_distance.py)
in a three-line spelling check and exercise both builds.

### Pass command-line arguments

Translate a small Python CLI to native Blood and WebAssembly. Save it as
`accept.py` and keep your existing command.

```python
from sys import argv

def accepts(text: str, limit: int) -> bool:
    return len(text) <= limit

if __name__ == "__main__":
    label = argv[1]
    n = int(argv[2])
    print(accepts(label, n))
```

```sh
python3 accept.py 'é🚆' 2
printf '%s\n' '["é🚆","2"]' '["e\u0301","1"]' > args.jsonl
blood-anything translate accept.py draft --app --cases args.jsonl --preview --agent
blood-anything translate accept.py draft --app --cases args.jsonl --target both --verify
blood-anything export draft native-out
blood-anything export draft wasm-out --target wasm
./native-out/app 'é🚆' 2
node wasm-out/wasi.mjs 'é🚆' 2
```

All three commands print `True`. The second case in the file contains a
combining accent, so Python counts two code points and returns `False`.
Use `import sys` with `sys.argv[1]` or `from sys import argv` with `argv[1]`.
Start at slot 1 and read once in order. Text may contain spaces, newlines
and empty strings. Integer slots accept a sign and 1–10 ASCII digits in
signed 32-bit range. All referenced slots are required. Extra arguments are
ignored. Flags, reordered slots, argument mutation, mixing stdin with argv,
and the error behavior of invalid calls are outside the contract.

For a trusted command, [`go --accelerate`](accelerate.md#start-with-a-command)
can choose this boundary automatically. The executable starts directly in
Blood. The original Python file stays in place.

### Call a function from the next file

A Python command can also import a function directly from one sibling
module. This example uses the [unchanged edit-distance function](../examples/distance/upstream/levenshtein_distance.py)
in the repository. Start in a fresh directory with a copy of that file.

```sh
cat > compare.py <<'PY'
import sys
from levenshtein_distance import levenshtein_distance as score
print(score(sys.argv[1], sys.argv[2]))
PY

python3 compare.py kitten sitting
blood-anything translate compare.py draft --app --preview --agent
blood-anything translate compare.py draft --app --verify --target both
blood-anything export draft native-out
./native-out/app kitten sitting
```

Expect `3` from both commands. The preview identifies the real definition
in `levenshtein_distance.py`. `compare.py` remains the executable reference.
[Automatic acceleration](accelerate.md) can also select this boundary with
`blood-anything go --accelerate -- python3 compare.py kitten sitting`.

Use a direct call to one named function imported with `from module import name`.
An alias is fine. The driver can use positional arguments or `input()`.
The sibling can have its own local helpers. Package imports, additional
local modules and import-time work need a separate integration. Use the same
interpreter for the CLI and original with normal script lookup and cache
settings. The verifier checks for package shadows and stale bytecode.
After changing the helper, inspect `blood-anything sync draft --agent`.
A saved regression follows the driver into a compatible update.

## Translate a Node command

The following JavaScript command calls a TypeScript function. Save the two
files in an empty directory with Node 24 and the Blood toolchain on PATH.

```js
// ticket.mjs
import { price } from "./rules.mts"
const id = process.argv[2] ?? ""
const n = Number(process.argv[3] ?? 0)
console.log(price(id, n))
```

```ts
// rules.mts
export function price(id: string, n: number): number {
  return id.startsWith("X-") ? 0 : n + id.length
}
```

```sh
blood-anything go -- node ticket.mjs '𝄞' -7
printf '%s\n' '[]' '["X-","22"]' '["𝄞","-7"]' '["a\nb","2"]' > args.jsonl
blood-anything verify .blood-anything/draft --target both --cases args.jsonl
printf '["é🚆","-1"]' | blood-anything run --plan .blood-anything/draft/blood-anything.json --mode blood --target wasm
```

Expect `2`. JavaScript counts three UTF-16 units in `é🚆`. To generate the
package before running any project code, use
`blood-anything translate ticket.mjs tickets --app`. Either route generates
one package with a file for each translated module.

Use explicit, relative named imports in the entry directory or its children.
Keep modules free of side effects. You can declare synchronous `const` arrow
helpers before reading arguments, including typed arrows in an imported
TypeScript module. Use previously declared bindings in these helpers.
Read positional arguments in order with an empty string or zero default.
For example, these bindings work with `??` or `||`.

```js
const args = process.argv.slice(2)
const label = args[0] || ""
const units = Number(args[1] ?? 0)
console.log(label.length + units)
```

You can also destructure `const [user = "", code = ""] = process.argv.slice(2)`
or skip the executable and script with `const [, , user = ""] = process.argv`.
Numeric slots accept signed decimal integers in the i32 range. Negative
zero is rejected because Node can print its sign. Print one integer or boolean
with `console.log` or `process.stdout.write(String(value) + "\n")`.

Each JSONL test is a complete argument array. The native command accepts those
arguments directly. Blood 0.0.25 does not read the WASI argument table in this
program. The generated Node launcher accepts the same arguments and passes an
array on stdin to the Wasm module. Run `node wasi.mjs arg1 arg2` in the build
directory or supply JSON to the raw Wasm module. Both paths use the same Blood
source. Reproduce the integration checks with
[`python3 scripts/check_programs.py`](../scripts/check_programs.py).

## Select files and functions

```sh
blood-anything translate shop-js draft-js -f charge --strict
blood-anything translate Cargo.toml draft-rs -f total --strict
```

These examples use the [shop sources](../scripts/check_programs.py). Put the
three JavaScript files in `shop-js/`. By default, public functions become exports.
Repeat `-f` or `--function` to export selected names and include their helpers.
A blocked helper blocks its callers. Select the directory containing both
sides of a call. Directory scans skip hidden entries, symlinks and common
dependency and build directories. Repeat `--language` to filter files.

* **Python** resolves `from costs import price as unit_price` when `costs.py`
  sits beside the caller. Use a directory to translate both files. Package
  imports and runtime module loading need a project-specific harness.
* **JavaScript and TypeScript** resolve named relative imports such as
  `import { percent as fee } from "./tax.mjs"`. Include the extension
  (`.js`, `.mjs`, `.ts` or `.mts`). Package imports and dynamic imports
  fall outside this resolver.
* **Rust** resolves declared modules such as `mod prices;` in `lib.rs` or
  `main.rs`. Supply exactly one of `prices.rs` and `prices/mod.rs`. Call
  `crate::prices::discount(n)` or import it with
  `use crate::prices::{cost, discount as rebate};`. A flat group can name
  functions from a sibling module or direct Cargo dependency. Nested groups
  and wildcard imports require explicit names.
  Pass `Cargo.toml` for the root package and in-tree workspace `members`, subject
  to `exclude`. Discovery skips crate-root `build.rs`. Verification uses
  `rustc` directly for [selected in-tree path dependencies](rust.md#translate-a-cargo-workspace),
  including renamed imports. Registry dependencies, build scripts and features
  require separate work. Use a single Rust file for [records and methods](rust.md).

**Checking a module-local JavaScript or TypeScript function** works with
`-f NAME` on Node 24. For a selected internal function the reference caller
uses a Node load hook in an isolated process. It checks the exact module
bytes and adds an in-memory observation at the end of that module, leaving
the file and its export table alone. Public functions still use the module's
real exports. Like all verification, this executes top-level module code.
Run `python3 scripts/check_migration.py local_bindings` to reproduce the
native and WebAssembly checks.

During verification the CLI fingerprints local Python siblings, explicit Node
dependencies (including side-effect imports), in-tree package manifests, Rust
crate sources and compiler-reported local C/C++ headers. Changed dependencies
block saved evidence. Also pin the runtime, installed packages and system
headers in your own environment. Dynamic loading can escape static discovery.

## Read the result

Open `translation.json` for source hashes, locations, generated filenames,
symbols, calls and reasons for skipped bodies. `emitted` counts function bodies,
including helpers. `exports` counts callable entry points. Check `partial`,
`blocked`, `unreadable` and `missing` even when a comparison passed.

* `emitted` means Blood source was written. `checked` means Blood accepted it.
* `sampled` means the exports or application agreed on the recorded inputs for
  each requested target. Untested inputs and unobserved effects remain unchecked.
* `blocked` means no body was emitted or a requested check failed.
  `incomplete` means verification or checking has no final verdict.

Partial output can exit successfully. Add `--strict` to exit 2 on any partial
result. A missing requested name, no emitted bodies or a setup error also exits
2. When a requested name is missing, `translate` preserves the partial draft
and skips both `--check` and `--verify`. Check `available` for exact names,
then retry in a fresh directory. If two modules declare the same name,
select a single source file when it is self-contained.
A `mismatch` exits 1 and reports the reduced failing request.

## Choose library inputs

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

## Infer argument types without running code

An untyped `size(s)` could receive bytes or text. Supply example rows when
drafting to distinguish the two. The following command generates a package
without loading the module. Only the final command executes trusted code.

```sh
printf '%s\n' 'export function size(s, active) { return active ? s.length : 0; }' > size.mjs
printf '%s\n' '{"function":"size","inputs":[["hi",true]]}' > example.jsonl
blood-anything translate size.mjs text-port --cases example.jsonl --agent
printf '%s\n' '{"function":"size","inputs":[["😀",true],["hi",false]]}' > new.jsonl
blood-anything verify text-port --cases new.jsonl --target both --agent
```

Expect `[2, 0]` from the two calls. JavaScript counts UTF-16 code units. Python
counts Unicode code points. Go string length and Rust `str.len()` count UTF-8
bytes. The same emoji has lengths 2, 1 and 4 respectively. The generated
callers encode JSON strings without normalization. Raw byte-slice callers
must supply valid UTF-16LE for JavaScript, UTF-32LE for Python and UTF-8 for
Go and Rust.

The draft records argument kinds in `translation.json`. Each parameter must
have a consistent type across rows. Integers and fractional numbers together
infer `f64`. Declared signatures can narrow the accepted set. The draft keeps
no argument values. Give `verify` the file again to replay the same examples.
Use `translate --cases FILE --verify` to draft and execute in one command.

## Check fresh inputs

For a translated library with generated cases, ask for additional argument
rows after reviewing the first results. The CLI excludes recorded rows and
saved regressions for each function. With the same corpus and runtime, the
same seed repeats the challenge.

```sh
blood-anything verify tested --fresh 8 --seed 731 --agent
```

Check `generated_samples` in the reply. Each export receives eight new rows.
When a generated call fails, the next verification replays the original
failure and its minimized form, even without `--fresh`. A finite domain can run out. A Boolean with both values recorded has no unseen
inputs left. Reduce the request or use a new output directory with wider valid
bounds. Custom batches and stdin apps have no inferred generation domain.
Use an independently chosen corpus for those cases.

## Edit and replay

To check the draft from the first example, edit `draft/port/port.blood` and
run `blood-anything verify draft --target both`. This prepares callers and
checks your actual edits. The first check sets the targets and the corpus.
Run `blood-anything verify draft` again to replay every configured module,
including any saved regressions. Use a new translation for a different input
set. A changed source or dependency requires review, even after an interrupted
first check. Both forms run trusted original code, including module initialization.

For just one plan, use the following commands with the `tested` folder from
the first example. Keep the original source and generated caller in place.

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
Use it for the latest result after edits. The translation report distinguishes
generated file hashes in `sources` from the checked implementation in
`verified_sources`. A separate `verify --plan` updates just that plan’s evidence.
For a project, audit each `files[].plan` relative to the output directory.

CLI shadow mode runs both implementations and returns the original answer.
Use it only for pure library calls. A discrepancy disables the port until
verification passes again. Switch back with `--mode original`, the default.

## Keep a port current

```sh
blood-anything sync draft --agent
blood-anything sync draft --out reviewed --verify
```

The first command inspects a draft without executing source. It reports
changed inputs, affected callers, local edits and conflicts. The second writes a
new directory and runs the regular verifier using the saved sampling settings.
Use it only for trusted code. Omit `--verify` for an offline review.

Compatible minimized regression inputs stay attached to the same source and
operation. Their previous answers remain in the original draft. The new
verification records fresh answers so intentional upstream changes can be
checked on their own terms. Inspect warnings about unsupported transfers,
particularly numbered Rust operations. Conflicting edits stop the merge.
An upstream edit invalidates the old evidence even if the new code looks
similar. The new draft carries no prior pass or speedup decision.

## Translate Unicode text

From a checkout with the CLI installed, translate two real functions from
[TheAlgorithms/Python](../examples/distance/upstream/levenshtein_distance.py).
They compute edit distance with nested loops and local lists.

```sh
blood-anything translate examples/distance/upstream/levenshtein_distance.py text-port \
  -f levenshtein_distance -f levenshtein_distance_optimized --strict
blood-anything verify text-port --target both
printf '%s' '{"function":"levenshtein_distance","inputs":[["kitten","sitting"],["a🦀b","ab"],["café","café"]]}' |
  blood-anything run --plan text-port/blood-anything.json --mode blood --target wasm
```

Expect `[3,1,2]`. The last pair compares a single precomposed é with an e and a
combining accent. Python compares Unicode code points, so the caller sends
read-only UTF-32LE bytes to Blood. There’s no normalization or byte order mark.
Python and JSON callers still pass strings. The raw ABI expects a byte slice.
The [replay](evidence.md#automatic-unicode-edit-distance) checks 1,024 pairs
per function against both targets and an independent algorithm.

## Call a verified port from Python

With the [Python package](install.md#install-a-local-package) available, load
the generated Python library plan in the same process as your application.

```python
from blood_anything.api import load_port

plan = "tested/blood-anything.json"
events = []
shadow = load_port(plan, mode="shadow", report=events.append)
assert shadow.gcd(54, 24) == 6
assert not events
native = load_port(plan, mode="blood")
original = load_port(plan)
```

Each load runs the source module once. Use pure functions with scalar
values, strings or immutable `bytes`. Shadow and Blood modes audit the verified native build at load time.
Reload after changes. Shadow returns the Python result and sends differences
or native errors to your callback. Keep the callback nonthrowing. The default
mode runs Python with just the plan, spec and original source.

## Call from Node

A verified JavaScript or TypeScript translation includes `port.mjs`. Given
the shop example, run `blood-anything verify draft-js --target both`.
In a Node 24 ES module beside the output directory, call the same export.

```js
import { loadPort } from "./draft-js/port.mjs"

const plan = new URL("./draft-js/blood-anything.json", import.meta.url)
const events = []
const shop = await loadPort(plan, {
  mode: "shadow", target: "wasm", report: event => events.push(event)
})
console.log(shop.charge(9)) // 11
```

The loader audits the requested target once at load time with the CLI on
your PATH. Pass `cli` to use a specific executable. Change the mode to
`"blood"` to call the port or omit it to run the original without a build.
Use `"native"` for the Node addon. Restart Node after edits because its
module cache survives repeated imports. Both in-process APIs send shadow
incidents to your callback. Your application controls routing and rollback.
Only the CLI’s `run --mode shadow` invalidates a saved pass on mismatch.

## Return a list or an error

A TypeScript string filter can keep the same array interface in Node.

```ts
// labels.mts
export const visible = (labels: string[]): string[] =>
  labels.filter(label => label !== "" && !label.startsWith("#"))
```

```sh
blood-anything translate labels.mts labels --verify --target both
printf '%s' '{"function":"visible","inputs":[[["#private","😀","","😀"]],[[]]]}' |
  blood-anything run --plan labels/blood-anything.json --mode blood --target wasm
```

Expect `[["😀","😀"],[]]`. For untyped JavaScript pass `--cases` with a
nonempty string array. A stable filter may return `xs.filter(x => predicate)`
or push each retained item into a fresh array in a `for…of` loop. The input
must be a dense array of well-formed strings. Sorting, mapping, and mutation
of the input are outside this subset. The bridge sends a four-byte
little-endian byte count before each UTF-16LE string. A single call writes
the retained records back to a distinct output buffer.

Rust functions can return `Option<i32>` or `Result<i32, &'static str>`.
The adapters distinguish `{"some":0}` from `{"none":true}` and
`{"ok":0}` from `{"err":""}`. The generated Blood uses native variants,
including explicit early returns for Rust's `?` operator. The exported
adapter reserves integers starting at 2³¹ for missing values or error
lengths and returns error bytes separately. Use literal UTF-8 error
strings up to 4,096 bytes. Other result payload types require a manual port.

Run [`python3 scripts/check_structured.py`](../scripts/check_structured.py) to
check native and Wasm outputs against independently calculated values,
including the full signed i32 endpoints, error text and duplicate strings.

## What fits

Start with functions that return one scalar and use local arithmetic, branches,
loops and direct helper calls. The common types are `i32`, `u32`, `i64`, `u64`,
`bool` and `f64`, plus read-only byte inputs where supported. Keep intermediates
within their types, indices in bounds and divisors nonzero. JSON calls need
finite numbers with magnitude at most 2⁵³ − 1 and byte values from 0 to 255.

| Language | Useful inputs | Examples outside the subset |
| --- | --- | --- |
| Python | `int` and untyped parameters default to `i32`, plus `float`, `bool`, `bytes`, `str` | Decorators, default arguments, list comprehensions |
| JavaScript | Named exports, booleans, numbers, strings and byte loops | Async functions, dynamic property calls |
| TypeScript | `number` defaults to `i32`, plus `boolean`, `string`, `string[]` filters, `Uint8Array` | Union parameters, generic functions |
| Go | `int` uses `i64`, byte slices, UTF-8 string offsets, simultaneous scalar assignments | Maps, multiple return values, rune bindings |
| Rust | [Structs, enums, methods](rust.md), fixed-width numbers, `&str`, `&[u8]`, wrapping operations, local dependencies | Arbitrary generic exports, mutable slices, build scripts |
| Bash | [Declared integer functions](languages.md#bash-to-blood), local assignments, comparisons, ternaries | Pipelines, dynamic calls, file I/O |
| C | Counted loops over a `const uint8_t *` followed by its `size_t` length | Mutable pointers, conditional compilation inside a body |
| Ruby | Top-level methods with explicit parameters, guards and implicit returns | Classes, blocks, dynamic dispatch |
| C++ | Free functions, fixed-width scalars, guarded reads from const byte slices | Overloads, default arguments |

JavaScript and TypeScript text support length, in-bounds `charCodeAt`, strict
literal equality and the literal tests `startsWith`, `endsWith` and `includes`.
Go and Rust also support counting Unicode scalars with `len([]rune(s))`,
`utf8.RuneCountInString(s)` or `s.chars().count()`. Run
[`python3 scripts/check_text.py`](../scripts/check_text.py) to reproduce the
cross-language checks on native and Wasm.

Python text supports length, iteration, indexing, `enumerate`, character
comparisons and `ord`. Supported substring tests include containment,
`startswith`, `endswith`, `find` and `count` with one search argument.
[Replay the Unicode search cases](../scripts/check_search.py). Local integer lists support indexing, assignment,
`append` and simple construction with literals, repetition and `list(range(n))`.
Keep lists local. An inner loop can transfer a fresh row to an outer list,
but sharing a mutable list across names or callers is unsupported.

For early exits, Python supports `any` and `all` on bytes, ranges and selected
single generators. JavaScript and TypeScript support `some` and `every`
with a predicate over a `Uint8Array`. Keep indexed reads in bounds. For
example, the second predicate below checks the index before looking back.

```python
def printable(data: bytes):
    return all(32 <= b < 127 for b in data)
```

```js
export const ascending = data => data.every((x, i) => i === 0 || x >= data[i - 1])
```

The loops stop at the first decisive value. Empty input returns false for
`any` and `some`, true for `all` and `every`. Use explicit comparisons in
JavaScript predicates. To replay these examples with the Python, JavaScript
and TypeScript callers, run `python3 scripts/check_migration.py predicates`.

### Preserve the index while filtering

In Python, an index assigned by `enumerate` belongs to the original sequence.
For example, skipping the byte 255 must leave the next byte's weight intact.

```python
def weighted(data: bytes, cutoff: int):
    return sum((i + 1) * b for i, b in enumerate(data) if b >= cutoff if b != 255)
```

With `bytes([3, 255, 5])` and cutoff 2 the result is 18. Use a single
zero-based `enumerate` over a named bytes or string parameter. Integer sums
can refer to unchanged i32 parameters. Keep intermediates in range.

Go's `for i := range s` advances by **UTF-8 byte offsets**. For `"aλ🙂b"`,
the indices are 0, 1, 3 and 7. The bridge requires valid UTF-8. Use an
index-only loop, `for i, _ := range s` or `for range s`. To try both languages
in one draft, run `python3 scripts/check_migration.py sequences`.

The byte input examples show Python `sum` with a filtered integer generator,
JavaScript and TypeScript `Uint8Array.reduce`, Rust `map`, `filter`, `count`
and `fold`, and guarded C/C++ buffer reads. Each supported pointer and length
pair becomes one read-only slice and one JSON byte array.

To reproduce the [seven-module example](../scripts/translations.py) from a
checkout, run `python3 scripts/translations.py`. One shared build produced
21 bodies and 19 public exports. The 608 inputs matched on each of native
and Wasm. `--static` checks generation counts alone.
