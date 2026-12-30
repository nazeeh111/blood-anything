# Blood Anything benchmarks

**Which rewrite should you ship?** In one Python program, switching a single
function to Blood saved time on large inputs and cost time on small ones.
The middle workload won on Linux and lost on macOS. An agent using only the
fastest case would have recommended the wrong switch on both hosts.

[Raw pairs and output hashes](../evidence/trials.json) ·
[Hosted run](https://github.com/nazeeh111/blood-anything/actions/runs/52587951284) ·
[Exact source](https://github.com/nazeeh111/blood-anything/tree/fea3d0567bfc5b17c7e4df46c4b019fcde660665) ·
[Offline audit](../scripts/audit_trials.py)

## Can translating Python to Blood make an application faster?

The [driver](../scripts/bench_application.py) calls an unmodified
[Levenshtein function from TheAlgorithms/Python](https://github.com/TheAlgorithms/Python/blob/9059f70e80e3be3c987b9e7c20d63f5053b0d440/strings/levenshtein_distance.py).
The script builds two Unicode strings with disjoint alphabets, so we can
independently check the exact sum. The driver contains no Blood-specific code.
The trial profiles the large case, translates one function and replays its
three distinct real inputs alongside generated cases. It checks bridge
receipts, times complete launches and tests the original after a source edit.

| Workload per process | Linux x64 | macOS arm64 |
| --- | ---: | ---: |
| 8 characters, 1 call | 0.27× [0.26, 0.27] | 0.27× [0.24, 0.35] |
| 128 characters, 32 calls | **1.16× [1.16, 1.18]** | 0.87× [0.77, 1.00] |
| 384 characters, 16 calls | **4.87× [4.74, 4.91]** | **2.54× [1.77, 3.60]** |

Bold means the launcher cleared the default 1.10× threshold. Ratios below
one favor Python. On the large case, original and launcher median times were
271 and 56 ms on Linux, 436 and 153 ms on macOS. The speedup is the median
of the paired ratios, which can differ from the ratio of those two medians.

Each cell includes startup, Python argument conversion, bridge calls, native
execution, result handling and the launcher checks at the recorded revision.
Translation, compilation and preflight verification are one-time setup and
excluded from steady use. The pinned revision predates additional checks on
the final decision file and new regression files. Re-run [the trial](accelerate.md)
for the cost of your installed version and your own inputs.

The brackets are 95% sign-test intervals for the median across 11 pairs of
fresh processes. Each pair alternates which side starts first. A diagnostic
warmup is excluded. These are separate intervals, conditional on the host,
workload and independent pairs. They do not measure variation across machines.
The raw data includes wall time, CPU time, bridge timing and OS peak RSS. Peak
RSS can include inherited pages and child-process accounting. The Linux
samples often share a floor. We make no claim of memory savings.

## How fast is translation for a coding agent?

[`blood-anything serve`](agents.md#persistent-translator) translates a stream
of inline requests without a new Python process for each edit. Each independent
pair compares a fresh CLI per request against one new worker for all five
requests. Both sides used the same Python installation and a primed bytecode
cache. All 105 replies per host matched, including file contents and refusals.

| Request | Linux fresh → worker | macOS fresh → worker |
| --- | ---: | ---: |
| Startup through first response | 49.10 → 49.04 ms | 79.92 → 75.96 ms |
| Different single function | 49.27 → 0.65 ms | 77.03 → 0.49 ms |
| Exact repeat | 49.14 → 0.27 ms | 76.91 → 0.08 ms |
| New 12-function module | 50.69 → 1.68 ms | 88.80 → 1.50 ms |
| One function edited in that module | 50.65 → 1.61 ms | 85.29 → 1.44 ms |
| **All five, including shutdown** | **287.82 → 61.34 ms** | **453.68 → 90.95 ms** |

Median speedup for the full session was **4.68× [4.64, 4.75]** on Linux and
**5.09× [4.03, 5.49]** on macOS over 21 pairs. For a changed single
function it was 76.55× [73.12, 79.84] and 143.31× [116.26, 205.55].
The first response had no clear advantage. Only the exact repeat exercised
the response cache. This run resubmitted the entire module on each edit and
predates per-function reuse. These numbers measure source generation.
Compilation and application execution are separate measurements.

## Blood Anything vs rust2blood

Both translators emitted and compiled **15 of 15 operations** in
[rust2blood's medium_module.rs](https://github.com/cinderflaer/rust2blood/blob/362834160a326b07b8e6e0236941572eba807b42/benches/medium_module.rs).
Both matched Rust on **386 of 386 native calls on each host**. The cases
include every byte classification, signed division, wrapping arithmetic,
enum discriminants and post-call state of the mutable accumulator.

| Median fresh-process package generation | Linux x64 | macOS arm64 |
| --- | ---: | ---: |
| rust2blood | 1.87 ms [1.71, 2.10] | 9.70 ms [8.15, 13.64] |
| Blood Anything | 78.16 ms [77.53, 79.09] | 119.89 ms [104.88, 128.67] |

**rust2blood generated packages faster.** The median paired ratio was 42.43×
[37.35, 45.65] on Linux and 11.34× [8.17, 14.33] on macOS. Each tool wrote
its normal package to a fresh directory. Blood Anything also emits the
command adapter and provenance report. We alternated order across 11 pairs
after two warmups. Compiler checks and replay ran separately. The two tools
have different implementation languages and output formats.

The [shared driver](../scripts/bench_rust_peer.py) adapts names, method syntax
and byte widths for the peer. It leaves translated bodies untouched and checks
typed observations against `rustc`. We wrote the cases after studying the
fixture. They are public, targeted probes. The comparison covers one known module. General workspace performance remains open. The peer's separate `--verify` command covered six
functions and 192 samples on Linux. That command exited nonzero on macOS,
where the shared native replay still passed. We do not know the cause.
The [separate 12-task comparison](comparison.md) measures automatic
verification by each CLI using different fixtures.

## Reproduce and audit

The project maintains these benchmarks. GitHub-hosted jobs used Blood 0.0.26
on Ubuntu 24.04 x64 and macOS 26 arm64. Python was 3.14.10 and 3.14.11,
respectively. Each machine ran both sides. Check the toolchain identities,
process order, input hashes and all raw pairs in [trials.json](../evidence/trials.json).
Reruns due to unavailable macOS capacity did not run a benchmark on the
cancelled machines. No timed pairs were discarded for being slow.

Audit the published data offline from the repository root with Python 3.11+.

```sh
python3 scripts/audit_trials.py
```

To repeat the historical experiment, use a clean checkout at
`fea3d0567bfc5b17c7e4df46c4b019fcde660665`. Use
[the workflow](../.github/workflows/benchmarks.yml) or install the
[toolchain](install.md#compile-ports), Python, Node 24, Git and Rust, then run
the following commands on a disposable host. Review third-party code first.
The Rust comparison builds and executes an external repository.

```sh
scratch=$(mktemp -d)
git clone https://github.com/cinderflaer/rust2blood.git "$scratch/peer"
git -C "$scratch/peer" checkout --detach 362834160a326b07b8e6e0236941572eba807b42
python3 scripts/bench_engine.py --pairs 21 --out "$scratch/engine.json"
python3 scripts/bench_application.py --pairs 11 --out "$scratch/application.json"
python3 scripts/bench_rust_peer.py --paired --runs 11 --checkout "$scratch/peer" --out "$scratch/rust.json"
```

Offline audit recomputes the summaries and checks recorded observation
digests. It cannot establish that an experiment ran honestly. A clean rerun
is the independent check. Neither these timings nor sampled agreement
establishes a best tool for all repositories.
