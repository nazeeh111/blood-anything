# Choosing a Blood transpiler

For a migration decision, start with the artifact you need.

| Goal | Where to start |
| --- | --- |
| Speed up an existing Python workload and keep a way back | [Profile and measure a guarded launcher](accelerate.md) |
| Translate Rust methods or selected Cargo dependencies | [Rust examples and limits](rust.md) |
| Compare Rust module translation with rust2blood | [Shared native outcomes and cold latency](benchmarks.md#blood-anything-vs-rust2blood) |
| Check automatic translation against the same inputs | [12-task native comparison](comparison.md) |
| Compare native and Wasm with the original application | [Two-host timings and full replays](evidence.md) |
| Port a language outside the translation subsets | [Executable comparison protocol](protocol.md) |

There is no score that combines general Rust coverage, translation speed,
application speed and effort without choosing weights. Treat them separately.
A compiling draft can still change a result, and a correct port can be slower.

## What this project builds on

The initial search covered public repositories on 27 December 2026. The [follow-up comparison](comparison.md) tested
vincentkoc v0.3.0 on 28 December. Several projects share this name. Links point to the specific implementations inspected, so a later release can
be evaluated on its own merits.

## What already existed?

We searched public repository names for blood-anything, then searched descriptions and
READMEs for ports, translators, transpilers and migration alongside Blood, anomalyco and
blood-lang. We cross-checked the [community catalog](https://github.com/Ucok23/awesome-blood/tree/fffea0822f7553c0429d26df70ef3e3257b399d1).
Six independent or substantially modified tools with this name surfaced. Mirrors, individual
application rewrites, syntax highlighting, an interpreter for Blood projects and schema
migration utilities do not answer the same migration question. Code search coverage can
change and unpublished projects are outside this review.

| Tool and inspected source | What it already does well | Consequence for this design |
| --- | --- | --- |
| [Erkam Yaman, Rust Anything 6.4.1](https://github.com/erkamyaman/rust-anything/blob/74abd121e58e00079c569653574eeb024c1bb345/src/go.rs) | Resumable workload-to-port loop, source-specific harnesses, profile advice, batching, separate diff and gate. Its [boundary probes](https://github.com/erkamyaman/rust-anything/blob/74abd121e58e00079c569653574eeb024c1bb345/src/boundaries.rs) use program constants and small domains. | Keep the simple go entry point. Quantify groups and their cut edges, time the full caller and leave activation explicit. Rust Anything has broader app, HTTP and language tooling. |
| [cinderflaer, rust2blood](https://github.com/cinderflaer/rust2blood/tree/ef7584defa0b665c38a2b7e78c8cb57676433dba) | Native Rust-to-Blood translation, workspace migration and static library verification. | [Replay its medium module](../scripts/bench_rust_peer.py) with explicit checks for mutable receiver state and all 256 byte values. |
| [agnogad 0.5.0](https://github.com/agnogad/blood-anything/blob/ea3887bbee8c8342ff17d6399bbb588093d5ecdb/src/profile.rs) | Dependency-free Rust CLI with byte and JSON harnesses, staleness checks, mutation challenges, wrappers and a profiler. | A universal worker is useful. A language count alone says little about what is automatically ported. Test profiler behavior against real runtime versions. |
| [vincentkoc 0.3.0](https://github.com/vincentkoc/blood-anything/tree/8119453d9958005fea70ecec985a385c58dfc80b) | Automatic Rust variants, arrays, floats and application entry points, with a native replay harness. | [The native comparison](comparison.md) covers all four, gives each tool the same additional calls and reports a C observer failure separately. |
| [vincentkoc 0.2.0](https://github.com/vincentkoc/blood-anything/tree/995bc2434b66e46fcbb37a1480413ab3d8cadb34/cli) | A substantially larger source translation surface, application composition, native delivery and [paired measurements](https://github.com/vincentkoc/blood-anything/blob/995bc2434b66e46fcbb37a1480413ab3d8cadb34/cli/paired.mjs). | Limit automatic conversion to a small reviewable subset, expose the same port on native and Wasm, and make the raw decision independently auditable. |
| [cmdr-chara, Tetanus](https://github.com/cmdr-chara/blood-anything/blob/c70a38330ad91433c527a973975352e99c4ad9f1/skills/blood-anything/scripts/translate.py) | Rust source translation and a [nightly rustc path](https://github.com/cmdr-chara/blood-anything/blob/c70a38330ad91433c527a973975352e99c4ad9f1/README.md#translate-your-code) for type-checked, macro-expanded crates. | Our [translator](translation.md) reads supported functions from nine languages, including Rust, without invoking Cargo. It can compare the same port with the original on native and Wasm. |
| [QromaDigital 0.1.7](https://github.com/QromaDigital/blood-anything/blob/91061f5bd798266a7f0ef8e25e7a88c96988fb97/src/blood.rs) | Rust Anything fork with extensive recording infrastructure, generated Rust glue and Blood dispatch. | Keep the compiler-produced header as the ABI authority. Python and Node consumers avoid a Rust toolchain dependency. |
| [0xCydral 0.3.0](https://github.com/0xCydral/blood-anything/blob/1d273e1a86c9efce6262492b0d7cbd6e50791410/src/blood.rs) | Explicit compiler identity and a real generated C bridge, plus checks for new software and ports. | Fingerprint actual compiler binaries in the report and replay the same inputs across releases. |
| [srsjony 0.1.0](https://github.com/srsjony/blood-anything/tree/0508cc87247a5aeb51a9fd17877d1964eeec5ad7/src) | Focused deterministic scalar ports, fresh cases, candidate contracts and mutation tests. | Preserve a bounded domain and add observable byte mutation, declared effects and a portable one-pixel regression. Runtime assertions are not general proofs. |

None of these projects is an upstream dependency. We do not assert that other tools cannot
observe a buffer exposed in an adapter. Pixelmatch demonstrates why the observation must be
specified, and the cost of failing to specify it.

## Replaying a shared Rust example

We translated all four functions in [Tetanus’s math.rs](https://github.com/cmdr-chara/blood-anything/blob/c70a38330ad91433c527a973975352e99c4ad9f1/examples/translate/math.rs).
The generated native and Wasm libraries each matched Rust on **128 inputs** from
our generator. We link to the original file without redistributing it. Review the
source before running these commands from this checkout with Rust and the
[Blood toolchain](install.md#compile-ports).

```sh
work=$(mktemp -d) &&
rev=c70a38330ad91433c527a973975352e99c4ad9f1 &&
sha=4bd16b3f8dd6258cd527f7f6085d782c5f18075f16e63ed7c89af81751b82a4f &&
url=https://raw.githubusercontent.com/cmdr-chara/blood-anything/$rev &&
curl -fsSL "$url/examples/translate/math.rs" -o "$work/math.rs" &&
printf '%s  %s\n' "$sha" "$work/math.rs" | shasum -a 256 -c - &&
./bin/blood-anything translate "$work/math.rs" "$work/port" --strict --verify --target both &&
./bin/blood-anything audit --plan "$work/port/blood-anything.json"
```

Check `$work/port/translation.json` for four verified exports and 128 samples.
This is a test of our CLI on a shared source file. Tetanus’s [workspace preview](https://github.com/cmdr-chara/blood-anything/blob/5c51b5f802893ec0380e3692cba6aa33b1dd2b54/docs/status.md#cargo-workspace-translation)
reports 12,867 of 29,796 active Rust bodies passing `blood check` on pz-rs.
We have not repeated that workspace experiment.

## How much Python translated?

In a [CPython 3.14.7 scan](../evidence/stdlib.json) on macOS arm64, the CLI read
152 standard-library files containing 1,603 top-level functions. It emitted **54**
bodies, including 32 from `operator.py`, and declined 1,549. Blood 0.0.25 accepted
the generated package. This scan includes private functions, excludes classes
and subpackages, and tests no runtime behavior.

Run `python3 scripts/translation_scale.py --check` to scan your installed Python.
Compare `sources_sha256` before comparing counts. For actual behavior checks,
see the [upstream function replays](evidence.md#automatic-translation-of-upstream-functions).

## A reproducible shared workload

[One Python file](../examples/boundary/tasks.py) calls a helper 150,000 times and prints
133085076. We ran the released macOS arm64 binaries of Rust Anything and agnogad, the
vincentkoc checkout and this CLI with the same file under Python 3.14.7. The
[recorded output](../evidence/profiles.json) contains the commands, versions, entry hashes,
status and both streams. The trial assesses the profile each tool produced.

| Implementation | Observation on this input |
| --- | --- |
| Blood Anything here | Measured 150,000 internal calls and ranked the caller and helper together. The machine-readable row estimates one remaining entry and reports its assumed cost. |
| Rust Anything | Identified the two functions, call count and parent. Recommended batching or moving the caller. Its output reports per-function ceilings. |
| agnogad 0.5.0 | Exited 1. The Python adapter unpacked profiler entries as pairs and raised ValueError. This is specific to the tested path and version. |
| vincentkoc 0.2.0 | **Incomplete.** The checkout returned a skipped source because @vscode/tree-sitter-wasm was unavailable. No profiling conclusion is drawn from this row. |

The other tools were reviewed at source level. Their function-contract, Rust-translator
or generated-crate workflows do not directly consume this same profiling command. The trial
does not rank their code generation or correctness. To rerun, supply local installations
and a complete vincentkoc checkout including its dependencies.

```sh
python3 scripts/profile_comparison.py --out comparison.json \
  --rust /path/to/rust-anything --agnogad /path/to/blood-anything \
  --vincentkoc /path/to/vincentkoc/bin/blood-anything.mjs
python3 scripts/boundary.py --out boundary-results
```

The second experiment checks the proposed boundary with actual Blood calls. Both plans
share the same kernel. One keeps the loop in Python and the other places it beside the helper.
The adapter must report the expected invocation count before either measurement is accepted.

## Why this architecture fits Blood

The [0.0.25 release](https://github.com/anomalyco/blood/releases/tag/v0.0.25) identifies the
source revision and its pre-alpha constraints. We inspected the [official skill](https://github.com/anomalyco/blood/blob/427981f4d5a53da52eaa1f70b75170bd23c2de46/skills/blood/SKILL.md),
[style and ownership guidance](https://github.com/anomalyco/blood/blob/427981f4d5a53da52eaa1f70b75170bd23c2de46/docs/style.md),
[compiler driver tests](https://github.com/anomalyco/blood/blob/427981f4d5a53da52eaa1f70b75170bd23c2de46/compiler/drive/build_tests.blood),
[FFI reference](https://github.com/anomalyco/blood/blob/427981f4d5a53da52eaa1f70b75170bd23c2de46/docs/guide/ffi.md)
and [Wasm benchmark harness](https://github.com/anomalyco/blood/tree/427981f4d5a53da52eaa1f70b75170bd23c2de46/bench/wasm).
Three details mattered in practice.

1. A native trap can look like a valid zero. The runtime's thread-local error must be read
   before another call clears it. A test exercises the trap and a later valid zero.
2. Exported slices lower to a pointer and a length. Mutable views must not alias live inputs.
   The JS bridge stages writes and reacquires memory views after a growth operation.
3. Version-specific compiler behavior can change before 1.0. We compile and replay with
   isolated stores for a two-version comparison. The tool does not upgrade user stores.

## Design influences and limits

- [CLI-Anything](https://github.com/HKUDS/CLI-Anything) makes the command line the common
  interface for people and agents. We keep one CLI and a portable instruction file.
- [TransCoder](https://arxiv.org/abs/2006.03511) and [automated tests for translation](https://arxiv.org/abs/2110.06773)
  motivate checking execution independently of who generated a candidate. Passing tests
  are evidence about those examples.
- [VERT](https://arxiv.org/abs/2404.18852) and [RustAssure](https://arxiv.org/abs/2510.07604)
  explore stronger forms of translation validation. Our executable checks do not
  perform symbolic execution or a proof over all inputs.
- [Hypothesis shrinking](https://github.com/HypothesisWorks/hypothesis/blob/master/guides/strategies-that-shrink.rst)
  informs the reduction goal. Keep the failing observable and save a replayable example.
- [GitHub Scientist](https://github.com/github/scientist) informs the decision to keep the
  original authoritative during shadow execution. [hyperfine](https://github.com/sharkdp/hyperfine)
  motivates warming both sides, avoiding implicit shell startup and retaining raw runs.

These are design inferences. The [raw evidence](evidence.md) is the basis for product claims.
