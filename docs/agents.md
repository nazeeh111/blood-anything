# Translate with a coding agent

From your project on macOS or Linux, [install the CLI](install.md) and choose one
command below. Windows is unsupported.

| Agent | Command | File in your project |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills) | `blood-anything skill codex` | `.agents/skills/blood-anything/SKILL.md` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `blood-anything skill claude` | `.claude/skills/blood-anything/SKILL.md` |
| [OpenCode](https://opencode.ai/docs/skills/) | `blood-anything skill opencode` | `.opencode/skills/blood-anything/SKILL.md` |

The installer checks the file contents and preserves any different copy. If your
agent doesn't discover it, point the agent at the file or give it the
[portable skill](../src/blood_anything/skills/blood-anything/SKILL.md) directly.

## Give the agent your source path

Replace `src/score.py` with a file or directory in your project.

> Use the Blood Anything skill to translate `src/score.py` into a new directory.
> Leave the original in use. Show me the generated Blood, list each skipped
> function and explain why. Check the types against our callers. Show me one
> real input and one edge case we should test. Don't run the source yet.

To try the same workflow yourself in this checkout, translate
[a Python loop and its helper](../examples/boundary/tasks.py) without running them.

```sh
./bin/blood-anything translate examples/boundary/tasks.py --out review --json
```

Look for `work` and its call to `twice`. In Python, `twice(-1)` returns **1775**
because `-2 % 1777` wraps into the positive range. Check that the Blood helper
agrees even though the loop only passes nonnegative values.

## Verify trusted code

`--verify` runs the original and the candidate with your permissions. Review
imports and top-level code first. Our example prints `work()` when loaded,
even if you select only `twice`. That extra output can break the JSON response.

With the [toolchain](install.md#compile-ports) ready, substitute a trusted module
that stays quiet on import and the function you want to check. Use a fresh
output path.

```sh
blood-anything translate src/score.py --function score --out checked --verify --target native
```

Use `--target both` to include WebAssembly. For an edited port, ask the agent to
test that copy. Review the build and test results per target, the inputs checked
and the evidence paths. Keep the first mismatch as a regression. Preserve earlier
recordings and keep them private. A pass covers only the behavior checked.
