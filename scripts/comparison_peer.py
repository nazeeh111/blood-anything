"""Drive vincentkoc/blood-anything v0.3.0 through its public Node CLI."""
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
import re


def _same(a, b):
    # JS serializes finite integer-valued floats as integers. Booleans remain distinct.
    if type(a) in (float, int):
        return type(b) in (float, int) and a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return a == b


def check_decline(stage, detail):
    """Only explicit unsupported-input diagnostics are scoreable refusals."""
    if stage != "draft" or not detail or re.search(
        r"\b(ENOENT|EACCES|ENOSPC|EMFILE|EPERM|ETIMEDOUT)\b|cannot find (module|package)|no such file"
        r"|permission denied|command not found|not found on PATH|timed out|use Node 24|expected Blood \d",
        detail, re.I,
    ) or not re.search(
        r"unsupported|not supported|outside the|only supports|cannot translate|expected an array of bytes"
        r"|--app expects|no supported source|bridge without --draft|provide --types"
        r"|^expected one top-level function or named export: ",
        detail, re.I,
    ):
        raise RuntimeError(f"inconclusive {stage}: {detail}")


def _outputs(directory, app):
    if not app:
        code = (directory / "port.blood").read_bytes()
        if not code.strip() or b"TODO_PORT" in code:
            raise RuntimeError("expected an implementation in port.blood")
        return sha256(code).hexdigest()
    files = {str(p.relative_to(directory)): sha256(p.read_bytes()).hexdigest()
             for p in directory.rglob("*.blood")}
    if "checkout/main.blood" not in files:
        raise RuntimeError("expected generated application sources")
    return sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _c_diagnostic(peer, dest, task, run, result):
    # This probe can only add independent agreement, never a CLI verification.
    script = Path(__file__).resolve().with_name("comparison_c.mjs")
    code, evidence = run(["node", script, peer, dest])
    rows = task.seed + task.probe
    if (code or _outputs(dest, False) != result["digest"] or not _same(evidence["declared"], task.expected)
            or not _same(json.loads((dest / "cases.json").read_text()), rows)
            or not _same(evidence["raw"], [v % 2**32 for v in task.expected])
            or len(evidence["actual"]) != len(rows)):
        raise RuntimeError("inconclusive C observer diagnosis")
    first = next(i for i, v in enumerate(task.expected) if v != evidence["raw"][i])
    result.update(compiled=True, observer=dict(input=rows[first], raw=evidence["raw"][first],
                  declared=task.expected[first]), independent=sum(_same(x, y)
                  for x, y in zip(evidence["actual"], task.expected)))


def compare(peer: Path, task, root: Path, run, result: dict) -> None:
    """Withhold probes until the emitted code is fixed. Never supply an implementation."""
    def invoke(stage, *args):
        code, doc = run(["node", peer / "bin/blood-anything.mjs", *args, "--json"])
        if doc.get("status") == "ERROR":
            if code != 2:
                raise RuntimeError("inconsistent peer error status")
            detail = doc["error"]
            if not (stage == "record" and task.source == "balance.c" and detail == "result type differs from i64"):
                check_decline(stage, detail)
            result.update(reason=stage, detail=detail)
            return None
        if code != (1 if doc.get("status") == "FAIL" else 0):
            raise RuntimeError(f"inconsistent peer exit at {stage}")
        return doc

    app = task.function is None
    dest = root / "converted"
    rows = task.seed + task.probe
    n = len(rows)
    if app:
        draft = invoke("draft", "app", "convert", task.source, dest, "--name", "checkout")
        if draft is None:
            return
        binary = dest / "bin/checkout"
        if (draft["status"] != "BUILT" or draft["mode"] != "app-convert"
                or sha256(binary.read_bytes()).hexdigest() != draft["binary_sha256"]):
            raise RuntimeError("missing application build evidence")
        result["compiled"] = True
    else:
        seed = root / "seed.json"
        seed.write_text(json.dumps(task.seed))
        flags = ["--types", task.types] if task.types else []
        draft = invoke("draft", "bridge", task.source, task.function, dest, "--draft", "--cases", seed, *flags)
        if draft is None:
            return
        if draft["status"] != "BRIDGED" or draft["translation"] != "automatic":
            raise RuntimeError("expected automatic bridge")
    result.update(drafted=True, digest=_outputs(dest, app))

    if app:
        python = Path(task.source).suffix == ".py"
        command = ["python3" if python else "node", str(task.source)]
        manifest = root / "commands.json"
        cases = [{"stdin" if python else "args": row} for row in rows]
        spec = {"kind": "cli", "command": command, "cases": cases}
        manifest.write_text(json.dumps(spec))
        workspace = root / "recording"
        record = invoke("record", "app", "record", manifest, workspace)
        evidence = workspace / "app.json"
        expected = [{**row, **{k: b64encode(row[k].encode()).decode() for k in ("stdout", "stderr")}}
                    for row in task.expected]
        replay = ["app", "gate", workspace, "--binary", binary]
    else:
        # The editable bridge cases become immutable once the CLI records them.
        spec = rows
        (dest / "cases.json").write_text(json.dumps(rows))
        record = invoke("record", "record", dest)
        evidence = dest / "record.json"
        expected = task.expected
        replay = ["diff", dest]
    if record is None:
        _c_diagnostic(peer, dest, task, run, result)
        return
    if record["status"] != "RECORDED" or record["cases" if app else "calls"] != n:
        raise RuntimeError("incomplete source recording")
    captured = json.loads(evidence.read_text())
    inputs = captured["spec"] if app else json.loads((dest / "cases.json").read_text())
    if len(expected) != n or not _same(inputs, spec):
        raise RuntimeError("recorded inputs changed")
    report = invoke("replay", *replay)
    if report is None:
        return
    if _outputs(dest, app) != result["digest"] or report["total"] != n:
        raise RuntimeError("changed draft or replay count")
    if app:
        if not report["original_rechecked"] or report["binary_sha256"] != draft["binary_sha256"]:
            raise RuntimeError("application gate checked a different artifact")
    elif report["groups"] != {"recorded": n}:
        raise RuntimeError("unexpected replay groups")
    result["compiled"] = True
    if report["status"] == "FAIL":
        if (not _same(captured["expected"], expected) or not 0 <= report["matched"] < n
                or not isinstance(report.get("first_mismatch"), dict) or not report["first_mismatch"]):
            raise RuntimeError("inconsistent mismatch or invalid source recording")
        result.update(reason="mismatch", detail=json.dumps(report["first_mismatch"], sort_keys=True))
        return
    if report["status"] != "PASS" or report["matched"] != n or report.get("first_mismatch") is not None:
        raise RuntimeError("incomplete comparison")
    result["verified"] = True
    if not _same(captured["expected"], expected):
        result.update(reason="oracle", detail="source recording disagrees with independent expectations")
        return
    result["matched"] = n
