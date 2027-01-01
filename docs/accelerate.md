# Speed up a Python or Node command with Blood

`blood-anything go --accelerate` answers a specific question. Does moving this
workload to Blood save time **after** startup, conversion and the checks needed
to switch safely? It times the exact launcher it offers. Your existing command
still runs the original.

Install [the CLI, Blood and Clang](install.md#compile-ports). Use trusted,
repeatable programs. The profiler, verification and benchmark execute user code
many times with your permissions.

## Start with a command

From a fresh project directory, try this [Python command](../examples/subtotal/workload.py).

```sh
cat > workload.py <<'PY'
import sys

def subtotal(n: int) -> int:
    total = 0
    for i in range(n):
        total += i % 7
    return total

if __name__ == "__main__":
    print(subtotal(int(sys.argv[1])))
PY

blood-anything go --accelerate -- python3 workload.py 4000000
```

The expected answer is `11999994`. This whole command fits in Blood. The
candidate reads `4000000` directly from the command line and starts without
Python. The original script stays in place. `--agent` reports `kind: app`.
[Compare both input sizes on Linux and macOS](benchmarks.md#can-a-python-cli-run-without-python).
Use [`translate --app`](translation.md#pass-command-line-arguments) to export
a standalone native executable and the same implementation as WebAssembly.

### When only part of the application translates

For a larger Python driver, the profiler ranks functions and caller groups.
If the first entry cannot be translated, the tool checks the next candidate.
A `library` trial keeps the selected function's argument binding and replaces
its body only inside a separate Python process. A native call receipt checks
that the measured work actually reached Blood.

This trial also records actual arguments to the selected Python function and
replays those calls against the compiled library. Two runs must agree. For
each workload it retains up to 32 distinct argument lists, including the first,
last and lexicographic extremes. The report distinguishes observed examples
from generated tests and flags truncation. The call recorder runs separately
from the timed processes.

**Why check the function if the app already matched?** An application that
prints `score(921) > 0` prints the same thing whether the result is 42 or 43.
[This regression test](../scripts/check_boundary.py) hides exactly that bug
from the final output. It then detects the wrong intermediate value, saves
the failing call and checks the repair. Run `python3 scripts/check_boundary.py`
from the checkout to reproduce it.

### A Python driver with an imported function

When the command directly prints the result of one function from a sibling
file, the translator can compile the function, its helpers and argument
handling into one executable. A change to either file invalidates the trial.
[Try the two-file command](translation.md#call-a-function-from-the-next-file)
using the original Python edit-distance implementation.

### Other standalone commands

A [Python stdin program](translation.md#translate-a-python-command) or
[JavaScript or TypeScript argument parser](translation.md#translate-a-node-command)
can also become a standalone executable. Try these in separate projects.

```sh
blood-anything go --accelerate --stdin input.txt -- python3 prices.py
blood-anything go --accelerate -- node tally.mjs 10000
```

## Try several input sizes

In the first example, vary the number of iterations. Keep the same primary
invocation. Each JSON Lines entry adds one named set of arguments **after**
the script name. The first case is always `profile`.

```sh
printf '%s\n' '{"label":"small","args":["10"]}' \
              '{"label":"medium","args":["250000"]}' > sizes.jsonl
blood-anything go --accelerate --workloads sizes.jsonl -- python3 workload.py 4000000
```

Use `--stdin input.txt` with entries like `{"label":"batch","stdin":"batch.txt"}`
to vary input bytes instead. Paths are relative to the project root. Select
distinct inputs and supply no more than 63 additional cases. A case cannot
replace the script or executable. Only the first invocation chooses the boundary.
Every case goes through the original and the same compiled candidate **before**
timing. A disagreement stops the trial. A small case that loses on time can
stay on Python while a winning large case gets a launcher.

For an existing open-source implementation, run this from the repository root.

```sh
python3 scripts/bench_application.py --pairs 11 --out trial.json
```

The [driver](../scripts/bench_application.py) imports the unmodified
[Levenshtein implementation](../examples/distance/upstream/levenshtein_distance.py).
It checks a known answer, the number of actual calls, the launchers, a changed
source and rollback. The output includes the individual timing pairs.

## Understand the decision

| Outcome | What to do |
| --- | --- |
| `prepared` | Use the printed `Run` command for that exact case. The original is unchanged. |
| `kept` | Stay on the original. A missing candidate, slower timings or insufficient evidence can all lead here. |
| `blocked` or `mismatch` | Review the diagnostic or regression before another run. No new switch is authorized. |

To pick up a project later, run `blood-anything status` at its root.
It audits the most recently modified trial without running the workload.
If the result is stale, keep using the original. To inspect the underlying
plan separately, use `status --plan .blood-anything/plan.json`. For an agent,
`status --agent` returns a bounded summary and an audit command without the
workload arguments or stdin.

If you edit a generated port, review the changes and run
`blood-anything verify .blood-anything/draft`. Then repeat the same
`go --accelerate` command. It checks the edited source against the saved
evidence before profiling and reruns the workload before timing. A partial
translation can accelerate a supported function while leaving other code
in place. It cannot approve a pending compiler upgrade.

The default is 11 pairs of fresh processes, alternating which side runs first.
Speedup is the original time divided by candidate time for each pair.
The full 95% sign-test interval for the median must exceed `1.10×`. Adjust
`--threshold` or `--pairs` to fit your decision. Fewer than six pairs cannot
qualify. Each interval is per workload. The results do not bound future inputs,
other machines or all cases jointly.

The launcher checks the project directory, arguments, stdin, watched files,
regression inventory, decision digest, interpreter identity and selected startup
settings. The digest is part of the executable name. Keep that name intact.
While timing, the launcher hashes a padded preflight record at least as large
as the eventual decision file. This charges the candidate for that check
before timing data is available. Each timing entry references an input by
its SHA-256 digest. Auditing compares that digest with the recorded input,
so the decision file stays small even for large stdin workloads.
For `--stdin`, the launcher copies at most the measured length plus one byte
into a private temporary file unlinked before use. After the read it checks
the watched paths and passes the exact bytes it hashed to the candidate.
The measured time includes this work.

A stale or unmeasured input exits 125. Run the original command to roll back. A new verification can
invalidate old launchers. Keep the local `.blood-anything` directory private.
It contains arguments, input bytes, captured function values, recordings and paths.

```sh
blood-anything audit --acceleration .blood-anything/acceleration-REPLACE.json
```

Use the actual path printed by the trial. `--agent` also returns the next audit
command as an argument array. The audit recomputes the decision and checks
evidence and executable hashes without rerunning the application.

### Scope

Automatic trials cover supported deterministic Python scripts with a single
selected function in the script or an imported sibling, and supported complete
Python and Node commands. A conservative source check rejects many other
scripts. It is not a sandbox. Review imports, runtime configuration, argument
types and input bounds. Files outside the declared observations, network
traffic, background jobs and external services require a [custom adapter](protocol.md).
For an arbitrary program, use `go` without `--accelerate` or [compare two executables](workflow.md).

## Export the verified build

After `verify draft --target both`, copy the exact tested bytes into new directories.

```sh
blood-anything export draft native-out
blood-anything export draft wasm-out --target wasm
blood-anything audit --export native-out
```

Save the printed manifest digest separately. To verify a transferred copy,
use `blood-anything audit --export native-out --sha256 HEX_DIGEST` with that
digest. A native command runs as `./native-out/app` on a compatible system.
Run a WASI command with `node wasm-out/wasi.mjs`. Library bundles contain
bindings for the chosen target. An export is a standalone build, independent
of the guarded workload launcher. Its manifest records sampled verification.
Auditing a detached copy only checks the files and manifest. Recheck the
original draft to detect upstream changes.
