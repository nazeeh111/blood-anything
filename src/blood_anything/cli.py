"""Human and machine interfaces to the same experiment."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys

from . import __version__
from .core import (LIMIT, STATE, Failure, Problem, b64, require, un64, wire)


def compiler_path(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a nonempty compiler path")
    return str(Path(value).absolute()) if "/" in value else value


class _Parser(argparse.ArgumentParser):
    """Use structured diagnostics even when argument parsing cannot finish."""

    def error(self, message):
        if getattr(self, "machine", None):
            command = self.prog.split()[1:]
            response = dict(status="blocked", reason=message, usage=self.format_usage().strip())
            if self.machine == "--agent":
                response.update(version=1, command=command[-1] if command else None, exit=2)
            print(wire(response).decode())
            raise SystemExit(2)
        super().error(message)


def parser(machine=None):
    p = _Parser(prog="blood-anything", allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Translate code to Blood. Check it against the original. Measure the result.",
        epilog="Preview a project    blood-anything translate . --preview\n"
               "Start with source    blood-anything translate src draft --agent\n"
               "Start with a run     blood-anything go -- python3 workload.py\n"
               "Resume safely        blood-anything status --agent\n"
               "Set up agents        blood-anything skill all\n"
               "Inspect --help on a command for its inputs and outputs.")
    p.machine = machine
    p.add_argument("-V", "--version", action="version", version=f"blood-anything {__version__}")
    sub = p.add_subparsers(dest="action", required=True, metavar="COMMAND")

    def command(name, help):
        cmd = sub.add_parser(name, description=help, help=help, allow_abbrev=False)
        cmd.machine = machine
        output = cmd.add_mutually_exclusive_group()
        output.add_argument("--json", action="store_true", help="return full JSON evidence")
        if name != "run":
            output.add_argument("--agent", action="store_true", help="return a compact result and next action as JSON")
        return cmd

    sub.add_parser("serve", help="translate a stream of JSON Lines requests without restarting",
                   description="One inline source request per line. Read docs/agents.md for the protocol.")
    a = command("toolchain", "check, install, follow or roll back official Blood releases")
    a.add_argument("operation", choices=["status", "check", "sync", "watch", "pin", "rollback"], nargs="?", default="status")
    a.add_argument("--interval", type=int, metavar="SECONDS", help="watch interval, 300..86400 (default 900)")
    a.add_argument("--follow", action="store_true", help="check for upgrades on compiler use after an hour")
    a.add_argument("--wasm", action="store_true", help="also require WebAssembly compatibility before switching")
    a = command("export", "copy an audited binary or library into a new portable bundle")
    a.add_argument("draft", type=Path, help="complete, verified translation")
    a.add_argument("out", type=Path, help="new destination outside the draft")
    a.add_argument("--target", choices=["native", "wasm"], default="native")
    a = command("sync", "inspect changed sources and optionally regenerate an editable sibling draft")
    a.add_argument("draft", type=Path)
    a.add_argument("--out", type=Path, help="write a new draft here, keeping the previous one intact")
    a.add_argument("--verify", action="store_true", help="check the new draft using the saved sampling options")
    a.add_argument("--compiler", type=compiler_path, default="blood")
    a = command("prove", "check integer expression equivalence for Python and Blood without running code")
    a.add_argument("draft", type=Path)
    a.add_argument("-f", "--function")
    a.add_argument("--min", type=int, default=-16)
    a.add_argument("--max", type=int, default=16)
    a.add_argument("--case-out", type=Path, metavar="FILE",
                   help="write a counterexample as a new JSONL verification case for a single-export draft")
    a = command("mutate", "challenge a verified translation with small changes on its recorded targets")
    a.add_argument("draft", type=Path)
    a.add_argument("--limit", type=int, default=8, help="number of changes to try, 1 to 100")
    a.add_argument("--compiler", type=compiler_path, default="blood")
    a = command("status", "inspect a project or translation without executing it")
    a.add_argument("path", nargs="?", type=Path, help="existing translation directory")
    a.add_argument("--plan", type=Path, help="inspect this plan instead of auto-discovery")
    for name, desc in [("go","profile a workload and draft Blood. Re-run to test a configured port"),
                       ("profile","measure a workload without creating a migration"),
                       ("compare","compare two commands separated by ::: without a compiler")]:
        a = command(name, desc)
        a.add_argument("--timeout", type=float, help="seconds per invocation")
        group = a.add_mutually_exclusive_group()
        group.add_argument("--cases", help="JSONL, one JSON input per process")
        group.add_argument("--stdin", help="file containing exact input bytes")
        if name != "compare":
            a.add_argument("--kernel", default=4.0, type=float, help="modeled kernel speedup (4)")
            a.add_argument("--boundary-us", default=1.0, type=float, help="modeled time per crossing (1 µs)")
            a.add_argument("--plain", action="store_true", help="disable runtime profiler")
        if name == "go":
            mode = a.add_mutually_exclusive_group()
            mode.add_argument("--profile-only", action="store_true", help="skip source translation and configured ports")
            mode.add_argument("--accelerate", action="store_true",
                              help="verify and time a trusted workload. Prepare an opt-in launcher if faster")
            a.add_argument("--refresh", action="store_true",
                           help="regenerate and retime the last acceleration after source changes")
            a.add_argument("--threshold", type=float, help="minimum speedup for --accelerate (1.10)")
            a.add_argument("--workloads", type=Path, help="additional labelled arguments or stdin files for --accelerate")
        if name == "compare":
            a.add_argument("--allow", action="append", type=int, help="allowed application exit, repeatable")
            a.add_argument("--budget", type=int, default=40, help="maximum shrink probes")
        if name != "profile":
            a.add_argument("--pairs", default=None if name == "go" else 0, type=int,
                           help="also benchmark N pairs once the port passes (11 for --accelerate)")
        a.add_argument("workload", nargs=argparse.REMAINDER, metavar="-- WORKLOAD")

    for name, desc in [("record","freeze stable original observations"),
                       ("verify","build and test recordings, regressions and fresh inputs"),
                       ("bench","verify, then time whole processes in alternating order"),
                       ("audit","check the last local evidence against sources and artifacts"),
                       ("run","run one stdin request through original, shadow or port")]:
        a = command(name, desc)
        a.add_argument("--plan", type=Path, help="use this exact manifest (required when both default plans exist)")
        if name == "record":
            a.add_argument("--refresh", action="store_true", help="archive and replace the previous baseline")
        if name == "audit":
            group = a.add_mutually_exclusive_group()
            group.add_argument("--acceleration", type=Path, help="check an acceleration report and launcher offline")
            group.add_argument("--export", type=Path, help="inspect a detached bundle instead of a plan")
            a.add_argument("--sha256", help="expected manifest digest for --export")
        if name in ("verify", "bench"):
            a.add_argument("--seed", type=int)
            a.add_argument("--fresh", type=int, help="distinct generated cases, using the plan domain")
            a.add_argument("--budget", type=int, default=40, help="maximum shrink probes")
            a.add_argument("--compiler", type=compiler_path, default="blood", help="explicit compiler executable")
        if name == "verify":
            a.add_argument("draft", nargs="?", type=Path, help="check a trusted translation directory, keeping your edits")
            a.add_argument("--target", choices=["native", "wasm", "both"], help="targets for a new draft")
            a.add_argument("--count", type=int, help="samples per export in a new draft")
            a.add_argument("--min", type=int, help="lower sampling bound for a new draft")
            a.add_argument("--max", type=int, help="upper sampling bound for a new draft")
            a.add_argument("--cases", type=Path, help="JSONL batches or application inputs for a new draft")
            a.add_argument("--against", type=compiler_path, metavar="PATH|previous",
                           help="replay with another executable or the previous managed compiler")
        if name == "bench":
            a.add_argument("--pairs", type=int, default=11, help="pairs per size (11)")
        if name == "run":
            a.add_argument("--mode", choices=["original", "shadow", "blood"], default="original")
            a.add_argument("--target", help="verified target, defaults to native when available")
    a = command("translate", "translate a file, directory or Cargo workspace into editable Blood")
    a.add_argument("source", type=Path, help="file, folder, Cargo.toml, or - with --language to read stdin")
    a.add_argument("destination", type=Path, nargs="?", help="fresh output directory (default blood-port)")
    a.add_argument("--out", type=Path, help="output directory instead of a positional destination")
    a.add_argument("--function", "-f", action="append", default=[], help="select a function with its helpers, repeatable")
    a.add_argument("--language", action="append", choices=["python","javascript","typescript","go","rust","c","cpp","ruby","bash"])
    a.add_argument("--preview", action="store_true", help="show translatable entries and skips without writing a draft")
    a.add_argument("--check", action="store_true", help="typecheck generated Blood")
    a.add_argument("--verify", action="store_true", help="compile and run trusted originals and their Blood ports")
    a.add_argument("--rust-tests", action="store_true",
                   help="with --verify, replay trusted Rust tests and check eligible native bindings in the suite")
    a.add_argument("--strict", action="store_true", help="fail if any selected body is missing")
    a.add_argument("--app", action="store_true", help="translate a Python stdin command or a Python/JS/TS command with positional arguments")
    a.add_argument("--target", choices=["native","wasm","both"], default="native")
    a.add_argument("--cases", type=Path, help="validate JSONL cases or infer library signatures. For --app use stdin strings or argument arrays. Add --verify to replay")
    a.add_argument("--count", type=int, default=32, help="up to this many inputs per function")
    a.add_argument("--seed", type=int, default=42)
    a.add_argument("--min", type=int, default=-16, help="inclusive sampling bound")
    a.add_argument("--max", type=int, default=16, help="inclusive sampling bound")
    a.add_argument("--compiler", type=compiler_path, default="blood")
    a = command("lift", "port one bounded integer expression and verify it with the real compiler")
    a.add_argument("source", help="Python or a single-function JS, TS, C, C++, Go or Rust source")
    a.add_argument("function", help="function name")
    a.add_argument("--target", choices=["native", "wasm", "both"],
                   help="default wasm for JS/TS and native for other sources")
    a.add_argument("--min", type=int, default=-16, help="inclusive lower input bound")
    a.add_argument("--max", type=int, default=16, help="inclusive upper input bound")
    a.add_argument("--out", default="lifted", help="new directory name and manifest stem")
    a = command("build", "build a standalone program or reusable bindings into a new directory")
    a.add_argument("directory")
    a.add_argument("--entry", required=True, help="package for a library, main for an unnamespaced app")
    a.add_argument("--out", required=True, type=Path)
    a.add_argument("--target", choices=["app", "app-both", "native", "both"], default="native")
    a.add_argument("--node", action="store_true", help="also compile a native Node-API binding")
    a.add_argument("--compiler", type=compiler_path, default="blood")
    a = command("skill", "install a project-local coding agent skill without editing agent configuration")
    a.add_argument("client", choices=["all", "codex", "claude", "opencode"])
    a.add_argument("--check", action="store_true", help="inspect project skills without installing or updating them")
    sub.add_parser("mcp", help="serve static source translation over MCP stdio", allow_abbrev=False,
                   description="Serve translate_source over stdio. No source execution, network or project edits.")
    a = command("demo", "save the self-contained Pixelmatch replay for a browser")
    a.add_argument("--out", type=Path, default=Path("blood-anything-demo.html"))
    command("doctor", "check runtime and compiler availability")
    return p


def _profile_text(report):
    from .command import recommendations

    assumptions = report["assumptions"]
    intro = f"{report['method']} · {report['profile_ms']:.1f} ms · {len(report['inventory']['files'])} source files"
    lines = [intro, f"Assuming {assumptions['kernel_speedup']:g}× kernel and {assumptions['boundary_us']:g} µs per crossing",
             "", recommendations(report), "", *report["notes"]]
    if report.get("plan") and not report.get("evidence"):
        lines.append(f"\nPlan  {report['plan']}   ·   Agent task  {STATE}/TASK.md")
        if report.get("draft", {}).get("emitted"):
            if report["draft"].get("workload"):
                lines.append(f"Replay this workload  blood-anything verify --plan {report['plan']}")
                lines.append(f"Try additional inputs  blood-anything verify {STATE}/draft")
            elif report["draft"]["kind"] == "app":
                lines.append(f"Verify the command  blood-anything verify {STATE}/draft")
            elif report["draft"]["exports"]:
                lines.append(f"Check trusted code  blood-anything verify {STATE}/draft")
            else:
                lines.append("No exported function. Select a callable entry with translate --function NAME.")
        else:
            lines.append("Review the plan. Add a Blood port, then rerun this command or use blood-anything verify.")
    if report.get("evidence"):
        lines.append(_verdict(report["evidence"]))
    return "\n".join(lines)


def _verdict(data):
    rows = data["observations"]
    n, fresh = data.get("rust_calls", len(rows)), data["fresh"]
    if data.get("batch_key") == "inputs":
        n = sum(len(r["input"]["inputs"]) for r in rows)
        fresh = sum(len(r["input"]["inputs"]) for r in rows if r["source"] == "generated")
    lines = [f"Matched {n} inputs ({fresh} generated) · {', '.join(data['targets'])}",
             "Sampled agreement only. No claim for untested inputs or unobserved effects."]
    if abi := data.get("build"):
        lines += [f"{abi['compiler']['version']}   {data['directory']}"]
    if bench := data.get("benchmark"):
        if data.get("logical_cpus") and data.get("load_average", [0])[0] > data["logical_cpus"]:
            lines.append("High host load at start. Repeat on a quiet host before switching.")
        lines += ["", "Target    Input               Original      Port    Speedup   Median interval     Decision"]
        for target, result in bench["results"].items():
            for row in result["buckets"]:
                bounds = row["interval"]
                ci = f"[{bounds[0]:.2f}, {bounds[1]:.2f}]" if bounds else "too few pairs"
                lines.append(f"{target:<9} {row['label'][:17]:<17} {row['original']['wall_ns']/1e6:8.2f} ms "
                             f"{row['candidate']['wall_ns']/1e6:7.2f} ms {row['speedup']:6.2f}×   {ci:<18} {row['decision']}")
            for low, high in result["first_winning_intervals"]:
                lines.append(f"  {target} · first qualifying bucket after {low} was {high}")
        lines.append(f"Fresh processes · lower bound must exceed {bench['min_speedup']:g}×. See --json for raw pairs and RSS.")
    return "\n".join(lines)


def _preview_text(data):
    from shlex import join
    counts = f"{data['emitted']} translated · {data['blocked']} blocked · {data['unreadable']} unreadable"
    lines = [f"Preview · {counts}"]
    for row in data["entries"] or data.get("selectable", []):
        name = "main" if data["kind"] == "app" else row["function"]
        signature = f"({', '.join(row['params'])}) → {row['result']}" if "params" in row else ""
        lines.append(f"  {row['file']}:{row['line']}  {name}{signature}")
    for issue in data["issues"]:
        where = f"{issue['file']}:{issue.get('line', 1)} " if issue.get("file") else ""
        lines.append(f"  {where}{issue.get('function', '')} · {issue['reason']}")
    if data.get("available"):
        lines.append("Available  " + ", ".join(row["name"] for row in data["available"]))
    if data.get("hint"):
        lines.append(data["hint"])
    if data["more_entries"] or data["more_issues"]:
        lines.append("Use --json for all entries, skipped bodies and generated code.")
    if data.get("next"):
        label = "Preview selection" if data.get("selectable") else "Write a draft"
        lines.append(f"{label}   " + join(data["next"]["argv"][:-1]))
    return "\n".join(lines)


def _translate(a):
    from .agent import preview, selection_hint
    from .translate import _batches, describe, translate
    if a.source == Path("-"):
        require(not a.rust_tests, "--rust-tests requires a trusted Rust file")
        require(not a.preview, "stdin is already a static preview. Omit --preview.")
        from .snippet import MAX_SOURCE_BYTES, snippet
        require(a.language and len(a.language) == 1, "use exactly one --language with stdin")
        require(not (a.out or a.destination or a.check or a.verify),
                "stdin is a static preview. To verify trusted code, translate a file or directory.")
        source = sys.stdin.buffer.read(MAX_SOURCE_BYTES + 1)
        require(len(source) <= MAX_SOURCE_BYTES, "source exceeds 64 KiB, translate a file")
        data = snippet(source.decode("utf-8"), a.language[0], functions=a.function,
                       app=a.app, examples=_batches(a.cases))
        message = data["code"].get("port.blood", "").rstrip()
        if data.get("missing"):
            data.update(selection_hint(data))
            message = "Missing function " + ", ".join(data["missing"][:5]) + "\n" + data["hint"]
            if data.get("available"):
                message += "\nTry -f with a source name  " + ", ".join(row["name"] for row in data["available"])
        elif not message:
            issues = [f.get("reason") for r in data["files"] for f in r["functions"] if f.get("reason")]
            message = "Blocked · " + (issues or [data["files"][0].get("error", "no matching function")])[0]
        elif data.get("partial") and not (a.agent or a.json):
            print("Partial translation. Use --agent to inspect skipped bodies.", file=sys.stderr)
        return data, message
    require(not (a.out and a.destination), "provide only one destination")
    out = a.out or a.destination or Path("blood-port")
    data = translate(a.source, out, functions=a.function, languages=set(a.language or []) or None,
                     check=a.check, verify=a.verify, app=a.app, target=a.target, inputs=a.cases, count=a.count,
                     seed=a.seed, low=a.min, high=a.max, compiler=a.compiler, preview=a.preview, rust_tests=a.rust_tests)
    if a.preview:
        return data, "" if a.agent or a.json else _preview_text(preview(a, data, out))
    message = describe(data, out)
    if data.get("missing") or not (a.json or a.agent):
        if selection := selection_hint(data):
            data["hint"] = selection["hint"]
            message += "\n" + selection["hint"]
    if a.cases and data["emitted"] and not a.verify and not data.get("missing"):
        message += ("\nValidated the input format. Pass --cases to verify to run these commands." if a.app else
                    "\nInferred argument types only. Use --cases again to replay these calls.")
    return data, message


def dispatch(a):
    if a.action == "toolchain":
        from .toolchains import describe, toolchain
        require(a.interval is None, "--interval is only for toolchain watch")
        require(a.operation == "sync" or not (a.follow or a.wasm), "use --follow or --wasm with toolchain sync")
        info = toolchain(a.operation, follow=True if a.follow else None, wasm=True if a.wasm else None)
        return info, describe(info)
    if a.action == "sync":
        from .sync import describe_sync, sync
        require(not a.verify or a.out, "sync --verify requires --out NEW_DIRECTORY")
        require(a.verify or a.compiler == "blood", "--compiler requires sync --verify")
        result = sync(a.draft, destination=a.out)
        if not a.verify or result["status"] != "written":
            return result, describe_sync(result)
        from .sync import verify_synced
        from .translate import describe
        try:
            verified = verify_synced(a.out, compiler=a.compiler)
        except Failure as exc:
            raise Failure({**exc.report, "regression": str(a.out / exc.report["regression"])}) from exc
        except (Problem, OSError, ValueError) as exc:
            raise Problem(f"Kept the new draft at {a.out}. Verification stopped. {exc}") from exc
        result.update(status="sampled", verify=None, targets=verified["targets"],
                      partial=verified.get("partial", False), compiler=verified["compiler"],
                      verified_samples=verified["verified_samples"])
        return result, "Synced " + str(a.draft) + " → " + str(a.out) + "\n" + describe(verified, a.out)
    if a.action == "prove":
        from .proof import prove
        data = prove(a.draft, low=a.min, high=a.max, function=a.function)
        lines = [f"{data['status'].capitalize()} · integer arguments from {a.min} to {a.max} inclusive"]
        for row in data.get("functions", []):
            detail = row.get("counterexample") or row.get("reason") or ""
            if row["status"] == "proved" and "region_count" in row:
                count = row["region_count"]
                detail = f"across {count} input region" + ("" if count == 1 else "s")
            lines.append(f"  {row['name']}  {row['status']}  {detail}".rstrip())
        if "case" in data:
            lines.append("Replay case  " + wire(data["case"]).decode())
        if a.case_out and data["status"] == "counterexample":
            from .core import atomic
            try:
                require("case" in data, "replay needs a draft with one exported function")
                require(not a.case_out.resolve().is_relative_to(a.draft.resolve()),
                        "save the counterexample outside the draft")
                atomic(a.case_out, wire(data["case"]) + b"\n", new=True)
            except (Problem, OSError, RuntimeError) as exc:
                # The mathematical counterexample still stands if the file cannot be saved.
                data["case_error"] = str(exc)
                lines.append(f"Case not saved. {exc}")
            else:
                data["case_path"] = str(a.case_out)
                lines.append(f"Saved   {a.case_out}")
        if data.get("reason"):
            lines.append(data["reason"])
        lines.append(data["scope"])
        return data, "\n".join(lines)
    if a.action == "mutate":
        from .mutation import mutate
        data = mutate(a.draft, limit=a.limit, compiler=a.compiler)
        lines = [f"Control matched on {', '.join(data['targets'])}. "
                 f"Tested {data['tested']} of {data['available']} edits.",
                 f"{data['detected']} detected · {data['survived']} survived · "
                 f"{data['inconclusive']} inconclusive"]
        for row in data["mutants"]:
            details = row["issues"] or row["witnesses"]
            reason = details[0].get("reason") or details[0].get("path") if details else ""
            lines.append(f"{row['file']}:{row['line']}:{row['column']}  "
                         f"{row['before']} → {row['after']}  {row['status']}  {reason}".rstrip())
        if not data["tested"]:
            lines.append("No eligible edits. Test strength is unknown.")
        if data["survived"]:
            lines.append("Inspect the surviving edits for missing inputs or equivalent expressions.")
        return data, "\n".join(lines)
    if a.action == "translate":
        return _translate(a)

    from .build import build, compiler_info
    from .command import compare, go, install_skill, run
    from .profile import profile
    from .session import Session

    root = Path.cwd()
    if a.action == "status":
        from .status import inspect_status
        data = inspect_status(root, a.path, plan=a.plan)
        lines = [f"{data['scope'].capitalize()} · {data['status']}"]
        for key in ("reason", "translation", "draft", "plan", "port", "regression", "evidence"):
            if key in data:
                lines.append(f"{key.capitalize():12} {data[key]}")
        if data["scope"] == "acceleration" and data["status"] == "stale" and data.get("draft"):
            lines.append(f"Inspect changed sources   blood-anything sync {data['draft']}")
        if data["scope"] == "acceleration" and data.get("benchmark"):
            for row in data.get("workloads", [data]):
                lines.append(f"  {row.get('label', 'profile')}  {row['speedup']:.2f}×  {row['status']}")
            if data.get("more_workloads"):
                lines.append(f"  and {data['more_workloads']} more")
            lines.append(f"Recheck and show commands   blood-anything audit --acceleration {data['benchmark']}")
        if "verified_samples" in data:
            lines.append(f"Matched {data['verified_samples']} inputs · {', '.join(data.get('targets', []))}")
        if suite := data.get("rust_tests"):
            detail = (f"{suite['native_calls']} native calls per run" if suite["mode"] == "native"
                      else f"input replay only · {suite['reason']}")
            lines.append(f"Rust tests   {suite['passed']} passed · {suite['distinct']} distinct inputs · {detail}")
        if data.get("compilers"):
            lines.append("Compared  " + " → ".join(data["compilers"]))
        if data.get("partial"):
            lines.append("Partial translation. Review skipped functions in translation.json.")
        if data["status"] == "empty":
            lines.append("Translate a file with blood-anything translate PATH or profile a workload with go.")
        if data.get("hint"):
            lines.append(data["hint"])
            if data.get("available"):
                lines.append("Try -f with a source name  " + ", ".join(row["name"] for row in data["available"]))
        elif data.get("translation") and data["status"] in ("emitted", "checked", "edited"):
            from .agent import verification_command
            lines.append("Verify trusted code   " + verification_command(data["translation"], data.get("pending")))
        elif data.get("workload_draft") and data["status"] in ("profiled", "recorded"):
            from shlex import quote
            from .core import path_argument
            lines.append("Replay this workload   blood-anything verify --plan " + quote(path_argument(data["plan"])))
        return data, "\n".join(lines)
    if a.action in ("go", "profile", "compare"):
        cmd = a.workload[1:] if a.workload[:1] == ["--"] else a.workload
        require(cmd, f"usage: blood-anything {a.action} -- <workload>")
        if a.action == "go":
            if a.accelerate:
                from .accelerate import accelerate, describe_acceleration
                require(a.cases is None, "--accelerate accepts a workload with arguments or --stdin")
                report = accelerate(cmd, pairs=a.pairs, threshold=a.threshold,
                                    stdin=a.stdin, workloads=a.workloads, timeout=a.timeout, plain=a.plain, kernel=a.kernel,
                                    boundary_us=a.boundary_us, refresh=a.refresh)
                return report, describe_acceleration(report)
            require(not a.refresh, "--refresh needs --accelerate")
            require(a.threshold is None and a.workloads is None, "--threshold and --workloads need --accelerate")
            if a.pairs is None:
                a.pairs = 0
            report = go(a, cmd)
            return report, _profile_text(report)
        if a.action == "compare":
            report = compare(a, cmd)
            return report, _verdict(report)
        session = Session(root, dict(version=1, original=cmd, protocol="json" if a.cases else "stdio",
                                    cases=a.cases or [""]))
        first = {"base64": b64(Path(a.stdin).read_bytes())} if a.stdin else session.cases[0]
        report, _ = profile(cmd, root, first, session.protocol, plain=a.plain,
                            timeout=a.timeout or 60, kernel=a.kernel, boundary_us=a.boundary_us)
        return report, _profile_text(report)
    if a.action == "lift":
        from .lift import lift
        manifest = lift(root, a.source, a.function, a.out, a.min, a.max, a.target)
        data = Session.from_path(manifest).verify()
        return data, (f"Port  {a.out}/port/port.blood · Plan  {manifest.name}\n" + _verdict(data) +
                      f"\nNext  blood-anything audit --plan {manifest.name}")
    if a.action == "skill":
        data = install_skill(a.client, root, check=a.check)
        if "file" in data:
            return data, "Verified " + data["file"]
        return data, "\n".join(f"{s['agent']:<10} {s['state']:<10} {s['file']}" for s in data["skills"])
    if a.action == "demo":
        from .core import ROOT, atomic
        payload = (ROOT / "demo.html").read_bytes()
        if not a.out.exists():
            atomic(a.out, payload, new=True)
        require(not a.out.is_symlink() and a.out.read_bytes() == payload,
                "destination differs, choose a new --out")
        return {"file": str(a.out.resolve())}, f"Open {a.out.resolve()} in a browser. Everything runs offline."
    if a.action == "doctor":
        data = {exe: shutil.which(exe) for exe in ["blood", "clang", "wasm-ld", "node", "go", "rustc", "ruby", "bash"]}
        import os
        data.update(python=sys.version.split()[0], wasm_linker=os.getenv("BLOOD_WASM_LD") or data["wasm-ld"])
        data["wasm_cc"] = os.getenv("BA_WASM_CC") or os.getenv("BLOOD_CC") or data["clang"]
        from .toolchains import home
        if (home() / "active.json").exists() or data["blood"]:
            from .toolchains import selected
            managed = selected(refresh=False)
            if managed:
                data["blood"] = str(managed)
            if data["blood"]:
                data["compiler"] = compiler_info()[1]["version"]
        return data, "\n".join(f"{item:12} {path or 'not found'}" for item, path in data.items())
    if a.action == "build":
        options = dict(kind="app" if a.target.startswith("app") else "library", dir=a.directory, entry=a.entry,
                       targets=["native", "wasm"] if a.target == "app-both" else ["native"],
                       node=a.node, adapters={"native": [], "wasm": []} if a.target == "both" else {"native": []})
        require(not a.node or options["kind"] == "library", "--node is for libraries")
        out, abi = build(root, options, destination=a.out, compiler=a.compiler)
        return abi, f"Built {a.target} · {out}\n" + "  ".join(abi["artifacts"])
    if a.action == "verify":
        if a.draft:
            from .translate import describe, verify_draft
            require(a.plan is None, "choose a translation directory or --plan")
            report = verify_draft(a.draft, target=a.target, inputs=a.cases, count=a.count,
                                  seed=a.seed, low=a.min, high=a.max, compiler=a.compiler, budget=a.budget,
                                  fresh=a.fresh, against=a.against)
            return report, describe(report, a.draft)
        require(all(v is None for v in (a.target, a.cases, a.count, a.min, a.max)),
                "sampling and target options need a translation directory")
    if a.action == "export":
        from .export import export, describe_export
        report = export(a.draft, a.out, target=a.target)
        return report, describe_export(report)
    if a.action == "audit" and a.export:
        from .export import audit_export, describe_export
        require(a.plan is None, "choose --plan or --export")
        report = audit_export(a.export, sha256=a.sha256)
        return report, describe_export(report)
    if a.action == "audit":
        require(a.sha256 is None, "--sha256 requires --export")
    if a.action == "audit" and a.acceleration:
        from .accelerate import audit_acceleration, describe_acceleration
        require(a.plan is None, "choose --plan or --acceleration")
        report = audit_acceleration(a.acceleration)
        return report, describe_acceleration(report)
    session = Session.from_path(a.plan) if a.plan else Session(root)
    if a.action == "run":
        data = sys.stdin.buffer.read(LIMIT + 1)
        result, incident = run(session, a.mode, a.target, data)
        if incident:
            from .core import save
            save(session.work / "shadow.json", incident)
            print("shadow differed, port disabled until verification. See " + str(session.work / "shadow.json"),
                  file=sys.stderr)
        sys.stdout.buffer.write(wire(result["stdout"]) + b"\n" if session.protocol == "json" else un64(result["stdout"]))
        sys.stderr.buffer.write(un64(result["stderr"]))
        raise SystemExit(result["exit"])
    if a.action == "record":
        data = session.record(refresh=a.refresh)
        return data, f"Recorded {len(data['cases'])} stable inputs · {session.baseline}"
    if a.action == "verify" and a.against is not None:
        from .matrix import compare_compilers
        data = compare_compilers(session, a.against, a.compiler, seed=a.seed,
                                 fresh=a.fresh, budget=a.budget)
        old, new = data["runs"]
        return data, (f"Matched {old['cases']} inputs on {', '.join(old['targets'])} with both compilers.\n"
                      f"{old['compiler']['version']} → {new['compiler']['version']}\n"
                      f"Sampled agreement only · {session.work / 'compilers.json'}")
    if a.action == "audit":
        data = session.audit()
    else:
        if a.action == "bench":
            require(1 <= a.pairs <= 200, "choose 1..200 pairs")
        data = session.verify(fresh=a.fresh, seed=a.seed, budget=a.budget,
                              compiler=a.compiler, pairs=getattr(a, "pairs", 0))
    return data, _verdict(data) + f"\nEvidence  {session.latest}"


def _project_replay(args):
    """Identify the draft or plan being replayed, including after an edit."""
    if args.action == "translate" and args.verify:
        return args.out or args.destination or Path("blood-port")
    if args.action == "sync" and args.verify:
        return args.out
    if args.action == "go" and args.accelerate:
        return Path(STATE) / "acceleration"
    if args.action == "verify" and args.draft:
        return args.draft
    if args.action in ("verify", "bench", "go"):
        from .session import plan_path
        return getattr(args, "plan", None) or plan_path(Path.cwd())


def _emit(a, result, message, code=0):
    if code and a.action == "go" and getattr(a, "accelerate", False) and result.get("draft"):
        message += f"\nInspect this attempt   blood-anything status {result['draft']}"
    trial = getattr(a, "upgrade_trial", None)
    if trial and trial.event:
        # The CLI result and the saved comparison have separate lifetimes.
        result = dict(result, toolchain_update=trial.event)
        before, version = trial.event["previous"], trial.event["candidate"]
        if trial.event["status"] == "pending":
            message += f"\nUsing Blood {before}. {version} is waiting for the original {trial.event['requires']} run."
        else:
            outcome = {"activated": "activated after replay", "superseded": "selection changed during replay",
                       "not_activated": "not activated by this run"}[trial.event["status"]]
            message += f"\nBlood {before} → {version} · {outcome}"
    if getattr(a, "agent", False):
        from .agent import response
        print(wire(response(a, result, code)).decode())
    elif a.json:
        print(wire(result).decode())
    else:
        print(message, file=sys.stderr if code else sys.stdout)
    return code


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # Never treat arguments after -- as flags for this process.
    options = argv[:argv.index("--")] if "--" in argv else argv
    machine = next((flag for flag in ("--agent", "--json") if flag in options), None)
    if machine and argv[0] == machine and len(argv) > 1 and not argv[1].startswith("-"):
        argv[0], argv[1] = argv[1], argv[0]
    args = parser(machine).parse_args(argv)
    try:
        if args.action == "toolchain" and args.operation == "watch":
            from .toolchains import watch, describe_event
            require(not (args.follow or args.wasm), "use --follow or --wasm with toolchain sync")
            try:
                for event in watch(interval=args.interval if args.interval is not None else 900):
                    _emit(args, event, describe_event(event))
                    sys.stdout.flush()
            except KeyboardInterrupt:
                if not (args.json or args.agent):
                    print("Stopped watching. Use toolchain status to see your selection.", file=sys.stderr)
                return 130
            except BrokenPipeError:
                return 0
            return 0
        if args.action == "serve":
            from .engine import serve
            return serve()
        if args.action == "mcp":
            from .mcp import serve
            return serve()
        if args.action in {"doctor", "verify", "bench", "go", "mutate", "lift", "build"} or (
                args.action == "translate" and (args.verify or args.check)) or (args.action == "sync" and args.verify):
            from .build import compiler_session
            refresh = args.action != "doctor" and getattr(args, "against", None) is None
            trial = None
            if refresh and (project := _project_replay(args)):
                from .toolchains import UpgradeTrial
                operation = ("go --accelerate" if args.action == "go" and args.accelerate else
                             "bench" if args.action == "bench" or getattr(args, "pairs", 0) else "verify")
                args.upgrade_trial = trial = UpgradeTrial(project, operation)
            with compiler_session(refresh=refresh, trial=trial):
                result, message = dispatch(args)
            if trial:
                trial.finish(result.get("evidence", {}) if args.action == "go" and not args.accelerate else result)
        else:
            result, message = dispatch(args)
        code = 0
        if args.action == "translate" and (not result["emitted"] or result["missing"]
                or (args.strict and result["partial"])):
            code = 2
        if args.action == "go" and args.accelerate and result["status"] == "blocked":
            code = 2
        if args.action == "mutate":
            code = {"detected": 0, "survived": 1, "inconclusive": 2}[result["status"]]
        if args.action == "prove":
            code = {"proved": 0, "counterexample": 1}.get(result["status"], 2)
        if args.action == "sync" and result["status"] in {"blocked", "conflict"}:
            code = 2
        if args.action == "skill" and args.check and not result["current"]:
            code = 2
        return _emit(args, result, message, code)
    except Failure as exc:
        data = exc.report
        reduced = data["reduced"]
        diff = reduced["difference"]
        message = (f"Mismatch · {data['target']} · {diff['path']}\n"
                   f"Expected {str(diff['expected'])[:100]}, got {str(diff['actual'])[:100]}\n"
                   f"Reduced {reduced['before_bytes']} → {reduced['after_bytes']} bytes · {data['regression']}")
        if comparison := data.get("compiler_comparison"):
            failed = comparison["runs"][-1]["compiler"]["version"]
            message += f"\nComparison  {comparison['status']} · {failed}"
        return _emit(args, data, message, 1)
    except (Problem, OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        result = {"status": "blocked", "reason": str(exc)}
        if isinstance(exc, Problem) and exc.draft:
            result["draft"] = exc.draft
        return _emit(args, result, f"Blocked · {exc}", 2)
    except KeyboardInterrupt:
        msg = "Interrupted. No new passing verdict."
        return _emit(args, {"status": "incomplete", "reason": msg}, msg, 130)
