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

### What if the application hides a wrong answer?

A program can print `True` while one helper returns 43 instead of 42.
In [this regression test](../scripts/check_boundary.py), that happens once
in 1,024 calls. Input 921 is missing from the 32 examples saved for replay.
The checker still finds it, reproduces the wrong return in isolation and saves
the failing input. After repair, the same test checks that an upstream change
to 44 replaces the old expectation. Run `python3 scripts/check_boundary.py`
from the checkout to reproduce it.

For supported Python and Node library trials, the original runs twice
under observation. A separate shadow run compares each outermost call to
the native implementation and returns the original's value to the caller.
The complete ordered sequence of arguments and returns must have the same
digest in all three runs. The native bridge must report the same number of
calls and zero traps. An unexplained difference blocks the switch.

For replay outside the application, the tool keeps up to 32 distinct inputs
per workload, including the first, last and lexicographic extremes. It saves
the first shadow discrepancy even if that input missed the sample. The agent
report separates observed `boundary.calls` from retained `boundary.samples`.
These checks run before timing. They cover the supplied workload and selected
function, with no guarantee about unseen inputs.

### Keep the Node caller

A Node command that formats an object as JSON can keep its public interface.
In a fresh directory, try a driver and a module with a private loop.

```sh
cat > cart.mjs <<'JS'
function cost(n) {
    let sum = 0;
    for (let i = 0; i < n; i++) sum += i % 7;
    return sum;
}
export function report(n) { return {value: cost(n)}; }
JS
cat > app.mjs <<'JS'
import {report} from './cart.mjs';
const n = Number(process.argv[2]);
console.log(JSON.stringify(report(n)));
JS
blood-anything go --accelerate -- node app.mjs 20000000
```

V8 profiles the command. When it selects `cost`, Node 24 loads a separate
process with the verified binding in memory. The public export and both files
stay unchanged. The measurements include loading Node and the native addon,
checking the launcher and printing the JSON. For a small loop these costs can
outweigh the gain. Look for `prepared` or `kept` in the [decision](#understand-the-decision).

Use named function declarations in imported `.mjs` or `.mts` files, named
local imports, a separate deterministic driver and an empty `NODE_OPTIONS`.
The selected function accepts supported integer, boolean or UTF-16 string
inputs and returns a 32-bit integer or boolean. The preflight rejects
unsupported operations before repeating the program. A short workload can
finish before V8 samples a useful frame.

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

## Refresh after a source change

After a completed trial, edit the original source and review the diff. Repeat
the command with `--refresh`. For example, after changing the subtotal rule
in the [first example](#start-with-a-command), run this in the same directory.

```sh
blood-anything status --agent
blood-anything go --accelerate --refresh -- python3 workload.py 4000000
```

Use the same command, interpreter, arguments and input files. If you used
`--workloads sizes.jsonl` or `--stdin input.txt`, supply them again.
The previous threshold and number of pairs carry over unless you override
them. Only refresh trusted code. A refresh executes the updated original
and the merged Blood, including any local edits.

Blood Anything checks the prior recording and first response, syncs the same
selected boundary, then profiles, verifies and times it again. The new draft
and recording live under `.blood-anything/refresh-…/`. Prior files stay in
place. A changed rule can change the expected answer. Saved regression inputs
are replayed against the updated original. If both sides edited the same
function, resolve the conflict before continuing. A previous win gives the
new code no credit. Check the latest decision for a new launcher.

To review the merge before executing code, use the `draft` path from
`blood-anything status --agent` in place of `DRAFT` below.

```sh
blood-anything sync DRAFT --agent
```

If a refresh fails after preparing a new draft, the diagnostic identifies
that attempt. Use `blood-anything status DRAFT` with the path from the
**failure**. A bare `status` still checks the last completed trial. Keep
the regression, repair the new draft, verify it and retry the same command
with `--refresh`. A changed source or an edit to the previous draft starts
a different attempt.

Use [sync](agents.md#resume-after-a-change) for a standalone
translation or a different set of test cases.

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

If you edit a completed trial's port, review the changes and run
`blood-anything verify DRAFT` using the path from that trial. Initially this
is `.blood-anything/draft`. After a refresh use the new path. Repeat the
same `go --accelerate` command without `--refresh`. It checks the edited source against the saved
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

Automatic trials cover supported complete Python and Node commands or one
selected function in a Python script, a Python sibling or an imported Node
module. A conservative source check rejects many other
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
