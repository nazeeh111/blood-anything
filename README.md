<p align="center">
  <a href="#try-the-offline-demo"><img src="docs/assets/drop.svg" width="128" height="104" alt="A pixel drop holding red and blue swatches"></a>
</p>

<h1 align="center">Blood Anything</h1>

<p align="center"><strong>Find the hot path. Translate it to Blood. Keep it if it wins.</strong></p>

<p align="center">
  <a href="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml"><img src="https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml/badge.svg?branch=main&amp;event=push" alt="Migration checks on Linux x64"></a>
  <a href="https://github.com/nazeeh111/blood-anything/actions/workflows/macos.yml"><img src="https://github.com/nazeeh111/blood-anything/actions/workflows/macos.yml/badge.svg?branch=main&amp;event=push" alt="Migration checks on macOS arm64"></a>
  <a href="docs/install.md"><img src="docs/assets/compiler.svg" alt="Tested with Blood 0.0.30"></a>
  <a href="evidence/upstream.tap"><img src="docs/assets/pixelmatch.svg" alt="Pixelmatch upstream suite, 26 of 26 on native and Wasm"></a>
  <a href="LICENSE"><img src="docs/assets/license.svg" alt="MIT license"></a>
</p>

**Blood Anything** is an open-source [Blood](https://github.com/anomalyco/blood) transpiler and migration CLI for Python, JavaScript, TypeScript, Rust, Go, C, C++, Ruby and Bash. Generate editable Blood and check native and WebAssembly builds against the original. Works locally with or without a coding agent.

```sh
blood-anything go --accelerate -- python3 workload.py 4000000
```

[Try this example](docs/benchmarks.md#can-a-python-cli-run-without-python) or [profile your own command](docs/accelerate.md). Blood Anything translates a supported hot path, checks the result and times the **whole application**, including startup and any bridge. You get an opt-in launcher only when the gain clears the threshold. Run the original command to switch back. After editing the source, [add `--refresh`](docs/accelerate.md#refresh-after-a-source-change) to test the same migration again.

**How much faster?** We turned a [two-file Python command](docs/benchmarks.md#translate-an-imported-python-function-into-a-standalone-command) using TheAlgorithms’ edit-distance function into a standalone executable. Comparing two 1,152-character strings ran **20.49× faster on Linux** and **5.94× faster on macOS**. At eight characters the Mac kept Python.

**Already have Rust tests?** [Run them through the generated binding](docs/rust.md#replay-inputs-from-rust-tests).
Blood Anything checks the actual return even if your test only checks that it’s positive.

```sh
blood-anything translate shop.rs draft -f charge --verify --rust-tests
```

**Keeping the Python caller?** [Replacing just the function](docs/benchmarks.md#can-translating-python-to-blood-make-an-application-faster) adds a bridge. Only the largest of these workloads cleared the 10% margin on both hosts.

| Workload | Linux x64 | macOS arm64 |
| --- | ---: | ---: |
| 384 characters × 16 | **4.46× faster** | **3.25× faster** |
| 128 characters × 32 | Keep Python | Keep Python |
| 8 characters × 1 | Keep Python | Keep Python |

[Reproduce all 66 pairs](docs/benchmarks.md#reproduce-and-audit) · [Raw data](evidence/trials-0.0.30.json) · [12/12 automatic native migrations](docs/comparison.md) · [Rust head-to-head](docs/benchmarks.md#blood-anything-vs-rust2blood)

[Install](#install) · [Accelerate](docs/accelerate.md) · [Agents](#bring-your-coding-agent) · [Translate](#migrate-a-function) · [Demo](#try-the-offline-demo) · [Benchmarks](docs/benchmarks.md) · [Docs](llms.txt)

## Install

Use [uv](https://github.com/astral-sh/uv) with Python 3.11+ on macOS or Linux.

```sh
uv tool install git+https://github.com/nazeeh111/blood-anything.git
blood-anything translate . --preview
```

Try it at the root of a project. [Preview](docs/translation.md#preview-a-project) shows callable functions, inferred types and skips without running your code or writing a draft. Translation needs no compiler. For verification and acceleration, [install Blood and Clang](docs/install.md#compile-ports) and run `blood-anything doctor`. From a checkout, use `./bin/blood-anything`.

**Track official Blood releases.** [Connect once](docs/install.md#follow-official-blood-releases) for hourly checks on compiler use. If `verify` finds an update, it tries your project with the new compiler before switching. A mismatch keeps the current version active.

```sh
blood-anything toolchain sync --follow
```

For [live checks while idle](docs/install.md#follow-the-release-feed-while-idle), leave `blood-anything toolchain watch` open. After an upgrade, [compare your own draft](docs/install.md#compare-your-application-after-an-upgrade) with `blood-anything verify draft --against previous`. Roll back with `blood-anything toolchain rollback`.

## Bring your coding agent

```sh
blood-anything skill codex       # or claude, opencode, all
blood-anything translate src --preview --agent
```

> Translate the hot function in src/score.py to Blood. Keep my edits. Test real inputs and edge cases. Show me the smallest failure or the evidence, and how to roll back.

`--agent` returns compact JSON with paths, skipped work and a suggested next command. `status` checks saved work without running it. For a pasted function, use [MCP](docs/agents.md#optional-mcp-server) or pipe source directly.

```sh
printf 'def fee(n): return 3 * n + 7\n' |
  blood-anything translate - --language python --agent
```

Editing one function in a 2,201-line Rust file took **1.29 ms on Linux** and **1.94 ms on macOS** in the persistent worker. [Every edited reply matched full translation](docs/benchmarks.md#editing-a-2201-line-rust-module). These are medians for independent numeric functions. [See what changes when 179 functions share a helper](docs/benchmarks.md#editing-linked-rust-functions).

[Persistent translation](docs/agents.md#persistent-translator) · [Agent quickstart](docs/agents.md) · [Machine contract](docs/agents.md#machine-contract) · [Portable skill](src/blood_anything/skills/blood-anything/SKILL.md)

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
| Python | [CLI arguments](docs/translation.md#pass-command-line-arguments), stdin, Unicode strings, integer lists, loops and local helpers |
| JavaScript, TypeScript | [Keep the Node caller](docs/accelerate.md#keep-the-node-caller), [string filters](docs/translation.md#return-a-list-or-an-error), byte reductions and named imports |
| Rust | [Replay inputs from existing tests](docs/rust.md#replay-inputs-from-rust-tests), [structs, enums, methods, iterators](docs/rust.md), wrapping arithmetic and local Cargo dependencies |
| Go | UTF-8 strings, byte slices, loops and local functions |
| C, C++ | Free functions, typed locals and counted loops |
| Ruby | Top-level methods with scalar arguments, guards and implicit returns |
| Bash | [Integer functions](docs/languages.md#bash-to-blood) with local variables and decimal output |
| Any executable | Compare arguments or stdin, stdout, errors and declared file effects |

Native and Wasm builds each matched [4,886 calls across 17 functions from seven open-source projects](docs/evidence.md#automatic-translation-of-upstream-functions). Replay [608 calls across 19 exports](scripts/translations.py), [164 Unicode and arithmetic cases](scripts/check_text.py) and [47 checks of lists and tagged results](scripts/check_structured.py) on native and Wasm. See [both Python edit-distance functions](docs/evidence.md#automatic-unicode-edit-distance) translated without edits, and the [Go standard-library replay](evidence/go-stdlib.json).

## Try the offline demo

**Both programs return 38. One writes 76 wrong bytes.** [Pixelmatch](https://github.com/mapbox/pixelmatch) counts changed pixels and paints them red. We deliberately swapped red and blue in the Blood port.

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

**One wrong return in 1,024 calls.** Both programs printed `True`. The saved sample missed the error. [See how shadow replay found and isolated it](docs/accelerate.md#what-if-the-application-hides-a-wrong-answer).

Open `.blood-anything/TASK.md` for the ranking and `.blood-anything/draft/port/` for editable Blood. Use [`--workloads`](docs/accelerate.md#try-several-input-sizes) to test small and large inputs separately. A win on a large batch can hide a slowdown on a single call.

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
| Translate a directory offline | `blood-anything translate src draft --agent` |
| Find [one wrong answer in 4,294,967,296](docs/agents.md#find-one-wrong-answer-in-4294967296) | `blood-anything prove draft --min -2147483648 --max 2147483647 --case-out edge.jsonl` |
| Test whether the checks catch a changed operator | `blood-anything mutate draft --limit 1` |
| Recheck trusted upstream edits | [`blood-anything sync draft --out next --verify`](docs/agents.md#resume-after-a-change) |
| Copy a verified binary or library | [`blood-anything export draft bundle`](docs/accelerate.md#export-the-verified-build) |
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
