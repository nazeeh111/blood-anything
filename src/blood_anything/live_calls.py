"""Check the selected boundary on arguments that actually crossed it.

A command can mask a bad return value. Repeatedly observe its original calls,
then verify a regular replay plan against the same native build. The plan is
local to the draft and shares its regression directory.
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .core import (LIMIT, ROOT, Failure, Problem, difference, file_hash, key, load,
                   open_seal, require, save, seal, within)
from .hot_patch import preflight
from .runtime.call import arguments, result
from .session import Session

_OBSERVER = ROOT / "runtime/trace_calls.py"


def _capture(session, draft, command, baseline):
    _, source, _, fn = preflight(session.root, command, draft.root)
    # Session appends the individual argv inputs for a multi-workload plan.
    cmd = [command[0], str(_OBSERVER), str(source), fn["name"], str(fn["line"]), *session.original[1:]]
    reports, size = [], 0
    observer = file_hash(_OBSERVER)
    with TemporaryDirectory(prefix="ba-live-") as directory:
        for i, (value, expected) in enumerate(zip(session.cases, baseline["observed"], strict=True)):
            previous = None
            for repeat in range(session.repeats):
                path = Path(directory) / f"calls-{i}-{repeat}.json"
                current, _ = session.execute((cmd, {"BA_TRACE_PATH": str(path)}, None), value)
                require(not difference(expected, current), "Python call tracing changed the workload answer")
                require(path.is_file() and not path.is_symlink(), "missing Python boundary trace")
                if previous is None:
                    size += path.stat().st_size
                    require(size <= LIMIT // 2, "captured calls too large, use fewer workloads")
                    previous = path
                else:
                    require(file_hash(previous) == file_hash(path), "unstable Python boundary trace")
            reports.append(load(previous))
    require(observer == file_hash(_OBSERVER), "call observer changed during capture")
    session.unchanged(baseline["identity"])
    return dict(version=1, recording=key(baseline), observer=observer, function=fn["name"], runs=reports)


def _cases(trace, draft):
    name = trace["function"]
    spec = load(within(draft.root, "caller/spec.json"))["functions"]
    require(list(spec) == [name], "observed a different Python function")
    params, output = spec[name]["params"], spec[name]["result"]
    unique = {}
    for run in trace["runs"]:
        require(run["version"] == 1 and type(run["calls"]) is int
                and 1 <= len(run["rows"]) <= min(32, run["calls"])
                and type(run["truncated"]) is bool
                and run["distinct_lower_bound"] == len(run["rows"]) + int(run["truncated"])
                and run["distinct_lower_bound"] <= run["calls"], "invalid Python call counts")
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
                raise Problem(f"observed Python call outside the translated signature: {exc}") from exc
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
    label = "observed-" + key([baseline["identity"], draft.plan])[:16]
    path = draft.root / f"{label}.trace.json"
    require(not path.is_symlink(), "refusing a linked call recording")
    if create:
        trace = _capture(session, draft, command, baseline)
        if not path.exists():
            seal(path, trace, new=True)
        require(key(open_seal(path)) == key(trace), "live calls changed since the prior trial")
    require(path.is_file() and not path.is_symlink(), "missing live call recording")
    trace = open_seal(path)
    require(trace["version"] == 1 and trace["recording"] == key(baseline)
            and trace["observer"] == file_hash(_OBSERVER) and len(trace["runs"]) == len(session.cases),
            "stale Python call trace")
    batch, answers = _cases(trace, draft)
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
    require(counts == boundary["calls"], "replacement missed or added a live Python call")
