"""Time the complete guarded launcher. A pass never rewrites the original."""
from __future__ import annotations

import os
from pathlib import Path
from shlex import join, quote
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from .bench import audit_timings, crossovers, measure
from .build import bind_trial
from .command import go
from .core import (STATE, Failure, Problem, argv as command_line, atomic, blood_sources, digest,
                   executable, file_hash, key, load, open_seal, require, seal, within)
from .process import payload
from .session import PLAN, Session, plan_path, session_root, trial_folder
from .translate import _draft_sources, verify_draft
from .workloads import read_workloads, trial_session
from .live_calls import check_boundary, check_crossings


def _preflight(root, command, stdin, tasks):
    """Inspect accepted script shapes before even the first trusted profile run."""
    if len(command) < 2 or command[1].startswith("-"):
        return False
    if Path(command[0]).name == "node" and command[1].endswith((".js", ".mjs", ".ts", ".mts")):
        from .translate import _render
        from .translate_js_app import check_args
        require(stdin is None, "Node argument workloads cannot also read stdin")
        from .translate_links import _local_js
        entry = _local_js(root, root / command[1])
        try:
            _, report, _ = _render(entry, [entry], entry.parent, (), True, None, None)
        except Problem:
            # An object result or the driver's output format can keep the
            # caller in Node. Screen the entire graph before profiling it.
            if entry.suffix not in {".mjs", ".mts"}:
                raise
            from .hot_js import check_node_runtime, preflight_node_workload
            preflight_node_workload(root, command)
            check_node_runtime(root, command)
        else:
            check_args(report["node_args"], [t.command[2:] for t in tasks])
        return True
    if command[1].endswith(".py"):
        from .hot_patch import preflight_python_workload
        preflight_python_workload(root, command)
        from .translate_app import check_args, parse_program
        script = root / command[1]
        try:
            _, params, argv, _ = parse_program(script.read_text(encoding="utf-8"), script)
        except (Problem, UnicodeDecodeError, RecursionError):
            # A driver can still call an eligible library function.
            return True
        if argv:
            require(stdin is None, "Python argument workloads cannot also read stdin")
            check_args(params, [t.command[2:] for t in tasks])
        return True
    return False


def _generated(root, scope=None, *, historical=False):
    """Decline custom plans before profiling, replaying, or updating their evidence."""
    path = plan_path(root)
    require(path == root / STATE / "plan.json" and not path.is_symlink(),
            "automatic acceleration needs a generated plan. Use bench for a custom plan.")
    folder = trial_folder(root, scope)
    path = folder / "plan.json"
    require(not path.is_symlink(), "refusing linked trial plan")
    session = Session.from_path(path, read_only=True)
    port = session.port or {}
    directory = str(folder.relative_to(root))
    require(set(session.plan) <= {"version", "original", "protocol", "cases", "port", "sources", "timeout", "regressions"}
            and session.plan.get("regressions") == (directory + "/regressions" if scope else None)
            and session.protocol in ("stdio", "argv") and len(session.cases) == 1
            and port.get("kind") == "app" and port.get("entry") == "main"
            and port.get("dir") in ("blood", f"{directory}/draft/port")
            and set(port) <= {"kind", "entry", "dir", "node_args", "python_args", "python_module"},
            "automatic acceleration needs a generated single-workload plan. Use bench for a custom plan.")
    first = session.work / "first.json"
    require(first.is_file() and not first.is_symlink(), "missing first response. Review the saved workload.")
    record = open_seal(first)
    require(key(record["input"]) == key(session.cases[0]), "stale first input differs from the saved plan")
    if not historical:
        require(record["identity"] == session.inputs(),
                "missing or stale first response. After reviewing source changes, retry with --refresh.")
        if session.baseline.exists():
            session._recording()
    return session


def _check_draft(draft, *, merged=False):
    path = draft / "translation.json"
    require(not draft.is_symlink() and path.is_file() and not path.is_symlink()
            and not (draft / PLAN).is_symlink(), "expected a translation without symlinks")
    report = load(path)
    require(isinstance(report, dict) and report.get("version") == 1, "invalid translation report")
    if report.get("emitted"):
        require(not (draft / "port").is_symlink(), "unexpected symlink in the Blood draft")
        sources = blood_sources(draft / "port")
        if not merged and sources != report.get("sources"):
            from .status import inspect_status
            root = session_root(draft.parent / "plan.json")
            require(report.get("verified_sources") == sources
                    and inspect_status(root, draft)["status"] == "sampled",
                    f"kept edited Blood. Review it, run blood-anything verify {draft.relative_to(root)}, "
                    "then retry acceleration.")
        _draft_sources(draft, report)
    return report


def _workload(base, command, draft, *, read_only=False):
    directory = str((draft / "port").relative_to(base.root))
    if base.port["dir"] == directory:
        return base
    # A profile-only plan predates the draft. Give it a separate integration
    # session and preserve its original plan, first response and recordings.
    report = load(draft / "translation.json")
    trial = dict(base.plan)
    if report.get("kind") == "app":
        port = dict(kind="app", dir=directory, entry="main")
        if "python_module" in report:
            port["python_module"] = report["python_module"]
        argv = {k: report[k] for k in ("node_args", "python_args") if k in report}
        if argv:
            port.update(argv)
            trial.update(protocol="argv", original=command[:2], cases=[command[2:]])
    else:
        from .hot_patch import library_port
        port = library_port(base.root, command, draft, read_only=read_only)
    return base.subtrial({**trial, "port": port}, "integration", read_only=read_only)


def _tracked(session, draft, data):
    root = session.root
    work = draft.root.parent
    out = within(root, data["directory"])
    files = {work / name for name in ("first.json", "plan.json")}
    if work != root / STATE:
        files.add(work / "origin.json")
    files.update({draft.path, draft.latest, draft.baseline, draft.root / "translation.json",
                  session.latest, session.baseline, out / "abi.json"})
    files.update(out / name for name in data["build"]["artifacts"])
    files.update(root / name for name in session.sources + session.port.get("sources", []))
    files.update(root / session.port["dir"] / name for name in data["build"]["sources"])
    files.update(root / name for name in data["original"]["original"]["arguments"])
    files.update(root / name for info in data["port"]["adapters"].values() for name in info["arguments"])
    for current in (draft, session):
        files.update(current.regressions().glob("ba-*.json"))
    absent = set()
    if session.port.get("node"):
        from .hot_js import preflight_node_workload
        files.update(preflight_node_workload(root, session.original, absent=absent))
    elif "node_args" in session.port:
        from .translate_links import js_dependencies
        entry = (root / session.original[1]).absolute()
        files.update(js_dependencies(root, entry, [], absent=absent))
    elif session.original[1].endswith(".py"):
        from .hot_patch import python_import_absences
        absent.update(python_import_absences(root, session.original, tracked=files))
    return files, absent


def _guard(root, command, files, absent, stdin, target, env, *, directories=(), decision=None):
    """A single SHA-256 process for watched files, with no shell evaluation of inputs."""
    runtime = executable(command, root)
    info = runtime.stat()
    # Session.audit hashes the original interpreter. Check its file identity at
    # launch so a new Node installation invalidates the result without reading
    # the entire (often 100+ MB) interpreter on every invocation.
    stat = (["/usr/bin/stat", "-Lf", "%d:%i:%z:%m:%c"] if sys.platform == "darwin" else
            ["/usr/bin/stat", "-Lc", "%d:%i:%s:%Y:%Z"])
    identity = f"{info.st_dev}:{info.st_ino}:{info.st_size}:{int(info.st_mtime)}:{int(info.st_ctime)}"
    scanner = (["/usr/bin/sha256sum", "-b"] if Path("/usr/bin/sha256sum").is_file()
               else ["/usr/bin/openssl", "dgst", "-sha256", "-r"])
    require(all(Path(exe).is_file() for exe in (scanner[0], stat[0], "/usr/bin/cmp")),
            "the launcher needs stat, cmp and sha256sum or openssl in /usr/bin")
    source = root / stdin if stdin is not None else None
    paths = sorted(files | ({source} if source is not None else set()))
    require(all(p.is_file() and not p.is_symlink() and not any(c in str(p) for c in '\n\r\\')
                for p in paths), "expected regular files with single-line paths for the launcher")
    names = [os.path.relpath(p, root) if p.is_relative_to(root) else str(p) for p in paths]
    names = ["./" + x if x.startswith("-") else x for x in names]
    hashes = {p: file_hash(p) for p in paths}
    expected = "\n".join(f"{hashes[p]} *{name}" for p, name in zip(paths, names))
    lines = [
        "#!/bin/sh", "set -eu",
        "stale() { echo 'Blood Anything: stale integration. Recheck or run the original.' >&2; exit 125; }",
        "input() { echo 'Blood Anything: unmeasured input. Run the original.' >&2; exit 125; }",
        f'[ "$(pwd -P)" = {quote(str(root))} ] || stale',
        f'[ "$#" -eq {len(command) - 2} ] || input',
    ]
    lines.extend(f'[ "${{{n}}}" = {quote(arg)} ] || input' for n, arg in enumerate(command[2:], 1))
    # Finish blocking reads before inspecting any watched paths. A producer
    # may atomically replace a watched file while the launcher waits for EOF.
    if source is None:
        lines.append('[ -t 0 ] || /usr/bin/cmp -s - /dev/null || input')
    else:
        require(all(Path(exe).is_file() for exe in ("/usr/bin/mktemp", "/usr/bin/head", "/bin/rm")),
                "the stdin launcher needs mktemp, head and rm")
        # Unlink while empty. Separate read offsets let the verifier and
        # target consume exactly the same bounded snapshot, even on a pipe.
        lines += ['[ ! -t 0 ] || input',
                  'capture=$(/usr/bin/mktemp /tmp/ba-stdin.XXXXXXXXXX) || stale',
                  """trap '/bin/rm -f "$capture"' 0""",
                  'exec 3>"$capture" 4<"$capture" 5<"$capture"',
                  '/bin/rm -f "$capture" || stale',
                  'trap - 0',
                  f'/usr/bin/head -c {source.stat().st_size + 1} >&3 || input',
                  'exec 0<&5 3>&- 5<&-']
    # Pin interpreter startup without saving a copy of environment values.
    watched = ("LANG", "LC_ALL", "LC_CTYPE", "TZ") + (
        ("NODE_PATH", "NODE_OPTIONS", "NODE_NO_WARNINGS") if Path(command[0]).name == "node" else
        ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONHOME", "PYTHONPATH", "PYTHONWARNINGS",
         "PYTHONOPTIMIZE", "PYTHONHASHSEED", "PYTHONSAFEPATH", "PYTHONNOUSERSITE",
         "PYTHONINTMAXSTRDIGITS", "PYTHONPYCACHEPREFIX", "PYTHONINSPECT"))
    values = b"".join(os.fsencode(os.environ.get(k, "")) + b"\0" for k in watched)
    variables = " ".join('"$' + "{" + k + "-}" + '"' for k in watched)
    lines += [f"""stamp=$(printf '%s\\0' {variables} | {join(scanner)}) || stale""",
              f'[ "${{stamp%% *}}" = {quote(digest(values))} ] || stale',
              'if [ -n "${BA_WITNESS-}" ]; then',
              '    [ ! -e "$BA_WITNESS" ] && [ ! -L "$BA_WITNESS" ] || stale',
              'fi']
    if "/" not in command[0]:
        lines.append(f'[ "$(command -v {quote(command[0])})" = {quote(str(runtime))} ] || stale')
    lines.append(f'[ "$({join([*stat, str(runtime)])})" = {quote(identity)} ] || stale')
    for name in sorted(absent):
        path = quote(str(name))
        lines.append(f'[ ! -e {path} ] && [ ! -L {path} ] || stale')
    for folder in sorted(set(directories)):
        # Hashes cover known files. A count also detects newly added regressions.
        require(not folder.is_symlink(), "unexpected linked regression directory")
        count = sum(1 for p in files if p.parent == folder and p.match("ba-*.json"))
        location = quote(str(folder))
        lines += [f'[ ! -L {location} ] || stale', 'seen=0',
                  f'for fixture in {location}/ba-*.json; do',
                  '    if [ -e "$fixture" ] || [ -L "$fixture" ]; then seen=$((seen + 1)); fi',
                  'done', f'[ "$seen" -eq {count} ] || stale']
    lines += [f'set -- {join(names)}',
              'for watched do',
              '    [ -f "$watched" ] && [ ! -L "$watched" ] || stale',
              'done']
    if decision:
        # Keep the decision digest in the executable name to avoid a circular
        # dependency between the sealed report and the launcher bytes.
        lines += ['decision="${0%/*}/"' + quote(decision),
                  '[ -f "$decision" ] && [ ! -L "$decision" ] || stale',
                  f'actual=$({join(scanner)} "$@" "$decision") || stale',
                  f'[ "$actual" = {quote(expected + chr(10))}"${{0##*-}} *$decision" ] || stale']
    else:
        lines += [f'actual=$({join(scanner)} "$@") || stale',
                  f'[ "$actual" = {quote(expected)} ] || stale']
    if source is not None:
        lines += [f'stamp=$({join(scanner)} <&4) || input',
                  f'[ "${{stamp%% *}}" = {quote(hashes[source])} ] || input',
                  'exec 4<&-']
    if env and Path(command[0]).name == "node":
        lines.append('unset BA_TRACE_PATH BA_SHADOW_PATH')
    lines.extend(f'export {k}={quote(v)}' for k, v in env.items())
    lines.append(f'exec {join(target)}' + (" < /dev/null" if source is None else ""))
    return ("\n".join(lines) + "\n").encode()


def _candidate(session, command, stdin, data, row, files, absent, directories, decision):
    out = within(session.root, data["directory"])
    calls, witness, env = None, None, {}
    if session.port["kind"] == "library":
        calls = row["results"]["native"]["metrics"]["bridge"]["calls"]
        witness = data["build"]["native"]["sha256"]
        target = session.port["adapters"]["native"]
        if session.protocol == "argv":
            target = [*target, *command[2:]]
        env = dict(BA_TARGET="native", BA_MODE="blood", BA_BUILD=str(out), BA_EXPECT_CALLS=str(calls),
                   PYTHONDONTWRITEBYTECODE="1")
    else:
        target = [str(out / "app"), *command[2:]]
    script = _guard(session.root, command, files, absent, stdin, target, env,
                    directories=directories, decision=decision)
    return script, witness, calls


def _check_timings(session, data, stats, threshold, witness, calls):
    expected = {key(row["input"]): key(row["expected"]) for row in data["observations"]}

    def receipt(_name, metrics, _value):
        if witness:
            required = calls[key(_value)] if isinstance(calls, dict) else calls
            bridge = metrics.get("bridge")
            require(isinstance(bridge, dict) and bridge.get("id") == witness
                    and type(bridge.get("calls")) is int and bridge["calls"] == required
                    and type(bridge.get("traps")) is int and bridge["traps"] == 0,
                    "integration missed a verified Blood call")

    audit_timings(stats, session.sizes(), expected, ["native"], threshold, receipt)
    return stats["results"]["native"]["buckets"][0]


def _input_path(root, name):
    path = root / name
    require(not any(p.startswith(".env") for p in path.parts)
            and not any(p.startswith(".env") for p in path.resolve().parts)
            and not path.is_symlink() and path.is_file(), "expected a regular stdin file")
    return path


def _profile_input(base, stdin):
    if base.protocol == "argv":
        require(stdin is None, "argument workloads cannot also read stdin")
        return [*base.original, *base.cases[0]]
    data = payload(base.cases[0], "stdio")
    require((_input_path(base.root, stdin).read_bytes() if stdin is not None else b"") == data,
            "pass --stdin with the same bytes as the saved workload")
    return base.original


def _present(root, path, evidence, record, bucket, *, suffix=""):
    command = record["command"]
    prepared = bucket["decision"] == "migrate"
    name = str(path.relative_to(root))
    launcher = f"{STATE}/run-{record['evidence'][:12]}{suffix}" if prepared else None
    reason = ("The full interval clears the target." if prepared else
              "The timing interval does not clear the target." if bucket["interval"] else
              "Too few pairs for a confidence interval. Use --pairs 11.")
    folder = trial_folder(root, record.get("scope")).relative_to(root)
    return dict(status="prepared" if prepared else "kept", reason=reason, draft=str(folder / "draft"),
                target="native", plan=str(folder / "plan.json"), evidence=str(evidence.relative_to(root)),
                samples=record["samples"], benchmark=name, pairs=bucket["pairs"], threshold=record["threshold"],
                speedup=bucket["speedup"], interval=bucket["interval"], original=bucket["original"],
                candidate=bucket["candidate"], launcher=launcher, rollback=command, stdin=record["stdin"],
                launch=[launcher, *command[2:]] if prepared else None,
                kind=record["kind"], calls=record["calls"])


def _summarize(root, path, evidence, record, tasks):
    buckets = record["benchmark"]["results"]["native"]["buckets"]
    rows = []
    fingerprint = "-" + file_hash(path) if path.is_file() else ""
    for index, (task, bucket, calls) in enumerate(zip(tasks, buckets, record["calls"], strict=True)):
        info = dict(record, command=task.command, stdin=task.stdin, calls=calls)
        index_tag = f"-{index+1}" if len(tasks) > 1 else ""
        row = _present(root, path, evidence, info, bucket, suffix=index_tag + fingerprint)
        rows.append(dict(row, label=task.label))
    if len(rows) == 1:
        return dict(rows[0], boundary=record.get("boundary"))
    wins = sum(row["status"] == "prepared" for row in rows)
    header = {k: rows[0][k] for k in ("target", "plan", "evidence", "samples", "benchmark", "draft",
                                     "pairs", "threshold", "kind")}
    return dict(header, status="prepared" if wins else "kept", workloads=rows, prepared=wins,
                boundary=record.get("boundary"),
                reason=f"{wins}/{len(rows)} workloads cleared the target. Only those have launchers.")


def _candidates(session, draft, data, tasks):
    observed = {key(row["input"]): row for row in data["observations"] if row["source"] == "recorded"}
    files, absent = _tracked(session, draft, data)
    directories = (draft.regressions(), session.regressions())
    decision = f"acceleration-{key(data)[:12]}.json"
    for task, (_, value) in zip(tasks, session.sizes(), strict=True):
        yield _candidate(session, task.command, task.stdin, data, observed[key(value)], files, absent,
                         directories, decision)


def _confirm(session, data, record, candidates):
    threshold = record["threshold"]
    require(type(threshold) in (int, float) and 1 <= threshold <= 1000, "invalid speed threshold")
    require(record["calls"] == [c for _, _, c in candidates]
            and record["guard"] == [digest(s) for s, _, _ in candidates], "the launcher inputs have changed")
    calls = {key(v): count for (_, v), count in zip(session.sizes(), record["calls"], strict=True)}
    field = "input" if record["version"] == 1 else "input_sha256"
    require(all(field in b for b in record["benchmark"]["results"]["native"]["buckets"]),
            "unexpected benchmark input format")
    _check_timings(session, data, record["benchmark"], threshold, candidates[0][1], calls)


def _read_trial(path):
    record = open_seal(path)
    require(path.name == f"acceleration-{record['evidence'][:12]}.json", "unexpected acceleration report path")
    version = record["version"]
    require(type(version) is int and (
        version in (1, 2) and "scope" not in record and "history" not in record
        or version == 3 and record.get("scope") is not None and "history" not in record
        or version == 4 and isinstance(record.get("history"), dict)), "invalid acceleration revision")
    return record


def audit_acceleration(path):
    """Recheck the integration, including its paired timings, without replaying the workload."""
    path = Path(path).absolute()
    require(path.parent.name == STATE and not path.parent.is_symlink() and not path.is_symlink()
            and path.name.startswith("acceleration-") and path.suffix == ".json",
            "expected a local acceleration report")
    root = path.parent.parent.resolve()
    path = root / STATE / path.name
    record = _read_trial(path)
    base = _generated(root, record.get("scope"))
    command = _profile_input(base, record["stdin"])
    require(record["command"] == command, "changed workload")
    manifest = root / record["workloads"] if record["workloads"] else None
    tasks, files = read_workloads(root, manifest, command, record["stdin"])
    translation = _check_draft(base.work / "draft")
    draft = Session.from_path(base.work / "draft" / PLAN, read_only=True)
    tested = draft.audit()
    session = trial_session(_workload(base, command, draft.root, read_only=True), tasks, files, read_only=True)
    boundary = check_boundary(session, draft, command)
    require(boundary == record.get("boundary"), "observed calls changed")
    data = session.audit()
    check_crossings(boundary, data)
    if record["version"] == 4:
        from .refresh import history
        require(record["history"] == history(base, data, tested), "prior trial history changed")
    require(record["kind"] == session.port["kind"] and record["evidence"] == key(data)
            and record["draft_evidence"] == key(tested) and tested["build"] == data["build"]
            and record["samples"] == translation["verified_samples"], "stale acceleration report")
    base.check_first(base.cases[0], data["observations"][0]["expected"])
    candidates = list(_candidates(session, draft, data, tasks))
    _confirm(session, data, record, candidates)
    report = _summarize(root, path, session.latest, record, tasks)
    report.update(_coverage(translation, data))
    if "scope" in record:
        origin = open_seal(base.work / "origin.json")
        require(record["scope"] == "refresh-" + origin["intent"][:16], "refresh identity changed")
        report["refresh"] = {k: origin[k] for k in ("previous", "preserved", "replay_inputs")}
    for row, (script, _, _) in zip(report.get("workloads", [report]), candidates, strict=True):
        if row["launcher"]:
            launcher = root / row["launcher"]
            require(launcher.is_file() and not launcher.is_symlink() and os.access(launcher, os.X_OK)
                    and file_hash(launcher) == digest(script), "launcher missing or changed")
    return report


def _coverage(translation, data):
    return dict(compiler=data["build"]["compiler"], partial=translation["partial"],
                missing=translation.get("missing", []))


def _time(base, session, draft, tasks, workloads, data, tested, translation, pairs, threshold, boundary):
    root = session.root
    candidates = list(_candidates(session, draft, data, tasks))
    path = root / STATE / f"acceleration-{key(data)[:12]}.json"
    expected = {key(r["input"]): r["expected"] for r in data["observations"]}
    with TemporaryDirectory(prefix=".accelerate-", dir=base.work) as stage:
        # Charge the candidate for checking its decision file. While timing
        # runs, hash a padded preflight receipt at least as big as the final
        # record. Never treat that receipt as a measured decision.
        decision = Path(stage) / path.name
        from .refresh import history
        record = dict(version=4, history=history(base, data, tested), command=tasks[0].command, stdin=tasks[0].stdin,
                      workloads=os.path.relpath(workloads, root) if workloads else None,
                      kind=session.port["kind"], samples=translation["verified_samples"],
                      evidence=key(data), draft_evidence=key(tested),
                      boundary=boundary,
                      calls=[c for _, _, c in candidates], guard=[digest(s) for s, _, _ in candidates],
                      threshold=threshold)
        if base.work != root / STATE:
            record["scope"] = base.work.name
        seal(decision, dict(record, status="timing"))
        budget = 16384 + (pairs * 2400 + 8192) * len(tasks)
        with decision.open("ab") as stream:
            stream.write(b" " * budget)
        receipt = file_hash(decision)
        executables, buckets = [], []
        for index, (task, size, candidate) in enumerate(zip(tasks, session.sizes(), candidates, strict=True)):
            script, witness, _ = candidate
            temp = Path(stage) / f"run-{index}-{receipt}"
            atomic(temp, script, new=True)
            temp.chmod(0o700)
            executables.append(temp)
            runner = [str(temp)] if session.protocol == "argv" else [str(temp), *task.command[2:]]
            stats = measure([size], {"native": (runner, {}, witness)}, session.execute,
                            expected, pairs=pairs, threshold=threshold)
            # The sealed verification already contains each exact input.
            # Hashing an additional copy on every launch penalizes large stdin.
            bucket, = stats["results"]["native"]["buckets"]
            bucket["input_sha256"] = key(bucket.pop("input"))
            buckets.append(bucket)
        stats["results"]["native"] = dict(buckets=buckets, first_winning_intervals=crossovers(buckets))
        record["benchmark"] = stats
        _confirm(session, data, record, candidates)
        require(session.audit() == data and draft.audit() == tested and
                [file_hash(p) for p in executables] == record["guard"], "evidence changed during timing")
        require(file_hash(decision) == receipt, "trial receipt changed while timing")
        base.check_first(base.cases[0], data["observations"][0]["expected"])
        require(list(_candidates(session, draft, data, tasks)) == candidates,
                "launcher inputs changed while timing")
        checked = Path(stage) / "checked.json"
        seal(checked, record, new=True)
        require(checked.stat().st_size <= decision.stat().st_size, "timing report exceeded the measured size")
        # A decision becomes visible only after all its guarded launchers
        # exist. Before that link, the launchers cannot pass their guard.
        summary = _summarize(root, checked, session.latest, record, tasks)
        for row, temp in zip(summary.get("workloads", [summary]), executables, strict=True):
            if row["launcher"]:
                os.link(temp, root / row["launcher"])
        os.link(checked, path)
    return audit_acceleration(path)


def accelerate(argv, *, pairs=None, threshold=None, timeout=None, stdin=None, plain=False,
               kernel=4.0, boundary_us=1.0, workloads=None, refresh=False):
    """Profile a trusted command and prepare an opt-in launcher only for a measured gain."""
    command = command_line(argv)
    root = Path.cwd()
    from .status import latest_trial_path
    work = trial_folder(root)
    latest = latest_trial_path(work)
    previous = _read_trial(latest) if latest else None
    scope = previous.get("scope") if previous is not None else None
    require(not refresh or previous is not None, "--refresh requires an earlier completed acceleration trial")
    if pairs is None:
        pairs = len(previous["benchmark"]["results"]["native"]["buckets"][0]["raw"]) if refresh else 11
    if threshold is None:
        threshold = previous["threshold"] if refresh else 1.1
    require(type(pairs) is int and 1 <= pairs <= 200, "pairs must be 1..200")
    require(type(threshold) in (int, float) and 1 <= threshold <= 1000, "invalid speed threshold")
    draft_path = trial_folder(root, scope) / "draft"
    require(not draft_path.is_symlink() and not plan_path(root).is_symlink(),
            "refusing a symlinked state directory, plan or draft")
    if stdin is not None:
        stdin = os.path.relpath(_input_path(root, stdin), root)
    if plan_path(root).exists():
        base = _generated(root, scope, historical=refresh)
        require(command == _profile_input(base, stdin), "workload changed. Review the saved plan first.")
        if not refresh and draft_path.exists():
            _check_draft(draft_path)
    else:
        require(not previous and not any((work / name).exists()
                                        for name in ("draft", "first.json", "recording.json", "latest.json")),
                "existing work without its plan. Review the saved evidence before proceeding.")
    tasks, files = read_workloads(root, workloads, command, stdin)
    if not _preflight(root, command, stdin, tasks):
        return dict(status="kept", reason="Use go without --accelerate to profile this command.",
                    launcher=None, rollback=command, stdin=stdin, launch=None)
    merged, regressions = False, []
    if refresh:
        from .refresh import refresh as prepare_refresh
        scope, merged, regressions = prepare_refresh(base, previous, tasks, files, workloads)
        draft_path = trial_folder(root, scope) / "draft"
    try:
        if refresh:
            _check_draft(draft_path, merged=merged)
            require(command == _profile_input(base, stdin), "workload changed during refresh")
        bind_trial(command, stdin, files, pairs, threshold)
        args = SimpleNamespace(cases=None, stdin=stdin, timeout=timeout, kernel=kernel,
                               boundary_us=boundary_us, plain=plain, profile_only=False,
                               pairs=0, defer_verify=True)
        if refresh and stdin is not None:
            args.saved_stdin = base.cases[0]
        report = go(args, command, scope=scope) if scope else go(args, command)
        draft = report.get("draft", {})
        if not draft.get("emitted") or (draft["kind"] != "app" and not draft["exports"]):
            return dict(status="kept", reason="No callable translation for this workload.",
                        plan=report["plan"], draft=draft.get("directory"), launcher=None,
                        rollback=command, stdin=stdin, launch=None)
        base = _generated(root, scope)
        require(command == _profile_input(base, stdin), "workload changed during profiling")
        selected = _check_draft(draft_path, merged=merged)
        if draft["kind"] == "library":
            from .hot_patch import preflight
            preflight(root, command, draft_path)
        else:
            require(draft["kind"] == "app" and (root / command[1]).resolve() == (root / draft["source"]).resolve(),
                    "this application is not wired to the profiled workload. Review the generated plan.")
        try:
            if scope and selected.get("pending"):
                from .sync import verify_synced
                translation = verify_synced(draft_path)
            else:
                translation = verify_draft(draft_path, target="native")
        except Failure as exc:
            regression = str(draft_path.relative_to(root) / exc.report["regression"])
            raise Failure({**exc.report, "regression": regression}) from exc
        if merged:
            _check_draft(draft_path)
        prepared = Session.from_path(draft_path / PLAN, read_only=True)
        tested = prepared.audit()
        session = trial_session(_workload(base, command, draft_path), tasks, files)
        shared = (within(draft_path, tested["directory"]), tested["build"])
        for value in regressions:
            session._save_regression(value, session.stable(None, value, "refreshed original"))
        boundary = check_boundary(session, prepared, command, shared=shared)
        data = session.verify(shared=shared)
        try:
            check_crossings(boundary, data)
            base.check_first(base.cases[0], data["observations"][0]["expected"])
            return _time(base, session, prepared, tasks, workloads, data, tested, translation,
                         pairs, threshold, boundary)
        except BaseException:
            session.invalidate("acceleration incomplete. Recheck before switching.")
            raise
    except Failure as exc:
        # A root status check selects the last completed trial. This failure
        # and its regression can belong to a newer draft in a different folder.
        raise Failure({**exc.report, "draft": str(draft_path.relative_to(root))}) from exc
    except Problem as exc:
        if not draft_path.is_symlink() and (draft_path / "translation.json").is_file():
            exc.draft = str(draft_path.relative_to(root))
        raise


def describe_acceleration(result):
    live = result.get("boundary")
    detail = []
    if updated := result.get("refresh"):
        detail.append(f"Refreshed {result['draft']} · preserved {updated['preserved']} edits · "
                      f"replayed {updated['replay_inputs']} regression inputs.")
    if live:
        limit = " (bounded sample)" if live["truncated"] else ""
        detail.append(f"Checked all {sum(live['calls'])} observed calls to {live['function']} in shadow. "
                      f"Replayed {live['samples']} distinct inputs separately{limit}.")
    if "workloads" in result:
        lines = [result["reason"], f"Matched {result['samples']} draft inputs. Sampled agreement only.",
                 f"{result['pairs']} pairs per workload with launcher overhead · target {result['threshold']:g}×"]
        lines.extend(detail)
        for row in result["workloads"]:
            bounds = row["interval"]
            interval = f"[{bounds[0]:.2f}, {bounds[1]:.2f}]" if bounds else "too few pairs"
            decision = "run" if row["launcher"] else "keep original"
            lines.append(f"{row['label']}  {row['speedup']:.2f}× {interval} · {decision}")
            if row["launcher"]:
                suffix = f" < {quote(row['stdin'])}" if row.get("stdin") else ""
                lines += ["  Run       " + join(row["launch"]) + suffix,
                          "  Rollback  " + join(row["rollback"]) + suffix]
        lines.append(f"Raw measurements  {result['benchmark']}")
        return "\n".join(lines)
    lines = ["Prepared a native launcher." if result["launcher"] else "Keep the original."]
    if result.get("benchmark"):
        bounds = result["interval"]
        interval = f"[{bounds[0]:.2f}, {bounds[1]:.2f}]" if bounds else "unavailable"
        lines += [f"Matched {result['samples']} draft inputs and the profiled workload. Sampled agreement only.",
                  f"{result['speedup']:.2f}× with launcher overhead · {result['pairs']} pairs · "
                  f"median interval {interval} · target {result['threshold']:g}×",
                  f"Raw measurements  {result['benchmark']}"]
    lines.extend(detail)
    lines.append(result["reason"])
    if result["launcher"]:
        suffix = f" < {quote(result['stdin'])}" if result.get("stdin") else ""
        lines.extend(["Only this tested workload is enabled. Source files are unchanged.",
                      "Run       " + join(result["launch"]) + suffix,
                      "Rollback  " + join(result["rollback"]) + suffix])
    return "\n".join(lines)
