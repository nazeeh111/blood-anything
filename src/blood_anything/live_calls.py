"""Check the selected boundary on arguments that actually crossed it.

A command can mask a bad return value. Repeatedly observe its original calls,
then verify a regular replay plan against the same native build. The plan is
local to the draft and shares its regression directory.
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .core import (LIMIT, ROOT, Failure, Problem, difference, digest, file_hash, key, load,
                   open_seal, require, save, seal, within)
from .hot_patch import preflight
from .runtime.call import arguments, result
from .session import Session


def _observers(session, draft, command):
    script, source, _, fn = preflight(session.root, command, draft.root)
    # Session appends each workload's arguments for an argv plan.
    if session.port.get("node"):
        shadow = session.port["adapters"]["native"]
        trace = shadow.copy()
        spec = within(session.root, trace[2])
        trace[3] = digest("".join(file_hash(p) for p in (script, spec, spec.with_name("call.mjs"))).encode())
    else:
        trace = [command[0], str(ROOT / "runtime/trace_calls.py"), str(source),
                 fn["name"], str(fn["line"]), *session.original[1:]]
        shadow = trace
    return trace, shadow, fn["name"]


def _check_shadow(run, native):
    """Every recorded call, even one omitted from the bounded sample, has a native receipt."""
    shadow = run["shadow"]
    stream = run["stream_sha256"]
    require(isinstance(stream, str) and len(stream) == 64 and all(c in "0123456789abcdef" for c in stream)
            and shadow["version"] == 1 and shadow["stream_sha256"] == stream,
            "shadow observed different function arguments or returns")
    require(type(shadow["calls"]) is int and shadow["calls"] == run["calls"]
            and key(shadow["bridge"]) == key(dict(id=native, calls=run["calls"], traps=0)),
            "missing native calls in shadow replay")
    return shadow["mismatch"]


def _capture(session, draft, command, baseline, shared):
    trace, shadow, name = _observers(session, draft, command)
    reports, size = [], 0
    observer = file_hash(trace[1])
    build, abi = shared
    witness = abi["native"]["sha256"]
    env = dict(BA_BUILD=str(build), BA_TARGET="native", BA_MODE="blood",
               BA_SHADOW_SPEC=str(draft.root / "caller/spec.json"))
    with TemporaryDirectory(prefix="ba-live-") as directory:
        for i, (value, expected) in enumerate(zip(session.cases, baseline["observed"], strict=True)):
            previous = None
            for repeat in range(session.repeats):
                path = Path(directory) / f"calls-{i}-{repeat}.json"
                current, _ = session.execute((trace, {"BA_TRACE_PATH": str(path)}, None), value)
                require(not difference(expected, current), "call tracing changed the workload answer")
                require(path.is_file() and not path.is_symlink(), "missing boundary trace")
                if previous is None:
                    size += path.stat().st_size
                    require(size <= LIMIT // 2, "captured calls too large, use fewer workloads")
                    previous = path
                else:
                    require(file_hash(previous) == file_hash(path), "unstable boundary trace")
            # Return the original answer to the caller while checking each
            # return in a separate untimed run. Keep just the first mismatch.
            path = Path(directory) / f"shadow-{i}.json"
            runner = (shadow, dict(env, BA_SHADOW_PATH=str(path)), witness)
            current, metrics = session.execute(runner, value)
            require(not difference(expected, current), "shadow replay changed the workload answer")
            require(path.is_file() and not path.is_symlink(), "missing shadow call report")
            size += path.stat().st_size
            require(size <= LIMIT // 2, "shadow record too large, use fewer workloads")
            bridge = {field: metrics["bridge"][field] for field in ("id", "calls", "traps")}
            run = dict(load(previous), shadow=dict(load(path), bridge=bridge))
            _check_shadow(run, witness)
            reports.append(run)
    require(observer == file_hash(trace[1]), "call observer changed during capture")
    session.unchanged(baseline["identity"])
    return dict(version=2, recording=key(baseline), observer=observer, function=name, runs=reports)


def _cases(trace, draft):
    name = trace["function"]
    spec = load(within(draft.root, "caller/spec.json"))["functions"]
    require(list(spec) == [name], "observed a different function")
    params, output = spec[name]["params"], spec[name]["result"]
    unique = {}
    for run in trace["runs"]:
        require(run["version"] == 1 and type(run["calls"]) is int
                and 1 <= len(run["rows"]) <= min(32, run["calls"])
                and type(run["truncated"]) is bool
                and run["distinct_lower_bound"] == len(run["rows"]) + int(run["truncated"])
                and run["distinct_lower_bound"] <= run["calls"], "invalid observed call counts")
        seen = set()
        for row in run["rows"]:
            args = row["args"]
            try:
                args_checked = arguments(params, args)
                require(all(kind != "f64" or type(v) is float for kind, v in zip(params, args)),
                        "Python passed an integer to a float parameter. Review the function contract.")
                require(output != "f64" or type(row["value"]) is float,
                        "observed a non-float return for a float contract")
                answer = result(output, row["value"])
            except (TypeError, ValueError, OverflowError) as exc:
                raise Problem(f"observed call outside the translated signature: {exc}") from exc
            token = key(args)
            require(token not in seen and len(args_checked) == len(params), "duplicate observed arguments")
            seen.add(token)
            previous = unique.setdefault(token, (args, answer))
            require(key(previous[1]) == key(answer), "same arguments produced different results")
    return dict(function=name, inputs=[v[0] for v in unique.values()]), [v[1] for v in unique.values()]


def _pinned(path, data, *, create):
    if create and not path.exists():
        save(path, data, new=True)
    require(path.is_file() and not path.is_symlink() and key(load(path)) == key(data), "live call plan changed")


def check_boundary(session, draft, command, *, shared=None):
    """Attach validated live evidence to the application session. Audit never runs code."""
    if session.port["kind"] != "library":
        return None
    create = shared is not None
    baseline = session.record() if create and not session.baseline.exists() else session._recording()
    native = draft.audit()["build"]["native"]["sha256"]
    observer = file_hash(ROOT / ("runtime/hot_patch.mjs" if session.port.get("node") else "runtime/trace_calls.py"))
    label = "observed-" + key([baseline["identity"], draft.plan, observer, native])[:16]
    path = draft.root / f"{label}.trace.json"
    require(not path.is_symlink(), "refusing a linked call recording")
    if create:
        trace = _capture(session, draft, command, baseline, shared)
        if not path.exists():
            seal(path, trace, new=True)
        require(key(open_seal(path)) == key(trace), "live calls changed since the prior trial")
    require(path.is_file() and not path.is_symlink(), "missing live call recording")
    trace = open_seal(path)
    require(trace["version"] == 2 and trace["recording"] == key(baseline)
            and trace["observer"] == observer and len(trace["runs"]) == len(session.cases),
            "stale call trace")
    mismatches = [_check_shadow(run, native) for run in trace["runs"]]
    batch, answers = _cases(trace, draft)
    wrong = next((row for row in mismatches if row is not None), None)
    if wrong is not None:
        # Replay the actual failing call even when it wasn't one of the 32
        # examples. The standard verifier minimizes it and saves a regression.
        require(create, "a live call failed shadow verification")
        batch["inputs"] = [wrong["args"]]
    plan = {**draft.plan, "cases": [batch], "sources": [*draft.sources, path.name]}
    # Real inputs can be outside the original generator's synthetic bounds.
    plan.pop("domain", None)
    plan_path = draft.root / f"{label}.json"
    _pinned(plan_path, plan, create=create)
    check = Session.from_path(plan_path, read_only=not create)
    try:
        tested = check.verify(shared=shared) if create else check.audit()
    except Failure as exc:
        regression = draft.root.relative_to(session.root) / exc.report["regression"]
        raise Failure({**exc.report, "regression": str(regression)}) from exc
    require(wrong is None, "shadow disagreement did not reproduce in isolation, keep the original")
    live = [row for row in tested["observations"] if row["source"] == "recorded"]
    require(len(live) == 1 and key(live[0]["expected"]["stdout"]) == key(answers)
            and tested["build"] == draft.audit()["build"], "in-process calls differ from the isolated replay")
    watched = [path, plan_path, check.latest, check.baseline]
    session.port["sources"] = sorted(set(session.port.get("sources", [])) |
                                     {p.relative_to(session.root).as_posix() for p in watched})
    return dict(function=trace["function"], samples=len(answers), calls=[r["calls"] for r in trace["runs"]],
                truncated=any(r["truncated"] for r in trace["runs"]), evidence=key(tested),
                plan=plan_path.relative_to(session.root).as_posix())


def check_crossings(boundary, data):
    if boundary is None:
        return
    counts = [row["results"]["native"]["metrics"]["bridge"]["calls"]
              for row in data["observations"] if row["source"] == "recorded"]
    require(counts == boundary["calls"], "replacement missed or added a live call")
