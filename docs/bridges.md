# One implementation, multiple callers

Build the distance library from the repository root.

```sh
blood-anything build examples/distance/port --entry distance --target both --node --out distance-build
```

Use a new directory for each build. The compiler emits the header. The generator accepts its
supported declarations or fails closed on an unsupported shape. No Rust compiler is required
to build a Python or Node binding. A library requires a native build for the header even when
your adapter uses only WebAssembly.

| Artifact | Interface |
| --- | --- |
| libport.dylib or libport.so, port.h | Blood shared library and compiler-generated C declarations |
| checked.h | ba_NAME returns the trap status and writes a successful result through the last argument |
| bridge.hpp | C++20 blood_port::call_NAME with std::span and exceptions |
| bridge.rs | Rust call_NAME with slices and Result, link the artifact directory with -L native |
| go/port.go | Go package bloodport, Call_NAME returns a value and an error using cgo |
| native.py | Python ctypes, exports[name] |
| port.wasm, web.mjs | Browser or runtime with WebAssembly, instantiate(abi, bytes) |
| bridge.mjs, bridge.d.mts | Node ES module and TypeScript declarations. Default Wasm, BA_TARGET=native for an addon built with --node |
| abi.json | Generated signatures, compiler and artifact digests |
| app, app.wasm, wasi.mjs | Application mode. Use --target app or --target app-both, and invoke node wasi.mjs for WASI |

Supported types are i32, u32, i64, u64, f64 and bool for parameters and results, and borrowed
or mutable byte slices as parameters. JS 64-bit integers use BigInt. Node buffers are byte
arrays. A Python output buffer must be a bytearray. Pass disjoint mutable storage with ordinary
C lifetime and exclusivity rules. The Python and JavaScript bridges stage mutable outputs and
copy back only after success. Raw C, C++, Go and Rust callers lend memory directly. Discard or
restore those buffers on failure. Keep the shared library discoverable by the system loader.
The emitted Go file expects its parent directory to contain the library and checked.h.

A native Blood export can return a zero sentinel on a trap. Each binding queries the runtime
immediately on the same thread. Wasm traps throw and the wrapper constructs a fresh instance.
The Wasm wrapper frees temporary allocations after normal calls and refreshes views after memory
growth. The web module takes bytes from its caller, so verify their origin separately.
[Real compile-and-call tests](../scripts/abi.py) include a buffer mutation, a trap and a later
valid zero. The suite exercises each listed scalar type and disjoint input and output byte slices.

## Python

```python
import sys
sys.path.insert(0, "distance-build")
from native import exports

def distance(a, b):
    return exports["distance"](a.encode("utf-32le"), b.encode("utf-32le"), 4)

assert distance("kitten", "sitting") == 3
assert distance("🚀", "") == 1
```

## JavaScript

```js
import port from "./distance-build/bridge.mjs";
const distance = (a, b) => port.distance(Buffer.from(a, "utf16le"), Buffer.from(b, "utf16le"), 2);
console.log(distance("kitten", "sitting"), distance("🚀", ""));
```

The second JS result is 2. JavaScript uses two UTF-16 code units for that emoji. Python
iterates one code point. The same Blood kernel takes a stride to preserve each contract.
The example covers ordinary Unicode strings, excluding isolated surrogates, and the two-argument
default export of leven. It does not implement its optional distance cap or closestMatch.

## Switch and roll back

Start with a **pure synchronous function** over the supported inputs. The Python module exports
`route(original, candidate, mode, report)`. The JS module exports the same helper by name.
Original mode returns the original callable. Shadow invokes the original and then the candidate
on copies of the inputs, reports scalar or buffer differences and candidate exceptions, and
returns the original answer. Supply a local, nonthrowing reporter and disjoint byte buffers.
Use a stable, side-effect-free receiver. Original exceptions propagate. Shadowing a payment,
a write, or a queue consumer can perform it twice.

```js
import {route} from "./distance-build/web.mjs";
const active = route(currentDistance, distance, "shadow", event => console.error(event));
```

After measuring a win and reviewing the evidence, change the mode to `blood` at that call site.
Set it back to `original` to roll back. Keep any import of the candidate lazy in a production
feature switch so original mode works even if the new artifact cannot load. The helper never
automatically selects a failed implementation.

For a verified plan the CLI can execute one request explicitly from the repository root.

```sh
blood-anything verify --plan examples/distance/blood-anything.json
printf '%s' '{"left":"book","right":"back"}' | blood-anything run --mode shadow --plan examples/distance/blood-anything.json
printf '%s' '{"left":"book","right":"back"}' | blood-anything run --mode blood --plan examples/distance/blood-anything.json
printf '%s' '{"left":"book","right":"back"}' | blood-anything run --mode original --plan examples/distance/blood-anything.json
```

The CLI defaults to original, audits a saved pass before selecting Blood, and never edits a
production route. Each request uses a fresh process. Use the generated library inside an app to
avoid a fresh process per call. In-process JS defaults to Wasm where present. For verification,
the toolkit sets BA_TARGET explicitly. For a native-only Node build set BA_TARGET=native. The CLI picks native if available, or
the plan's only other verified target when none is specified.

For a native Node call, the bridge checks both the addon and library digests, opens the
library by absolute path and checks which file owns each symbol. This allows two ports
with the same function name to coexist. [The isolation test](../scripts/check_native.mjs)
imports the broken and repaired Pixelmatch libraries into a single process in both orders,
with a conflicting library search path. Keep each bundle intact and use a new directory for
a new build. Native runtimes can stay mapped until process exit.

WASI here is preview 1 with standard streams only, using Node's experimental WASI host.
There are no preopened directories, inherited application arguments or environment variables.
Do not treat this as a security boundary.

## Call the export from Rust

After [verifying the shop example](rust.md#replay-inputs-from-rust-tests),
export the native library. The bundle contains the exact checked Rust
binding and shared library. Keep the application source outside the
bundle so its file inventory stays auditable.

```sh
blood-anything export draft bundle
cat > order.rs <<'RS'
#[path = "bundle/bridge.rs"]
mod bridge;

fn main() {
    assert_eq!(bridge::call_port_charge(1000), Ok(995));
}
RS
rustc --edition=2021 order.rs -L native=bundle -o order
LD_LIBRARY_PATH="$PWD/bundle" DYLD_LIBRARY_PATH="$PWD/bundle" ./order
blood-anything audit --export bundle
```

The wrapper returns a Rust `Result`. Treat a Blood trap as an error.
Use `--sha256` with the digest from export to check a transferred bundle.
The compiler and dynamic loader must target the same platform as the library.
