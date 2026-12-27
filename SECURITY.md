# Execution and data boundaries

Blood Anything runs local commands with the current user's permissions. Treat a plan, a
source tree, a compiler, a test fixture and a built library as executable inputs. Inspect them
before running. The runner uses argument arrays and does not add a shell. Explicit shell
commands, imports, compiler hooks and code under test still have normal process privileges.
Use an isolated checkout or a separately provisioned sandbox for unfamiliar projects.

## What can change?

- Workloads can write files or contact services. Use test doubles and a disposable data store.
  A profile runs real work. Verification, shrinking and benchmarking repeat it many times.
- A fresh BA_EFFECTS directory scopes the observed files. It cannot confine arbitrary writes.
  Shadow mode is for pure operations. Never duplicate a real payment or outbound message.
- Local state may include raw commands, captured data, output, errors and machine paths.
  The CLI creates a private .blood-anything directory and ignores it in Git. Inspect all
  regression files and generated plans before sharing. Keep tokens out of command lines.
- The core CLI makes no model request and requires no login. The optional compiler installer
  and upstream suite fetch pinned public assets. Coding agents have their own trust settings.
- A checksum detects drift from trusted bytes. A local operator can forge a report and its
  checksum. A bridge witness catches missing calls, wrong artifacts and traps in cooperating
  adapters. It cannot establish that a malicious wrapper used the result. Inspect the adapter.
- Use a reviewed compiler release. Blood is pre-alpha. Preserve native slice exclusivity and
  perform immediate trap checks. Do not load untrusted libraries into an application process.

## Reporting

For reproducible, non-sensitive defects, include the version, OS, compiler, exact command
and a minimal sanitized input. For a private security issue, use the repository host's
private vulnerability reporting mechanism when enabled. No hosted disclosure address or
response-time commitment is advertised.
