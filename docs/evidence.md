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

All results here come from one Apple silicon Mac, Darwin 27.3.0, Python 3.14.7, Node 24.14.0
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
The raw samples remain in your chosen output directory.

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
blood-anything verify --plan examples/cli/blood-anything.json --against /path/to/blood-0.0.24/blood
```

The [ABI test](../scripts/abi.py) compiles C, C++20, Rust and Go and runs Python, JS and TS
against generated files. It exercises byte slices, i32, u32, i64, u64, f64 and Boolean values,
including a deliberate trap followed by a legitimate zero. JS and TS are exercised on both
backends. TypeScript uses Node type stripping. Static type checking is separate.

The [compiler replay](../evidence/compilers.json) records separate 0.0.24 and 0.0.25 binary
hashes, fresh stores, the same five inputs and the same observed trace through native and
WASI. It is a regression sentinel for one program. It does not certify either compiler.

The recorded native callers ran with Apple Clang 21, Go 1.26.12 and a Rust 1.95.0-dev
host compiler at 96d65bc22 from [Anza platform-tools v1.59](https://github.com/anza-xyz/platform-tools/releases/tag/v1.59).
The Wasm linker was LLD 23.1.6. Use a recent stable Rust for the caller test. No Rust
compiler is required to run the CLI itself.
