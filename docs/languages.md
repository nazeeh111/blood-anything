# Port a function to Blood in seven languages

Choose **one** example in a fresh directory. Each computes a product minus three. All seven use the same two integer inputs, each between 2 and 4 inclusive. This gives nine possible calls, small enough to replay the entire grid. The [test driver](../scripts/lifts.py) also builds the same port for native and WebAssembly and tests switching back to the original.

Install [Blood Anything and the compiler](install.md) first. The examples use the default target for each language. Pass `--target both` when Node 24 and the Wasm toolchain are available. Native Node bindings also need the Node headers.

## Python to Blood

Use an undecorated top-level function. Blood Anything imports the module to call the original. Keep module initialization safe to repeat.

Save as `bill.py`.

```python
def calculate(x, y):
    return x * y - 3
```

```sh
blood-anything lift bill.py calculate --min 2 --max 4 --out calc
```

## JavaScript to Blood

Use a named ECMAScript module export. The default port uses WebAssembly. Choose a domain where the function never produces negative zero.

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

Use an i32 expression or return statement. The original compiles as a cdylib. For a direct Rust integration, link the generated bridge and handle its Result.

Save as `bill.rs`.

```rust
pub fn calculate(x: i32, y: i32) -> i32 { x * y - 3 }
```

```sh
blood-anything lift bill.rs calculate --min 2 --max 4 --out calc
```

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

## What about larger functions?

Automatic lifting covers [one arithmetic expression](workflow.md#automatic-lifting). Inputs, intermediate values and the result must fit a signed 32-bit integer. It does not translate arbitrary control flow or project dependencies. For a loop, parser, image operation or complete executable, [profile the real workload](workflow.md), select a boundary and implement the port manually or with an [agent](agents.md).

For C, C++, Go and Rust, the lift checks a compiled original via Python's foreign function interface. The harness includes Python startup and conversion costs. Benchmark the [direct binding](bridges.md) in the application before making a performance decision.
