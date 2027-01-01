# From a workload to a reviewed port

## Which command should I use?

| Goal | Command |
| --- | --- |
| Find a boundary and start a local plan | `blood-anything go -- python3 workload.py` |
| Explore another hypothesis without replacing a plan | `blood-anything profile --boundary-us 3 --kernel 2 -- node bench.mjs` |
| Compare any two programs directly | `blood-anything compare --cases corpus.jsonl -- ./old ::: ./new` |
| Generate and test a small arithmetic port | `blood-anything lift math.py score --min 1 --max 20` |
| Freeze the current original | `blood-anything record` |
| Replay both implementations | `blood-anything verify` |
| Check a [managed upgrade](install.md#compare-your-application-after-an-upgrade) | `blood-anything verify draft --against previous` |
| Challenge two compilers | `blood-anything verify --against /opt/blood-old/blood --compiler /opt/blood-new/blood` |
| Measure complete calls and processes | `blood-anything bench --pairs 11` |
| Recheck saved files and calculations | `blood-anything audit` |
| Generate callable artifacts | `blood-anything build port --entry distance --target both --node --out release` |
| Deliver a local input through a verified route | `blood-anything run --mode shadow --target native` |

All measurements are local. Start with trusted code and a disposable copy of any writable data.
The toolkit executes the commands you supply. A profiler, a fresh working directory and a timeout
are not security sandboxes. See [execution and privacy](../SECURITY.md).

## Resume a migration

Run `blood-anything status --agent` before starting work. Pass an existing
translation directory or `--plan FILE` to select a specific result. The command
reads local state and audits a saved pass without executing the project.
`empty` means it found no default plan or conventional draft. It never crawls
your disk for old work. [Agent guide](agents.md)

## 1. Find a candidate

Run from the project root. Use a representative operation, including realistic data volumes.
For raw stdin pass `--stdin path`. For a JSON Lines corpus pass `--cases path`. The first
request is profiled unless the plan supplies a separate `workload`. Without either, stdin is empty.

```sh
blood-anything go -- python3 app.py
```

The first run executes the workload once. The CLI selects a measured function
and its reachable helpers where it has a profile. For short or uninstrumented
commands it can try the source file passed to the program. Inspect the result
in `.blood-anything/draft/port/` and the skipped functions in
`.blood-anything/draft/translation.json`. A repeat keeps your edits.

For Node, a supported command takes priority, followed by measured public
functions. If neither translates, `go` can select a measured private function
in an unchanged `.mjs` or `.mts` module. The declaration must be unambiguous
and its local imports must be free of top-level work. Node 24 can replay it
without adding an export to your code.

Run `blood-anything verify .blood-anything/draft` to test that draft against
trusted code. Importing a module can run top-level statements. Keep workload
drivers separate from pure libraries or guard the Python entry point with
`if __name__ == "__main__":`. Function checks cover the library boundary.
The workload plan tests your integrated application separately. For a supported
Python [stdin](translation.md#translate-a-python-command) or [positional command](translation.md#pass-command-line-arguments), or a [Node command](translation.md#translate-a-node-command), the first
run can wire the generated application into the workload plan directly. Repeat
`go` to verify the command on the saved input. No production switch occurs.

Use `--profile-only` to skip drafting. Private state lives in `.blood-anything/`.
Open `TASK.md` and `profile.json` for the ranked choices, inventory, imports, local dependencies,
call graph, cost assumptions and limitations. Source files are never patched by this command.
Use `--plain` if instrumentation changes the program's behavior. With a JSONL corpus
or a binary stdin file, repeat the same command after adding your port. The second
run checks the stored corpus or the actual stdin bytes before running the workload.
A changed input requires review.

```sh
blood-anything go --cases requests.jsonl -- python3 adapter.py
blood-anything go --stdin request.bin -- ./decoder
```

These commands describe separate projects. Each plan owns one original workload.

A Python script uses cProfile. A Node script uses V8 CPU samples and execution counts.
TypeScript runs through Node's built-in type stripping. Compile syntax Node does not support
first, or profile the actual executable. Other executables get process time, peak RSS and a
source inventory. No invented function profile fills the gaps. Threads, workers, generated
code and dynamic imports can escape attribution. A multi-profile V8 run is rejected.

### Why would I move two functions together?

For a candidate group, let T be the larger of the profile duration and measured wall time.
Let S be the sum of **exclusive** time inside that group, capped at T. Calls between group
members stay inside the new boundary. We charge for entries plus calls back out. Direct Python recursion stays internal. Sampled recursion,
inlined frames and multiply-called functions can make the counts approximate. V8 edge weights
are samples, so the model only removes a child's coverage count when it has one observed parent.

```text
saved milliseconds = S × (1 − 1 / kernel_speedup) − crossings × boundary_us / 1000
modeled speedup    = T / (T − saved milliseconds)
```

The CLI also answers how much each crossing can cost. To reach the plan's
`min_speedup` (1.10× by default), subtract the time the whole workload needs to save
from the modeled kernel savings, then divide the remaining time by the crossings.
The JSON field `max_crossing_us` gives that average budget in microseconds. A zero
means even free crossings miss the goal at the assumed kernel speed. A missing
count leaves the estimate unknown. Treat this as a reason to measure, never a release gate.

The default 4× kernel and 1 µs boundary are user-adjustable scenarios. They are not performance
measurements. The ranking discounts positive savings for function length, multiple members,
file boundaries and risk signals such as I/O, nondeterminism and callbacks. Unknown call
counts suppress the group's speedup. The source inventory uses Python syntax trees and
best-effort import patterns elsewhere. It excludes hidden, dependency and build directories,
limits a source to 1 MB and scans at most 2,000 sources. Check the skipped list and the
inferred source set before treating either as complete. Long I/O waits can look hot.

## 2. Choose a migration boundary

Keep either a tracked `blood-anything.json` or the generated `.blood-anything/plan.json` as
the default. If both exist, choose one explicitly with `--plan`. A missing explicit plan
blocks execution. To compare alternate ports,
use `--plan other.json` on record, verify, bench, audit and run. Paths are relative to the
manifest's directory. The generated private plan uses the original project root.
Choose JSON Lines when a CLI can accept one isolated request per process. Otherwise keep
stdio byte-exact. [Examples](../examples/) contain complete configurations.

### A whole executable

```json
{
  "version": 1,
  "original": ["python3", "original.py"],
  "protocol": "stdio",
  "cases": ["", "one\ntwo\n", {"base64":"AP8K"}],
  "port": {"kind":"app", "dir":"port", "entry":"main", "targets":["native","wasm"]}
}
```

The [line counter](../examples/cli/) compiles as a standalone executable and as WASI.
Omit targets for native only. Compare whole applications by turning a complete user journey
into one input, including an ordered sequence of actions in a single request for a stateful
service. A test harness must expose all relevant results, errors and state. There is no
automatic production traffic proxy, database capture or GUI driver.

### A library

See the [Python plan](../examples/distance/blood-anything.json), [Node plan](../examples/distance/leven.json)
and [Pixelmatch plan](../examples/pixelmatch/blood-anything.json). The port declares a Blood
package, its entry and one command per backend. The runner sets BA_BUILD, BA_TARGET and
BA_MODE. Each request must use the generated bridge. See [bindings](bridges.md).

### Automatic lifting

`lift` writes a new directory and a peer manifest, captures stable examples, generates
ordinary Blood tests and verifies the resulting build. It refuses to replace an existing
destination. Use one to six positional parameters, integer literals, parentheses, unary
minus and the operators +, − and × (written with an asterisk in source).

| Input | Accepted function shape | Original execution |
| --- | --- | --- |
| Python | Undecorated top-level function with a single return | Python import |
| JS and TS | One named ESM export with a one-line return, optional number annotations | Node 24 |
| C and C++ | One function using int or int32_t, optionally including the standard integer header | cc or c++ builds a native library |
| Rust | One i32 function with a tail expression or return | rustc builds a cdylib |
| Go | One package main function with individually typed int32 parameters | Go with cgo builds a shared library |

A generated adapter checks argument count, integer values and bounds before evaluating
the function. The plan explicitly tracks the original source file even if its name
starts with a dash. The default domain is −16 through 16. Conservative interval analysis rejects possible
i32 overflow at any intermediate. For JavaScript choose a range with no negative-zero
behavior. Prefer .mjs and .mts or declare an ESM package. This path does not cover
arbitrary statements, comments inside an expression, dependencies or general applications.

The original compiled-language adapters use Python ctypes to call the source library.
The compiler output lives under .blood-anything/oracles. A source or library change requires
a fresh lift. Compare the actual production binding separately before rollout. In particular,
a ctypes timing cannot predict the cost of a direct C call.

Python, C, C++, Rust and Go default to native Blood. JS and TS default to Wasm. Add
`--target both` to compile and verify both. The Wasm caller uses Node. Native JS and
TS require Node headers. For `--out calc`, always pass `--plan calc.json` to later
commands. Check the generated tests with `(cd calc/port && blood test)`.

## 3. Freeze, change and replay

Run `record` before developing against an existing baseline. A first `verify` can record
automatically. Every repeated original must agree. The first profiled result is checked
against the uninstrumented original. Use a stable fixture for clocks, randomness and IDs.
The original's executable, direct file arguments, declared source files and corpus are
fingerprinted. List transitive imports, data files and runtime locks explicitly in `sources`.
List port-only adapter dependencies under `port.sources`. The Blood package is checked again
after the run. Changing an undeclared dependency, an environment variable, an interpreter
library or an external service can escape a file audit. Re-run verification after such changes.

If you intentionally change the corpus or original, compare the existing recording and first
response before `record --refresh`. It preserves the replaced document under history.
A failing run invalidates the latest pass. Future checks replay the minimized input.
If the failure came from a generated challenge, they also replay the original
request. Keep both fixtures after repairing the port.

```sh
blood-anything verify
blood-anything verify --seed 90210 --fresh 24
blood-anything bench --pairs 11
blood-anything audit
```

The second command requires a generator domain. The two-compiler comparison uses separate
temporary stores and records both executable hashes and a digest of the sampled trace.
A disagreement after the first compiler passes is a regression **candidate**. The toolchain,
linker, host and adapter must be ruled out before attributing a compiler defect.

## 4. Decide with the real caller

A benchmark refuses to run before verification. Bring sizes that matter to your users.
Label an empty request separately for a startup-plus-empty-work baseline. Compare
memory and the per-call conversion cost alongside speed. A crossover is an interval between
tested buckets in the supplied order, never an exact interpolated threshold. Use the same
repeat count if you want to isolate input length. [Measurement protocol](evidence.md)

Keep rollout reversible. Begin with a pure function in shadow mode. Watch errors and mismatches
on representative inputs, then select Blood explicitly for validated callers. Original mode is
available without compiling or loading the port. An offline audit is a consistency check,
not a new execution or an assurance against forged evidence.
