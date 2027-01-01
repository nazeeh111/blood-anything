"""Small, stable handoffs for coding agents. Never attach a recorded workload."""
from __future__ import annotations

from collections import Counter
from itertools import islice
import os
from pathlib import Path

from .core import STATE, path_argument


def _short(value, limit=240):
    return str(value)[:limit]


def _command(*parts, runs=False):
    # Present data, not a shell command. Never include arbitrary workload argv.
    action, *tail = parts
    if not tail:
        return {"argv": ["blood-anything", action, "--agent"], "runs_code": runs}
    # The final token is always the output directory or a plan path. Path("./--agent")
    # normalizes away the dot and could otherwise dispatch against a default plan.
    return {"argv": ["blood-anything", action, *tail[:-1], path_argument(tail[-1]), "--agent"],
            "runs_code": runs}


def verification_options(out, pending):
    """Render only draft check options. Saved case paths are relative to the draft."""
    if not pending:
        return []
    target = pending.get("target")
    options = ["--target", target] if target in ("wasm", "both") else []
    if "cases" in pending:
        cases = Path(out).resolve() / pending["cases"]
        cases = os.path.normpath(cases) if Path(out).is_absolute() else os.path.relpath(cases)
        options += ["--cases", path_argument(cases)]
    else:
        for key in ("count", "min", "max", "seed"):
            if key in pending:
                options += ["--" + key, str(pending[key])]
    return options


def verification_command(out, pending):
    from shlex import join
    return join(["blood-anything", "verify", *verification_options(out, pending), path_argument(out)])


def selection_hint(data):
    """Explain what a name selects without choosing a file on the caller's behalf."""
    if data.get("missing"):
        return dict(hint="Retry with exact names using -f NAME. Translate files into a fresh directory.")
    if data.get("kind", "library") != "library" or not data["emitted"]:
        return {}
    if data["exports"] and (not data.get("selected") or data["exports"] == 1 or len(data["files"]) == 1):
        return {}

    def locations():
        for record in data["files"]:
            for fn in record["functions"]:
                if fn["status"] == "emitted" and (not data["exports"] or fn.get("exported")):
                    yield dict(function=fn["name"], file=record["path"], line=fn["line"])

    # A file cannot emit the same function twice. Count beyond the preview's five entries.
    counts = Counter(row["function"] for row in locations()) if len(data["files"]) > 1 else {}
    repeated = sum(n for n in counts.values() if n > 1)
    scope = "In a directory, -f NAME selects every match. For one self-contained function, pass its source file."
    if not data["exports"]:
        return dict(selectable=list(islice(locations(), 5)), more_selectable=max(0, data["emitted"] - 5),
                    hint="No callable exports. " + (scope if repeated else
                          "Translate with -f NAME into a new directory to select a function."))
    if not repeated:
        return {}
    matches = (row for row in locations() if counts[row["function"]] > 1)
    return dict(matches=list(islice(matches, 5)), more_matches=max(0, repeated - 5),
                hint="The same name was selected in multiple files. " + scope)


def _translation(data, out):
    view = {k: data[k] for k in ("status", "kind", "partial", "emitted", "exports", "blocked",
                                 "unreadable", "verified_samples", "generated_samples", "targets", "compilers", "available")
            if k in data}
    view.setdefault("kind", "library")
    failures = [dict(function=_short(name), reason="requested function not found")
                for name in data.get("missing", [])]
    outputs, plans = [], []
    for record in data["files"]:
        src = record["path"]
        if "error" in record:
            failures.append({"file": src, "reason": _short(record["error"])})
        if out and record.get("plan"):
            plans.append(str(out / record["plan"]))
        if out and record.get("output"):
            outputs.append(str(out / "port" / record["output"]))
        for fn in record["functions"]:
            if "reason" in fn:
                failures.append(dict(file=src, line=fn["line"], function=_short(fn["name"]),
                                     reason=_short(fn["reason"])))
    if data["status"] == "sampled" and len(data["files"]) == 1:
        replay = data["files"][0].get("replay", {})
        if tests := replay.get("rust_tests"):
            view["rust_tests"] = dict(passed=tests["passed"], ignored=tests["ignored"],
                                      calls=tests["calls"], distinct=replay["count"])
    view["issues"] = failures[:5]
    view["more_issues"] = max(0, len(failures) - 5)
    view["file_count"] = len(data["files"])
    view.update(selection_hint(data))
    if view["kind"] == "app":
        view["protocol"] = "argv" if "python_args" in data or "node_args" in data else "stdio"
    if out:
        view["report"] = str(out / "translation.json")
        if outputs:
            view["edit"] = outputs[:5]
        if plans:
            view.update(plans=plans[:5], plan_count=len(plans))
        if data["status"] == "sampled":
            view["next"] = _command("status", out)
        elif not view.get("hint") and (data["exports"] or data.get("kind") == "app"):
            options = verification_options(out, data.get("pending")) if not plans else []
            view["next"] = _command("verify", *options, out, runs=True)
    elif not data.get("preview"):
        view["code"] = data["code"]
    return view


def preview(args, data, out):
    """Show a few real signatures and offer a static next step."""
    report = _translation(data, None)
    entries = (dict(file=rec["path"], line=fn["line"], function=fn["name"],
                    params=fn["params"], result=fn["result"])
               for rec in data["files"] for fn in rec["functions"] if fn.get("exported") or fn.get("entry"))
    choices = list(islice(entries, 5))
    count = data["exports"] + int(data.get("kind") == "app")
    report.update(preview=True, entries=choices, more_entries=max(0, count - len(choices)))
    if not data["emitted"] or data["missing"] or (args.strict and data["partial"]):
        return report
    if os.path.lexists(out):
        report["hint"] = (report.get("hint", "") + f" {out} already exists. Choose a fresh destination.").strip()
        return report
    options = verification_options(out, data.get("pending"))
    if args.app:
        options.append("--app")
    if args.strict:
        options.append("--strict")
    for language in args.language or []:
        options.extend(["--language", language])
    for name in args.function:
        options.extend(["-f", name])
    if report.get("selectable"):
        if report["partial"] or report["emitted"] != 1:
            return report
        # Let the caller inspect the new public interface before writing it.
        options.extend(["--preview", "-f", report["selectable"][0]["function"]])
    report["next"] = _command("translate", *options, path_argument(args.source), out)
    return report


def _evidence(data):
    rows = data["observations"]
    count = data.get("rust_calls", len(rows))
    if data.get("batch_key") == "inputs":
        count = sum(len(row["input"]["inputs"]) for row in rows)
    view = dict(status=data["status"], targets=data["targets"], verified_samples=count)
    if data.get("directory"):
        view["build"] = data["directory"]
    if "benchmark" in data:
        buckets = [dict(target=name, label=_short(row["label"], 80), speedup=row["speedup"],
                        interval=row["interval"], decision=row["decision"])
                   for name, series in data["benchmark"]["results"].items() for row in series["buckets"]]
        view["measurements"] = buckets[:8]
        view["more_measurements"] = max(0, len(buckets) - 8)
    return view


def acceleration_summary(data):
    report = {}
    # Keep application arguments, stdin and raw per-run observations local.
    if data.get("missing"):
        report["missing_count"] = len(data["missing"])
    for field in ("status", "plan", "draft", "kind", "partial", "samples", "calls", "pairs", "speedup",
                  "interval", "threshold", "launcher", "benchmark", "refresh"):
        if field in data:
            report[field] = data[field]
    if data.get("reason"):
        report["reason"] = _short(data["reason"].splitlines()[0])
    if live := data.get("boundary"):
        report["boundary"] = {k: live[k] for k in ("function", "samples", "truncated", "plan")}
        report["boundary"]["calls"] = sum(live["calls"])
    if "workloads" in data:
        report["workloads"] = [{k: row[k] for k in ("label", "status", "speedup", "interval", "launcher")}
                               for row in data["workloads"][:8]]
        report["prepared"] = data["prepared"]
        report["more_workloads"] = max(0, len(data["workloads"]) - 8)
    return report


def _retry(args, directory):
    """Retain the compiler, comparison, fresh inputs and benchmark sizes on repair."""
    argv = ["blood-anything", "bench" if args.action == "bench" else "verify"]
    if getattr(args, "against", None):
        argv.extend(["--against", args.against])
    if args.compiler != "blood":
        argv.extend(["--compiler", args.compiler])
    if args.action in ("verify", "bench"):
        if args.seed is not None and (not directory or args.fresh):
            argv.extend(["--seed", str(args.seed)])
        if args.fresh is not None:
            argv.extend(["--fresh", str(args.fresh)])
        if args.budget != 40:
            argv.extend(["--budget", str(args.budget)])
        if args.action == "bench":
            argv.extend(["--pairs", str(args.pairs)])
        if args.plan:
            argv.extend(["--plan", path_argument(args.plan)])
    if directory:
        argv.append(path_argument(directory))
    return dict(argv=[*argv, "--agent"], runs_code=True)


def response(args, data, code):
    """Bound lists, preserve outcome paths and distinguish running trusted code from inspection."""
    name = args.action
    report = {"version": 1, "command": name, "exit": code}
    if "toolchain_update" in data:
        report["toolchain_update"] = data["toolchain_update"]
    if code == 130:
        return {**report, **data}
    if data.get("status") == "mismatch" and "reduced" in data:
        result = data["reduced"]
        report.update(status="mismatch", target=data["target"], path=result["difference"]["path"],
                      before_bytes=result["before_bytes"], after_bytes=result["after_bytes"],
                      regression=data["regression"])
        if comparison := data.get("compiler_comparison"):
            report["stage"] = comparison["status"]
            report["compiler"] = _short(comparison["runs"][-1]["compiler"]["version"])
        if name in {"verify", "bench", "translate", "sync"}:
            directory = getattr(args, "draft", None)
            if name == "translate":
                directory = args.out or args.destination or Path("blood-port")
            if name == "sync":
                directory = args.out  # The diagnostic already includes the new directory.
            elif directory:
                report["regression"] = str(directory / data["regression"])
            elif args.plan:
                from .session import session_root
                report["regression"] = os.path.relpath(session_root(args.plan.resolve()) / data["regression"])
            report["next"] = _retry(args, directory)
        if data.get("port", {}).get("blood"):
            report["review"] = "Inspect the failing fixture locally. Fix the port and rerun verification."
    elif data.get("status") == "blocked" and "reason" in data and "scope" not in data:
        # Subprocess diagnostics can contain the user's raw inputs and stderr.
        report.update(status="blocked", reason=_short(data["reason"].splitlines()[0] if data["reason"] else "Blocked"))
        if "\n" in data["reason"]:
            report["review"] = "Open the full diagnostic locally without --agent before retrying."
        if name == "translate" and str(args.source) != "-" and not args.preview:
            out = args.out or args.destination or Path("blood-port")
            if (out / "translation.json").is_file():
                report["next"] = _command("status", out)
        if name == "verify" and args.draft:
            report["next"] = _command("status", args.draft)
        if name == "go" and getattr(args, "accelerate", False):
            report["next"] = _command("status")
    elif name == "toolchain":
        report.update({k: v for k, v in data.items() if k not in {"version", "test"}})
        report["active_version"] = data["version"]
        if "test" in data:
            report.update({k: data["test"][k] for k in ("targets", "checks", "sha256")})
    elif name == "export" or name == "audit" and getattr(args, "export", None):
        for field in ("status", "directory", "kind", "target", "platform", "manifest_sha256", "verified_samples"):
            report[field] = data[field]
        if name == "export":
            report["next"] = _command("audit", "--sha256", data["manifest_sha256"], "--export", data["directory"])
        report["scope_note"] = "Artifact integrity only. The saved verification was sampled."
    elif name == "sync":
        for field, value in data.items():
            if field == "verify":
                if value:
                    report["next"] = {"argv": value if "--agent" in value else [*value, "--agent"],
                                      "runs_code": True}
            elif isinstance(value, list):
                report[field] = [_short(item) for item in value[:5]]
                if len(value) > 5:
                    report["more_" + field] = len(value) - 5
            elif field not in report:
                report[field] = value
        if data["status"] == "sampled":
            report["next"] = _command("status", data["destination"])
    elif name == "mutate":
        for field in ("status", "targets", "verified_samples", "control", "available", "tested",
                      "detected", "survived", "inconclusive"):
            report[field] = data[field]
        failed = [row for row in data["mutants"] if row["status"] != "detected"]
        report["issues"] = [{k: v for k, v in row.items() if k not in ("issues", "witnesses")}
                            | {"causes": row["issues"][:1]} for row in failed[:5]]
        report["more_issues"] = max(0, len(failed) - 5)
    elif name == "prove":
        report.update(status=data["status"], scope=data["scope"], domain=data["domain"])
        functions = sorted(data.get("functions", []), key=lambda row: row["status"] != data["status"])
        fields = ("name", "status", "reason", "counterexample", "region_count")
        report["functions"] = [{k: r[k] for k in fields if k in r} for r in functions[:5]]
        report["more_functions"] = max(0, len(functions) - 5)
        if "case" in data:
            report["case"] = data["case"]
        if "case_error" in data:
            report["case_error"] = _short(data["case_error"])
        if "case_path" in data:
            report["case_path"] = data["case_path"]
            if target := data.get("replay_target"):
                report["next"] = _command("verify", "--target", target, "--cases",
                                          path_argument(args.case_out), args.draft, runs=True)
        if data.get("reason"):
            report["reason"] = _short(data["reason"])
    elif name == "status":
        report.update({k: v for k, v in data.items() if k not in report})
        for field in ("plans", "evidence"):
            if isinstance(report.get(field), list) and len(report[field]) > 5:
                report["more_" + field] = len(report[field]) - 5
                report[field] = report[field][:5]
        if data.get("scope") == "acceleration" and data["status"] in {"prepared", "kept"}:
            report["next"] = _command("audit", "--acceleration", data["benchmark"])
        elif data["status"] == "empty":
            report["start"] = ["translate PATH --agent", "go --agent -- COMMAND"]
        elif data.get("workload_draft") and data["status"] in {"profiled", "recorded"}:
            report["next"] = _command("verify", "--plan", data["plan"], runs=True)
        elif "draft" in data and data["status"] == "profiled":
            report["next"] = _command("status", data["draft"])
        elif data["status"] in {"emitted", "edited", "checked", "mismatch", "incomplete"}:
            if (data.get("translation") and not data.get("hint")
                    and (data.get("exports") or data.get("kind") == "app")):
                out = data["translation"]
                options = verification_options(out, data.get("pending"))
                report["next"] = _command("verify", *options, out, runs=True)
            elif data.get("plan") and not data.get("translation"):
                report["next"] = _command("verify", "--plan", data["plan"], runs=True)
        elif data["status"] == "stale":
            if data.get("scope") == "acceleration" and data.get("draft"):
                report["next"] = _command("sync", data["draft"])
            report["review"] = "Review changed sources and saved evidence before rechecking. Keep the original active."
    elif name == "translate" and data.get("preview"):
        report.update(preview(args, data, args.out or args.destination or Path("blood-port")))
    elif name == "translate" or name == "verify" and args.draft:
        out = args.draft if name == "verify" else args.out or args.destination or Path("blood-port")
        report.update(_translation(data, None if "code" in data else out))
        # Only a fresh file translation supplies trusted source and destination arguments.
        if (name == "translate" and "selectable" in report and "code" not in data
                and not args.function and not report["partial"] and report["emitted"] == 1
                and report["file_count"] == 1 and args.source.name == report["selectable"][0]["file"]
                and args.source.is_file() and not args.source.is_symlink()):
            sibling = out.with_name(out.name + "-selected")
            if not os.path.lexists(sibling):
                options = verification_options(out, data.get("pending"))
                if args.strict:
                    options.append("--strict")
                report["next"] = _command("translate", "-f", report["selectable"][0]["function"],
                                          *options, path_argument(args.source), sibling)
    elif (name == "go" and getattr(args, "accelerate", False)
          or name == "audit" and getattr(args, "acceleration", None)):
        report.update(acceleration_summary(data))
        if name == "go" and data.get("benchmark"):
            report["next"] = _command("audit", "--acceleration", data["benchmark"])
    elif name in {"go", "profile"}:
        report["status"] = "profiled"
        report["method"] = data["method"]
        report["candidates"] = [
            dict(members=row["members"][:6], crossings=row["crossings"],
                 modeled_speedup=row["modeled_speedup"], clears_target=row["clears_target"],
                 risks=row["risks"][:5]) for row in data["candidates"][:3]]
        if name == "go":
            report.update(plan=data["plan"], task=f"{STATE}/TASK.md", profile=f"{STATE}/profile.json")
            report["next"] = _command("status", "--plan", data["plan"])
            if draft := data.get("draft"):
                report["draft"] = draft
                if not draft.get("workload"):
                    report["next"] = _command("status", draft["directory"])
            if data.get("evidence"):
                report.update(_evidence(data["evidence"]))
                report["next"] = _command("status", "--plan", data["plan"])
    elif "observations" in data:
        report.update(_evidence(data))
        if getattr(args, "plan", None):
            report["plan"] = str(args.plan)
            if name != "audit":
                report["next"] = _command("audit", "--plan", args.plan)
    elif name == "record":
        report.update(status="recorded", count=len(data["cases"]))
    elif name == "build":
        report.update(status="built", directory=str(args.out), files=list(data["artifacts"])[:10])
    elif name == "verify" and args.against:
        old, new = data["runs"]
        report.update(status="sampled", compilers=[r["compiler"]["version"] for r in (old, new)],
                      targets=new["targets"], cases=new["cases"])
    else:
        report.update(status="ok" if code == 0 else "blocked")
        report.update({k: v for k, v in data.items() if k not in report})
    if code and name == "go" and getattr(args, "accelerate", False) and data.get("draft"):
        report["draft"] = data["draft"]
        report["next"] = _command("status", data["draft"])
    if report["status"] == "sampled":
        report["scope_note"] = "Only the recorded inputs, targets and observed effects were checked."
    return report
