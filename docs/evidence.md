# Reproducing the evidence

## Shortest independent checks

```sh
python3 scripts/audit.py
node scripts/check_demo.mjs
```

The first script imports only the Python standard library. It checks the pinned source and build
digests, the mismatch and regression, the two compiler traces, recorded upstream test totals,
every timed answer, bridge call counts, medians and the decision intervals. It recomputes
binomial coverage independently of the CLI. The second evaluates the exact embedded JS oracle
and WebAssembly modules on both the full and reduced images. These checks do not reconstruct
a timing experiment or render a browser.

## Automatic translation of upstream functions

Across seven projects we replayed **4,886 calls per target** through 17 selected functions.
Each call supplies one row of arguments. The same input to two different functions counts twice.
The [Go results](../evidence/go-stdlib.json) cover 1,153 calls, [Unicode edit distance](../evidence/unicode.json)
covers 2,048 and the [other five projects](../evidence/translated.json) account for 1,685.

The [first replay](../evidence/translated.json) matched the original results on
**1,685 inputs per target**, native and WebAssembly. Blood Anything generated 11 function
bodies for 10 selected exports. The extra body is imageproc’s private `num_features` helper.
[CI repeated the replay on Ubuntu 24.04 and macOS 26](https://github.com/nazeeh111/blood-anything/actions/runs/52192867054)
at [68a60f4](https://github.com/nazeeh111/blood-anything/tree/68a60f4e8eab95f2e421d39b187dbb5e2a71416b).

| Source | Selected functions | Inputs per target |
| --- | --- | ---: |
| CPython | `isleap` for 1601–2000 and `leapdays` for 128 year pairs | 528 |
| PNGJS | `paethPredictor` on all triples from seven byte values | 343 |
| TheAlgorithms/Rust | `dynamic_lucas_number`, `square_pyramidal_number`, `signum` | 302 |
| imageproc | `number_of_haar_features` | 128 |
| Ryu | `div5`, `div10`, `div100` | 384 |

Use Python 3.14, Node 24, Rust and the [Blood toolchain](install.md#compile-ports).
The three upstream replays default to the [current release pin](../src/blood_anything/releases.json). For the
original 0.0.25 runs, put that release on PATH and add `--blood-version 0.0.25`
to each command. The [compiler replays](../evidence/) connect each later
reference to the original. All versions must match the same sources, generated
code, call counts and response digests.

Run from the repository root with a new output directory. The [replay script](../scripts/verify_translations.py)
downloads [pinned sources](../scripts/translation-inputs.json), checks their SHA-256 digests,
then runs the originals and both compiled targets. It checks the input and output digests
and the number of calls per function against the saved results.

```sh
python3 scripts/verify_translations.py --out translated-examples
```

For repeat runs add `--cache .blood-anything/inputs`. The script rechecks each
cached source and uses only named files. With a complete cache it needs no network.
Transient source requests get up to three retries. A wrong digest stops the run.

The Rust inputs contain selected functions extracted by line range. The Python and JavaScript
inputs are complete files. The results cover the listed functions and cases only. This
check measures neither project-wide coverage nor speed. [Sources and licenses](../THIRD_PARTY.md#translation-inputs)

### Go standard library

The [Go replay](../evidence/go-stdlib.json) translates five functions directly
from four complete source files in Go 1.26.12. It checks the installed sources
against SHA-256 hashes before running them. Use a 64-bit Go installation with
cgo and the same native and Wasm tools as above.

```sh
python3 scripts/verify_translations.py --go-stdlib --out translated-go
```

| Source | Selected functions | Inputs per target |
| --- | --- | ---: |
| [image/color](https://github.com/golang/go/blob/go1.26.12/src/image/color/color.go) | `sqDiff` on 11 × 11 ordered channel pairs, including unsigned wraparound | 121 |
| [encoding/csv](https://github.com/golang/go/blob/go1.26.12/src/encoding/csv/reader.go) | `lengthNL` on empty, every one-byte value and four multi-byte lines | 261 |
| [encoding/hex](https://github.com/golang/go/blob/go1.26.12/src/encoding/hex/hex.go) | `EncodedLen` and `DecodedLen` on lengths 0 through 256 | 514 |
| [encoding/ascii85](https://github.com/golang/go/blob/go1.26.12/src/encoding/ascii85/ascii85.go) | `MaxEncodedLen` on lengths 0 through 256 | 257 |

The five functions share a generated Blood package. Both replays check the
generated source digests and exact invocation counts on each target.
`python3 scripts/audit.py` recomputes all 4,886 expected answers with independent
formulas using the same input generator, without any compiler or network.
These samples establish agreement on selected functions. For broader coverage
limits see the [standard-library scan](research.md).

### Automatic Unicode edit distance

This test takes [TheAlgorithms/Python’s complete module](../examples/distance/upstream/levenshtein_distance.py)
unchanged and selects its two Levenshtein functions. The translator lowers nested loops,
recursion, code-point comparisons, list indexing, row updates and negative indices. The
[record](../evidence/unicode.json) includes the original and generated file digests.

```sh
python3 scripts/verify_distance.py --out translated-text
```

Each export sees 1,024 ordered pairs from 32 strings, including empty, NUL,
combining marks, emoji and right-to-left text. The oracle and both builds must
agree on every answer. An independent recursive implementation checks the
distances. Four more pairs per function exercise the in-process Python wrapper
in shadow and native modes. These eight fresh calls are outside the totals above.

Add `--bench` with a new output directory to time the optimized Python function
and its generated native and Wasm translations through the JSON adapters.
The [earlier distance measurements](#hosted-results) use the separately
[handwritten implementation](../examples/distance/port/edit.blood).

The [automatic translation timings](../evidence/automatic.json) below cover
11 fresh process pairs per size and target, through the generated adapters.
Each cell gives the median speedup and its interval. The launcher includes
Python on both native paths. Wasm calls use Node. Short inputs can favor
the original even if large inputs benefit from translation.

| Characters × calls | Target | [Linux x64](https://github.com/nazeeh111/blood-anything/actions/runs/52271688545/job/161650000085) | [macOS arm64](https://github.com/nazeeh111/blood-anything/actions/runs/52271688545/job/161649999494) |
| --- | --- | ---: | ---: |
| 8 × 1 | Native | 0.95× [0.94, 0.96] | 0.98× [0.95, 1.23] |
| 128 × 16 | Native | 1.58× [1.57, 1.59] | 1.45× [1.06, 1.70] |
| 384 × 16 | Native | 6.27× [6.17, 6.36] | 4.89× [4.56, 5.57] |
| 8 × 1 | Wasm | 0.96× [0.92, 1.03] | 1.00× [0.81, 1.63] |
| 128 × 16 | Wasm | 1.43× [1.40, 1.52] | 1.50× [1.30, 1.92] |
| 384 × 16 | Wasm | 5.36× [4.84, 5.58] | 4.84× [4.01, 5.43] |

On Linux the 8-character case favored keeping Python. On macOS the interval
for both 8-character results crossed 1.10×. Neither supported switching.
Every 384-character result cleared the threshold. The [offline audit](../scripts/audit.py)
reconstructs the timed text, recomputes edit distance, checks recorded answer
digests and derives the decisions from the raw pairs.

## A whole command generated by go

The [Python workload](../examples/boundary/tasks.py) calls a helper 150,000 times
and prints `133085076`. In the [adapter experiment](#hosted-results), Python still
had to start and load a library after we moved the loop. For this run the CLI
translated both functions and their entry point. The [generated executable's
source](../examples/boundary/standalone/port.blood) has no Python dependency.

| GitHub runner | Python median | Native median | Paired speedup | Median interval |
| --- | ---: | ---: | ---: | ---: |
| [Linux x64](https://github.com/nazeeh111/blood-anything/actions/runs/52261519080/job/161616327154) | 24.66 ms | 0.88 ms | **27.82×** | 26.07–31.55× |
| [macOS arm64](https://github.com/nazeeh111/blood-anything/actions/runs/52261519080/job/161616327437) | 44.01 ms | 6.32 ms | **8.17×** | 5.93–10.52× |

[Raw pairs](../evidence/application.json) include process startup. A
[second run](../evidence/automatic.json) with identical generated source gave
29.19× [27.41, 32.40] on Linux and 7.40× [5.10, 8.21] on macOS. The ratio
column is the median of 11 paired ratios, which can differ from dividing the
two time medians. RSS is the OS-reported process peak and can include memory
inherited from the launcher. We make no memory-savings claim. The run covers
one deterministic, no-input command. The compiler is free to optimize work
on fixed inputs. Results don't predict another program’s speedup.

Run these commands from a checkout with the [native toolchain](install.md#compile-ports)
and the CLI on your PATH. Use a fresh directory to keep the generated plan
separate from the example's existing integration experiments.

```sh
work=$(mktemp -d)
cp examples/boundary/tasks.py "$work/tasks.py"
(
  cd "$work" || exit 1
  blood-anything go -- python3 tasks.py
  blood-anything go --pairs 11 -- python3 tasks.py
  blood-anything audit
  blood-anything run --mode blood
)
```

The first run profiles Python and creates the Blood command. The second
checks the first response, compiles the program and times it after replay.
The [CI test](../scripts/check_programs.py) creates a fresh workspace for
each command and checks the output through the public CLI.

## Hosted results

We repeated all three experiments on [Ubuntu 24.04 x64](https://github.com/nazeeh111/blood-anything/actions/runs/52147318451/job/161256295031) and [macOS 15 arm64](https://github.com/nazeeh111/blood-anything/actions/runs/52147318451/job/161256295481) at [ca71b83](https://github.com/nazeeh111/blood-anything/tree/ca71b830768a5ac113acbaa85b53ea42833962b6). Each row used 11 process pairs. The versions were CPython 3.14.10 and Node 24.22.3 on Linux, CPython 3.14.11 and Node 24.24.0 on macOS, and Blood 0.0.25 on both. The large Python case used a different repeat count from the medium case. Use the fixed-call sweep for a comparison by length alone.

| Caller and input | Target | Linux median and interval | macOS median and interval |
| --- | --- | ---: | ---: |
| Python, 8 characters once | Native | 0.64× [0.63, 0.65] | 0.69× [0.65, 0.73] |
| Python, 128 × 32 | Native | 2.07× [2.06, 2.11] | 2.00× [1.77, 2.19] |
| Python, 384 × 16 | Native | 6.94× [6.89, 7.16] | 6.31× [6.07, 6.57] |
| JavaScript, 6 vs 7 × 100,000 | Native | 0.36× [0.35, 0.38] | 0.45× [0.43, 0.47] |
| Same JavaScript inputs | Wasm | 0.26× [0.25, 0.27] | 0.37× [0.36, 0.38] |
| Python, 150,000 crossings | Native | 0.09× [0.09, 0.09] | 0.13× [0.13, 0.14] |
| Python, one crossing | Native | 0.69× [0.68, 0.70] | 0.73× [0.70, 0.75] |

A ratio of 2 means that the port took half the time. The brackets give a range for the median under the [measurement policy](#measurement-policy). All numbers are rounded to two decimal places. For 16 calls at 64 characters the ratios were 0.84× and 0.88×. At 128 they rose to 1.38× and 1.46×. That is the first tested length whose lower bound passed 1.10× on both hosts.

The [full set of hosted summaries](../evidence/hosted.json) preserves the job log values, load averages, job IDs and archive digests. Both jobs ran the arithmetic audit before uploading their raw samples. [Linux archive](https://github.com/nazeeh111/blood-anything/actions/runs/52147318451/artifacts/17991826527) · [macOS archive](https://github.com/nazeeh111/blood-anything/actions/runs/52147318451/artifacts/17992013446). Actions archives may require sign-in and expire. The macOS runner reported high load, including 47.47 before Python and 28.47 before the sweep. These are observations of two hosts, not a prediction for a deployment.

### Repeating the experiment

We repeated the experiment on [Linux](https://github.com/nazeeh111/blood-anything/actions/runs/52155561375/job/161279006584) and [macOS](https://github.com/nazeeh111/blood-anything/actions/runs/52155561375/job/161292668787) at [b535894](https://github.com/nazeeh111/blood-anything/tree/b53589454ed12cee02e208519b84e1345af7026f). This time GitHub provided macOS 26 in place of macOS 15. The Python, Node and Blood versions were unchanged. The original macOS job did not get a runner. Only that job was retried. The hosted runners share resources, so compare directions and intervals alongside medians.

![At 16 calls per process the repeat cleared the speed threshold at 128 characters on Linux and 384 on macOS.](assets/hosted.svg)

The 384-character workload was faster on both hosts again. The 100,000-call JavaScript workload was slower on both targets again. The first qualifying length in the fixed-call sweep moved to 384 on the second Mac. Its 256-character median was 2.13× but its interval ran from 1.02× to 2.77×. This misses the rule requiring the lower end to exceed 1.10×. A port that looks promising can still need another measurement.

The [462 original and candidate timing pairs](../evidence/repeat.json) are the audit program's JSON lines from those jobs, grouped by host. The audit checked each timed response, the call count and the library identity on the runner before exporting these costs. The committed pairs support a separate check of every median, interval and decision without GitHub or the CLI. They do not contain the full application output or memory samples. Run the commands below for those details. The hosted results apply to the linked revisions. Rerun after changing a caller or a bridge.

## Original local run

The original results below come from one Apple silicon Mac, Darwin 27.3.0, Python 3.14.7, Node 24.14.0
and Blood 0.0.25 unless stated otherwise. **The host was severely oversubscribed**. The
distance trials recorded one-minute load averages of 261 and 333 on 10 logical CPUs at the start
of verification. Wall time includes scheduler delay and runtime startup. Absolute times and
ratios on another machine will differ. The local evidence supports a decision on these inputs
under these conditions. It is unsuitable as a general compiler speed claim.

## Repeat on GitHub Actions

In a checkout with Actions enabled, open **Migration checks** and select **Run workflow**.
Check **Run the three performance experiments on each host**. The workflow runs the
distance suite, fixed-call sweep and boundary experiment in sequence. It uploads raw
measurements only after the standard-library audit passes. A normal push runs the compiler,
upstream and package checks instead. Each job uses a fresh hosted runner.

Download and unpack the measurements for one host. From the corresponding source
revision recorded in `revision`, replace `results` with the unpacked directory and run

```sh
python3 scripts/audit.py results/benchmarks
python3 scripts/audit.py results/sweep
python3 scripts/audit.py results/boundary
```

The local reproductions below use temporary compiler stores. Each store is shared by
compatible builds in the same experiment and goes away when the process finishes.
The raw samples remain in your chosen output directory. To save just the paired times,
run `python3 scripts/audit.py --samples results/sweep > pairs.jsonl`. Each pair lists
original then candidate wall time in nanoseconds, independent of which process ran first.

## The wrong image

The input has 16 columns and 12 rows. Exactly 38 pixels differ, forming the digits 38. A
port that interchanges the red and blue stores returns 38 while 76 of the 768 output bytes
are wrong. The first disagreement is the red channel at offset 72. The generated repair
restores the two stores. The candidate is actually compiled twice. No presentation logic
simulates the wrong output.

```sh
python3 scripts/pixelmatch.py --out replay
python3 scripts/demo.py replay --out replay.html
node scripts/check_demo.mjs replay.html
```

The [reproduction script](../scripts/pixelmatch.py) creates a clean copy, plants the mutation
only in that copy, requires a mismatch, restores the source in a finally block and checks the
regression plus generated inputs. The reduced request occupies 25 canonical JSON bytes and
contains one RGBA pair. [Original observation and both build manifests](../evidence/pixelmatch.json)
· [Exact regression](../examples/pixelmatch/regressions/ba-29be3e1594568fb0.json)
· [Scope and unsupported inputs](../examples/pixelmatch/SCOPE.md)

### Upstream test suite

The following command pair uses a new output and downloads the pinned public test repositories
on the first run. The only switch is the imported implementation. The test file, PNG fixtures,
assertions and decoder are unchanged across runs. UPDATE is removed from the test environment.

```sh
blood-anything build examples/pixelmatch/port --entry pixels --target both --node --out pixel-build
python3 scripts/upstream.py --cache .blood-anything/upstream --bundle pixel-build
```

The [TAP output](../evidence/upstream.tap) records 26 passes per implementation, including
golden output images, transparent colors, masks, anti-aliasing and sliding windows. It covers
the upstream test cases, not every input accepted by the JS API. The generated challenge
is a separate experiment.

## Distance through the public caller

```sh
python3 scripts/benchmarks.py --out local-results
python3 scripts/audit.py local-results
python3 scripts/benchmarks.py --fixed --out local-sweep
python3 scripts/audit.py local-sweep
```

The baseline in [Python](../examples/distance/workload.py) is the optimized function from
TheAlgorithms/Python. In [JavaScript](../examples/distance/workload.mjs) it is the default
two-argument function from leven. The Blood source is shared. Different string units preserve
the caller's Unicode semantics. Every process parses its request, loads the implementation,
converts its inputs and serializes an answer. The comparison includes that work.

Median paired speedup equals the median of original wall time divided by candidate wall time
**within each pair**. Do not divide the marginal medians. RSS columns show the median of
per-process peaks in MiB. Times are milliseconds.

| Caller | Workload | Target | Original | Port | RSS original / port | Median and interval |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| Python | Empty strings | Native | 1,351 | 2,591 | 16.2 / 21.3 | 0.53× [0.22, 1.38] |
| Python | 8 × 1 | Native | 1,237 | 2,192 | 16.1 / 21.3 | 0.42× [0.23, 2.08] |
| Python | 128 × 32 | Native | 7,255 | 3,117 | 16.1 / 20.3 | 2.68× [1.90, 3.51] |
| Python | 384 × 16 | Native | 32,216 | 3,439 | 16.1 / 21.2 | 8.96× [6.25, 15.11] |
| JS | 6 vs 7 × 100,000 | Native | 5,949 | 16,953 | 60.1 / 62.1 | 0.35× [0.28, 0.45] |
| JS | 6 vs 7 × 100,000 | Wasm | 5,657 | 18,214 | 60.0 / 63.4 | 0.29× [0.23, 0.38] |

[All 12 buckets](../evidence/benchmarks/summary.json) · [Python observations](../evidence/benchmarks/python.json)
· [JavaScript observations](../evidence/benchmarks/leven.json)

For the large Python request, median child CPU time moved from 657 ms to 170 ms. Peak RSS
increased. A latency improvement is not automatically a memory improvement. In the short
JS loop, encoding strings and crossing the bridge repeatedly was a poor trade. The runner
recommended keeping JavaScript on both routes. The original sweep varies both size and
repetition count. Use the fixed-call sweep to investigate length alone.

## How many calls should cross the boundary?

A [single helper](../examples/boundary/tasks.py) runs 150,000 times per request. The
[measured profile](../evidence/boundary/profile.json) ranked moving both functions first.
Both experiments used a byte-identical native library, and both callers returned 133085076.
The adapter reports its call count on every process. Each plan used a separate series of
11 pairs against Python. Compare the two program designs cautiously because scheduling
differed across series.

| Boundary | Actual calls | Median candidate wall | Median candidate CPU | Paired ratio against Python |
| --- | ---: | ---: | ---: | ---: |
| [Move the helper](../evidence/boundary/split.json) | 150,000 | 15,268 ms | 464 ms | 0.11× [0.04, 0.54] |
| [Move caller and helper](../evidence/boundary/group.json) | 1 | 2,191 ms | 118 ms | 0.58× [0.20, 1.73] |

Batching removed 149,999 crossings. The grouped candidate still failed to establish a
win over Python. Keep the current route. Run `python3 scripts/boundary.py --out group-results`
to check both designs.

## Fixed-call sweep

![Speedup intervals by string length in a fixed 16-call Python workload](assets/crossover.svg)

With 16 calls per fresh process the first qualifying length was 128 (1.65×, interval
1.16–1.92). At 64 the median was already 1.35× but the interval was 0.55–4.41. The decision
changed between those sampled buckets. The measured range does not establish an exact
break-even length. At 384 the median was 8.21× and the interval 6.90–12.79. This check
also ran under extreme contention, with a one-minute load average above 500 at launch.
[Plan](../evidence/sweep/plan.json) · [All observations](../evidence/sweep/sweep.json) ·
[Seven decisions](../evidence/sweep/summary.json)

## Measurement policy

1. Verify the original, all configured targets and any extra benchmark inputs. Refuse
   unstable responses, stale files, missing calls and traps. Recheck all timed answers.
2. Start fresh processes. Warm both sides once per size. Alternate AB and BA order.
   Capture wall nanoseconds, CPU nanoseconds and peak resident bytes with wait4.
   This is a process peak, not peak memory for an entire application tree.
3. Measure parent input encoding and result decoding separately from child wall time.
   The empty request is startup plus a minimal operation. It is not a pure loader timer.
   The diagnostic pass measures aggregate bridge preparation and invocation inside the
   adapter. Invocation includes wrapper and runtime work. Normal timing disables these
   extra clocks but retains the call receipt. This is deliberate verification overhead.
4. Compute an exact, two-sided order-statistic interval of at least 95% coverage for a
   median under independent pairs. With 11 pairs the endpoints are the second and tenth
   ordered ratios. Require the lower endpoint to exceed 1.10×. Keep the original if the
   upper endpoint is at most 1.10×. Otherwise report inconclusive. Fewer than six pairs
   cannot pass. Autocorrelation, thermal changes and the many comparisons in a sweep
   limit the interpretation. Repeat on a quiet machine and check resource budgets separately.

## Toolchain and bindings

```sh
python3 scripts/abi.py
blood-anything verify --plan examples/cli/blood-anything.json --against previous
```

The [ABI test](../scripts/abi.py) compiles C, C++20, Rust and Go and runs Python, JS and TS
against generated files. It exercises byte slices, i32, u32, i64, u64, f64 and Boolean values,
including a deliberate trap followed by a legitimate zero. JS and TS are exercised on both
backends. TypeScript uses Node type stripping. Static type checking is separate.

After a managed upgrade, `previous` selects the prior verified SDK.
For other installations pass the older executable to `--against`. The
[first replay](../evidence/compilers.json) compared 0.0.24 to 0.0.25.
The [second replay](../evidence/compilers-0.0.26.json) compared 0.0.25 to
0.0.26. The [third](../evidence/compilers-0.0.27.json) compared 0.0.26 to
0.0.27. The [fourth](../evidence/compilers-0.0.28.json) compared 0.0.27 to
0.0.28. The [fifth replay](../evidence/compilers-0.0.29.json) compares 0.0.28
and [0.0.29](https://github.com/anomalyco/blood/releases/tag/v0.0.29) on
[Linux x64](https://github.com/nazeeh111/blood-anything/actions/runs/53064898599/job/164318445534)
and [macOS arm64](https://github.com/nazeeh111/blood-anything/actions/runs/53064898631/job/164318445927)
at [the same commit](https://github.com/nazeeh111/blood-anything/tree/22826439a1748b24994ec2a50dac5bf1039dd245).

The [sixth replay](../evidence/compilers-0.0.30.json) compares 0.0.29 with
[0.0.30](https://github.com/anomalyco/blood/releases/tag/v0.0.30) on
[Linux x64](https://github.com/nazeeh111/blood-anything/actions/runs/53079757732/job/164366444826)
and [macOS arm64](https://github.com/nazeeh111/blood-anything/actions/runs/53079757749/job/164366444919)
at [9eb8d17](https://github.com/nazeeh111/blood-anything/tree/9eb8d17cdb3fc93f05e06262006463056d45b9dc).

Each compiler used a separate store. All seven produced the same five observed
line counts on native and WASI, including binary input and an unterminated
line. `python3 scripts/audit.py` recomputes the expected responses and checks
the full chain. This covers one program and five inputs. Starting with 0.0.29,
the evidence includes both job attempts and their compiler and artifact hashes.

The recorded native callers ran with Apple Clang 21, Go 1.26.12 and a Rust 1.95.0-dev
host compiler at 96d65bc22 from [Anza platform-tools v1.59](https://github.com/anza-xyz/platform-tools/releases/tag/v1.59).
The Wasm linker was LLD 23.1.6. Use a recent stable Rust for the caller test. No Rust
compiler is required to run the CLI itself.
