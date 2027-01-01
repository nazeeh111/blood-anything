# Translate code to Blood with a coding agent

Use Blood Anything with Codex, Claude Code, OpenCode or a script. The
[CLI](install.md), [JSON Lines worker](#persistent-translator) and
[MCP server](#optional-mcp-server) run locally without an AI account.
Translation reads source. Verification runs trusted code with your permissions.

## Install one skill

| Agent | Command | Project file |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills) | `blood-anything skill codex` | `.agents/skills/blood-anything/SKILL.md` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `blood-anything skill claude` | `.claude/skills/blood-anything/SKILL.md` |
| [OpenCode](https://opencode.ai/docs/skills/) | `blood-anything skill opencode` | `.opencode/skills/blood-anything/SKILL.md` |

Use `blood-anything skill all` for all three. `skill all --check --agent`
reports missing or changed files without writing. The installer checks all
destinations first and refuses to replace customizations. Start a new session
or point the agent to the [portable skill](../src/blood_anything/skills/blood-anything/SKILL.md).

## Give your agent this task

> Translate the hot function in src/score.py and its helpers to Blood.
> Resume any existing port and preserve my edits. Show what translated and
> what you skipped. Review imports before running code. Check real calls and
> edge cases. Time the application. Show the smallest failure or the evidence
> path and how to roll back. Keep the original selected.

After `go --agent -- node app.mjs`, look for `draft.local_binding`. If true,
review the selected private helper and its imports before verification with
Node 24. To measure the full command on trusted code, use
[`go --accelerate --agent -- node app.mjs`](accelerate.md#keep-the-node-caller).
In a library trial, `boundary.calls` counts all observed calls checked in shadow.
`boundary.samples` counts distinct inputs replayed separately. A truncated
sample still gets a full shadow check on the supplied workload.

## Preview an unfamiliar project

```sh
blood-anything translate src draft --preview --agent
```

Look at `entries` for source locations and inferred signatures, then read
`issues` and `more_issues`. For a full inventory and the actual generated
Blood, use `--preview --json`. No project code runs and no draft is written.
When the destination is free, `next.argv` can propose writing a draft.
For a single private function it offers a second preview with an explicit
selection, so you can review the resulting interface before writing.

For a standalone command, add `--app`. An agent can check a case file
with `--cases calls.jsonl --preview` before it runs anything. With
`protocol: argv` each line is an array of argument strings. With
`protocol: stdio` each line is a JSON string containing the input.
[Try the Python CLI example](translation.md#pass-command-line-arguments).

## First port

For a library, check `exports` before running verification. When a draft
only contains internal functions, `selectable` lists up to five names with
their source files and lines. `more_selectable` counts the rest. For a single
clear choice, inspect `next.argv` and its proposed `-f NAME` before running
it. This writes a separate draft and leaves the original selection intact.

In a directory, `-f NAME` selects every match. If the same name is exported
from multiple files, `matches` lists up to five source-relative locations
with `file`, `function` and `line`. `more_matches` counts the rest. To narrow
the selection, preview a self-contained source file. Otherwise review the
full set and call `verify DRAFT` explicitly. Examples in `--cases` require a
unique function name.

Try this in an empty directory. No Blood compiler is needed for these steps.

```sh
printf 'def fee(n): return 3 * n + 7\n' > cost.py
blood-anything translate cost.py draft --agent
blood-anything prove draft -f fee --min 0 --max 100 --agent
```

Open `draft/port/port.blood`. `translate` reports `emitted`.
`prove` reports `proved` for every integer from 0 through 100.
To see a counterexample, replace `7i32` with `8i32` in the generated return.
Repeat `prove`. At `0` Python gives `7` and Blood gives `8`. Undo that edit.

`prove` compares straight-line Python and Blood integer bodies using polynomial
identities and checks that intermediate values fit signed 32-bit integers.
The proof covers the named return values and bounds. Imports, compiler output,
bindings and runtime behavior still need testing.

With the [native toolchain](install.md#compile-ports) installed, test the compiled port.

```sh
blood-anything verify draft --count 8 --min 0 --max 100 --agent
blood-anything verify draft --fresh 8 --seed 731 --agent
blood-anything status draft --agent
blood-anything mutate draft --limit 1 --agent
```

`--fresh` checks eight unseen inputs alongside the eight saved ones. `status`
audits the evidence without running code. On a complete sampled draft, `mutate`
replays an unchanged control and temporary edits. Only repeatable differences
count as `detected`. A survivor may need a better test or be equivalent. Build
failures, timeouts and traps are inconclusive. Use `--json` for each outcome.

## Find one wrong answer in 4,294,967,296

A one-character edit can change exactly one answer. Try this in a fresh
directory. The first two commands need only Blood Anything.

```sh
printf 'def charge(n): return 9 if n < 1000003 else 23\n' > rates.py
blood-anything translate rates.py rates --target both
```

Change `<` to `<=` in `rates/port/port.blood`. Check the full signed 32-bit
range and save the failing input for replay.

```sh
blood-anything prove rates --min -2147483648 --max 2147483647 --case-out edge.jsonl --agent
```

Expect exit 1. Python returns 23 and the edited Blood returns 9 at
**1,000,003**. The checker partitions the domain using thresholds from
both bodies. Here the two comparisons split the domain into three regions,
including the single input where the answers differ. Use `--json` to see the
bounds and polynomial for each region examined.

The saved file contains one line.

```json
{"function":"charge","inputs":[[1000003]]}
```

With the [toolchain](install.md#compile-ports) installed, replay that case
against the compiled port. This runs your source and should exit 1 with a
regression path. Change `<=` back to `<` before the last two commands.

```sh
blood-anything verify rates --target both --cases edge.jsonl
# Restore the strict comparison in rates/port/port.blood.
blood-anything prove rates --min -2147483648 --max 2147483647
blood-anything verify rates
```

The proof covers the return values for all integers in the requested range.
The compiled check covers the saved input. Run the [complete repair](../scripts/check_migration.py)
with `python3 scripts/check_migration.py guarded_return` from a checkout.

- Supported guards compare one integer parameter to a constant with `<`,
  `<=`, `==`, `!=`, `>=` or `>`. Each path must return a polynomial built
  from parameters, integer literals, addition, subtraction and multiplication.
  Branches with assignments or calls are outside this grammar.
- At most 128 regions are checked. Possible overflow or an unresolved identity
  gives `inconclusive` unless another region supplies a concrete mismatch.
- `--case-out` writes a **new** file outside a single-export draft only on a
  counterexample. Check `case_path` or `case_error`. A fresh draft can suggest
  the replay in `next.argv`. Existing verification plans keep their inputs.

## After a Blood upgrade

For [live release events](install.md#follow-the-release-feed-while-idle), consume
`blood-anything toolchain watch --agent` as JSON Lines after opting in with
`toolchain sync --follow`. The watcher runs SDK probes only.

If verification itself discovers a release, read `toolchain_update` in the
reply. It names `previous` and `candidate`. Only `status: activated` means
this run switched compilers. For `not_activated`, repair the port and
repeat the original check. A `pending` result used the active compiler
because the project, plan, sampling or timing settings differed. Repeat
the operation in `requires` with the original settings. For `superseded`,
check the current selection. `toolchain status --agent` reports
`pending_replay` while an update is held. Avoid `toolchain sync` during
repair because it bypasses the project replay.

Run `blood-anything toolchain status --agent` first. When `previous` is set,
`blood-anything verify PORT --against previous --agent` replays the whole
draft with both SDKs, without a network check. Use only trusted code.
The `compilers` list is ordered from prior to current. Count each input once.
A `reference-failed` result means the older compiler failed to establish a
baseline. A `changed` result requires investigation. Inspect the reduced
failure and rerun the same comparison after repair. For a successful draft,
`status PORT --agent` checks the saved evidence for both builds offline.

## Resume after a change

For a completed acceleration trial, first review the upstream diff and
inspect the prior draft with `sync DRAFT --agent`. To recheck a trusted
workload, repeat the original [acceleration command with `--refresh`](accelerate.md#refresh-after-a-source-change).
Use the new `draft` and `plan` paths in the reply. The `refresh` object gives
the prior evidence digest, preserved edit count and regression input count.
On failure, follow `next.argv` to inspect the attempted `draft` if present.
A bare `status` inspects the last completed trial. Keep the regression and
repair the attempted draft before retrying the same refresh.
An agent should obtain workload arguments from the user or a trusted project
script. They stay out of the status reply.

Run `blood-anything status draft --agent`. If you edited Blood, review the diff
and rerun `verify draft`. If the original changed, inspect its impact first.

```sh
blood-anything sync draft --agent
blood-anything sync draft --out draft-next --agent
```

Check `affected_exports`, `preserved`, `conflicts` and `blockers`. A clean `--out`
writes an **unverified** draft to a new directory. Resolve conflicting edits
manually. For a trusted project, combine regeneration and verification.

```sh
blood-anything sync draft --out reviewed --verify --agent
```

This keeps the previous draft intact, carries compatible minimized inputs into
the new draft and asks the updated original for fresh answers. Check
`replay_inputs` and warnings for any gaps. The draft keeps the saved
verification options. Inspect behavior changes before switching callers.

## Measure the application

`blood-anything go --agent -- python3 workload.py` profiles a trusted run.
Check the workload plan separately from the draft. For an opt-in trial, use
a repeatable command that is safe to run many times.

```sh
blood-anything go --accelerate -- python3 workload.py
```

Use [`--workloads`](accelerate.md#try-several-input-sizes) for additional
argument lists or stdin files. The trial compares the original with a native
launcher, including startup.
By default, a launcher is offered only if the full timing interval clears
1.10× over 11 pairs. The original command remains the rollback for that input.
Verify the saved decision without executing the workload with `blood-anything audit --acceleration PATH --agent`.
[Time the real caller](workflow.md) · [Shadow execution and rollback](bridges.md#switch-and-roll-back)

## Machine contract

Use `--agent` for a compact JSON object on stdout or `--json` for the full record.
Place flags before the workload separator `--`. `run` reserves stdout for the
program's response.

| Key | How to use it |
| --- | --- |
| `version`, `command`, `exit` | Schema version 1, command name and process exit code |
| `status` | Distinguish an in-memory project preview (`preview`), generated code (`emitted`), compiler acceptance (`checked`) and observed agreement (`sampled`) |
| `partial`, `issues`, `more_issues` | Inspect up to five translation issues. Open `report` for every skip. |
| `edit`, `plans`, `evidence`, `regression` | Local paths when available |
| `available`, `selectable`, `hint` | Recover an exact source name or choose a private function. A missing selector stops automatic verification. |
| `next.argv`, `next.runs_code` | Review the proposed arguments and whether they run code. Pass arguments separately. |

A successful `status` inspection can report `empty`, `stale` or `mismatch`.
Check `status` and `partial` even on exit 0. Exit 1 indicates a mismatch,
counterexample or surviving mutation. Exit 2 covers blocked, incomplete,
conflicting or inconclusive requests, including a failed skill inspection.

For the first verification, inspect the options and cases path in `next.argv`.
A bare `verify draft` uses defaults. A saved plan controls subsequent replay.
On mismatch, inspect the local regression, fix the port and rerun the same
check. Keep sensitive examples and diagnostics local.

## Persistent translator

For editor integrations, start `blood-anything serve` once. Write one UTF-8
JSON object per line. Each reply is flushed in order. Close stdin to exit.

```sh
blood-anything serve <<'JSONL'
{"id":1,"language":"python","source":"def fee(n): return 3 * n + 7"}
{"id":2,"language":"rust","source":"pub fn square(n: i32) -> i32 { n * n }","functions":["square"]}
JSONL
```

Supply a string or integer `id`. `version` defaults to `1`. Match replies by
`id`. When `ok` is false, read `error.code` and `error.message`. When true,
inspect `emitted`, `partial`, `missing` and `files` inside `result` before
using `result.code["port.blood"]`. A valid request can yield zero translated bodies.
The worker keeps up to 16 translations in memory for its lifetime. Use a
separate worker per client. For modules of 3–256 functions, the worker can
reuse unchanged bodies. Python `i32` functions use the full syntax tree and
invalidate connected callers and dependencies. Rust supports direct calls
between public and private scalar functions. With stable signatures and
line boundaries, changing a helper body does not require retranslating
all its callers. Rust line comments, doc comments and Windows line endings
can coexist with reuse. The source digest still covers the entire file. Signature edits, a visibility change, shared state,
uncertain bindings or explicit selections trigger a full translation.
The worker still takes a full document per request. It stores no files.
[Matched cold and persistent measurements](benchmarks.md#how-fast-is-translation-for-a-coding-agent)
include both a changed function and a full-session comparison.

## Optional MCP server

Configure your stdio client to launch `blood-anything mcp`. The installer leaves
client settings alone. For [Codex](https://developers.openai.com/codex/mcp), use this entry.

```toml
[mcp_servers.blood_anything]
command = "blood-anything"
args = ["mcp"]
```

Call `translate_source` with the same inline arguments as `serve`, omitting
`id` and `version`. Add `examples` to infer library argument types. Use the
CLI for project access, verification and timing. Keep private inputs out of
model prompts.

```json
{"language":"javascript","source":"export function size(s, active) { return active ? s.length : 0; }","examples":[{"function":"size","inputs":[["hi",true]]}]}
```

Read `isError` and `structuredContent`. Check for partial results even on
success. If a selector is missing, `available` can show up to five matching
declarations and their line numbers. Retry `translate_source` with the exact
name in `functions`. The CLI and persistent worker use the same suggestions.
The translator never substitutes a name automatically.

For a one-off CLI preview, use `blood-anything translate - --language python --agent < cost.py`
and read `code["port.blood"]` directly.

Both interfaces accept `python`, `javascript`, `typescript`, `rust`, `go`, `c`,
`cpp`, `ruby` and `bash`. Optional `functions` selects names. Set `app` to `true`
for a Python stdin command or a self-contained Python, JavaScript or
TypeScript command with positional arguments. Omit `examples` for apps. Limits are 64 KiB each for UTF-8 source,
function selection and encoded examples, 256 KiB per translation report and
512 KiB per incoming line.

The [stdio tests](../tests/test_mcp.py) exercise
[2025-11-25 initialization](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
and [2026-07-28 discovery](https://modelcontextprotocol.io/specification/2026-07-28/server/discover).
In an isolated Codex CLI 0.180.0-alpha.5.1 profile we checked skill discovery,
MCP tool listing and Python translation without a model call. Claude Code and
OpenCode checks cover project-local installation.
