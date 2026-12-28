# Native translation challenge

Can two tools turn the same source into editable Blood, compile it and reproduce
its behavior on new calls? The [driver](../scripts/compare_tools.py) runs this
checkout and [vincentkoc/blood-anything v0.3.0](https://github.com/vincentkoc/blood-anything/tree/8119453d9958005fea70ecec985a385c58dfc80b).
Both use Blood 0.0.25 on the same machine. The comparison uses native builds,
the common target.

## Reproduce

The [manual workflow](../.github/workflows/compare.yml) runs on clean Linux
and macOS hosts, one at a time. To run locally use a disposable environment,
the [pinned toolchain](install.md#optional-project-local-compiler-download),
Node 24+, Python 3.14, Go, rustc, Ruby and Clang. Review both repositories
before running. This executes third-party tools and inputs.

```sh
git clone --depth 1 --branch v0.3.0 https://github.com/vincentkoc/blood-anything.git ../peer
git -C ../peer rev-parse HEAD
(cd ../peer && npm ci --omit=dev --ignore-scripts --no-audit --no-fund)
python3 scripts/compare_tools.py --peer ../peer --out native.json
```

The driver requires peer commit `8119453d9958005fea70ecec985a385c58dfc80b`.
[Upstream files](../scripts/translation-inputs.json) are pinned and checked
before use. Pass `--cache DIR` to reuse previously checked sources.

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
