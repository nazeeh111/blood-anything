# Blood Anything vs. vincentkoc/blood-anything

**In both published runs, this project verified 12 of 12 automatic native
migrations and vincentkoc v0.3.0 verified 5 of 12.** Both tools passed all six
controls. A separate check confirmed that a sixth port from v0.3.0 computed the right answers
even though its CLI could not record the C original.

This project maintains the test. We chose a small set of tasks, saw the source
and used failures to improve the translator. The input generator was fixed
[before the first run](https://github.com/nazeeh111/blood-anything/blob/65adab56169956940360d7dfddadb4f36ab3b5db/scripts/comparison_tasks.py).
The 32 additional inputs per task were withheld from both generators. They
are public and repeatable. These results apply to this set of tasks.

[Run on GitHub](https://github.com/nazeeh111/blood-anything/actions/runs/52397671352) · [Results and timings](../evidence/comparison.json) · [Check the report](../scripts/audit_comparison.py)

## Which programs worked?

[Linux x64](https://github.com/nazeeh111/blood-anything/actions/runs/52397671352/job/162077874860)
and [macOS arm64](https://github.com/nazeeh111/blood-anything/actions/runs/52397671352/job/162077875671)
gave the same outcomes. The columns compare
[nazeeh111 at 9113782](https://github.com/nazeeh111/blood-anything/tree/91137820869e2d66a0ec79d809c8c5a2402b0754)
and [vincentkoc at 8119453](https://github.com/vincentkoc/blood-anything/tree/8119453d9958005fea70ecec985a385c58dfc80b)
using Blood 0.0.25. Native is the common target. Each pass required an automatic
editable implementation, an unedited build, the tool's own replay and a check
against independent expected values.

| Source | Task | Calls | nazeeh111 | vincentkoc |
| --- | --- | ---: | --- | --- |
| vincentkoc | Rust inventory, optional stock and errors | 40 | Pass | Pass |
| vincentkoc | JavaScript float arithmetic | 36 | Pass | Pass |
| vincentkoc | JavaScript string-array filter | 36 | Pass | Pass |
| vincentkoc | Three-file Node shop command | 40 | Pass | Pass |
| This project | Optimized Python Levenshtein from TheAlgorithms | 36 | Pass | Declined `range` |
| This project | Rust discount in a Cargo workspace | 36 | Pass | Requires standalone source |
| This project | JavaScript charge with imported helper | 36 | Pass | Declined imported call |
| This project | Python fare command | 36 | Pass | Declined entry statement |
| CPython | Leap-year predicate | 36 | Pass | Pass |
| PNGJS | Paeth pixel predictor | 36 | Pass | Could not select CommonJS export |
| TheAlgorithms/Rust | Iterative Lucas numbers | 36 | Pass | Declined `u32` |
| New C11 example | Loop with negative remainders | 36 | Pass | Recording failed, 36/36 separately |
| **Verified by CLI** | **12 tasks** | **440** | **12/12** | **5/12** |
| Separate controls | Shipping in Python, JS, TS, Rust, Go and Ruby | 210 | 6/6 | 6/6 |

The C example matters. For `balance(1, 2)`, the original returns `-2`.
The peer observer read `4294967294`. Passing the declared C integer widths
to its observer restored `-2`. The [separate replay](#check-the-c-observer-separately)
credited the resulting agreement, while preserving the CLI failure.

## How long did the first draft take?

Median elapsed milliseconds, with the fastest and slowest of ten runs in
parentheses. This measures starting the CLI and writing one editable Python
translation. It says nothing about the speed of the generated application.

| Host | nazeeh111 | vincentkoc |
| --- | ---: | ---: |
| Linux x64 | **132.04** (128.35–138.02) | 153.58 (151.56–160.63) |
| macOS arm64 | **93.54** (88.79–96.59) | 105.54 (102.60–126.60) |

The [repeat on 9e97ece](https://github.com/nazeeh111/blood-anything/actions/runs/52403447553)
produced identical task outcomes and generated-source hashes. Draft medians
were **98.94 vs. 113.42 ms** on Linux and **160.22 vs. 182.27 ms** on macOS.
This CLI finished first in **39/40 pairs** across both runs. The
[raw file](../evidence/comparison.json) stores each repeat's new timings, revision
and SHA-256. The audit reconstructs both complete repeat reports using the
unchanged task rows and checks those digests.

The [earlier run](https://github.com/nazeeh111/blood-anything/actions/runs/52375210486)
verified nine tasks here, and vincentkoc drafted the Python example faster.
We deferred imports during static translation, then added Node commands,
Rust variants and string-array filters. Different runs can land on different
machines. Compare each tool with its partner on the same host.

## Reproduce

### Audit both published runs offline

Use the current checkout. The [combined report](../evidence/comparison.json)
includes the repeat since `304be45`. The audit checks the frozen task list,
outcomes, generated source digests and timings across both hosts. It then
reconstructs the repeat and checks its two file hashes. Neither translator runs.

```sh
python3 scripts/audit_comparison.py
```

### Run the current checkout on one host

The [manual workflow](../.github/workflows/compare.yml) runs on clean Linux
x64 and macOS arm64 hosts, one at a time. Use a clean checkout in a disposable
environment with [Blood 0.0.25](install.md#optional-project-local-compiler-download)
(`--blood-version 0.0.25`), Node 24+, Python 3.14, Go, rustc, Ruby and Clang. Review both repositories
before running. This executes third-party tools and inputs.

```sh
git clone --depth 1 --branch v0.3.0 https://github.com/vincentkoc/blood-anything.git ../peer
git -C ../peer rev-parse HEAD
(cd ../peer && npm ci --omit=dev --ignore-scripts --no-audit --no-fund)
python3 scripts/compare_tools.py --peer ../peer --cache ../inputs --out native.json &&
  python3 scripts/audit_comparison.py --native native.json --peer ../peer --cache ../inputs
```

The driver requires peer commit `8119453d9958005fea70ecec985a385c58dfc80b`.
[Upstream files](../scripts/translation-inputs.json) are pinned and checked
before use. Choose a fresh output path for each run. `--native` scores only
the supplied file. The optional pair `--peer` and `--cache` also rebuilds
the task fingerprints from local sources. Without `--native`, those flags
still audit the published results. To check a downloaded job artifact alone,
use `python3 scripts/audit_comparison.py --native native.json`.

### Rerun the historical revisions

Keep the current audit script. The first revision predates the combined
report and neither historical revision supports `--native`. After setting up
the peer and toolchain above, run both drivers in separate worktrees from a
checkout with full history.

```sh
for rev in 91137820869e2d66a0ec79d809c8c5a2402b0754 9e97ecec0f059e3467d0bd7c89e49cf6be1b9c8a
do
  git worktree add --detach "../ba-$rev" "$rev" &&
    python3 "../ba-$rev/scripts/compare_tools.py" --peer ../peer --cache ../inputs --out "native-$rev.json" &&
    python3 scripts/audit_comparison.py --native "native-$rev.json" --peer ../peer --cache ../inputs ||
    echo "Incomplete run for $rev" >&2
done
```

These are the first published revision and the repeat, in order. Report both
runs, including any failures. A single host cannot establish agreement across
hosts. Latency varies with machine, load and runtime versions.

## What counts

The [task definitions](../scripts/comparison_tasks.py) contain 12 tasks and
440 calls. Both tools get the same four examples from each project. The other
four are CPython, PNGJS, TheAlgorithms/Rust and a new C loop. The three
upstream functions were already part of our test coverage. Six additional
shipping-price controls from the peer exercise the same calculation across
languages. They are reported separately.

1. Supply the same source in fresh directories. Give function translators
   the seed rows and supply explicit signatures where required. No model,
   hand edits or supplied Blood implementations. Each CLI generates its own
   application entry point.
2. After generation, add 32 distinct probes per task. The drivers verify
   the unedited Blood source and check the recorded original against a
   separately implemented formula. Compare booleans strictly, numeric values
   by value, and application stdout, stderr and exit status exactly.
3. Require every row and a successful native verification. The local CLI uses
   `translate`, `verify` and `audit`. The [peer driver](../scripts/comparison_peer.py)
   uses `bridge --draft`, `record` and `diff`, or `app convert`, `app record` and
   `app gate`. A refusal earns no credit. An unexpected tool failure, invalid
   reference or missing dependency makes a run inconclusive.

### Check the C observer separately

The C task declares a signed `int` result. If the peer CLI rejects the recorded
type, [a separate probe](../scripts/comparison_c.mjs) reads its bridge metadata,
runs its observer unchanged, then repeats with the source's declared C types.
It compiles the untouched draft through the peer's own native harness. The
driver compares all outputs to the independent formula and records
`independent` matches separately. The official recording still failed.

## Draft latency

Time the first editable implementation of the annotated Python shipping
control. Use two warm-up pairs, then ten alternating pairs in fresh output
directories. Include CLI startup, parsing and file writes. Exclude source
execution, compilation and verification. Every timed implementation must
match the previously verified one. `draft_ns` gives the individual elapsed
times in nanoseconds. The CLIs write different supporting files.

This is a small, deliberately selected sample. It measures these tasks and
one drafting workflow. It cannot establish universal correctness, application
speed or a ranking for arbitrary projects.
