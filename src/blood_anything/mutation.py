"""Challenge an audited translation with independent one-token changes."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .build import check_build, compiler_info, targets
from .core import (
    Problem,
    blood_sources,
    difference,
    digest,
    file_hash,
    key,
    load,
    require,
    within,
)
from .mutants import sites
from .session import Session
from .status import inspect_status


def _audit(out):
    state = inspect_status(out, Path("."))
    require(state["status"] == "sampled" and not state["partial"] and state["verified_samples"],
            "mutation requires a complete, currently verified translation")
    report = load(out / "translation.json")
    require(not report.get("partial"), "cannot mutate a partial translation")
    if "generator" in report and report.get("kind", "library") in {"app", "library"}:
        from .sync import _baseline
        _baseline(report)
    callers = []
    for plan in state["plans"]:
        session = Session.from_path(within(out, plan), read_only=True)
        evidence = session.audit()
        require(session.root == out and session.port["dir"] == "port"
                and evidence["targets"] == state["targets"] and evidence["observations"],
                "incomplete caller coverage")
        callers.append((plan, session, evidence))
    require(callers, "missing verified callers")
    return report, state, callers


def _reason(exc, phase):
    # Never propagate process diagnostics, which can include private workloads.
    message = str(exc)
    if message.startswith("timeout after "):
        return "timeout"
    if phase == "build":
        return "build_failed"
    if message.startswith("unstable "):
        return "unstable"
    if ("trap" in message.lower() or "stopped by signal" in message
            or "RuntimeError:" in message and "wasm://wasm/" in message):
        return "trap_or_invalid_call"
    if "bridge receipt" in message or "Blood calls" in message:
        return "invalid_bridge"
    return "execution_failed"


def _replay(session, runner, observations, plan, target, witnesses, issues):
    found = False
    seen = {}
    for index, row in enumerate(observations, 1):
        where = {"plan": plan, "target": target, "observation": index, "source": row["source"]}
        try:
            actual = session.stable(runner, row["input"], target)
            # A repeated request may appear in both the recording and a regression.
            # Two stable runs per observation can still disagree across the corpus.
            session._consistent(seen, row["input"], actual)
        except (Problem, OSError) as exc:
            issues.append(dict(where, phase="replay", reason=_reason(exc, "replay")))
            return
        diff = difference(row["expected"], actual)
        if diff and (actual["exit"] or row["expected"]["exit"]):
            # Even an application exit allowed by the plan is not a successful
            # output comparison. A matching error can still act as a control.
            issues.append(dict(where, phase="replay", reason="nonzero_exit"))
            return
        if diff and not found:
            # Preserve array positions, never response object keys or effect filenames.
            parts = diff["path"].split("/")
            path = "/" + parts[1] if parts[1] in {"exit", "files", "stderr", "stdout"} else "/"
            if session.port["kind"] == "app":
                where["sample"] = index
            elif path == "/stdout" and len(parts) > 2 and parts[2].isdecimal():
                path += "/" + parts[2]
                where["sample"] = int(parts[2]) + 1
            witnesses.append(dict(where, path=path, kind=diff["kind"]))
            found = True


def _trial(root, sources, callers, compiler, tool):
    """Build once per variant and use each plan's own adapter from its real root."""
    for name, data in sources.items():
        path = within(root / "port", name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    expected = {name: digest(data) for name, data in sources.items()}
    witnesses, issues = [], []
    shared = None
    for plan, session, evidence in callers:
        try:
            runners, folder, abi = targets(root, session.port, compiler=str(compiler),
                                           db=root / "db", shared=shared)
        except (Problem, OSError) as exc:
            issues.append({"phase": "build", "plan": plan, "reason": _reason(exc, "build")})
            break
        shared = folder, abi
        require(abi["compiler"] == tool and abi["sources"] == expected,
                "compiler or package changed during mutation")
        check_build(folder, abi)
        if list(runners) != evidence["targets"]:
            issues.append({"phase": "replay", "plan": plan, "reason": "missing_target"})
            break
        for name, runner in runners.items():
            _replay(session, runner, evidence["observations"], plan, name, witnesses, issues)
        check_build(folder, abi)
    require(blood_sources(root / "port") == expected, "temporary package changed during mutation")
    return witnesses, issues


def mutate(out: Path, *, limit=8, compiler="blood") -> dict:
    """Replay sampled evidence against a control and a bounded prefix of eligible sites."""
    require(type(limit) is int and 1 <= limit <= 100, "mutation limit must be 1..100")
    require(not out.is_symlink(), "refusing a symlinked translation")
    out = out.resolve()
    report, state, callers = _audit(out)
    plans = {plan: key(data) for plan, _, data in callers}
    build = callers[0][2]["build"]
    tool, hashes = build["compiler"], build["sources"]
    require(all(data["build"]["compiler"] == tool and data["build"]["sources"] == hashes
                for _, _, data in callers), "callers disagree on compiler or sources")
    snapshot = {name: within(out / "port", name).read_bytes() for name in hashes}
    require({name: digest(data) for name, data in snapshot.items()} == hashes,
            "verified package changed")
    symbols = {fn.get("symbol") for rec in report["files"] for fn in rec["functions"]}
    require(all(isinstance(name, str) and name for name in symbols), "missing emitted symbol")
    candidates = [(name, site) for name, data in sorted(snapshot.items())
                  if name.endswith(".blood") and name != "package.blood"
                  for site in sites(data.decode(), symbols=symbols)]
    with TemporaryDirectory(dir=out, prefix=".mutation-") as folder:
        root = Path(folder)
        try:
            exe, actual = compiler_info(compiler, out, db=root / "db")
        except (Problem, OSError):
            raise Problem("cannot identify mutation compiler") from None
        require(actual == tool, "mutation requires the verified compiler")
        differences, issues = _trial(root, snapshot, callers, exe, tool)
        if issues:
            raise Problem("mutation control failed: " + issues[0]["reason"])
        require(not differences, "mutation control differs from audited observations")
    mutants = []
    counts = {"detected": 0, "survived": 0, "inconclusive": 0}
    for name, site in candidates[:limit]:
        source = snapshot[name].decode()
        start, end = site.offset, site.offset + len(site.before)
        require(source[start:end] == site.before and site.before != site.after, "invalid mutation site")
        changed = (source[:start] + site.after + source[end:]).encode()
        with TemporaryDirectory(dir=out, prefix=".mutation-") as folder:
            witnesses, issues = _trial(Path(folder), {**snapshot, name: changed}, callers, exe, tool)
        result = "inconclusive" if issues else "detected" if witnesses else "survived"
        counts[result] += 1
        mutants.append({"file": name, "line": site.line, "column": site.column,
                        "before": site.before, "after": site.after, "status": result,
                        "witnesses": witnesses, "issues": issues})
    latest, current, checked = _audit(out)
    require(key(latest) == key(report) and current == state and file_hash(exe) == tool["sha256"]
            and {plan: key(data) for plan, _, data in checked} == plans,
            "verified evidence or compiler changed during mutation")
    status = ("inconclusive" if not mutants or counts["inconclusive"]
              else "survived" if counts["survived"] else "detected")
    return dict(version=1, status=status, control="matched", targets=state["targets"],
                verified_samples=state["verified_samples"], plans=plans, compiler=tool,
                sources=hashes, limit=limit, available=len(candidates), tested=len(mutants),
                **counts, mutants=mutants)
