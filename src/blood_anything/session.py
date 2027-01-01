"""Freeze the original, test both implementations, and preserve reproducible failures."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import cached_property
import os
from pathlib import Path
import platform
import re
import sys
from time import time_ns

from . import __version__
from .bench import audit_timings, measure
from .build import bind_trial, blood_sources, check_build, targets
from .cases import generate, shrink, valid
from .core import (STATE, Failure, Problem, argv, difference, digest, executable, file_hash, key, language_files,
                   load, mkdir, open_seal, parse, require, seal, state, wire, within)
from .process import observe, payload

PLAN = "blood-anything.json"
_DEFAULT_PLAN = object()  # A supplied plan can decode to JSON null.
FIELDS = {"version", "protocol", "original", "cases", "sources", "port", "timeout", "allowed",
          "scratch", "domain", "seed", "fresh", "benchmark", "min_speedup", "repeats",
          "regressions", "workload", "rust_suite"}


def plan_path(root):
    explicit = root / PLAN
    generated = root / STATE / "plan.json"
    require(not (explicit.exists() and generated.exists()),
            f"found both {PLAN} and {STATE}/plan.json. Keep one default plan or select a file with --plan")
    return explicit if explicit.exists() else generated


def _arrays(items):
    return isinstance(items, list) and all(isinstance(x, str) for x in items)


def _identity(cmd, root):
    files = {}
    for item in argv(cmd)[1:]:
        if len(item) > 1024 or item.startswith("-"):
            continue
        path = root / item
        if path.is_file():
            require(not path.name.startswith(".env"), "do not use credential files as arguments")
            files[item] = file_hash(path)
    return {"argv": cmd, "executable": file_hash(executable(cmd, root)), "arguments": files}


REFRESH = re.compile(r"refresh-[0-9a-f]{16}")


def session_root(path):
    if path.name == "plan.json":
        if path.parent.name == STATE:
            return path.parents[1]
        if path.parent.parent.name == STATE and REFRESH.fullmatch(path.parent.name):
            return path.parents[2]
    return path.parent


def trial_folder(root, scope=None):
    """Only private, direct children of the project state can own refreshed plans."""
    work = root / STATE
    require(not work.is_symlink(), "refusing linked project state")
    if scope is not None:
        require(isinstance(scope, str) and REFRESH.fullmatch(scope)
                and not (work / scope).is_symlink(), "invalid or linked refresh directory")
        work = work / scope
    return work


class Session:
    @classmethod
    def from_path(cls, path, *, read_only=False):
        require(path.is_file(), f"plan not found: {path}")
        path = path.resolve()
        root, tag = session_root(path), None
        if root == path.parent and path.name != PLAN:
            tag = "plan-" + key(path.name)[:16]
        elif root != path.parent and REFRESH.fullmatch(path.parent.name):
            tag = path.parent.name
        result = cls(root, load(path), tag=tag, read_only=read_only)
        result.path = path
        return result

    def __init__(self, root, config=_DEFAULT_PLAN, *, tag=None, read_only=False):
        self.root = root.resolve()
        self.work = self.root / STATE if read_only else state(self.root)
        require(not self.work.is_symlink(), "refusing a symlinked state directory")
        if tag:
            self.work = self.work / tag if read_only else mkdir(self.work / tag)
            require(not self.work.is_symlink(), "refusing a symlinked evidence directory")
        self.path = plan_path(self.root) if config is _DEFAULT_PLAN else None
        if self.path:
            require(self.path.is_file(), "start with blood-anything go -- <workload>")
            config = load(self.path)
        require(isinstance(config, dict) and config.get("version") == 1, "expected a version 1 plan")
        unknown = set(config) - FIELDS
        require(not unknown, f"unknown plan fields: {sorted(unknown)}")
        self.plan = config
        self.original = argv(config.get("original"))
        self.protocol = config.get("protocol", "stdio")
        require(self.protocol in ("stdio", "json", "argv"), "protocol must be stdio, json or argv")
        self.timeout = config.get("timeout", 30)
        require(type(self.timeout) in (float, int) and 0 < self.timeout <= 3600, "invalid timeout")
        self.allowed = config.get("allowed", [0])
        require(isinstance(self.allowed, list) and self.allowed and
                all(type(c) is int and 0 <= c <= 125 for c in self.allowed),
                "allowed must list application exit codes 0..125")
        self.repeats = config.get("repeats", 2)
        require(type(self.repeats) is int and 2 <= self.repeats <= 10, "repeats must be 2..10")
        self.scratch = config.get("scratch", False)
        require(type(self.scratch) is bool, "scratch must be a boolean")
        self.sources = config.get("sources", [])
        require(_arrays(self.sources), "sources must be an array of relative file names")
        self.baseline = self.work / "recording.json"
        self.port = config.get("port")
        if self.port:
            self._validate_port()
        self.latest = self.work / "latest.json"

    def subtrial(self, plan, tag, *, read_only=False):
        """Avoid sharing mutable receipts between independent source revisions."""
        parts = self.work.relative_to(self.root / STATE).parts
        if parts and REFRESH.fullmatch(parts[0]):
            trial_folder(self.root, parts[0])
            tag = f"{parts[0]}/{tag}"
        return Session(self.root, plan, tag=tag, read_only=read_only)

    def _validate_port(self):
        p = self.port
        require(isinstance(p, dict), "expected a port object")
        kind = p.get("kind")
        permit = {"command": {"command"},
                  "app": {"dir", "entry", "targets", "node_args", "python_args", "python_module", "operations"},
                  "library": {"dir", "entry", "adapters", "node", "calls"}}
        require(kind in permit and not (set(p) - {"kind", "sources"} - permit[kind]),
                "invalid port configuration, use command, app or library")
        require(len({"node_args", "python_args", "operations"}.intersection(p)) <= 1,
                "choose one application input signature")
        if "operations" in p:
            names = p["operations"]
            require(self.protocol == "stdio" and _arrays(names) and names
                    and len(names) == len(set(names)) and all(s.isidentifier() for s in names),
                    "expected distinct Rust operations on a stdio command")
        if "node_args" in p:
            require(self.protocol == "argv" and len(self.original) == 2
                    and Path(self.original[0]).name == "node" and _arrays(p["node_args"])
                    and all(t in ("i32", "utf16") for t in p["node_args"]), "invalid Node command")
        if "python_args" in p or "python_module" in p:
            require(self.protocol == ("argv" if "python_args" in p else "stdio") and len(self.original) == 2
                    and "operations" not in p and "node_args" not in p
                    and re.fullmatch(r"python(?:3(?:\.[0-9]+)?)?", Path(self.original[0]).name)
                    and self.original[1].endswith(".py") and not self.original[1].startswith("-"),
                    "invalid Python command")
            if "python_args" in p:
                params = p["python_args"]
                require(_arrays(params) and 1 <= len(params) <= 256
                        and all(t in ("i32", "str") for t in params), "invalid Python command")
            if "python_module" in p:
                require(isinstance(p["python_module"], str) and p["python_module"].isidentifier(),
                        "invalid Python sibling module")
        require(_arrays(p.get("sources", [])), "port.sources must list file names")
        if kind == "command":
            argv(p.get("command"))
        else:
            require("dir" in p and "entry" in p, "Blood port requires dir and entry")
            within(self.root, p["dir"])
            if kind == "library":
                require(isinstance(p.get("adapters"), dict) and p["adapters"],
                        "library requires an adapters object")
                if "calls" in p:
                    require(p["calls"] == "inputs" or type(p["calls"]) is int and p["calls"] > 0,
                            "port.calls must be positive or inputs")
                for cmd in p["adapters"].values():
                    argv(cmd)

    @cached_property
    def cases(self):
        # Rollback to the original needs only the request, even if the corpus is offline.
        return self._cases()

    def _check_args(self, rows):
        if self.port and "python_args" in self.port:
            from .translate_app import check_args
            check_args(self.port["python_args"], rows)
        elif self.port and "node_args" in self.port:
            from .translate_js_app import check_args
            check_args(self.port["node_args"], rows)

    def _cases(self):
        values = self.plan.get("cases", {"stdio": [""], "argv": [[]]}.get(self.protocol))
        if isinstance(values, str):
            path = within(self.root, values)
            require(not path.name.startswith(".env"), "invalid input file")
            values = [parse(line, f"{path.name}:{i}") for i, line in
                      enumerate(path.read_bytes().splitlines(), 1) if line.strip()]
        require(isinstance(values, list) and 0 < len(values) <= 10000,
                "expected 1..10000 cases or a JSONL input file")
        if self.protocol == "argv":
            # Reject a malformed corpus before recording the first command.
            for value in values:
                payload(value, self.protocol)
            self._check_args(values)
            if "workload" in self.plan:
                payload(self.plan["workload"], self.protocol)
                self._check_args([self.plan["workload"]])
        if "workload" in self.plan and key(self.plan["workload"]) not in {key(v) for v in values}:
            values = [*values, self.plan["workload"]]
        return values

    def check_first(self, value, answer):
        first = self.work / "first.json"
        if not first.exists():
            return
        recorded = open_seal(first)
        require(recorded["identity"] == self.inputs(),
                "the original or inputs changed since profiling. Review and run record --refresh")
        if key(value) == key(recorded["input"]):
            if diff := difference(recorded["outcome"], answer):
                raise Problem(f"original drift from first response at {diff['path']}, review before record --refresh")

    def sizes(self):
        sizes = self.plan.get("benchmark")
        if sizes is None:
            return [(str(i + 1), v) for i, v in enumerate(self.cases)]
        require(isinstance(sizes, list) and sizes and all(
            isinstance(b, dict) and set(b) == {"input", "label"} and isinstance(b["label"], str)
            for b in sizes), "benchmark must be an array of {label, input}")
        require(len({b["label"] for b in sizes}) == len(sizes), "benchmark labels must be distinct")
        if self.protocol == "argv":
            self._check_args([b["input"] for b in sizes])
        return [(b["label"], b["input"]) for b in sizes]

    def check_js_library(self):
        if self.port and self.port["kind"] == "library" and self.original[0] == "node":
            from .translate_links import check_js_plan
            check_js_plan(self.root, self.original, self.sources)

    def inputs(self):
        self.check_js_library()
        original = _identity(self.original, self.root)
        if self.port and "python_module" in self.port:
            from .translate_app import sibling
            source = sibling(self.root / self.original[1], self.port["python_module"],
                             str(executable(self.original, self.root)))
            original["imports"] = {source.name: file_hash(source)}
        if self.port and "node_args" in self.port:
            from .translate_links import js_dependencies
            entry = (self.root / self.original[1]).absolute()
            linked = js_dependencies(entry.parent, entry, [])
            original["imports"] = {path.relative_to(entry.parent).as_posix(): sha for path, sha in linked.items()}
        return {"version": 1, "original": original,
                "sources": language_files(self.root, self.sources), "protocol": self.protocol,
                "cases": key(self._cases()), "scratch": self.scratch, "allowed": self.allowed}

    def candidate(self):
        p = self.port
        result = {"plan": key(self.plan), "sources": language_files(self.root, p.get("sources", []))}
        if p["kind"] == "command":
            result["command"] = _identity(p["command"], self.root)
        else:
            result["blood"] = blood_sources(within(self.root, p["dir"]))
            result["adapters"] = {k: _identity(cmd, self.root)
                                  for k, cmd in p.get("adapters", {}).items()}
        return result

    def _expected_calls(self, value):
        expected = self.port.get("calls")
        if expected == "inputs":
            require(isinstance(value, dict) and isinstance(value.get("inputs"), list)
                    and value["inputs"], "expected a nonempty input batch")
            return len(value["inputs"])
        return expected

    def execute(self, runner, value, *, detail=False):
        if self.protocol == "argv":
            self._check_args([value])
        cmd, extra, witness = runner or (self.original, {}, None)
        if detail:
            extra = {**extra, "BA_DETAIL": "1"}
        output, metrics = observe(cmd, self.root, value, self.protocol, timeout=self.timeout,
                                  scratch=self.scratch, allowed=self.allowed, extra=extra, witness=witness)
        if witness and self.port.get("calls"):
            observed = metrics["bridge"]["calls"]
            expected = self._expected_calls(value)
            require(observed == expected,
                    f"expected {expected} Blood calls, observed {observed} (partial fallback?)")
        return output, metrics

    def stable(self, runner, value, who, *, first=None):
        expected = first if first is not None else self.execute(runner, value)[0]
        for _ in range(self.repeats - 1):
            other, _ = self.execute(runner, value)
            if diff := difference(expected, other):
                raise Problem(f"unstable {who} at {diff['path']}, control time/randomness in the adapter")
        return expected

    def unchanged(self, identity, candidate=None):
        require(not self.path or key(load(self.path)) == key(self.plan), "plan changed while running")
        require(self.inputs() == identity, "stale recording: original, inputs or sources changed")
        if candidate:
            require(self.candidate() == candidate, "port changed while running")

    def _consistent(self, seen, value, outcome):
        # Bytes can be supplied either as text or as an explicit base64 object.
        request = digest(payload(value, self.protocol))
        answer = key(outcome)
        require(seen.setdefault(request, answer) == answer,
                "unstable original across repetitions of the same input")

    def record(self, refresh=False):
        identity = self.inputs()
        prior = None
        if self.baseline.exists():
            prior = open_seal(self.baseline)
            require(refresh, "recording exists, use record --refresh after reviewing the change")
        outputs, seen = [], {}
        for value in self.cases:
            stable = self.stable(None, value, "original")
            if not refresh:
                self.check_first(value, stable)
            self._consistent(seen, value, stable)
            outputs.append(stable)
        self.unchanged(identity)
        doc = dict(identity=identity, cases=self.cases, observed=outputs)
        if prior:
            history = mkdir(self.work / "history") / f"{key(prior)}.json"
            if not history.exists():
                seal(history, prior, new=True)
            require(key(open_seal(history)) == key(prior) == key(open_seal(self.baseline)),
                    "recording changed during refresh")
        first = self.work / "first.json"
        if refresh and first.exists():
            old = open_seal(first)
            archived = mkdir(self.work / "history") / f"first-{key(old)}.json"
            if not archived.exists():
                seal(archived, old, new=True)
            require(key(open_seal(archived)) == key(old) == key(open_seal(first)),
                    "first response changed during refresh")
            value = self.plan.get("workload", self.cases[0])
            i = next(i for i, x in enumerate(self.cases) if key(x) == key(value))
            seal(first, dict(identity=identity, input=value, outcome=outputs[i]))
        seal(self.baseline, doc, new=not prior)
        return doc

    def _recording(self):
        recording = open_seal(self.baseline)
        self.unchanged(recording["identity"])
        require(key(recording["cases"]) == key(self.cases) and
                len(recording["observed"]) == len(self.cases), "stale or incomplete recording")
        first = self.work / "first.json"
        if first.exists():
            item = open_seal(first)
            i = next((i for i, value in enumerate(self.cases) if key(value) == key(item["input"])), None)
            require(i is not None, "first workload missing from recording")
            self.check_first(self.cases[i], recording["observed"][i])
        return recording

    def regressions(self):
        name = self.plan.get("regressions", "regressions")
        path = within(self.root, name)
        require(path == Path(os.path.abspath(self.root / name)), "refusing linked regression directory")
        require(path != self.root, "choose a subdirectory for regressions")
        return path

    def _saved(self):
        cases = []
        for path in sorted(self.regressions().glob("ba-*.json")):
            require(not path.is_symlink(), f"refusing symlink {path}")
            doc = open_seal(path)
            require(doc["protocol"] == self.protocol, f"stale regression {path}")
            cases.append(("regression", doc["input"], doc["expected"]))
        return cases

    def _save_regression(self, value, expected):
        fixture = {"protocol": self.protocol, "input": value, "expected": expected}
        identity = key(fixture)
        dest = mkdir(self.regressions()) / f"ba-{identity[:16]}.json"
        require(not dest.is_symlink(), f"refusing symlink {dest}")
        if not dest.exists():
            seal(dest, fixture, new=True)
        require(key(open_seal(dest)) == identity, "regression name conflict")
        return str(dest.relative_to(self.root))

    def _failure(self, name, runner, value, expected, actual, budget, domain):
        first = difference(expected, actual)
        if isinstance(self.plan.get("domain"), dict) and self.plan["domain"].get("type") == "calls":
            domain = self.plan["domain"]
        def reproduce(small):
            try:
                left, _ = self.execute(None, small)
                if left["exit"] != expected["exit"]:
                    return False
                right, _ = self.execute(runner, small)
            except Problem:
                return False
            diff = difference(left, right)
            if not diff or right["exit"] != actual["exit"]:
                return False
            def shape(item):
                return [part for part in item["path"].split("/") if not part.isdecimal()]
            return diff["kind"] == first["kind"] and shape(diff) == shape(first)

        binary = self.protocol == "stdio" and isinstance(value, dict)
        if self.port.get("calls") == "inputs" and self.protocol == "json":
            # Never reduce a function name into a different, also-broken export.
            # Isolate the first differing output row before reducing arguments.
            rows = value["inputs"]
            remaining = budget
            parts = first["path"].split("/")
            if len(rows) > 1 and budget > 0 and len(parts) == 3 and parts[1] == "stdout" and parts[2].isdigit():
                index = int(parts[2])
                if index < len(rows):
                    candidate = {**value, "inputs": [rows[index]]}
                    # A real test can supply a value outside the generator's
                    # bounds. Isolating that exact call invents no new input.
                    observed = isinstance(domain, dict) and domain.get("type") == "calls"
                    if (not domain or observed or valid(candidate, domain)) and reproduce(candidate):
                        rows = candidate["inputs"]
                    remaining -= 1

            def same_export(batch):
                request = {**value, "inputs": batch}
                return bool(batch) and (not domain or valid(request, domain)) and reproduce(request)

            reduced, probes = shrink(rows, same_export, budget=remaining)
            small, count = {**value, "inputs": reduced}, probes + budget - remaining
        else:
            small, count = shrink(value, reproduce, domain=domain, budget=budget, binary=binary)

        def size(item):
            return len(wire(item)) if self.protocol == "json" else len(payload(item, self.protocol))

        left = self.stable(None, small, "reduced original")
        right = self.stable(runner, small, "reduced port")
        diff = difference(left, right)
        require(diff, "the discrepancy was not reproducible after reduction")
        regression = self._save_regression(small, left)
        return dict(status="mismatch", target=name, input=value, expected=expected, actual=actual,
                    difference=first, reduced={"input": small, "expected": left, "actual": right,
                    "difference": diff, "probes": count, "before_bytes": size(value),
                    "after_bytes": size(small)}, regression=regression)

    def _fresh_options(self, count, seed):
        return (self.plan.get("fresh", 0) if count is None else count,
                self.plan.get("seed", 17) if seed is None else seed)

    def _generate(self, saved, count, seed):
        known = self._cases() + [v for _, v, _ in saved] if count else []
        extras = generate(self.plan.get("domain"), count, seed, known)
        if self.protocol == "stdio":
            require(not extras, "fresh structured inputs require JSON")
        if self.protocol == "argv" and (saved or extras):
            self._check_args([v for _, v, _ in saved] + extras)
        return extras

    def preflight_fresh(self, count=None, seed=None):
        """Generate unseen inputs without recording, invoking commands or changing evidence."""
        return self._generate(self._saved(), *self._fresh_options(count, seed))

    def _corpus(self, baseline, saved, extras, pairs):
        corpus = list(zip(["recorded"] * len(self.cases), self.cases, baseline["observed"]))
        corpus += saved
        corpus.extend(("generated", value, None) for value in extras)
        if pairs:
            seen = {key(v) for _, v, _ in corpus}
            for _, value in self.sizes():
                if key(value) not in seen:
                    corpus.append(("benchmark", value, None))
                    seen.add(key(value))
        return corpus

    def invalidate(self, reason):
        seal(self.latest, {"status": "incomplete", "reason": reason, "started": time_ns()})

    def verify(self, *, seed=None, fresh=None, budget=40, pairs=0, compiler="blood", shared=None, db=None):
        require(self.port, "configure port in the plan first")
        fresh, seed = self._fresh_options(fresh, seed)
        saved = self._saved()
        extras = self._generate(saved, fresh, seed)
        if pairs and self.protocol == "argv" and "benchmark" in self.plan:
            self.sizes()  # Reject invalid argument vectors before recording or compiling.
        self.check_js_library()
        self.invalidate("verification started")
        new = not self.baseline.exists()
        baseline = self.record() if new else self._recording()
        candidate = self.candidate()
        corpus = self._corpus(baseline, saved, extras, bool(pairs))
        if compiler == "blood" and shared is None:
            # New regressions are welcome on retry. A smaller plan or a
            # run omitting the benchmark sizes cannot clear a failed replay.
            bind_trial(baseline["identity"], candidate["plan"], fresh, seed if fresh else None, pairs)
        runners, out, abi = targets(self.root, self.port, compiler=compiler, shared=shared, db=db)
        evidence = dict(version=1, engine=__version__, python=platform.python_version(),
                        started_utc=datetime.now(timezone.utc).isoformat(), load_average=list(os.getloadavg()),
                        logical_cpus=os.cpu_count(),
                        platform=[sys.platform, platform.machine(), platform.release()],
                        protocol=self.protocol, repeats=self.repeats, seed=seed, fresh=fresh,
                        recording=key(baseline), original=baseline["identity"], port=candidate,
                        build=abi, directory=str(out.relative_to(self.root)) if out else None,
                        targets=list(runners), observations=[], regressions=key(saved))
        if self.port.get("calls") == "inputs":
            evidence["batch_key"] = "inputs"
        repeated = {}
        for source, value, frozen in corpus:
            expected = frozen if new and source == "recorded" else self.stable(None, value, "original")
            self._consistent(repeated, value, expected)
            if frozen is not None and (diff := difference(frozen, expected)):
                raise Problem(f"original drift at {diff['path']} in {source} input {key(value)[:10]}")
            row = {"source": source, "input": value, "expected": expected, "results": {}}
            for name, runner in runners.items():
                actual, metrics = self.execute(runner, value, detail=True)
                self.stable(runner, value, name, first=actual)
                if difference(expected, actual):
                    # Unlike recorded cases, a generated request would disappear on plain replay.
                    if source == "generated":
                        self._save_regression(value, expected)
                    failure = self._failure(name, runner, value, expected, actual, budget,
                                            self.plan.get("domain") if source == "generated" else None)
                    evidence.update(failure)
                    seal(self.latest, evidence)
                    seal(self.work / "failure.json", evidence)
                    raise Failure(evidence)
                row["results"][name] = {"digest": key(actual), "metrics": metrics}
            evidence["observations"].append(row)
        require(any(row["expected"]["exit"] == 0 for row in evidence["observations"]),
                "all inputs exited with errors, include a successful observation")
        if "operations" in self.port:
            from .rust_project import count_calls
            evidence["rust_calls"] = count_calls(self.port["operations"], evidence["observations"])
        if "rust_suite" in self.plan:
            from .rust_tests import run_native
            evidence["rust_suite"] = run_native(self, evidence, out)
        if pairs:
            known = {key(row["input"]): row["expected"] for row in evidence["observations"]}
            evidence["benchmark"] = measure(self.sizes(), runners, self.execute, known, pairs=pairs,
                                            threshold=self.plan.get("min_speedup", 1.1))
        self.unchanged(baseline["identity"], candidate)
        require(key(self._recording()) == key(baseline) and key(self._saved()) == key(saved),
                "base evidence changed during run")
        if out:
            check_build(out, abi)
        evidence["status"] = "sampled"
        seal(self.latest, evidence)
        return self.audit()

    def audit(self):
        data = open_seal(self.latest)
        require(data.get("status") == "sampled", "no passing evidence for the last run")
        require(data["engine"] == __version__, "engine version changed, recheck")
        baseline = self._recording()
        require(data["recording"] == key(baseline) and data["original"] == baseline["identity"],
                "recording changed")
        require(data["protocol"] == self.protocol and data["repeats"] == self.repeats,
                "observation policy changed")
        require(data["port"] == self.candidate(), "port or plan changed, recheck")
        if "batch_key" in data:
            require(data["batch_key"] == self.port.get("calls") == "inputs", "batch policy changed")
        saved = self._saved()
        require(data["regressions"] == key(saved), "regressions changed, recheck")
        require(bool(data["build"]) == (self.port["kind"] != "command"), "wrong build type")
        if data["build"]:
            require(data["build"]["sources"] == data["port"]["blood"], "wrong Blood sources")
            check_build(within(self.root, data["directory"]), data["build"])
        names = self.port.get("targets") or list(self.port.get("adapters", {})) or [
            "command" if self.port["kind"] == "command" else "native"]

        def receipt(name, metrics, value):
            if self.port["kind"] != "library":
                return
            calls = metrics["bridge"]
            require(type(calls["calls"]) is int and calls["calls"] > 0
                    and type(calls["traps"]) is int and calls["traps"] == 0
                    and calls["id"] == data["build"][name]["sha256"], "invalid bridge receipt")
            require(self._expected_calls(value) in (None, calls["calls"]),
                    "observed calls differ from the plan")

        rows = data["observations"]
        if "operations" in self.port:
            from .rust_project import count_calls
            require(data["rust_calls"] == count_calls(self.port["operations"], rows), "Rust coverage changed")
        else:
            require("rust_calls" not in data, "unexpected Rust coverage")
        if "rust_suite" in self.plan or "rust_suite" in data:
            from .rust_tests import audit_native
            audit_native(self, data)
        extras = self._generate(saved, data["fresh"], data["seed"])
        corpus = self._corpus(baseline, saved, extras, "benchmark" in data)
        require(len(rows) == len(corpus), "observation set changed")
        require(names == data["targets"], "target set changed")
        seen = {}
        for row, (source, value, frozen) in zip(rows, corpus):
            require(row["source"] == source and key(row["input"]) == key(value),
                    "observation source or input changed")
            self._consistent(seen, value, row["expected"])
            if frozen is not None:
                require(key(row["expected"]) == key(frozen), "baseline or regression changed")
            require(set(row["results"]) == set(names), "missing target observation")
            for name, obs in row["results"].items():
                require(obs["digest"] == key(row["expected"]), "observed result differs")
                receipt(name, obs["metrics"], value)
        if "benchmark" in data:
            known = {key(row["input"]): key(row["expected"]) for row in rows}
            audit_timings(data["benchmark"], self.sizes(), known, names,
                          self.plan.get("min_speedup", 1.1), receipt)
        return data
