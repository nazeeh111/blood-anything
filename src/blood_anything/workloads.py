"""Explicit application inputs for end-to-end trials. Never execute a command from a case file."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re

from .core import LIMIT, b64, digest, file_hash, key, parse, require, within
from .process import payload


@dataclass(frozen=True)
class Workload:
    label: str
    command: list[str]
    stdin: str | None


def _local_file(root, name):
    path = root / name
    require(isinstance(name, str) and name and not any(p.startswith(".") and p != "." for p in path.relative_to(root).parts)
            and not path.is_symlink() and path.resolve() == path and path.is_file()
            and path.stat().st_size <= LIMIT, "use a regular, non-hidden project file for workload inputs")
    return within(root, path.relative_to(root).as_posix())


def read_workloads(root: Path, filename, command, stdin):
    """The profiled invocation is always first. Vary argv or stdin, never the program."""
    first = Workload("profile", command, stdin)
    if filename is None:
        return [first], {}
    name = os.path.relpath(filename, root)
    source = _local_file(root, name)
    raw = source.read_bytes()
    files = {name: digest(raw)}
    tasks = [first]
    seen = {"profile"}
    mode = "stdin" if stdin is not None else "args"
    for i, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        row = parse(line, f"workload {i}")
        require(isinstance(row, dict) and set(row) == {"label", mode},
                f"workload {i} requires a label and {mode}. Use --stdin to vary input files.")
        label = row["label"]
        require(isinstance(label, str) and re.fullmatch(r"[\w][\w .+-]{0,47}", label) and label not in seen,
                f"workload {i} needs a unique short label")
        seen.add(label)
        if mode == "args":
            args = row["args"]
            payload(args, "argv")
            tasks.append(Workload(label, [*command[:2], *args], None))
        else:
            extra = row["stdin"]
            require(isinstance(extra, str) and extra, f"workload {i} needs a path for stdin")
            path = _local_file(root, extra)
            files[extra] = file_hash(path)
            tasks.append(Workload(label, command, extra))
        require(len(tasks) <= 64, "at most 63 additional workloads per trial")
    require(len(tasks) > 1, "supply at least one additional workload")
    return tasks, files


def workload_cases(root, tasks, files):
    """Derive the same inputs and evidence location when checking a previous revision."""
    require(all(file_hash(root / name) == sha for name, sha in files.items()), "workload inputs changed")
    if tasks[0].stdin is not None:
        protocol = "stdio"
        values = [b64((root / w.stdin).read_bytes()) for w in tasks]
        require(sum(map(len, values)) <= LIMIT, "combined workload inputs exceed the limit")
        inputs = [{"base64": v} for v in values]
    else:
        protocol = "argv"
        inputs = [w.command[2:] for w in tasks]
    require(len(set(map(key, inputs))) == len(inputs), "duplicate workload, including the profiled invocation")
    cases = [dict(label=task.label, input=value) for task, value in zip(tasks, inputs, strict=True)]
    return protocol, cases, "workloads-" + key([cases, files])[:12]


def trial_session(session, tasks, files, *, read_only=False):
    """Use one verified build and one independently recorded full-program corpus."""
    if len(tasks) == 1:
        return session
    cmd = tasks[0].command
    port = dict(session.port)
    protocol, cases, tag = workload_cases(session.root, tasks, files)
    inputs = [case["input"] for case in cases]
    if protocol == "stdio":
        require(session.protocol == protocol, "this command only accepts arguments")
        require(payload(session.cases[0], protocol) == payload(inputs[0], protocol), "profiled stdin changed")
    else:
        cmd = cmd[:2]
        if port["kind"] == "library":
            # Session.execute appends the current arguments to both commands.
            runner = port["adapters"]["native"]
            require(runner[4:] == tasks[0].command[1:], "incompatible library integration command")
            port["adapters"] = {"native": runner[:5]}
        else:
            require("node_args" in port or "python_args" in port, "use --stdin with a Python stdin command")
    sources = sorted(set(session.sources) | set(files))
    plan = dict(session.plan, original=cmd, protocol=protocol, cases=inputs, benchmark=cases,
                sources=sources, port=port)
    trial = session.subtrial(plan, tag, read_only=read_only)
    trial.cases  # Validate every case before timing any of them.
    return trial
