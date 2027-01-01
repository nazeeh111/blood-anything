"""Regenerate a measured boundary from changed upstream code in a fresh private directory."""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .core import STATE, Problem, blood_sources, key, load, open_seal, require, seal
from .session import PLAN, Session, trial_folder
from .sync import sync
from .workloads import workload_cases


def _read(folder, name):
    path = folder / name
    require(not folder.is_symlink() and path.is_file() and not path.is_symlink(),
            f"missing or linked prior {name}")
    return open_seal(path)


def history(base, data, tested):
    """Bind both recordings and regression sets without copying large inputs."""
    return dict(plan=key(base.plan), first=key(_read(base.work, "first.json")),
                recording=data["recording"], protocol=data["protocol"], regressions=data["regressions"],
                draft_plan=tested["port"]["plan"], draft_recording=tested["recording"],
                draft_regressions=tested["regressions"])


def _prior(base, previous, tasks, files, manifest):
    """Permit source drift only. Check the old response against its own evidence."""
    command = tasks[0].command
    first = _read(base.work, "first.json")
    name = os.path.relpath(manifest, base.root) if manifest else None
    require(previous["command"] == command and previous["stdin"] == tasks[0].stdin
            and previous["workloads"] == name, "refresh requires the same command, inputs and workload file")
    if len(tasks) > 1:
        _, cases, tag = workload_cases(base.root, tasks, files)
        folder = base.work / tag
        require(folder.is_dir(), "workload inputs or manifest changed since the last trial")
    elif base.port["dir"] == "blood":
        folder = base.work / "integration"
    else:
        folder = base.work
    draft = base.work / "draft"
    require(not any(p.is_symlink() for p in (draft, draft / PLAN, draft / "translation.json", draft / "port")),
            "linked prior draft")
    if previous["version"] == 4:
        prior = previous["history"]
    else:
        # Older decisions predate history hashes. Their original evidence is required.
        data, tested = _read(folder, "latest.json"), _read(draft / STATE, "latest.json")
        require(key(data) == previous["evidence"] and key(tested) == previous["draft_evidence"],
                "prior trial changed since timing, review its recording")
        prior = history(base, data, tested)
    recording = _read(folder, "recording.json")
    require(key(recording) == prior["recording"], "prior workflow recording changed")
    caller = Session.from_path(draft / PLAN, read_only=True)
    require(key(caller.plan) == prior["draft_plan"]
            and key(_read(caller.work, "recording.json")) == prior["draft_recording"]
            and key(caller._saved()) == prior["draft_regressions"],
            "prior draft recording or regressions changed")
    if len(tasks) > 1:
        require(key([c["input"] for c in cases]) == key(recording["cases"])
                and all(recording["identity"]["sources"].get(p) == h for p, h in files.items()),
                "the measured workload set changed")
    buckets = previous["benchmark"]["results"]["native"]["buckets"]
    require(len(buckets) == len(recording["observed"]) == len(tasks)
            and all(row["observed"] == key(answer)
                    for row, answer in zip(buckets, recording["observed"]))
            and buckets[0]["observed"] == key(first["outcome"]), "prior first response differs from the trial")
    require(key(first) == prior["first"] and key(base.plan) == prior["plan"],
            "saved plan or first response changed")
    before, now = first["identity"], base.inputs()
    for identity in (before, now):
        require(identity["original"]["argv"] == base.original and identity["protocol"] == base.protocol
                and identity["cases"] == key(base.cases) and set(identity["sources"]) == set(base.sources),
                "prior plan changed")
    # The command's script is source. Other arguments that happened to be
    # paths at measurement time are inputs, even if they look like modules.
    def fixed(identity):
        info = identity["original"]
        return info["executable"], {k: v for k, v in info["arguments"].items() if k != command[1]}

    require(fixed(before) == fixed(now), "interpreter or workload arguments changed")
    require(before != now, "sources unchanged. Repeat go --accelerate without --refresh.")
    fixtures = []
    for path in sorted(base.regressions().glob("ba-*.json")):
        fixture = _read(path.parent, path.name)
        require(fixture["protocol"] == prior["protocol"], "incompatible previous workload regression")
        fixtures.append(("regression", fixture["input"], fixture["expected"]))
    require(key(fixtures) == prior["regressions"], "previous workload regressions changed")
    return now, [v for _, v, _ in fixtures]


def refresh(base, previous, tasks, files, manifest):
    """A failed attempt can resume without replacing an earlier draft or recording."""
    now, regressions = _prior(base, previous, tasks, files, manifest)
    old = base.work / "draft"
    report = load(old / "translation.json")
    source = (old / report["source_root"]).resolve()
    require(source.is_relative_to(base.root) and not source.is_relative_to(base.root / STATE),
            "the prior source must be in the project")
    intent = key([key(previous), now, report, blood_sources(old / "port")])
    scope = "refresh-" + intent[:16]
    folder = trial_folder(base.root, scope)
    draft = folder / "draft"
    if folder.exists():
        origin = _read(folder, "origin.json")
        require(origin["intent"] == intent and not draft.is_symlink(), "incomplete or conflicting refresh")
    else:
        # The staging directory is a sibling so all relative source and
        # case paths remain valid after publication. No partial scope escapes.
        with TemporaryDirectory(prefix=".prepare-", dir=base.root / STATE) as tmp:
            stage = Path(tmp).resolve()
            result = sync(old, destination=stage / "draft")
            if result["status"] != "written" or result["warnings"] or not result["verify"]:
                why = result["conflicts"] or result["blockers"] or result["warnings"] or ["no callable translation"]
                raise Problem("cannot refresh this draft: " + ", ".join(why[:3]))
            require(base.inputs() == now, "source changed during refresh")
            origin = dict(intent=intent, previous=previous["evidence"], sources=blood_sources(stage / "draft/port"),
                          preserved=len(result["preserved"]), replay_inputs=result["replay_inputs"])
            seal(stage / "origin.json", origin, new=True)
            # Stage is already private. Reserving an empty folder first would
            # strand it on interruption and prevent a retry of this intent.
            require(not os.path.lexists(folder), "another refresh started. Review it before retrying.")
            stage.rename(folder)
    require(not any((folder / p).is_symlink() for p in
                    ("draft/port", "regressions", "plan.json", "first.json", "recording.json")),
            "linked path in refreshed trial")
    return scope, origin["sources"] == blood_sources(draft / "port"), regressions
