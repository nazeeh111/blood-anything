# Use a coding agent you already have

The command line owns execution and evidence. An agent can read the local task, write a
reviewable port and replay the same checks as a human. There is no vendor service or
subscription in the verification path.

Run one installer from the repository you want to migrate. Each installation writes one
project-local SKILL.md, verifies it and refuses to replace a different authored skill.
It does not modify user-level settings.

| Host | Command | Project location |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills) | `blood-anything skill codex` | .agents/skills/blood-anything/SKILL.md |
| [Claude Code](https://code.claude.com/docs/en/skills) | `blood-anything skill claude` | .claude/skills/blood-anything/SKILL.md |
| [OpenCode](https://opencode.ai/docs/skills/) | `blood-anything skill opencode` | .opencode/skills/blood-anything/SKILL.md |
| Other assistants | Read [the portable skill](../src/blood_anything/skills/blood-anything/SKILL.md) directly | Use the same CLI |

These are file integrations. A verified installation means the expected bytes were written.
Host discovery depends on the host version and configuration. No live Claude Code or
OpenCode model session is part of the tests.

## Give the agent a concrete task

```sh
blood-anything go -- node workload.mjs
```

Start the agent from the same directory and ask it to use the Blood Anything skill.

> Read .blood-anything/TASK.md and the profile. Pick one boundary with a plausible
> whole-workload win. Freeze the caller's return, error, mutated arguments and intended
> file effects. Implement the smallest idiomatic Blood port. Leave my current route intact.
> Run verify, challenge the repair with a new seed and measure startup, peak memory and total
> time for my representative sizes. Show the first regression or the raw evidence path,
> and tell me when to keep the original.

Give the agent the [official version-matched Blood skill](https://github.com/anomalyco/blood/blob/v0.0.25/skills/blood/SKILL.md)
as language guidance. Prefer the local bundled copy when compiler versions differ.
Read the [FFI guide](https://github.com/anomalyco/blood/blob/v0.0.25/docs/guide/ffi.md)
before exposing a callable surface.

An agent may propose a new fixture or integration. Review any change that alters the original
oracle, permitted exits, effect visibility, generator boundaries, regressions, deployment route
or speed threshold. A faster candidate that omits work cannot qualify. The project's
recordings may contain private data. Do not attach them to an external task without approval.
