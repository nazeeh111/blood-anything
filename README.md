<p align="center">
  <a href="#try-the-offline-demo"><img src="docs/assets/drop.svg" width="128" height="104" alt="A pixel drop holding red and blue swatches"></a>
</p>

<h1 align="center">Blood Anything</h1>

<p align="center"><strong>Translate code to Blood. Check it against the original.</strong></p>

<p align="center">
  <a href="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml"><img src="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push" alt="Migration checks on main"></a>
  <a href="docs/install.md"><img src="docs/assets/compiler.svg" alt="Tested with Blood 0.0.25"></a>
  <a href="evidence/upstream.tap"><img src="docs/assets/pixelmatch.svg" alt="Pixelmatch upstream suite, 26 of 26 on native and Wasm"></a>
  <a href="LICENSE"><img src="docs/assets/license.svg" alt="MIT license"></a>
</p>

**Blood Anything** turns functions and source trees into editable [Blood](https://github.com/anomalyco/blood). Start with Python, JavaScript, TypeScript, Rust, Go, C or C++. Compile the port and run the original inputs through native and WebAssembly builds. No AI account required.

```sh
blood-anything translate src --out blood-port
```

[Install](#install) · [First translation](#migrate-a-function) · [Try the demo](#try-the-offline-demo) · [Benchmarks](#is-blood-faster) · [Agents](#bring-your-coding-agent) · [Docs](llms.txt)

## Install

Use [uv](https://github.com/astral-sh/uv) with Python 3.11+ on macOS or Linux.

```sh
uv tool install git+https://github.com/nazeeh111/blood-anything.git
blood-anything doctor
```

A checkout also works directly with `./bin/blood-anything`. Translating source and running the demo need no compiler. To verify a port, [install Blood 0.0.25 and Clang](docs/install.md#compile-ports). Blood is pre-alpha.

## Migrate a function

Save this as `maths.py` in a fresh directory.

```python
def gcd(a: int, b: int) -> int:
    while b != 0:
        a, b = b, a % b
    return abs(a)
```

```sh
blood-anything translate maths.py draft
cat draft/port/port.blood
```

Review the generated loop. To compile and compare the two implementations, run this on trusted code. Add `--target both` with the [Wasm toolchain](docs/install.md#compile-ports).

```sh
blood-anything translate maths.py tested --verify
printf '%s' '{"function":"gcd","inputs":[[54,24],[-21,14],[0,0]]}' |
  blood-anything run --plan tested/blood-anything.json --mode shadow
```

Expect **[6,7,0]**. Shadow mode returns the original answer and reports differences. A mismatch blocks the port until it passes verification again. [Switch and roll back](docs/bridges.md#switch-and-roll-back)

## Which languages work?

The [seven-language test](scripts/translations.py) generates 12 function bodies in one package. All 320 inputs across 10 exports matched on native and Wasm. We also [replayed 1,685 inputs](evidence/translated.json) against selected functions from CPython, PNGJS, TheAlgorithms/Rust, imageproc and Ryu.

| Start with | What to try |
| --- | --- |
| Python, JavaScript, TypeScript | Arithmetic, branches, local helpers, byte loops |
| Rust, Go | Fixed-width scalars, slice reads, loops and local functions |
| C, C++ | Free functions, typed locals and counted loops |
| Any executable | Compare stdin, stdout, errors and declared file effects |

Translate a file, directory or `Cargo.toml`. A [report](docs/translation.md) lists what translated and what needs work. Use `--strict` to fail on partial output. For general applications, migrate one boundary at a time. A passing replay covers only the cases checked.

## Try the offline demo

**Both programs return 38. One writes 76 wrong bytes.** [Pixelmatch](https://github.com/mapbox/pixelmatch) counts changed pixels and paints them red. We deliberately swapped red and blue in the Blood port.

[![JavaScript paints a red 38. The broken Blood port paints a blue 38. Both return 38.](docs/assets/cover.svg)](src/blood_anything/demo.html)

Run `blood-anything demo` or [download the HTML](src/blood_anything/demo.html) with **Download raw file**. Open it in your browser. The original JavaScript and two compiled Blood WebAssembly modules run offline.

1. Inspect `output[72]`. The port wrote **0** instead of **255**.
2. Click **Isolate one pixel**. A [25-byte input](examples/pixelmatch/regressions/ba-29be3e1594568fb0.json) still triggers the bug.
3. Click **Apply fix**, then **Full image**. All **768 bytes** match.

The repaired native and Wasm builds each passed [26 upstream tests](evidence/upstream.tap). [Reproduce the bug](docs/evidence.md#the-wrong-image) · [Port scope](examples/pixelmatch/SCOPE.md)

## Where should I start?

If you already have a workload, run it from your project root.

```sh
blood-anything go -- python3 workload.py
```

The first run profiles the command and writes a plan and agent task under `.blood-anything/`. For a supported module, it also drafts Blood under `draft/port/`. The original stays in use.

In [this Python loop](examples/boundary/tasks.py), moving a helper meant **150,000 calls** into Blood. Moving its caller too left **one call**. Python still won on both hosts. [How the ranking works](docs/workflow.md#why-would-i-move-two-functions-together)

## Is Blood faster?

The same Blood edit-distance function beat Python on long strings and lost to JavaScript on short ones. Each cell shows **first run / repeat**, with 11 fresh process pairs per median. Times include startup, conversion and calls into Blood. **2×** means half the time. **Below 1×** favors the original.

| Caller and workload | Target | Linux x64 | macOS arm64 |
| --- | --- | ---: | ---: |
| [Python](examples/distance/upstream/levenshtein_distance.py), 8 characters once | Native | 0.64× / 0.66× | 0.69× / 0.69× |
| Python, 128 characters × 32 calls | Native | 2.07× / 1.98× | 2.00× / 1.78× |
| Python, 384 characters × 16 calls | Native | **6.94× / 6.97×** | **6.31× / 5.61×** |
| [JavaScript](examples/distance/upstream/leven.mjs), 100,000 short comparisons | Native | 0.36× / 0.35× | 0.45× / 0.44× |
| Same JavaScript workload | Wasm | 0.26× / 0.25× | 0.37× / 0.37× |

**How long is long enough?** Holding Python at 16 calls, the repeat first cleared our 1.10× threshold at 128 characters on Linux and 384 on macOS. We require the whole interval to clear it.

![Median speedups and intervals for 16 calls. At 256 characters on macOS the median reached 2.13×, but the interval crossed the threshold.](docs/assets/hosted.svg)

[Hosts and intervals](docs/evidence.md#hosted-results) · [462 timing pairs](evidence/repeat.json) · [Reproduce](docs/evidence.md#repeat-on-github-actions)

## Compare programs from any language

Give two executables the same [JSON Lines cases](docs/protocol.md). Each reads one request from stdin and prints one JSON value. Include any changed buffers in that value so the verifier can see them.

```sh
blood-anything compare --cases inputs.jsonl -- ./original ::: ./candidate
```

## Bring your coding agent

Run `blood-anything skill codex`, `blood-anything skill claude` or `blood-anything skill opencode` in your project to install [one skill file](src/blood_anything/skills/blood-anything/SKILL.md). After `go`, [ask your agent](docs/agents.md) to start here.

> Read .blood-anything/TASK.md. Port one function to Blood. Check fresh inputs, measure through the caller and show me how to roll back. Keep the original selected.

## Commands

| In a configured project | Command |
| --- | --- |
| Record the original | `blood-anything record` |
| Replay inputs and regressions | `blood-anything verify` |
| Measure time and memory | `blood-anything bench --pairs 11` |
| Check saved evidence | `blood-anything audit` |

[Full workflow](docs/workflow.md) · [Complete CLI example](examples/cli)

## Security and privacy

Commands run locally with your permissions. Review recordings for private data before sharing. A pass covers only the inputs and effects you checked. [Security policy](SECURITY.md)

## Prior art and license

Inspired by [Rust Anything](https://github.com/erkamyaman/rust-anything) and [CLI-Anything](https://github.com/HKUDS/CLI-Anything). [How this project compares](docs/research.md)

[MIT](LICENSE) · [Credits](THIRD_PARTY.md) · [Contributing](CONTRIBUTING.md) · [Report a bug](https://github.com/nazeeh111/blood-anything/issues)
