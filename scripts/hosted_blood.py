"""Share verified compiler comparisons through existing read-only migration jobs."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import file_hash, key, open_seal, parse, require, wire

REPO = "nazeeh111/blood-anything"
NOTICE = "Blood compiler replay"
WORKFLOWS = {"linux": ".github/workflows/ci.yml", "darwin": ".github/workflows/macos.yml"}


def capture(folder, previous):
    """Only emit the bundled line-counter receipt after auditing both real builds."""
    from blood_anything.matrix import audit_pair
    from blood_anything.session import Session
    from blood_anything.toolchains import home, toolchain

    trial = Session(folder.resolve(), read_only=True)
    pair = open_seal(trial.work / "compilers.json")
    audit_pair(trial, trial.audit(), key(pair))
    before, after = pair["runs"]
    active = toolchain("status")
    release = open_seal(home() / "active.json")["known"]
    require(release["version"] == active["version"] and active["test"]["targets"] == ["native", "wasm"]
            and before["compiler"]["sha256"] == file_hash(previous)
            and after["compiler"]["sha256"] == active["test"]["sha256"], "compiler selection changed")
    sources = {p.name: file_hash(p) for p in (ROOT / "examples/cli/port").glob("*.blood")}
    require(all(row["build"]["sources"] == sources for row in pair["runs"]), "expected the bundled CLI example")
    envelope = dict(revision=os.environ["GITHUB_SHA"], run=int(os.environ["GITHUB_RUN_ID"]),
                    attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]), release=release, pair=pair)
    message = wire(envelope).decode().replace("%", "%25")
    require(len(message) < 8000 and str(ROOT) not in message and str(folder) not in message,
            "unexpected paths or oversized compiler notice")
    print(f"::notice title={NOTICE}::{message}")


def revision():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True, timeout=60).strip()

    head = git("rev-parse", "HEAD")
    require(re.fullmatch("[0-9a-f]{40}", head) and not git("status", "--porcelain", "--",
            "src", "scripts", "examples/cli", ".github/workflows"), "expected clean CI inputs at HEAD")
    return head


def _api(path):
    raw = subprocess.check_output(["gh", "api", "--hostname", "github.com", f"repos/{REPO}/{path}"],
                                  timeout=90)
    return parse(raw, "GitHub response")


def _runs(head):
    runs = _api(f"actions/runs?head_sha={head}&event=push&per_page=100")["workflow_runs"]
    result = {}
    for host, path in WORKFLOWS.items():
        selected = [r for r in runs if r["path"] == path and r["head_sha"] == head
                    and r["head_branch"] == "main" and r["event"] == "push"
                    and r["head_repository"]["full_name"] == REPO]
        require(len(selected) == 1 and selected[0]["conclusion"] == "success",
                f"need a successful {path} push for {head}")
        result[host] = (selected[0]["id"], selected[0]["run_attempt"])
    return result


def current(meta):
    expected = {h: (job["run"], job["attempt"]) for h, job in meta["jobs"].items()}
    return _runs(meta["revision"]) == expected


def collect(head, release):
    """Use only successful main pushes and the exact job attempt for this checkout."""
    proofs, pairs = {}, {}
    for host, (rid, attempt) in _runs(head).items():
        jobs = _api(f"actions/runs/{rid}/attempts/{attempt}/jobs")["jobs"]
        require(len(jobs) == 1 and jobs[0]["conclusion"] == "success" and jobs[0]["head_sha"] == head
                and jobs[0]["run_attempt"] == attempt, "expected one completed migration job")
        job = jobs[0]["id"]
        notes = _api(f"check-runs/{job}/annotations?per_page=100")
        messages = [n["message"] for n in notes if n["title"] == NOTICE and n["annotation_level"] == "notice"]
        require(len(messages) == 1, f"no unique compiler replay in job {job}")
        payload = parse(messages[0].encode(), NOTICE)
        pair = payload.pop("pair")
        require(payload == dict(revision=head, run=rid, attempt=attempt, release=release),
                "hosted replay has a different release or revision")
        proofs[host] = dict(run=rid, attempt=attempt, job=job, sha256=key(pair))
        pairs[host] = pair
    # Preserve the Apple Silicon reference chain. Keep the full Linux trial alongside it.
    return dict(pairs["darwin"], hosted=dict(revision=head, release=release, jobs=proofs, linux=pairs["linux"]))


if __name__ == "__main__":
    capture(Path(sys.argv[1]), Path(sys.argv[2]))
