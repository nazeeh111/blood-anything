"""Check the same original, inputs and port against two actual compiler binaries."""
from __future__ import annotations

from copy import copy
from pathlib import Path
from tempfile import TemporaryDirectory

from .build import check_build, compiler_info
from .core import Failure, Problem, key, open_seal, require, seal, within


def _sample(result):
    rows = result["observations"]
    return dict(status=result["status"], recording=result["recording"], build=result["build"],
                directory=result["directory"], targets=result["targets"], cases=len(rows),
                trace=key([[row["input"], row["expected"]] for row in rows]))


def audit_pair(session, current, expected):
    """Do not credit an old comparison after a rebuild, edit or artifact change."""
    path = session.work / "compilers.json"
    require(path.is_file() and not path.is_symlink(), "missing compiler comparison")
    report = open_seal(path)
    require(key(report) == expected and report["status"] == "sampled", "compiler comparison changed")
    old, new = report["runs"]
    require(new == dict(_sample(current), compiler=current["build"]["compiler"])
            and old["status"] == "sampled" and old["compiler"] == old["build"]["compiler"]
            and old["compiler"]["sha256"] != new["compiler"]["sha256"]
            and old["build"]["sources"] == new["build"]["sources"]
            and all(old[k] == new[k] for k in ("trace", "recording", "targets", "cases")),
            "compiler comparison no longer matches this verification")
    check_build(within(session.root, old["directory"]), old["build"])
    return [row["compiler"]["version"] for row in report["runs"]]


class CompilerPair:
    """Resolve once. A multi-file draft reuses one checked build per compiler."""

    def __init__(self, root, previous, current):
        require(previous != "previous" or current == "blood",
                "--against previous needs the managed compiler. Use an explicit path with --compiler.")
        candidate = compiler_info(current, root)
        if previous == "previous":
            from .toolchains import previous_compiler
            previous = str(previous_compiler(candidate[0]))
        self.compilers = compiler_info(previous, root), candidate
        require(self.compilers[0][1]["sha256"] != candidate[1]["sha256"],
                "the two compiler binaries are identical")
        self.builds = {}

    def verify(self, session, *, seed, fresh, budget):
        require(session.port and session.port["kind"] in ("library", "app"),
                "--against needs a Blood application or library")
        path = session.work / "compilers.json"
        source = session.candidate()
        original = session.inputs()
        if session.baseline.exists():
            session._recording()
        evidence = {"status": "incomplete", "runs": []}
        session.invalidate("compiler comparison started")
        seal(path, evidence)
        for exe, compiler in self.compilers:
            entry = {"compiler": compiler}
            evidence["runs"].append(entry)
            try:
                session.unchanged(original, source)
                # Never upgrade or reuse the other compiler's store.
                with TemporaryDirectory(prefix="ba-compiler-") as temp:
                    # A reference-only pass must never become the public verdict,
                    # even if execution is interrupted between the two builds.
                    probe = copy(session)
                    probe.latest = Path(temp) / "trial.json"
                    result = probe.verify(seed=seed, fresh=fresh, budget=budget, compiler=str(exe),
                                          shared=self.builds.get(exe), db=Path(temp) / "store")
                require(result["build"]["compiler"] == compiler, "compiler changed while building")
                entry.update(_sample(result))
                self.builds[exe] = (within(session.root, result["directory"]), result["build"])
                if len(evidence["runs"]) == 2:
                    prior = evidence["runs"][0]
                    for field in ("trace", "recording", "targets"):
                        require(entry[field] == prior[field], f"compiler replay changed {field}")
                    require(entry["build"]["sources"] == prior["build"]["sources"], "compiler sources changed")
                    check_build(*self.builds[self.compilers[0][0]])
                    evidence["status"] = "sampled"
            except (Problem, Failure, OSError) as exc:
                evidence["status"] = "changed" if len(evidence["runs"]) == 2 else "reference-failed"
                entry["status"] = "mismatch" if isinstance(exc, Failure) else "blocked"
                entry["reason"] = exc.report["difference"] if isinstance(exc, Failure) else str(exc)
                if isinstance(exc, Failure):
                    # Keep the reduced fixture visible to status and the agent.
                    seal(session.latest, exc.report)
                    exc.report["compiler_comparison"] = evidence
                    raise
                session.invalidate("compiler comparison failed")
                raise Problem(f"{evidence['status']} on {compiler['version']}: {exc}. See {path}") from exc
            finally:
                seal(path, evidence)
        seal(session.latest, result)
        return evidence, result


def compare_compilers(session, previous, current, *, seed, fresh, budget):
    pair = CompilerPair(session.root, previous, current)
    return pair.verify(session, seed=seed, fresh=fresh, budget=budget)[0]
