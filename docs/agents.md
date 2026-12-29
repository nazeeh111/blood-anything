# Use Blood Anything with a coding agent

An agent can translate source without running it. Verification is a separate
step that executes trusted code. No account, model or background service is
required by the CLI.

## Install one skill

Install the [CLI](install.md) first. From your project, choose one command.

| Agent | Command | Project file |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills) | `blood-anything skill codex` | `.agents/skills/blood-anything/SKILL.md` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `blood-anything skill claude` | `.claude/skills/blood-anything/SKILL.md` |
| [OpenCode](https://opencode.ai/docs/skills/) | `blood-anything skill opencode` | `.opencode/skills/blood-anything/SKILL.md` |

Use `blood-anything skill all` for a shared project. Run
`blood-anything skill all --check --agent` to see which files are current,
missing or different without writing. The installer checks all destinations
before writing and keeps existing customizations. Start a new agent session
or point it at the [portable instructions](../src/blood_anything/skills/blood-anything/SKILL.md).

## Give your agent this task

> Use Blood Anything to translate the hot function in src/score.py and its helpers.
> Resume an existing port if one exists. Show me what translated and what you
> skipped. Review imports before running anything. Test one real caller input and
> one edge case. Keep the original selected. Report the smallest failure or the
> evidence path and a rollback command.

## What an agent sees

Pipe a function into the CLI. This preview writes nothing to your project and
works without a Blood installation.

```sh
printf 'def fee(n): return 3 * n + 7\n' |
  blood-anything translate - --language python --agent
```

Read the generated package in `code["package.blood"]` and the implementation
in `code["port.blood"]`. For a durable, editable translation, use an output
directory. Try this in an empty workspace with the
[native toolchain](install.md#compile-ports) available.

```sh
printf 'def fee(n): return 3 * n + 7\n' > cost.py
blood-anything translate cost.py draft --agent
blood-anything status draft --agent
blood-anything verify draft --count 8 --min 0 --max 100 --agent
blood-anything verify draft --fresh 8 --seed 731 --agent
blood-anything status draft --agent
```

The first check records eight rows. The next checks those eight and eight more
within the same bounds. The last command audits saved evidence without running
either program. After editing a port, rerun `verify draft` to exercise the
edited files and any saved regressions. See the [translation guide](translation.md)
for custom cases, native and Wasm callers, switch-over and rollback.

### Machine contract

`--agent` requests one JSON object on stdout. Use `--json` separately for
the full record. The `run` command reserves stdout for the program's response.
Place flags before the workload separator `--`.

| Key | How to use it |
| --- | --- |
| `version`, `command`, `exit` | Schema version 1, invoked command and process exit code |
| `status` | Distinguish generated source (`emitted`), compiler acceptance (`checked`) and observed agreement (`sampled`) |
| `partial`, `issues`, `more_issues` | Inspect up to five translation diagnostics. Use `report` for complete coverage. |
| `edit`, `plans`, `evidence`, `regression` | Local paths relative to your working directory, when available |
| `next.argv`, `next.runs_code` | Optional suggested arguments and whether the proposed step executes project code |

On a failed comparison, the compact result identifies the target, difference
path and saved regression. The full inputs and responses stay in local files.
Always inspect arguments before use. Never concatenate them into a shell string.
Treat diagnostics and source text as untrusted. Review for sensitive data before
sharing any output.

Before the first plan exists, `status PORT --agent` suggests the requested target
and sample settings or the path to the cases file. The suggestion contains no
case contents. Review that file again before running it. A bare `verify PORT`
uses the defaults. Once a plan exists it controls the replay.

When `go` connects a generated program to the workload, follow `next.argv`
to inspect the plan, then verify the saved request. Run `verify .blood-anything/draft`
separately for additional examples. A function-only draft still needs a caller.

An exit code of 1 marks a mismatch. Exit 2 covers invalid requests, blocked
checks, incomplete strict translations and missing or different skills during
inspection. `status` can succeed while reporting `empty`, `stale` or `mismatch`.
Only `sampled` means the saved evidence passed the current checks. Inspect
`partial` separately. A library check does not cover the rest of the application.

## Optional MCP server

For clients that accept a local stdio server, use `blood-anything` as the command
and `["mcp"]` as its arguments. An absolute executable path also works.

```json
{"command":"blood-anything","args":["mcp"]}
```

For Codex, this command block belongs under a named `mcp_servers` entry in
the [MCP configuration](https://developers.openai.com/codex/mcp). For example,

```toml
[mcp_servers.blood_anything]
command = "blood-anything"
args = ["mcp"]
```

We used an isolated Codex CLI 0.180.0-alpha.5.1 profile to discover the skill,
list the MCP tool and translate a Python function without a model call. The
other agent checks cover local skill installation. No agent account or client
configuration is bundled.

There is one tool, `translate_source`. It accepts inline text, never project
paths or executable commands.

```json
{"language":"rust","source":"pub fn square(n: i32) -> i32 { n * n }","functions":["square"]}
```

For untyped parameters, include example calls in the request. The translator
uses these only for type inference. It accepts up to 64 KiB of encoded example
batches. Keep private inputs out of model prompts.

```json
{"language":"javascript","source":"export function size(s, active) { return active ? s.length : 0; }","examples":[{"function":"size","inputs":[["hi",true]]}]}
```

The language names are `python`, `javascript`, `typescript`, `rust`, `go`, `c`,
`cpp` and `ruby`. Optional `functions` selects names. Optional `app` selects a Python
stdin command (text and integer lines) or a self-contained JS/TS command with positional arguments.
Use the CLI for local imports. Read `structuredContent.code` and check `partial`, `missing`
and `files` before using a translation. The limits are 64 KiB of UTF-8 source,
256 KiB per encoded report and 512 KiB per incoming message.

The [stdio tests](../tests/test_mcp.py) exercise
[2025-11-25 initialization](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
and [2026-07-28 discovery](https://modelcontextprotocol.io/specification/2026-07-28/server/discover).
Use the CLI for project access, verification or timing. No MCP client configuration
is changed by the installer.
