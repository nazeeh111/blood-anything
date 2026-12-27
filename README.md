# Blood Anything

**Move software to [Blood](https://github.com/anomalyco/blood), one measured change at a time.** Blood Anything is an open-source CLI for comparing programs in any language, porting hot functions and verifying whole applications. Measure the result through the real caller, from the first request to the last output byte.

![JavaScript and a broken Blood port both return 38. The original paints red pixels and the port paints blue ones.](docs/assets/cover.svg)

```sh
blood-anything go -- node app.mjs
```

That command runs your workload. It maps local dependencies, profiles supported runtimes and writes a plan and a coding-agent task. You decide what to move. The original stays selected. No model subscription or API key is required.

[Try the offline demo](#try-the-offline-demo) · [Migrate a function](#migrate-a-function) · [Language support](#which-languages-work) · [Benchmarks](#when-should-i-keep-the-original) · [Evidence](docs/evidence.md) · [Agent guide](docs/agents.md)

## Try the offline demo

From this checkout, on macOS or Linux with Python 3.11 or newer, run the following commands. No dependencies, network connection, compiler or AI account are needed for the demo.

```sh
./bin/blood-anything demo
```

Open **blood-anything-demo.html** in a WebAssembly-capable browser. Switch between the broken and repaired builds. Inspect individual red, green, blue and alpha bytes. Select **Isolate one pixel** to replay the smallest image that still exposes the mistake. You can save either input as JSONL.

The original [Pixelmatch 8](examples/pixelmatch/upstream/pixelmatch.mjs) writes its result into a buffer supplied by the caller. A return-value test passes the broken port. Blood Anything catches byte 72, reduces the 4,582-byte request to 25 bytes, and saves a [permanent regression](examples/pixelmatch/regressions/ba-29be3e1594568fb0.json). Both repaired builds passed [all 26 upstream tests](evidence/upstream.tap), including the expected diff images.

## Install locally

This is the **nazeeh111** implementation. Other projects use the same command. Install from this repository or its [GitHub releases](https://github.com/nazeeh111/blood-anything/releases). No registry account is required.

```sh
uv tool install git+https://github.com/nazeeh111/blood-anything.git
blood-anything doctor
```

Alternatively, use `./bin/blood-anything` directly. The npm tarball uses the scoped name `@nazeeh111/blood-anything` and requires Python 3.11+ on PATH. [Package and compiler setup](docs/install.md) covers prerequisites, verification and clean removal.

For compiling ports, use [Blood 0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25) and Clang. Node 24 and wasm-ld are needed for the JavaScript and WebAssembly examples. Blood is pre-alpha. Pin the toolchain and recheck it before upgrading.

## Start with a workload

Run from your project root with a trusted, repeatable command.

```sh
blood-anything go -- python3 workload.py
blood-anything go -- node workload.mts
```

These are alternatives for separate projects. The first run writes `.blood-anything/profile.json`, `plan.json` and `TASK.md`. A Python or Node profile can identify a better boundary than the hottest leaf. In the [shared test workload](evidence/profiles.json), the leaf ran **150,000 times**. Moving its single caller with it leaves **one** modeled crossing. The estimate charges for crossings and discounts larger, riskier groups. Only a benchmark can establish a speedup.

Hand the task to your usual agent or implement the port yourself. Rerun the same command to build and verify a configured port. Use `profile` for a one-off analysis. Use `--plain` when instrumentation would change the workload. [Workflow and plan format](docs/workflow.md)

## Migrate a function

A narrow automatic path handles pure integer expressions. In a fresh directory with Blood and this CLI on PATH, try a small pricing function.

```sh
printf 'def price(qty, cents):\n    return qty * cents - 3\n' > cart.py
blood-anything lift cart.py price --min 1 --max 20
blood-anything verify --plan lifted.json --seed 714 --fresh 24
```

Read and edit `lifted/port/port.blood`. The command also writes caller adapters, Blood tests from the original and a replayable plan. Use `--target both` for native and Wasm. Arithmetic that could overflow the declared range is refused. More complex code belongs in a reviewed port. Install a project skill with `blood-anything skill codex`, `blood-anything skill claude` or `blood-anything skill opencode`. No agent runs during verification.

## Compare programs from any language

An executable can participate without a language plugin. Give it bytes on stdin, or one JSON request per invocation. Supply actual arguments, without a shell string.

```sh
printf '%s\n' '{"n":41}' '{"n":0}' > inputs.jsonl
blood-anything compare --cases inputs.jsonl -- \
  python3 -c 'import json,sys; print(json.load(sys.stdin)["n"]+1)' ::: \
  node -e 'console.log(JSON.parse(require("fs").readFileSync(0,"utf8")).n+1)'
```

The comparison includes exit status, stderr, output and files in an isolated effects directory. Represent mutated buffers and application errors explicitly in the response. Unstable inputs, traps, missing bridge calls and stale recordings block a passing verdict. A command comparison alone cannot attest that a program used Blood. [Protocol, trust model and limitations](docs/protocol.md)

## Which languages work?

| Starting point | Measured profile | Automatic source conversion | Integration exercised |
| --- | --- | --- | --- |
| Python | cProfile | Restricted integer expression | Native ctypes |
| JavaScript, TypeScript | Node V8 and coverage | Restricted named ESM expression | Native Node-API and WebAssembly |
| C, C++ | Process | Restricted integer expression | Checked C and C++20 callers |
| Rust, Go | Process | Restricted integer expression | Rust FFI and Go cgo callers |
| Any executable | Process | Agent or manual | Bytes or JSON over stdin/stdout |
| Blood application | Process | Already ported | Native executable and WASI preview 1 |

Automatic conversion is deliberately narrow. It handles [a single arithmetic expression](docs/workflow.md#automatic-lifting) over bounded integers. Use the coding agent or a manual port for loops, state and larger interfaces. The callable ABI supports selected scalars and byte slices. Check the [tested boundaries](docs/bridges.md) before using a binding. The table distinguishes comparison, source translation and calling a port. It does not promise general automatic conversion of a repository.

## When should I keep the original?

When the overhead of getting to Blood costs more than the work saved. We tried the same Blood distance kernel under two real callers. Median paired speedup is original time divided by candidate time. Values below one favor the original.

| Original and workload | Target | Median | Decision on this run |
| --- | --- | ---: | --- |
| TheAlgorithms/Python, 8 characters once | Native | 0.42× | Inconclusive |
| TheAlgorithms/Python, 128 characters × 32 | Native | 2.68× | Candidate |
| TheAlgorithms/Python, 384 characters × 16 | Native | 8.96× | Candidate |
| leven, 100,000 short comparisons | Native | 0.35× | Keep JavaScript |
| leven, 100,000 short comparisons | Wasm | 0.29× | Keep JavaScript |

**These are observations on a severely contended Apple silicon host.** Each row used 11 alternating pairs of fresh processes. The real caller, runtime startup, conversion and bridge were included. The large Python case also used more peak memory. Rerun locally before deployment. [All sizes, uncertainty, RSS, CPU and raw pairs](docs/evidence.md) · [Independent arithmetic check](scripts/audit.py)

![Measured migration crossover across input lengths](docs/assets/crossover.svg)

With 16 calls held constant, 128 characters was the first tested length that cleared the
threshold. In another experiment, [grouping two functions](docs/evidence.md#how-many-calls-should-cross-the-boundary)
removed 149,999 crossings without establishing an end-to-end win. Keep the original in that case.

## Replay the work

```sh
python3 scripts/audit.py
node scripts/check_demo.mjs
blood-anything verify --plan examples/cli/blood-anything.json
blood-anything verify --plan examples/pixelmatch/blood-anything.json
python3 scripts/pixelmatch.py --out replay
python3 scripts/benchmarks.py --out measurements
```

A passing replay establishes agreement on the observed cases only. It cannot rule out a discrepancy on the next input. Keep the original available, use shadow mode for pure operations, and [roll back](docs/bridges.md#switch-and-roll-back) by selecting the original.

## How is this different from other Blood migration tools?

This independent project pairs boundary-aware profiling with a single source for native and Wasm builds, checks the actual caller-visible buffers and exposes its timing decisions for independent recomputation. We ran a [shared profile comparison](docs/research.md) and documented where other tools are stronger.

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [MIT](LICENSE) · [Credits and licenses](THIRD_PARTY.md)
