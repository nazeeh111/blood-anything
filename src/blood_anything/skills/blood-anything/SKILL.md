---
name: blood-anything
description: Translate Python, JavaScript, TypeScript, C, C++, Go or Rust functions to the Blood programming language with blood-anything. Use for Blood migrations, reviewing generated code, debugging a mismatch or measuring a port.
---

# Blood Anything

Start in the user's project on macOS or Linux. Windows is unsupported. Check
`blood-anything translate --help` to confirm the right CLI is on PATH. In a
checkout, use `./bin/blood-anything`.

## Translate the requested source

1. Read the file, its callers and tests. On resume, inspect the existing port,
   plan, first recorded response and latest result before writing anything.
2. Run `blood-anything translate PATH --out PORT --json` with the actual file
   or directory and a fresh output path. This reads source without running it.
   Use `--function NAME` for a function and its reachable helpers. Select the
   parent directory for linked calls. Use `--app` on a supported Python
   integer command. Use `--strict` if the entire selection must translate.
3. Match each requested function to its Blood implementation and helpers. Check
   inferred types against real inputs, especially integer widths, division with
   negative operands, loop endpoints and byte indexing. For each unsupported
   function, give the location and reason. If a manual port is in scope, implement
   the missing behavior using the compiler's bundled `share/skill/SKILL.md`.
   Never fill gaps with stubs, recorded answers or calls back to the original.

## Check behavior

Only execute trusted projects. Review imports, initialization and side effects
first. `--verify` runs the original and candidate with your permissions. Even a
single function can load a whole module. Extra output on stdout can break the
JSON response. Keep recordings local and secrets out of fixtures.

```sh
blood-anything doctor
blood-anything verify PORT --target native --json
```

Use the existing translation directory as PORT, including `.blood-anything/draft`
after `go`. On the first check choose `--target both` for native and WebAssembly.
Use `--cases FILE` for real JSONL batches of the form
`{"function":"name","inputs":[[3,4],[0,-1]]}`. Check `partial`, the export
count and the targets. After edits rerun `blood-anything verify PORT` without
sampling flags. Audit the per-module plans listed in `translation.json`.
Distinguish a library pass from an end-to-end workload pass.

Exercise a real caller input and an independently chosen edge case. Check errors,
mutations and file effects separately when callers observe them. Preserve the
first failing input and both results. Fix the port and rerun that case plus a
fresh one. Never refresh a recording or weaken a comparison to get a pass.

## Report what ran

Give the output and evidence paths, functions translated and skipped, and build
and test results per target. State which inputs matched, what failed and what
remains unchecked. Leave production routing unchanged.

For performance work, profile a trusted command with `blood-anything go -- COMMAND`.
Read `.blood-anything/TASK.md`. With a configured plan, run
`blood-anything verify --plan FILE`, then `bench` and `audit` with that same plan.
Base speed claims on the full workload through its real caller.
