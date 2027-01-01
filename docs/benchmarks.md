# Blood Anything benchmarks

**Where should the language boundary go?** We timed two ways to migrate
the same Python function. One compiles the [entire command](#translate-an-imported-python-function-into-a-standalone-command).
The other [keeps the Python caller](#can-translating-python-to-blood-make-an-application-faster)
and crosses a bridge. Each trial compares its own workloads against the
original process. Run both on your inputs before choosing.

## Translate an imported Python function into a standalone command

The [three-line driver](translation.md#call-a-function-from-the-next-file)
imports the unmodified [edit-distance function from TheAlgorithms/Python](https://github.com/TheAlgorithms/Python/blob/9059f70e80e3be3c987b9e7c20d63f5053b0d440/strings/levenshtein_distance.py)
and prints the distance between two arguments. Each process makes one call.
The inputs repeat `a🚆` and `bλ` to the same length. With no characters in
common, the answer must equal the number of Unicode code points per string.

| Host | Code points | Python | Guarded Blood | Paired speedup | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Linux x64 | 1,152 | 185.34 ms | 9.06 ms | 20.49× [19.44, 20.73] | Offer launcher |
| Linux x64 | 8 | 12.33 ms | 5.06 ms | 2.43× [2.41, 2.48] | Offer launcher |
| macOS arm64 | 1,152 | 180.85 ms | 30.47 ms | 5.94× [5.76, 6.81] | Offer launcher |
| macOS arm64 | 8 | 22.25 ms | 26.19 ms | 0.80× [0.71, 0.95] | Keep Python |

[All 44 timing pairs and peak memory](../evidence/command.json) ·
[Linux x64](https://github.com/nazeeh111/blood-anything/actions/runs/53110745716/job/164463889511) ·
[Apple Silicon](https://github.com/nazeeh111/blood-anything/actions/runs/53110745736/job/164463889918) ·
[Measured revision](https://github.com/nazeeh111/blood-anything/tree/af24bbb6c5a1b984286a09fd53a31b3a1711e862)

Times are median wall times, including startup and the native launcher's
checks. Profiling, compilation and 32 generated checks happen once before
timing. Speedup is the median of 11 paired ratios. Brackets show its 95%
sign interval. The lower bound must exceed 1.10× to offer a launcher.
These jobs used Blood 0.0.30 and Python 3.14.10 on Linux, 3.14.11 on macOS.

To repeat both command trials, [install the native and Wasm tools](install.md#compile-ports)
and run from a checkout.

```sh
python3 scripts/check_programs.py --python-commands
python3 scripts/audit_trials.py
```

The first command prints fresh `BA_IMPORTED` results and checks five more
cases on native and Wasm. It runs both exported programs on `kitten` and
`sitting` and checks that editing the imported file invalidates the launcher.
On the measured revision run the full `python3 scripts/check_programs.py`
without the filter. The second command audits the published data offline.

## Can translating Python to Blood make an application faster?

Keeping the Python caller was profitable on the largest workload. On a short
input the bridge more than tripled the cost. For the middle workload on Linux,
the interval crossed the 10% margin, so the launcher stayed off.

[Raw pairs and output hashes](../evidence/trials-0.0.30.json) ·
[Hosted run](https://github.com/nazeeh111/blood-anything/actions/runs/53168048633) ·
[Exact source](https://github.com/nazeeh111/blood-anything/tree/12f1bd5d9c7d011000a809d5215de36ec9b2dc7f) ·
[Offline audit](../scripts/audit_trials.py)

The [driver](../scripts/bench_application.py) imports an unmodified
[Levenshtein function from TheAlgorithms/Python](https://github.com/TheAlgorithms/Python/blob/9059f70e80e3be3c987b9e7c20d63f5053b0d440/strings/levenshtein_distance.py).
It compares Unicode strings with disjoint alphabets, so the correct distance
is the string length. The driver contains no Blood-specific code. The trial
profiles the large workload, translates one function and checks the three
distinct inputs observed at runtime alongside generated inputs. It checks
all 49 calls in a separate shadow run before timing.

| Workload per process | Linux x64 | macOS arm64 |
| --- | ---: | ---: |
| 8 characters, 1 call | 0.27× [0.27, 0.27] | 0.30× [0.29, 0.32] |
| 128 characters, 32 calls | 1.08× [1.06, 1.11] | 0.91× [0.86, 0.97] |
| 384 characters, 16 calls | **4.46× [4.16, 4.63]** | **3.25× [3.17, 3.34]** |

Bold means the whole interval cleared the default 1.10× threshold. Below
1×, Python won. Median wall time fell from 211 to 47 ms on Linux and
from 306 to 93 ms on macOS for the largest workload. Speedup is the
median of paired ratios, which can differ from the ratio of the medians.

Each pair times fresh processes including interpreter startup, argument
conversion, bridge calls, native execution, result handling and the
[launcher checks](accelerate.md#understand-the-decision). Translation,
compilation and initial verification are one-time setup costs excluded from
the per-run times. The trial verifies the actual number of Blood calls,
rejects a changed input and checks rollback after editing the original.

The [earlier 0.0.26 trial](https://github.com/nazeeh111/blood-anything/blob/ee6b1da7621b6583cab7cc527b764b7cb1d9c9a9/docs/benchmarks.md)
cleared the threshold for the medium Linux workload. That revision had fewer
launcher checks. The machines, runtime and compiler changed as well. Re-run
the trial on your own inputs before making a switch.

## Can a Python CLI run without Python?

Yes, for this [subtotal command](../examples/subtotal/workload.py). The translator
read its arguments and loop and generated a complete native program. For four
million iterations both machines offered a launcher. For ten, the Mac kept
Python. The application stayed unchanged throughout the trial.

| Host | Iterations | Python | Guarded Blood | Paired speedup | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Linux x64 | 4,000,000 | 230.09 ms | 12.46 ms | 18.56× [17.83, 19.26] | Offer launcher |
| Linux x64 | 10 | 13.36 ms | 7.93 ms | 1.69× [1.57, 1.73] | Offer launcher |
| macOS arm64 | 4,000,000 | 147.31 ms | 38.19 ms | 3.95× [3.07, 4.63] | Offer launcher |
| macOS arm64 | 10 | 27.16 ms | 40.53 ms | 0.61× [0.55, 0.81] | Keep Python |

[All 44 pairs](../evidence/subtotal.json) ·
[Linux x64](https://github.com/nazeeh111/blood-anything/actions/runs/53094053621/job/164411943758) ·
[Apple Silicon](https://github.com/nazeeh111/blood-anything/actions/runs/53094053568/job/164411943575) ·
[Measured revision](https://github.com/nazeeh111/blood-anything/tree/2bb30d13928b12d72d013a463d0fb8c532d53679)

This synthetic example measures startup and a simple loop. Each process
starts fresh. The candidate includes the launcher checks. Compilation,
profiling and test generation happen once, outside the timed pairs.
Python versions were 3.14.10 on Linux and 3.14.11 on macOS. Both jobs used
Blood 0.0.30. Columns show median wall times. Brackets give the 95% sign
interval for the median of 11 paired ratios. Results apply to these runners
and workloads.

To repeat it from a checkout with Blood and Clang installed, use a new
working directory and the original Python file.

```sh
repo="$PWD"
work=$(mktemp -d)
cp examples/subtotal/workload.py "$work/"
cd "$work"
printf '%s\n' '{"label":"small","args":["10"]}' > sizes.jsonl
"$repo/bin/blood-anything" go --accelerate --workloads sizes.jsonl -- python3 workload.py 4000000
"$repo/bin/blood-anything" status --agent
```

The [hosted test](../scripts/check_programs.py) checks both answers against
a closed-form sum, checks the original command, exercises every offered
launcher and confirms that changed arguments or edited source disable it.
Look for `BA_SUBTOTAL` in the logs. Each row lists the original and
candidate wall time and peak memory in the order specified in the JSON file.
Use `python3 scripts/audit_trials.py` from the checkout to verify the
published measurements offline.

## How fast is translation for a coding agent?

[`blood-anything serve`](agents.md#persistent-translator) accepts a stream of
source edits. Each independent pair compares a fresh CLI per request against
one new worker for five requests. Both used the same Python installation and
a primed bytecode cache. All 105 replies per host matched.

| Python request | Linux fresh → worker | macOS fresh → worker |
| --- | ---: | ---: |
| Startup through first response | 41.42 → 41.34 ms | 105.92 → 87.33 ms |
| Different single function | 41.32 → 0.42 ms | 83.58 → 0.49 ms |
| Exact repeat | 41.38 → 0.06 ms | 87.39 → 0.08 ms |
| New 12-function module | 42.15 → 1.57 ms | 100.24 → 1.76 ms |
| One function edited in that module | 42.20 → 0.66 ms | 101.53 → 0.73 ms |
| **All five, including shutdown** | **237.22 → 49.79 ms** | **510.60 → 97.59 ms** |

Median speedup for the full session was **4.76× [4.72, 4.80]** on Linux and
**5.21× [4.79, 5.85]** on macOS over 21 pairs. Startup had no clear advantage.
Only the exact repeat exercised the full-response cache.

### Editing a 2,201-line Rust module

The worker receives the entire document after each change. We edited one
different function at a time in a 200-function numeric fixture. Each edit
built on the last. All 11 replies on each host matched full translation
byte for byte. Each edit changed the generated Blood.

| Host | Full translation | Reuse unchanged functions | Paired speedup |
| --- | ---: | ---: | ---: |
| Linux x64 | 56.36 ms | 1.29 ms | **44.02× [41.89, 45.65]** |
| macOS arm64 | 76.14 ms | 1.94 ms | **36.49× [29.53, 45.48]** |

This is a comparison within Blood Anything. Both paths use the JSON request
handler in an existing process with an empty whole-response cache. They
include decoding and encoding. The first document is recorded separately.
Transport, compilation and runtime are excluded. Reuse is limited to
[eligible modules](agents.md#persistent-translator). This fixture consists
of independent functions and is favorable to reuse.

### Editing linked Rust functions

Changing a small helper used by 179 functions took **1.20 ms on Linux**
and **0.79 ms on macOS**. Changing a much larger function that calls all
179 helpers still required translating that function. All 22 edited replies
on each host matched full translation byte for byte.

**Linux x64 · Python 3.14.10**

| Rust edit | Full | Reuse | Paired speedup |
| --- | ---: | ---: | ---: |
| Helper used by 179 callers | 29.23 ms | 1.20 ms | 24.18× [23.91, 27.10] |
| Caller using 179 helpers | 35.51 ms | 15.91 ms | 2.23× [2.21, 2.25] |

**macOS arm64 · Python 3.14.11**

| Rust edit | Full | Reuse | Paired speedup |
| --- | ---: | ---: | ---: |
| Helper used by 179 callers | 16.46 ms | 0.79 ms | 20.94× [18.96, 21.92] |
| Caller using 179 helpers | 21.47 ms | 10.63 ms | 2.03× [1.94, 2.05] |

[Raw pairs](../evidence/linked-rust.json) ·
[Linux job](https://github.com/nazeeh111/blood-anything/actions/runs/53016890679/job/164160176006) ·
[macOS job](https://github.com/nazeeh111/blood-anything/actions/runs/53016890914/job/164160176829) ·
[Measured source](https://github.com/nazeeh111/blood-anything/tree/f525850348eb824562d2cae335a332ecc938b522)

The tables use the matched hosts in `repeat`. The raw file retains the
[first Linux run](https://github.com/nazeeh111/blood-anything/actions/runs/52998742304/job/164099310880)
at [1e715ff](https://github.com/nazeeh111/blood-anything/tree/1e715ff13a3b6f2092eaaead604f61dba6b030bf).
The audit checks that all three runs produced the same Blood for every edit.

The fixtures are synthetic 180-function Rust modules. Both handlers
receive the complete source and an empty cache of exact replies. Each fixture
alternates order across 11 pairs and records the initial document separately.
Speedups are medians of paired ratios. They measure translation within the
worker and exclude transport, compilation and application runtime.

To repeat on the current checkout, choose a new output path.

```sh
python3 scripts/bench_engine.py --linked-rust --pairs 11 --out edits.json
python3 scripts/audit_trials.py --linked edits.json
python3 scripts/check_migration.py edited_helpers
```

The audit regenerates every input, retranslates without reuse and checks
the output hashes, elapsed times, CPU summaries and intervals. The last
command takes a separate edited package from the live worker, compares it
to a clean translation and replays it against Rust on native and WebAssembly
targets. Only that step needs compilers.

## Blood Anything vs rust2blood

Both translators emitted and compiled all **223 operations** across
[three fixtures from rust2blood v0.1.13](https://github.com/cinderflaer/rust2blood/tree/7925045ebdff6843b3a41b2199f5de12ade4e26b/benches).
Each matched the original on **1,010 of 1,010 native calls on each host**.
Most functions are synthetic. The 200-function file is one module, with no
workspace dependency graph. This result measures three fixtures.

| Rust input | Functions | Native calls | What the driver checks |
| --- | ---: | ---: | --- |
| Small numeric | 8 | 24 | Signed, unsigned and floating-point results by bits |
| Medium module | 15 | 386 | Methods, all byte classifications, enums, wrapping and mutable receiver state |
| Generated numeric | 200 | 600 | Three argument pairs per function and all returned values |

**rust2blood generated fresh packages faster on every fixture.** Times below
include process startup and file writes. Compilation and replay ran separately.
The tools use different output formats. Blood Anything also writes a provenance
report and, for the medium module, a command adapter.

| Input and tool | Linux x64 | macOS arm64 |
| --- | ---: | ---: |
| Small · rust2blood | 2.00 ms [1.91, 2.38] | 10.60 ms [8.04, 13.11] |
| Small · Blood Anything | 61.03 ms [60.01, 62.46] | 100.17 ms [90.03, 124.86] |
| Medium · rust2blood | 2.49 ms [2.27, 2.80] | 9.53 ms [7.43, 10.21] |
| Medium · Blood Anything | 69.43 ms [65.38, 71.14] | 97.37 ms [93.24, 125.88] |
| Large · rust2blood | 4.67 ms [4.49, 12.90] | 11.67 ms [10.64, 15.82] |
| Large · Blood Anything | 120.04 ms [117.28, 121.79] | 158.84 ms [146.46, 178.04] |

The separate **in-process** comparison also favored rust2blood. It ran five
full translations per timed block without launching a fresh process for
each translation. Blood Anything used `lower_snippet` with no reuse and
rust2blood used its own `bench` timer. These measure different internal
pipelines. The Rust edit test above measures a different operation.

| Median per full translation | Linux, BA / rust2blood | macOS, BA / rust2blood |
| --- | ---: | ---: |
| Small | 1.216 / 0.066 ms | 1.281 / 0.079 ms |
| Large | 56.229 / 2.271 ms | 69.943 / 3.944 ms |

The [medium driver](../scripts/bench_rust_peer.py) adapts symbol names, method
syntax and byte widths. The [numeric driver](../scripts/bench_scale.py) adds
a stdout observer to a separate copy of each package, granting that copy
stdio if the manifest explicitly lists no capabilities. The unmodified packages
must pass `blood check` first. No translated function body is changed.
Numeric results must match both `rustc` and independent calculations.

The peer's own `--verify` command separately checked 13 functions and 416 samples
on Linux. It exited nonzero on macOS. The shared native driver passed there.
We did not establish why the peer's standalone command failed. The
[12-task comparison](comparison.md) measures automatic verification on
different inputs. None of these probes establishes universal equivalence.

## Reproduce and audit

These two-host trials ran on Ubuntu 24.04 x64 and macOS 26 arm64 with Python
3.14.10 and 3.14.11, respectively. The project maintains the benchmarks.
Each host ran both sides with Blood 0.0.30. The peer's manifest declares
0.0.26. The benchmark overrides toolchain selection for a matched run.
All raw pairs, build and observation hashes, CPU times and OS peak RSS
are in [trials-0.0.30.json](../evidence/trials-0.0.30.json). RSS can include inherited
pages and child accounting. We make no memory savings claim.

Brackets give per-experiment 95% sign-test intervals for the median,
conditional on the host, workload and independent pairs. They do not measure
variation across machines. The trials alternate order, using 11 timed pairs
except for the five-request Python test, which uses 21. Fresh package timings
exclude two warmups. The other series exclude an initial run. No timed pair
was discarded for being slow.

Check the published numbers offline with Python 3.11+.

```sh
python3 scripts/audit_trials.py
```

To repeat the two-host trials in `trials-0.0.30.json`, use a clean checkout at
`12f1bd5d9c7d011000a809d5215de36ec9b2dc7f`. Run
[the pinned workflow](https://github.com/nazeeh111/blood-anything/blob/12f1bd5d9c7d011000a809d5215de36ec9b2dc7f/.github/workflows/benchmarks.yml) or install the
[toolchain](install.md#compile-ports), Python, Node 24, Git and Rust.
Review the third-party code before running on a disposable host.
The Rust trial runs the peer compiler and its pinned input generator.

```sh
scratch=$(mktemp -d)
git clone https://github.com/cinderflaer/rust2blood.git "$scratch/peer"
git -C "$scratch/peer" checkout --detach 7925045ebdff6843b3a41b2199f5de12ade4e26b
python3 scripts/bench_engine.py --pairs 21 --out "$scratch/engine.json"
python3 scripts/bench_application.py --pairs 11 --out "$scratch/application.json"
python3 scripts/bench_rust_peer.py --paired --scale --runs 11 --checkout "$scratch/peer" --out "$scratch/rust.json"
```

The [earlier raw results](../evidence/trials.json) and
[their interpretation](https://github.com/nazeeh111/blood-anything/blob/00ba89a4e21d90cc9380347120fb0350f99048d3/docs/benchmarks.md)
use Blood 0.0.28 and rust2blood 0.1.11. The same three input fixtures and
observers ran in both trials. Runner and tool changes prevent attributing
timing differences to any one code change.

Offline audit checks recorded observations and recomputes the summaries.
A clean rerun is the independent check.
