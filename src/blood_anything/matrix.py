"""Check the same original, inputs and port against two actual compiler binaries."""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .build import compiler_info
from .core import Problem, key, require, seal
from .session import Failure


def compare_compilers(session, previous, current, *, seed, fresh, budget):
    require(session.port and session.port["kind"] in ("library", "app"),
            "--against needs a Blood application or library")
    path = session.work / "compilers.json"
    seal(path, {"status": "incomplete"})
    compilers = [compiler_info(name, session.root) for name in (previous, current)]
    require(compilers[0][1]["sha256"] != compilers[1][1]["sha256"],
            "the two compiler binaries are identical")
    evidence = {"status": "incomplete", "runs": []}
    source = session.candidate()
    original = session.inputs()
    previous_db = os.environ.get("BLOOD_DB")
    for exe, compiler in compilers:
        entry = {"compiler": compiler}
        evidence["runs"].append(entry)
        try:
            session.unchanged(original, source)
            # Never upgrade or reuse the other compiler's store.
            with TemporaryDirectory(prefix="ba-compiler-") as temp:
                os.environ["BLOOD_DB"] = str(Path(temp) / "store")
                result = session.verify(seed=seed, fresh=fresh, budget=budget, compiler=str(exe))
            require(result["build"]["compiler"] == compiler, "compiler changed while building")
            entry.update(status=result["status"], recording=result["recording"],
                         build=result["build"], directory=result["directory"],
                         targets=result["targets"], cases=len(result["observations"]),
                         trace=key([[row["input"], row["expected"]] for row in result["observations"]]))
            if len(evidence["runs"]) == 2:
                prior = evidence["runs"][0]
                for field in ("trace", "recording", "targets"):
                    require(entry[field] == prior[field], f"compiler replay changed {field}")
                evidence["status"] = "sampled"
        except (Problem, Failure, OSError) as exc:
            evidence["status"] = "changed" if len(evidence["runs"]) == 2 else "reference-failed"
            entry["status"] = "mismatch" if isinstance(exc, Failure) else "blocked"
            entry["reason"] = exc.report["difference"] if isinstance(exc, Failure) else str(exc)
            seal(session.latest, {"status": "incomplete", "reason": "compiler comparison failed"})
            if isinstance(exc, Failure):
                exc.report["compiler_comparison"] = evidence
                raise
            raise Problem(f"{evidence['status']} on {compiler['version']}: {exc}. See {path}") from exc
        finally:
            if previous_db is None:
                os.environ.pop("BLOOD_DB", None)
            else:
                os.environ["BLOOD_DB"] = previous_db
            seal(path, evidence)
    return evidence
