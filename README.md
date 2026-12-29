<p align="center">
  <a href="#try-the-offline-demo"><img src="docs/assets/drop.svg" width="128" height="104" alt="A pixel drop holding red and blue swatches"></a>
</p>

<h1 align="center">Blood Anything</h1>

<p align="center"><strong>Translate code to Blood. Check it against the original.</strong></p>

<p align="center">
  <a href="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml"><img src="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push" alt="Migration checks on main"></a>
  <a href="docs/install.md"><img src="docs/assets/compiler.svg" alt="Tested with Blood 0.0.26"></a>
  <a href="evidence/upstream.tap"><img src="docs/assets/pixelmatch.svg" alt="Pixelmatch upstream suite, 26 of 26 on native and Wasm"></a>
  <a href="LICENSE"><img src="docs/assets/license.svg" alt="MIT license"></a>
</p>

**Blood Anything** translates supported functions and small commands into editable [Blood](https://github.com/anomalyco/blood). Start with Python, JavaScript, TypeScript, Rust, Go, C, C++ or Ruby. Verify the result locally with your coding agent or the CLI. No AI account required.

```sh
blood-anything go -- python3 workload.py        # Run a trusted workload
blood-anything translate src blood-port --agent  # Or draft without running it
```

On Linux and macOS, Blood Anything verified **[12/12 automatic migrations](docs/comparison.md)** in our 440-call native challenge. [vincentkoc/blood-anything v0.3.0](https://github.com/vincentkoc/blood-anything/tree/8119453d9958005fea70ecec985a385c58dfc80b) verified **5/12** and declined six drafts. Its C port matched all 36 calls in a [separate replay](docs/comparison.md#check-the-c-observer-separately). Both tools passed all six controls.

On [17 functions from seven open-source projects](docs/evidence.md#automatic-translation-of-upstream-functions), native and WebAssembly builds each matched **4,886 calls** to the originals.

[Install](#install) · [Agents](#bring-your-coding-agent) · [First port](#migrate-a-function) · [Demo](#try-the-offline-demo) · [Benchmarks](#is-blood-faster) · [Docs](llms.txt)

## Install

Use [uv](https://github.com/astral-sh/uv) with Python 3.11+ on macOS or Linux.

```sh
uv tool install git+https://github.com/nazeeh111/blood-anything.git
blood-anything doctor
```

From a checkout, use `./bin/blood-anything`. [Packages and toolchain](docs/install.md)

## Bring your coding agent

```sh
blood-anything skill codex       # or claude, opencode, all
blood-anything status --agent
```

> Translate the hot function in src/score.py to Blood. Keep my edits. Test real inputs and edge cases. Show me the smallest failure or the evidence, and how to roll back.

`--agent` returns compact JSON with paths, skipped work and a suggested next command. `status` checks saved work without running it. For a pasted function, use [MCP](docs/agents.md#optional-mcp-server) or pipe source directly.

```sh
printf 'def fee(n): return 3 * n + 7\n' |
  blood-anything translate - --language python --agent
```

[Agent quickstart](docs/agents.md) · [Machine contract](docs/agents.md#machine-contract) · [Portable skill](src/blood_anything/skills/blood-anything/SKILL.md)

## Migrate a function

Paste into a shell in an empty directory. No compiler needed.

```sh
cat > maths.py <<'PY'
def gcd(a: int, b: int) -> int:
    while b != 0:
        a, b = b, a % b
    return abs(a)
PY
blood-anything translate maths.py draft
cat draft/port/port.blood
```

Python’s `-21 % 14` returns `7`. The generated loop uses `std.i64.rem_floor` to preserve that behavior.

Install [Blood and Clang](docs/install.md#compile-ports) to check 32 generated inputs. Only verify trusted code. The check executes the original module. Add `--target both` with the Wasm toolchain.

```sh
blood-anything verify draft
printf '%s' '{"function":"gcd","inputs":[[54,24],[-21,14],[0,0]]}' |
  blood-anything run --plan draft/blood-anything.json --mode shadow
```

Expect `[6,7,0]`. Shadow mode returns Python’s answer and reports differences. A mismatch blocks the port until it passes again.

[Call from Python](docs/translation.md#call-a-verified-port-from-python) · [Call from Node](docs/translation.md#call-from-node) · [Translate a Python command](docs/translation.md#translate-a-python-command) · [Switch and roll back](docs/bridges.md#switch-and-roll-back)

## Which languages work?

Pass a file, directory or `Cargo.toml`. Use `--app` for a [Python command](docs/translation.md#translate-a-python-command) or a [Node command with JS/TS imports](docs/translation.md#translate-a-node-command). Select a function and its helpers with `-f NAME`. The [report](docs/translation.md) explains why functions were skipped. Add `--strict` to fail on partial output.

| Start with | What to try |
| --- | --- |
| Python | Unicode strings, integer lists, loops and local helpers |
| JavaScript, TypeScript | [String filters](docs/translation.md#return-a-list-or-an-error), byte reductions and named imports |
| Rust | Byte iterators, [Option and Result](docs/translation.md#return-a-list-or-an-error), scalar matches and local modules |
| Go | UTF-8 strings, byte slices, loops and local functions |
| C, C++ | Free functions, typed locals and counted loops |
| Ruby | Top-level methods with scalar arguments, guards and implicit returns |
| Any executable | Compare arguments or stdin, stdout, errors and declared file effects |

Replay [608 calls across 19 exports](scripts/translations.py), [164 Unicode and arithmetic cases](scripts/check_text.py) and [47 checks of lists and tagged results](scripts/check_structured.py) on native and Wasm. See [both Python edit-distance functions](docs/evidence.md#automatic-unicode-edit-distance) translated without edits, and the [Go standard-library replay](evidence/go-stdlib.json).

## Try the offline demo

**Both programs return 38. One writes 76 wrong bytes.** [Pixelmatch](https://github.com/mapbox/pixelmatch) counts changed pixels and paints them red. We deliberately swapped red and blue in the Blood port.

[![JavaScript paints a red 38. The broken Blood port paints a blue 38. Both return 38.](docs/assets/cover.svg)](src/blood_anything/demo.html)

Run `blood-anything demo` or [download the HTML](src/blood_anything/demo.html) via **Download raw file**. Open it to run JavaScript and both Blood Wasm builds offline.

1. Inspect `output[72]`. The port wrote **0** instead of **255**.
2. Click **Isolate one pixel**. A [25-byte input](examples/pixelmatch/regressions/ba-29be3e1594568fb0.json) still triggers the bug.
3. Click **Apply fix**, then **Full image**. All **768 bytes** match.

The repaired native and Wasm builds each passed [26 upstream tests](evidence/upstream.tap). [Reproduce the bug](docs/evidence.md#the-wrong-image) · [Port scope](examples/pixelmatch/SCOPE.md)

## Where should I start?

Profile a representative workload from your project root.

```sh
blood-anything go -- python3 workload.py
```

Open `.blood-anything/TASK.md` for the ranking. For a supported candidate, review the code in `.blood-anything/draft/port/` and run `blood-anything verify .blood-anything/draft` on trusted sources. Your original stays in use.

In [this Python command](examples/boundary/tasks.py), moving the loop and its helper together cut **150,000 calls** into Blood to **one**. Python still won. Translating the [whole command](examples/boundary/standalone/port.blood) also removed Python startup. The generated executable printed the same `133085076` and ran **27.82× faster on Linux** and **8.17× faster on macOS**. The [repeat](evidence/automatic.json) measured 29.19× and 7.40×.

[Reproduce the 11 paired runs](docs/evidence.md#a-whole-command-generated-by-go) · [Raw timings](evidence/application.json) · [Ranking](docs/workflow.md#why-would-i-move-two-functions-together)

## Is Blood faster?

The [automatic translation](docs/evidence.md#automatic-unicode-edit-distance) of Python edit distance reached **6.27× on Linux** and **4.89× on macOS** for 384 characters × 16 calls on native builds. On Linux, Python won the shortest case.

We also tested a [handwritten Blood library](examples/distance/port/edit.blood) with Python and JavaScript. Each cell shows **first run / repeat**. Each median covers 11 process pairs, including startup, conversion and calls into Blood. **2×** means half the time. **Below 1×** favors the original.

| Caller and workload | Target | Linux x64 | macOS arm64 |
| --- | --- | ---: | ---: |
| [Python](examples/distance/upstream/levenshtein_distance.py), 8 characters once | Native | 0.64× / 0.66× | 0.69× / 0.69× |
| Python, 128 characters × 32 calls | Native | 2.07× / 1.98× | 2.00× / 1.78× |
| Python, 384 characters × 16 calls | Native | **6.94× / 6.97×** | **6.31× / 5.61×** |
| [JavaScript](examples/distance/upstream/leven.mjs), 100,000 short comparisons | Native | 0.36× / 0.35× | 0.45× / 0.44× |
| Same JavaScript workload | Wasm | 0.26× / 0.25× | 0.37× / 0.37× |

**When did Blood win?** At 16 Python calls per run, the full interval first cleared 1.10× at 128 characters on Linux and 384 on macOS in the repeat.

![Median speedups and intervals for 16 calls. At 256 characters on macOS the median reached 2.13×, but the interval crossed the threshold.](docs/assets/hosted.svg)

[Hosts and intervals](docs/evidence.md#hosted-results) · [462 timing pairs](evidence/repeat.json) · [Reproduce](docs/evidence.md#repeat-on-github-actions)

## Compare programs from any language

Feed two executables the same [JSON Lines cases](docs/protocol.md). Each reads a request from stdin and prints a JSON value. Include changed buffers in that value so the verifier can see them.

```sh
blood-anything compare --cases inputs.jsonl -- ./original ::: ./candidate
```

## Commands

| In a configured project | Command |
| --- | --- |
| Record the original | `blood-anything record` |
| Replay inputs and regressions | `blood-anything verify` |
| Measure time and memory | `blood-anything bench --pairs 11` |
| Check saved evidence | `blood-anything audit` |

[Full workflow](docs/workflow.md) · [Complete CLI example](examples/cli)

## Security and privacy

Commands run with your permissions. Review recordings for private data before sharing. Blood is pre-alpha. A pass covers only the inputs and effects you checked. [Security policy](SECURITY.md)

## Prior art and license

Inspired by [Rust Anything](https://github.com/erkamyaman/rust-anything) and [CLI-Anything](https://github.com/HKUDS/CLI-Anything). [How this project compares](docs/research.md)

[MIT](LICENSE) · [Credits](THIRD_PARTY.md) · [Contributing](CONTRIBUTING.md) · [Report a bug](https://github.com/nazeeh111/blood-anything/issues)
