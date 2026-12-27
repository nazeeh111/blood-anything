<p align="center">
  <a href="#try-the-offline-demo"><img src="docs/assets/drop.svg" width="128" height="104" alt="A pixel drop holding the two colors the broken port confuses"></a>
</p>

<h1 align="center">Blood Anything</h1>

<p align="center"><strong>Find out which parts of your app are worth moving to Blood.</strong></p>

<p align="center">
  <a href="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml"><img src="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push" alt="Migration checks on main"></a>
  <a href="docs/install.md"><img src="docs/assets/compiler.svg" alt="Tested with Blood 0.0.25"></a>
  <a href="evidence/upstream.tap"><img src="docs/assets/pixelmatch.svg" alt="Pixelmatch upstream suite, 26 of 26 on native and Wasm"></a>
  <a href="LICENSE"><img src="docs/assets/license.svg" alt="MIT license"></a>
</p>

**Blood Anything** is an open-source CLI for migrating software to [Blood](https://github.com/anomalyco/blood). Run a real workload, pick a function or an entire command, then check the port against the original. Compare any executable. Work locally with or without a coding agent.

```sh
blood-anything go -- node app.mjs
```

<table>
<tr>
<td width="33%" valign="top">
<a href="#where-should-i-start"><img src="docs/assets/trace.svg" width="36" height="36" alt=""></a><br>
<strong>Choose what to port</strong><br>
A helper runs 150,000 times. Port its caller too and cross the boundary once.<br>
<a href="#where-should-i-start">Profile a workload</a>
</td>
<td width="33%" valign="top">
<a href="#try-the-offline-demo"><img src="docs/assets/pixels.svg" width="36" height="36" alt=""></a><br>
<strong>Catch the wrong image</strong><br>
Both programs return 38. One writes 76 wrong bytes. Reduce the bug to a pixel.<br>
<a href="#try-the-offline-demo">Try the demo</a>
</td>
<td width="33%" valign="top">
<a href="#is-blood-faster"><img src="docs/assets/meter.svg" width="36" height="36" alt=""></a><br>
<strong>Know when to stop</strong><br>
One port beat Python on long strings and lost to JavaScript on short ones.<br>
<a href="#is-blood-faster">Read the results</a>
</td>
</tr>
</table>

[Install](#install) · [First port](#migrate-a-function) · [Languages](#which-languages-work) · [Agents](#bring-your-coding-agent) · [Commands](#commands) · [Evidence](docs/evidence.md) · [Privacy](#security-and-privacy) · [Docs](llms.txt)

## Install

On macOS or Linux with Python 3.11+ and [uv](https://github.com/astral-sh/uv), install from this repository.

```sh
uv tool install git+https://github.com/nazeeh111/blood-anything.git
blood-anything doctor
```

Already cloned the repo? Use `./bin/blood-anything` directly. You can profile, compare commands and run the demo without a Blood compiler or a model subscription. For compiling ports, start with **Blood 0.0.25** and Clang. Blood is pre-alpha.

[Compiler setup](docs/install.md#compile-ports) · [Get the wheel, npm tarball or ZIP](docs/install.md#download-tested-packages) · [Clean package checks](docs/install.md#release-verification)

## Try the offline demo

**Can a port return the right answer and still break your app?** [Pixelmatch](https://github.com/mapbox/pixelmatch) returns how many pixels changed. It also paints the differences into a buffer. We deliberately swapped the red and blue writes in a Blood port.

[![Both implementations return 38. The JavaScript image is red. The broken Blood image is blue.](docs/assets/cover.svg)](src/blood_anything/demo.html)

```sh
blood-anything demo
```

Open **blood-anything-demo.html** in a browser. Or [open the file on GitHub](src/blood_anything/demo.html) and choose **Download raw file**. The page runs the original JavaScript and two compiled Blood WebAssembly modules offline.

1. Inspect **output[72]**. The port wrote 0 where the caller expected 255.
2. Click **Isolate one pixel**. The same bug survives in a 25-byte input, down from 4,582 bytes.
3. Click **Apply fix** and return to the full image. All 768 output bytes agree.

```diff
- output[offset] = colors[start + 2]
+ output[offset] = colors[start]
- output[offset + 2] = colors[start]
+ output[offset + 2] = colors[start + 2]
```

Both repaired builds passed all **26 upstream tests** including the expected diff images. The [one-pixel case](examples/pixelmatch/regressions/ba-29be3e1594568fb0.json) stays in the regression suite. [Reproduce the failure](docs/evidence.md#the-wrong-image) · [Check what the port covers](examples/pixelmatch/SCOPE.md) · [Read the upstream test results](evidence/upstream.tap)

## Where should I start?

Run one trusted command from your project root. Pick a workload your users care about.

```sh
blood-anything go -- python3 workload.py
```

The first run executes your original and writes a profile, migration plan and coding task in `.blood-anything/`. It leaves your source and production route alone. Once your port is configured, repeat the command to check it.

In our [Python workload](examples/boundary/tasks.py), one function called a helper **150,000 times**. Moving just the helper made each call cross from Python into Blood. Migrating both functions together left **one** crossing. The second design was much cheaper and still lost to Python on both hosted runners.

Blood Anything ranks groups by the time they could save across the whole run, accounting for boundary calls, code size and risk. It shows how cheap each crossing would have to be to meet the speed target. The profile gives you a hypothesis. A benchmark through the caller tests it. [How the ranking works](docs/workflow.md#why-would-i-move-two-functions-together) · [The two measured designs](docs/evidence.md#how-many-calls-should-cross-the-boundary)

## Is Blood faster?

It depends on the caller and the input. We put one Blood edit-distance kernel behind two open-source implementations. Each cell shows **first run / repeat**. Each number is the median speedup across 11 pairs of fresh processes, including startup, string conversion and the bridge. A value below 1 means the original finished sooner.

| Original and workload | Target | Linux x64 | macOS arm64 | Both runs |
| --- | --- | ---: | ---: | --- |
| [TheAlgorithms/Python](examples/distance/upstream/levenshtein_distance.py), 8 characters once | Native | 0.64× / 0.66× | 0.69× / 0.69× | Keep Python |
| Python, 128 characters × 32 calls | Native | 2.07× / 1.98× | 2.00× / 1.78× | Consider Blood |
| Python, 384 characters × 16 calls | Native | **6.94× / 6.97×** | **6.31× / 5.61×** | Consider Blood |
| [leven](examples/distance/upstream/leven.mjs), 100,000 short comparisons | Native | 0.36× / 0.35× | 0.45× / 0.44× | Keep JavaScript |
| Same JavaScript workload | Wasm | 0.26× / 0.25× | 0.37× / 0.37× | Keep JavaScript |

**When does the port pay off?** Holding calls at 16, Linux first cleared the speed threshold at 128 characters in both runs. The first Mac did too. On a busier Mac the repeat needed 384. Check the whole interval and peak memory before switching.

![The repeat benchmark shows the first clear win at 128 characters on Linux and 384 on macOS.](docs/assets/hosted.svg)

[462 timing pairs](evidence/repeat.json) · [Hosted runs and intervals](docs/evidence.md#hosted-results) · [Memory and CPU](docs/evidence.md#distance-through-the-public-caller) · [Reproduce](scripts/benchmarks.py)

## Migrate a function

Try the automatic path in a new directory with the CLI, Blood and Clang installed.

```sh
printf 'def price(qty, cents):\n    return qty * cents - 3\n' > cart.py
blood-anything lift cart.py price --min 1 --max 20
blood-anything verify --plan lifted.json --seed 714 --fresh 24
printf '[3,10]' | blood-anything run --plan lifted.json --mode shadow
```

The last command should print **27**. Shadow mode runs both implementations and returns the original result. Inspect `lifted/port/port.blood`, its generated unit tests and the caller adapters. Add `--target both` at lift time for native and WebAssembly. [Supported expressions](docs/workflow.md#automatic-lifting) · [Switch and roll back](docs/bridges.md#switch-and-roll-back)

## Which languages work?

| Source | Profile | Automatic conversion | Tested callers |
| --- | --- | --- | --- |
| Python | cProfile | Bounded integer expression | Python ctypes |
| JavaScript, TypeScript | V8 samples and coverage | Bounded ESM expression | Node-API and WebAssembly |
| C, C++ | Process | Bounded integer expression | C and C++20 |
| Rust, Go | Process | Bounded integer expression | Rust FFI and Go cgo |
| Any executable | Process | Agent or manual port | Bytes or JSON over stdin and stdout |
| Blood application | Process | Already ported | Native executable and WASI preview 1 |

Automatic conversion handles a single arithmetic expression with checked integer bounds. Use a reviewed port for loops, state and applications. The [bridge guide](docs/bridges.md) covers the supported scalar and byte-buffer interfaces. [Try your language](docs/languages.md) · [Seven source languages, tested both ways](scripts/lifts.py) · [Real caller tests](scripts/abi.py)

### Compare programs from any language

Give both commands the same requests. This example needs Python and Node, with no Blood installation.

```sh
printf '%s\n' '{"n":41}' '{"n":0}' > inputs.jsonl
blood-anything compare --cases inputs.jsonl -- \
  python3 -c 'import json,sys; print(json.load(sys.stdin)["n"]+1)' ::: \
  node -e 'console.log(JSON.parse(require("fs").readFileSync(0,"utf8")).n+1)'
```

A pass means the two programs agreed on the observations you exposed. Return mutated buffers and application errors in the response. File changes under `BA_EFFECTS`, exit codes and stderr are compared too. Plain command comparison cannot establish which implementation ran. [Protocol and limitations](docs/protocol.md)

## Bring your coding agent

Pick the command for your project. Each installs a single skill file. You control when the agent runs.

| Agent | Install |
| --- | --- |
| Codex | `blood-anything skill codex` |
| Claude Code | `blood-anything skill claude` |
| OpenCode | `blood-anything skill opencode` |
| Other agents | Read [SKILL.md](src/blood_anything/skills/blood-anything/SKILL.md) |

> Read .blood-anything/TASK.md. Pick one boundary, freeze the original behavior and implement it in Blood. Test fresh inputs, measure through the real caller and show me how to roll back. Keep the original selected.

[Agent guide](docs/agents.md) · [Official Blood skill](https://github.com/anomalyco/blood/blob/v0.0.25/skills/blood/SKILL.md)

## Commands

| Goal | Command |
| --- | --- |
| Profile without starting a migration | `blood-anything profile -- node app.mjs` |
| Freeze the original | `blood-anything record` |
| Check the port, including saved regressions | `blood-anything verify` |
| Look for a compiler regression | `blood-anything verify --against /path/to/older/blood` |
| Measure startup, memory and caller time | `blood-anything bench --pairs 11` |
| Check saved evidence against local files | `blood-anything audit` |

For complete applications, start with the [stdin and stdout example](examples/cli). For reusable libraries, [build a native and Wasm bundle](docs/bridges.md). For an independent check of the repository's results, run `python3 scripts/audit.py` from a checkout. [Full workflow](docs/workflow.md)

## Security and privacy

Use trusted workloads. They run with your permissions. The verifier runs locally and requires no AI account. A recording can contain private input, output and file details. Review it before sharing. Use shadow mode only for pure operations. A successful replay cannot establish equivalence on unseen inputs. [Security policy](SECURITY.md)

## Prior art and license

Inspired by [Rust Anything](https://github.com/erkamyaman/rust-anything) and [CLI-Anything](https://github.com/HKUDS/CLI-Anything). This independent implementation targets [anomalyco/Blood](https://github.com/anomalyco/blood). Several tools share the name. Use **nazeeh111/blood-anything** for this CLI and [see how the projects compare](docs/research.md).

[MIT license](LICENSE) · [Third-party credits](THIRD_PARTY.md) · [Contributing](CONTRIBUTING.md) · [Report a bug](https://github.com/nazeeh111/blood-anything/issues)
