# Executable protocol v1

A workload is an argument vector. No shell is inferred. Put toolkit flags before `--`.
In `compare`, one standalone `:::` separates the commands. Each invocation receives exactly
one request and EOF. A JSONL file supplies many independent invocations. If state must survive
between events, encode the entire sequence in one request. An adapter can be written in any
language. End-to-end comparisons need no SDK.

## What is observed?

| Channel | Contract |
| --- | --- |
| stdio | Exact stdout bytes, including whitespace, NULs, encoding and final newline. Cases are plain strings encoded as UTF-8 or objects containing only a base64 string. |
| json | One complete JSON value. Object order is immaterial. Array order, field presence, values, numeric type, Boolean type and signed zero matter. |
| stderr | Exact raw bytes for either protocol. Include a stable error code in JSON if an exception is part of the API. |
| exit | Defaults to 0. Add documented application errors with an array such as `"allowed":[0,7]`. A run made entirely of nonzero exits cannot pass. Signals, timeouts or invalid observations block comparison. |
| Files | A fresh directory is supplied in BA_EFFECTS. Compare relative paths, file content digests and file or directory permission bits. Empty directories count. Symlinks and special files are refused. |
| Library calls | The generated adapter records the target artifact digest, successful invocation count and trap count out of band. Zero calls, wrong target or reported traps block a verdict. Set `port.calls` to a positive integer for an exact invocation count. Generated library plans use `"calls": "inputs"` to require one invocation per row in the request’s `inputs` array. |

An object such as the following makes behavior that is usually hidden behind a function call
visible to an independent verifier.

```json
{"return":1,"mutations":{"output":[255,0,0,255]},"error":null,"effects":[]}
```

The verifier compares **all** fields. The names in this example are conventions. The tool
cannot infer a change in a buffer you never expose. Distinguish an application exception
from a crashed adapter. Compare the error kind, stable message or structured payload, and
whether the object changed before the error. Retain prior log lines if they are observable.

JSON rejects duplicate keys, invalid Unicode, infinities, NaN and decimals that cannot round-trip
through binary64. Encode nonfinite values, integers too large for a host runtime, references,
cycles and language-specific values explicitly, for example `{"u64":"18446744073709551615"}`.
When text spelling itself is observable, use stdio. Repeated requests must agree even across separate rows in a corpus. No field is silently ignored, trimmed or
compared with an approximate tolerance.

## Command arguments

Use `"protocol": "argv"` in a plan for a command that consumes positional
arguments. For example, `"cases": [[], ["two words", "😀", "-7"]]` starts
one process with no additional arguments and another with three. Each string
is one argument, passed directly without shell interpolation. NUL is invalid.
stdin stays empty. Exit status and both output streams are compared exactly.

Use `run` with one JSON array on stdin. Empty stdin means `[]`. The native and
WASI launchers for [generated Node commands](translation.md#translate-a-node-command)
take the arguments directly. The reported input size counts the compact JSON
array in UTF-8.

## Commands and plans

```json
{
  "version": 1,
  "original": ["./original"],
  "sources": ["rules.json"],
  "protocol": "json",
  "cases": "requests.jsonl",
  "domain": {"type":"object","fields":{"n":{"type":"int","min":-128,"max":127}}},
  "fresh": 24,
  "seed": 17,
  "timeout": 30,
  "repeats": 2,
  "port": {"kind":"command","command":["./candidate"]},
  "benchmark": [
    {"label":"empty","input":{"n":0}},
    {"label":"large","input":{"n":127}}
  ],
  "min_speedup": 1.1
}
```

`cases` also accepts an inline array. Use `workload` for a representative profile input.
That input joins the recorded cases if distinct. Use `scratch:true` to run with BA_EFFECTS
as the working directory. Use absolute paths to scripts and executables in this mode.
File effects outside that directory, transient writes, metadata such as timestamps, system
calls, network traffic and live database state are unobserved unless your adapter exposes them.

### Generated inputs

Specify a domain and a fresh count. A fixed seed replays the same generation strategy in the
same Python runtime. Change the seed to challenge the port after a repair. Edge probes precede
pseudorandom draws. Only distinct values outside the recorded and regression corpus count.
Insufficient diversity is an error. Generated inputs may be anticipated by a developer who can
see the seed. They are separate test cases, not a secret evaluation set.

| Type | Fields |
| --- | --- |
| int | Optional inclusive min and max inside ±(2⁵³ − 1) |
| bool | No parameters |
| text | Optional alphabet, min and max lengths up to 4096 |
| list | items domain, optional min and max lengths up to 4096 |
| tuple | Fixed ordered array of domains in items |
| object | Named domains in fields |
| choice | Nonempty list of JSON values in values |

The reducer tries smaller strings and arrays, contiguous deletions and simpler scalar values.
With binary stdin it removes whole bytes from the decoded input, then re-encodes each proposal
for the fixture. Sizes refer to raw bytes for stdio and canonical JSON bytes for JSON.
It retains the field path apart from array positions, comparison kind and exit classification
and rechecks stability. Generated cases must remain in their domain. The reducer tries
up to 40 candidates by default. The result may have a smaller equivalent failure.
Set `--budget 0` to keep the observed failure unchanged. A fresh challenge saves both
the original failing input and its reduction when they differ. Rechecks replay the
sealed `ba-*.json` files in the configured regressions directory.

### Failure policy

A successful CLI command returns 0, a reproducible mismatch returns 1, and a blocked or
invalid experiment returns 2. An inconclusive or unprofitable benchmark can still complete
successfully. Read its per-bucket decision before adopting a port. The `run` command
passes through a permitted application's exit code. Use `--json` for machine-readable reports.

Boundaries are explicit. Maximum input or captured stream size is 16 MiB per invocation.
BA_EFFECTS accepts at most 1,024 entries and 16 MiB of file data. The timeout is per process,
up to 3,600 seconds. This does not impose a CPU or memory quota. The runner uses POSIX process
groups and wait4. Run hostile code only in an independently isolated environment.
