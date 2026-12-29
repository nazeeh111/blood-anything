# Port a function to Blood in nine languages

For loops, helper calls and multi-file inputs, start with
[`translate`](translation.md). To try it without a compiler, save one of the
files below and substitute its name in this command.

```sh
blood-anything translate bill.py draft -f calculate --strict
```

The seven `lift` examples below check a narrower problem. Each computes a
product minus three for two integers from 2 through 4. Choose **one** in a
fresh directory. The [test driver](../scripts/lifts.py) replays all nine
possible calls on native and WebAssembly and switches back to the original.

For `lift`, install [Blood Anything and the compiler](install.md). Pass
`--target both` when Node 24 and the Wasm toolchain are available. Native
Node bindings also need Node headers.

## Python to Blood

Keep module initialization safe to repeat. For an in-process call, use
[`load_port` with a translated library](translation.md#call-a-verified-port-from-python).
For text and integer lines on stdin, see [`translate --app`](translation.md#translate-a-python-command).

Save as `bill.py`.

```python
def calculate(x, y):
    return x * y - 3
```

```sh
blood-anything lift bill.py calculate --min 2 --max 4 --out calc
```

## JavaScript to Blood

Use a named ECMAScript module export. JavaScript `lift` defaults to WebAssembly.
For named imports from relative paths, [translate the containing directory](translation.md#select-files-and-functions).

Save as `bill.mjs`.

```js
export function calculate(x, y) { return x * y - 3; }
```

```sh
blood-anything lift bill.mjs calculate --min 2 --max 4 --out calc
```

## TypeScript to Blood

Node 24 runs this module by removing its type annotations. Run the project's own type checker separately. Transformations that require a compiler are outside this path.

Save as `bill.mts`.

```ts
export function calculate(x: number, y: number): number { return x * y - 3; }
```

```sh
blood-anything lift bill.mts calculate --min 2 --max 4 --out calc
```

## C to Blood

Use a single function taking and returning int or int32_t. The original is compiled into a shared library with the host C compiler. The arithmetic checks reject ranges that could overflow a signed 32-bit result.

Save as `bill.c`.

```c
int calculate(int x, int y) { return x * y - 3; }
```

```sh
blood-anything lift bill.c calculate --min 2 --max 4 --out calc
```

## C++ to Blood

The original uses the host C++ compiler. For a production caller, the generated C++20 header provides a checked function and reports runtime traps as exceptions.

Save as `bill.cpp`.

```cpp
#include <cstdint>
std::int32_t calculate(std::int32_t x, std::int32_t y) { return x * y - 3; }
```

```sh
blood-anything lift bill.cpp calculate --min 2 --max 4 --out calc
```

## Rust to Blood

Use an `i32` expression or return statement for `lift`. The original compiles
as a `cdylib`.

Save as `bill.rs`.

```rust
pub fn calculate(x: i32, y: i32) -> i32 { x * y - 3 }
```

```sh
blood-anything lift bill.rs calculate --min 2 --max 4 --out calc
```

For [linked crate modules](translation.md#select-files-and-functions) or
integer and boolean `match` expressions, use `translate`. This helper uses
alternatives, an inclusive range and a final wildcard.

```rust
pub fn discount(n: i32) -> i32 {
    match n {
        0 | 1 => 0,
        2..=5 => 1,
        _ => 2,
    }
}
```

Give each arm a single expression. End with `_` or cover both boolean values.
Guards and destructuring patterns need a manual port.

For records, enums, mutable methods or Cargo path dependencies, see the
[Rust migration guide](rust.md).

## Ruby to Blood

Use `translate` for top-level methods with explicit parentheses, integer
arithmetic and boolean conditions. Verification runs trusted source with Ruby.

```sh
printf '%s\n' 'def band(n, enabled)' '  enabled || n.odd? ? n / 3 : n % 7' 'end' > band.rb
printf '%s\n' '{"function":"band","inputs":[[-10,true],[-8,false],[9,false]]}' > rows.jsonl
blood-anything translate band.rb bands --cases rows.jsonl --verify --target both
```

These calls return `[-4, 6, 3]`. Negative integer division rounds down.

## Go to Blood

Use package main with individually typed int32 parameters. The original uses cgo. The generated Go caller returns a value and an error so a trap stays distinguishable from a valid zero.

Save as `bill.go`.

```go
package main
func calculate(x int32, y int32) int32 { return x * y - 3 }
```

```sh
blood-anything lift bill.go calculate --min 2 --max 4 --out calc
```

## Try the result

These commands work after any one example above. The CLI chooses the only verified target or prefers native when both exist.

```sh
blood-anything audit --plan calc.json
printf '[4,3]' | blood-anything run --mode original --plan calc.json
printf '[4,3]' | blood-anything run --mode shadow --plan calc.json
printf '[4,3]' | blood-anything run --mode blood --plan calc.json
printf '[4,3]' | blood-anything run --mode original --plan calc.json
```

Each command that sends `[4,3]` should print **9**. The last one explicitly switches back. Sending `[5,3]` must be blocked. To change the domain, start a new lift in a different output directory and inspect the new bounds.

Read `calc/port/port.blood` for the generated function and `calc/port/port_tests.blood` for tests captured from the original. After editing, run `blood-anything verify --plan calc.json`. Keep the source file and its generated plan together.

## Bash to Blood

Save a declaration-only script as `bill.sh`. A `.sh` file must have a Bash
shebang. A `.bash` file can omit it. Verification uses a clean Bash subprocess.

```bash
#!/usr/bin/env bash
calculate() {
    local n="$1" rate="$2"
    printf '%d\n' "$((n * rate - 3))"
}
```

```sh
blood-anything translate bill.sh draft --verify --target both --strict
```

Use integer arguments, local variables and a single decimal result from
`printf` or `echo`. Supported arithmetic wraps at signed 64 bits. Pipelines,
external commands and scripts with top-level work need a separate adapter.
See [the Bash tests](../tests/test_translate_bash.py).

## What about larger functions?

[`lift`](workflow.md#automatic-lifting) bounds one arithmetic expression.
Inputs, intermediates and the result must fit a signed 32-bit integer. For a
larger port, check [what translates](translation.md#what-fits) and
[profile the workload](workflow.md) before deciding which calls to move.

For C, C++, Go and Rust, the lift checks a compiled original via Python's foreign function interface. The harness includes Python startup and conversion costs. Benchmark the [direct binding](bridges.md) in the application before making a performance decision.
