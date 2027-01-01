# Contributing

A good change lets someone migrate a real caller with less risk or less code. Start with
that caller and a small input. Keep the commands reproducible offline wherever possible.
Leave the original implementation and its license intact.

```sh
python3 -m unittest discover -s tests -v
python3 scripts/audit.py
node scripts/check_demo.mjs
python3 scripts/abi.py
python3 scripts/lifts.py --both
```

See [installation](docs/install.md) for compiler and linker setup. The first two commands
need only Python. Test any generated binding by compiling or executing it from a clean output
directory. Add both an accepted case and a counterexample. A dedicated regression should
continue to fail the faulty implementation, including its observed error or mutation.
Never refresh a fixture just to make a failing result disappear.

For a new source language, document separately how to run the executable, measure function
time, capture the meaningful boundary, translate supported syntax and load the result.
Keep unsupported syntax explicit. A process-level comparison does not qualify as automatic
conversion. Prefer the existing executable protocol to a new dependency.

For a performance claim, include size, repeat count, per-pair samples, environment, uncertainty
and the result through the caller. Keep failed attempts and unprofitable ports in the analysis.
[Release rehearsal](scripts/release.py) must pass before distributing new artifacts.

## Refresh the repository's compiler pin

The [release feed](docs/install.md#follow-the-release-feed-while-idle) updates the
local SDK. The repository keeps a separate, reproducible pin. Read the
upstream release and its upgrade notes before updating that pin.

### Use both CI replays

After an official release, the next push to `main` tests the new compiler
alongside the pinned one on Linux x64 and macOS arm64. With both checks
green, check out that exact commit and use Python 3.11+ and an authenticated
GitHub CLI. This path needs no local SDK or compiler downloads.

```sh
python3 scripts/promote_blood.py --ci
python3 scripts/promote_blood.py --ci --apply
python3 scripts/audit.py
python3 scripts/check_docs.py
git diff
```

The first command reads the two job receipts and cross-checks their revision,
attempt, release checksums, compiler versions, artifacts and observed results.
The second repeats the checks before preparing a local diff. Review the new
evidence file as well as the tracked changes. Neither command pushes or changes
your installed compiler. Keep historical benchmark pins fixed.

### Replay on a local Mac

Use a Mac with Apple Silicon, the prior pinned SDK active, Node, Clang
and a Wasm linker.

```sh
./bin/blood-anything toolchain sync --follow --wasm
python3 scripts/promote_blood.py
python3 scripts/promote_blood.py --apply
python3 scripts/audit.py
python3 scripts/check_docs.py
```

The [promotion check](scripts/promote_blood.py) requires the previous executable
to match the last recorded image. It replays the same application with both
compilers in separate stores and checks the original responses. The default
is a dry run. `--apply` prepares the registry, compiler badge, README label
and replay evidence locally. Review the changes and the two-host CI results.
Historical benchmark pins stay fixed.
