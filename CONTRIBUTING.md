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
