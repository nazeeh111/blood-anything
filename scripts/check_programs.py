#!/usr/bin/env python3
"""Replay generated programs and check that changed dependencies invalidate a pass."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/blood-anything"

DISTANCE_CLI = """import sys
from levenshtein_distance import levenshtein_distance as score
print(score(sys.argv[1], sys.argv[2]))
"""

PROGRAM = '''def fare(stops: int) -> int:
    if stops <= 0:
        return 0
    return 125 + 25 * (stops - 1)


if __name__ == "__main__":
    print(fare(int(input())))
'''

WORKSPACE = {
    "Cargo.toml": '[workspace]\nmembers = ["shop"]\nresolver = "2"\n[workspace.package]\nedition = "2021"\n',
    "shop/Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition.workspace = true\n',
    "shop/src/lib.rs": '''pub mod prices;
use crate::prices::discount as rebate;
pub fn total(n: i32) -> i32 { n - rebate(n) }
''',
    "shop/src/prices.rs": '''pub fn discount(n: i32) -> i32 {
    match n {
        0 | 1 => 0,
        2..=5 => 1,
        _ => 2,
    }
}
''',
}
ESM = {
    "setup.mjs": "globalThis.ready = true;\n",
    "cost.mjs": '''import "./setup.mjs";
import { percent as fee } from "./tax.mjs";
export function charge(price) { return price + fee(price); }
''',
    "tax.mjs": '''export function percent(x) {
    if (x < 4) return 1;
    return 2;
}
''',
}
PYTHON = {
    "sale.py": "from tax import percent as fee\n\ndef total(x): return x + fee(x)\n",
    "tax.py": "def percent(x): return 1 if x < 4 else 2\n",
}
HEADERS = {
    "quote.c": '#include "include/prices.h"\nint quote(int n) { return n * 7; }\n',
    "include/prices.h": '#include "policy.h"\n',
    "include/policy.h": "int quote(int n);\n",
}


def check_dependencies(project, plan, dependencies, env):
    audit = [CLI, "audit", "--plan", plan]
    for relative in dependencies:
        path = project / relative
        original = path.read_bytes()
        subprocess.run(audit, env=env, capture_output=True, timeout=120, check=True)
        try:
            path.write_bytes(original + b"\n")
            result = subprocess.run(audit, env=env, capture_output=True, timeout=120)
            if result.returncode != 2 or b"stale" not in result.stderr:
                raise ValueError(f"missed drift in {relative}: {result.stderr[:200]!r}")
        finally:
            path.write_bytes(original)


def run_json(cwd, env, action, *args, expected=0):
    proc = subprocess.run([CLI, action, "--json", *args], cwd=cwd, env=env, capture_output=True, timeout=3600)
    if proc.returncode != expected:
        raise ValueError((proc.stderr + proc.stdout).decode(errors="replace")[:1900])
    return json.loads(proc.stdout)


def execute(root, name, files, entry, flags, *dependencies):
    project = root / name
    for relative, contents in files.items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    out = project / "converted"
    env = {**os.environ, "BLOOD_DB": str(root / "store")}
    run_json(project, env, "translate", entry, out, "--strict", *flags)
    report = run_json(project, env, "verify", out, "--target", "both", "--count", "5")
    if (report["status"] != "sampled" or report["verified_samples"] != 5
            or report["targets"] != ["native", "wasm"] or report["sources"] != report["verified_sources"]):
        raise ValueError(f"incomplete verification for {name}")
    if name in ("command", "two-lines"):
        folder = out / report["directory"]
        data, expected = (b"6\n", b"250\n") if name == "command" else (b"6\n5\n", b"30\n")
        for cmd in ([folder / "app"], ["node", "--disable-warning=ExperimentalWarning", folder / "wasi.mjs"]):
            result = subprocess.run(cmd, input=data, capture_output=True, env=env, check=True, timeout=120)
            if result.stdout != expected or result.stderr:
                raise ValueError(f"{name} gave unexpected output")
    else:
        if report["emitted"] != (1 if name == "headers" else 2) or report["exports"] != 1:
            raise ValueError(f"unexpected number of bodies or exports in {name}")
        check_dependencies(project, out / "blood-anything.json", dependencies, env)
    print("PASS", name, report["emitted"], "bodies", report["targets"], flush=True)


def text_command(root):
    """Wrap one unchanged upstream function in a three-line spelling check."""
    import ast
    if __package__:
        from .verify_distance import SOURCE, SOURCE_SHA256, checked_file
    else:
        from verify_distance import SOURCE, SOURCE_SHA256, checked_file

    checked_file(SOURCE, SOURCE_SHA256)
    contents = SOURCE.read_text()
    fn, = [node for node in ast.parse(contents).body
           if isinstance(node, ast.FunctionDef) and node.name == "levenshtein_distance_optimized"]
    source = root / "spelling.py"
    source.write_text(ast.get_source_segment(contents, fn) + """

def close_enough(left, right, limit):
    return levenshtein_distance_optimized(left, right) <= limit

print(close_enough(input(), input(), int(input())))
""")
    env = {**os.environ, "BLOOD_DB": str(root / "store")}
    (root / "trial").write_bytes(b"kitten\nsitting\n3\n")
    first = run_json(root, env, "go", "--stdin", "trial", "--", "python3", source.name)
    if first["draft"]["kind"] != "app" or first["draft"]["emitted"] != 2:
        raise ValueError("go missed the spelling command or its helper")
    draft = root / first["draft"]["directory"]
    report = run_json(root, env, "verify", draft, "--target", "both", "--count", "13")
    if (report["verified_samples"] != 13 or report["targets"] != ["native", "wasm"]
            or run_json(root, env, "status", draft)["status"] != "sampled"):
        raise ValueError("incomplete Python command verification")
    folder = draft / report["directory"]
    # Direct execution also checks the exact spelling and newline on stdout.
    probes = [
        ("kitten\nsitting\n3\n", True), ("kitten\nsitting\n2\n", False),
        ("😀\n\n1\n", True), ("é\ne\u0301\n1\n", False), ("a\r\na\n0\n", False),
        ("a\0\nab\n0\n", False), (" \n\n0\n", False), ("\n\n0", True),
        ("😀" * 8300 + "\n\n8300\n", True), ("👩‍💻\n\n2\n", False),
        ("\n\n  -0007 \r\n", False), ("🦀\n\n+2147483647", True), ("\n\n-2147483648\n", False),
    ]
    for data, expected in probes:
        for cmd in (["python3", source], [folder / "app"],
                    ["node", "--disable-warning=ExperimentalWarning", folder / "wasi.mjs"]):
            result = subprocess.run(cmd, cwd=root, env=env, input=data.encode(), capture_output=True,
                                    check=True, timeout=120)
            if result.stdout != f"{expected}\n".encode() or result.stderr:
                raise ValueError(f"wrong spelling result on {data[:16]!r} from {cmd[0]}")
    print(f"PASS Python spelling command, 13 generated and {len(probes)} direct checks per target", flush=True)


def recheck(root, env, trial, command):
    """Rebase the same workload into a fresh workspace. Preserve the complete prior trial."""
    if run_json(root, env, "status")["status"] != "stale":
        raise ValueError("source edit failed to invalidate the original trial")
    from hashlib import sha256
    before = {p: sha256(p.read_bytes()).digest() for p in (root / ".blood-anything").rglob("*")
              if p.is_file()}
    # The new translated package must not reuse a different workspace's store.
    current = dict(env, BLOOD_DB=str(root / "refreshed-store"))
    updated = run_json(root, current, "go", "--accelerate", "--refresh", "--pairs", "1",
                       "--workloads", "sizes.jsonl", "--", *command)
    if (updated["kind"] != trial["kind"] or updated["draft"] == trial["draft"]
            or updated["status"] != "kept" or any(w["launcher"] for w in updated["workloads"])
            or updated != run_json(root, current, "audit", "--acceleration", updated["benchmark"])
            or run_json(root, current, "status")["benchmark"] != updated["benchmark"]):
        raise ValueError("refresh reused an earlier decision")
    if any(sha256(p.read_bytes()).digest() != h for p, h in before.items()):
        raise ValueError("refresh changed the previous trial")
    print("PASS source refresh", trial["kind"], "with fresh timings and prior evidence intact", flush=True)
    return updated


def node_library(root):
    """The JSON caller stays in Node. Only the measured numeric function crosses the bridge."""
    source = {
        "app.mjs": ("import {report} from './lib/cart.mjs';\nconst n = Number(process.argv[2]);\n"
                    "console.log(JSON.stringify(report(n)));\n"),
        "lib/cart.mjs": ("function cost(n) {\n    let sum = 0;\n"
                         "    for (let i = 0; i < n; i++) sum += i % 7;\n    return sum;\n}\n"
                         "export function report(n) { return {value: cost(n)}; }\n"),
    }
    (root / "lib").mkdir()
    for name, body in source.items():
        (root / name).write_text(body)
    (root / "sizes.jsonl").write_text('{"label":"small","args":["8"]}\n')
    env = dict(os.environ, BLOOD_DB=str(root / "store"))
    trial = run_json(root, env, "go", "--accelerate", "--pairs", "1", "--workloads", "sizes.jsonl",
                     "--", "node", "app.mjs", "20000000")
    if (trial["kind"] != "library" or trial["boundary"]["function"] != "cost"
            or trial["boundary"]["calls"] != [1, 1] or trial["boundary"]["samples"] != 2
            or trial["status"] != "kept" or any(t["launcher"] for t in trial["workloads"])):
        raise ValueError("expected two observed native calls and no switch with just one pair")
    if run_json(root, env, "audit", "--acceleration", trial["benchmark"]) != trial:
        raise ValueError("could not reproduce the measured Node integration")
    if any((root / name).read_text() != body for name, body in source.items()):
        raise ValueError("Node source changed")
    (root / "lib/cart.mjs").write_text(source["lib/cart.mjs"].replace("return sum;", "return sum + 1;"))
    command = ["node", "app.mjs", "20000000"]
    updated = recheck(root, env, trial, command)
    # A manual edit to the kernel survives an unrelated edit to the driver.
    # It is deliberately wrong. Follow the failure to the attempted draft.
    port = root / updated["draft"] / "port/port.blood"
    original = port.read_bytes()
    wrong = original.replace(b"let v_sum: i32 = 0i32", b"let v_sum: i32 = 1i32")
    if wrong == original:
        raise ValueError("expected the initial cost accumulator")
    port.write_bytes(wrong)
    (root / "app.mjs").write_text(source["app.mjs"].replace("JSON.stringify(report(n))",
                                                        "JSON.stringify({cart: report(n)})"))
    attempt = ["go", "--accelerate", "--refresh", "--workloads", "sizes.jsonl", "--", *command]
    current = dict(env, BLOOD_DB=str(root / "repair-store"))
    failed = run_json(root, current, *attempt, expected=1)
    draft = failed["draft"]
    regression = root / failed["regression"]
    saved = regression.read_bytes()
    if (draft == updated["draft"] or not regression.is_relative_to(root / draft)
            or run_json(root, current, "status", draft)["status"] != "mismatch"):
        raise ValueError("missing failure or wrong repair path")
    (root / draft / "port/port.blood").write_bytes(original)
    run_json(root, current, "verify", draft)
    repaired = run_json(root, current, *attempt)
    if (repaired["draft"] != draft or repaired["pairs"] != 1 or repaired["status"] != "kept"
            or regression.read_bytes() != saved or port.read_bytes() != wrong
            or run_json(root, current, "audit", "--acceleration", repaired["benchmark"]) != repaired):
        raise ValueError("repair lost the regression, old draft or inherited settings")
    print("PASS Node refresh repair, retained regression and inherited timing pairs", flush=True)
    (root / "lib/package.json").write_text('{"type":"module"}')
    if run_json(root, env, "status")["status"] != "stale":
        raise ValueError("new package scope was not detected")
    print("PASS Node library, private helper, two shadow calls, guarded timings and package drift", flush=True)


def accelerate_python(root, sibling=False):
    """Exercise the exact opt-in launcher and the unchanged rollback command."""
    import hashlib
    import platform

    env = dict(os.environ, BLOOD_DB=str(root / "store"), PYTHONDONTWRITEBYTECODE="1")
    if sibling:
        original = ROOT / "examples/distance/upstream/levenshtein_distance.py"
        (root / original.name).write_bytes(original.read_bytes())
        source = root / "compare.py"
        source.write_text(DISTANCE_CLI)
        # Disjoint alphabets give an independent answer of n replacements.
        cases = [(n, ["a🚆" * (n // 2), "bλ" * (n // 2)], n) for n in (1152, 8)]
    else:
        original = ROOT / "examples/subtotal/workload.py"
        source = root / original.name
        source.write_bytes(original.read_bytes())
        # Each complete group sums to 21, independent of either loop implementation.
        cases = [(n, [str(n)], 21 * (n // 7) + sum(range(n % 7))) for n in (4000000, 10)]
    driver = source.read_bytes()
    (root / "sizes.jsonl").write_text(json.dumps(dict(label="small", args=cases[1][1])) + "\n")
    trial = run_json(root, env, "go", "--accelerate", "--workloads", "sizes.jsonl",
                     "--", "python3", source.name, *cases[0][1])
    if trial["kind"] != "app" or trial["pairs"] != 11 or len(trial["workloads"]) != len(cases):
        raise ValueError("expected one standalone Blood application and two measured workloads")
    if run_json(root, env, "audit", "--acceleration", trial["benchmark"]) != trial:
        raise ValueError("saved decision differs from the verified trial")
    buckets = json.loads((root / trial["benchmark"]).read_bytes())["data"]["benchmark"]["results"]["native"]["buckets"]
    rows = []
    for (n, arguments, answer), result, bucket in zip(cases, trial["workloads"], buckets, strict=True):
        expected = str(answer) + "\n"
        if result["rollback"] != ["python3", source.name, *arguments]:
            raise ValueError("the original command changed")
        for cmd in (result["rollback"], result.get("launch")):
            if cmd and subprocess.check_output(cmd, cwd=root, env=env, timeout=60) != expected.encode():
                raise ValueError("wrong result through the application")
        if result.get("launcher"):
            extra = subprocess.run([*result["launch"], "extra"], cwd=root, env=env, capture_output=True, timeout=60)
            if extra.returncode != 125 or extra.stdout:
                raise ValueError("launcher accepted an unmeasured argv")
        pairs = [[r[side][k] for side in ("original", "candidate") for k in ("wall_ns", "max_rss_bytes")]
                 for r in bucket["raw"]]
        rows.append(dict(n=n, output=expected.strip(), status=result["status"], pairs=pairs,
                         speedup=result["speedup"], interval=result["interval"]))
    imported = root / original.name
    if source.read_bytes() != driver or imported.read_bytes() != original.read_bytes():
        raise ValueError("an original source was modified")
    if sibling:
        # Build the same unchanged module for both targets in a fresh draft.
        probes = [["kitten", "sitting"], ["", ""], ["🚆abc", "abλ"], ["abc", "ab"], ["café", "cafe"]]
        (root / "words.jsonl").write_text("".join(json.dumps(row) + "\n" for row in probes))
        # The standalone export has a different workspace from the timed draft.
        portable_env = dict(env, BLOOD_DB=str(root / "portable-store"))
        portable = run_json(root, portable_env, "translate", source.name, "portable", "--app", "--cases",
                            "words.jsonl", "--strict", "--verify", "--target", "both")
        if (portable["verified_samples"] != len(probes) or portable["targets"] != ["native", "wasm"]
                or portable["python_module"] != original.stem or portable["emitted"] != 1):
            raise ValueError("wrong sibling export or incomplete portable replay")
        for target in ("native", "wasm"):
            run_json(root, portable_env, "export", "portable", "out-" + target, "--target", target)
        for caller in (["out-native/app"], ["node", "--disable-warning=ExperimentalWarning", "out-wasm/wasi.mjs"]):
            if subprocess.check_output([*caller, "kitten", "sitting"], cwd=root, env=env, timeout=30) != b"3\n":
                raise ValueError("detached command returned a different edit distance")
    imported.write_bytes(imported.read_bytes() + b"\n# edit\n")
    if run_json(root, env, "status")["status"] != "stale":
        raise ValueError("upstream driver edit was not detected")
    for item in trial["workloads"]:
        if item["launcher"] and subprocess.run(item["launch"], cwd=root, env=env, capture_output=True,
                                                timeout=60).returncode != 125:
            raise ValueError("launcher accepted a stale source")
    if not sibling:
        source.write_bytes(driver.replace(b"return total", b"return total + 1"))
        recheck(root, env, trial, ["python3", source.name, *cases[0][1]])
    report = dict(system=platform.system(), machine=platform.machine(), python=platform.python_version(),
                  compiler=trial["compiler"], sha256=hashlib.sha256(original.read_bytes()).hexdigest(),
                  samples=trial["samples"], rows=rows)
    if sibling:
        report.update(driver_sha256=hashlib.sha256(driver).hexdigest(), portable_samples=len(probes))
    print("BA_IMPORTED" if sibling else "BA_SUBTOTAL", json.dumps(report, sort_keys=True, separators=(",", ":")),
          flush=True)


def python_arguments(root):
    """An agent can carry exact argv cases from a static preview into a portable command."""
    source = root / "accept.py"
    source.write_text("""from sys import argv
def accepts(text: str, limit: int) -> bool:
    return len(text) <= limit

if __name__ == "__main__":
    label = argv[1]
    n = int(argv[2])
    print(accepts(label, n))
""")
    rows = [["", "-0"], ["🚆", "1"], ["e\u0301", "1"], ["λ\n", "+0002", "unused"],
            ["a", "-2147483648"], ["x", "2147483647"]]
    cases = root / "arguments.jsonl"
    cases.write_text("".join(json.dumps(row) + "\n" for row in rows))
    env = dict(os.environ, BLOOD_DB=str(root / "store"))
    opts = [source.name, "draft", "--app", "--target", "both", "--cases", cases.name]
    preview = run_json(root, env, "translate", *opts, "--preview")
    if preview["python_args"] != ["str", "i32"] or (root / "draft").exists():
        raise ValueError("Python command preview changed its inputs or wrote a draft")
    run_json(root, env, "translate", *opts)
    if preview["code"] != {p.name: p.read_text() for p in (root / "draft/port").iterdir()}:
        raise ValueError("Python command preview differs from the written package")
    verified = run_json(root, env, "verify", "draft", "--target", "both", "--cases", cases.name)
    if verified["targets"] != ["native", "wasm"] or verified["verified_samples"] != len(rows):
        raise ValueError("incomplete Python command replay")
    bundle = root / "draft" / verified["directory"]
    for command in ([bundle / "app"], ["node", "--disable-warning=ExperimentalWarning", bundle / "wasi.mjs"]):
        for args, expected in ((["é🚆", "2"], b"True\n"), (["e\u0301", "1"], b"False\n")):
            result = subprocess.run([*command, *args], env=env, capture_output=True, timeout=120, check=True)
            if result.stdout != expected or result.stderr:
                raise ValueError("wrong Python Boolean output or Unicode length")
        for args in (["missing"], ["x", "not-a-number"]):
            invalid = subprocess.run([*command, *args], env=env, capture_output=True, timeout=120)
            if not invalid.returncode or invalid.stdout:
                raise ValueError("invalid required argument silently defaulted")
    print("PASS Python argv through native and WebAssembly, including Unicode and required slots", flush=True)


def js_command(root):
    """Exercise CLI arguments, missing defaults and a changed imported helper."""
    source = root / "ticket.mjs"
    source.write_text("""import { price } from './rules.mts'
const total = (label, count) => price(label, count)
const args = process.argv.slice(2)
const id = args[0] || ''
const n = Number(args[1] ?? 0)
console.log(total(id, n))
""")
    (root / "rules.mts").write_text("""export const price = (id: string, n: number): number => {
    return id.startsWith("X-") ? 0 : n + id.length
}
""")
    rows = [[], ["X-", "22"], ["𝄞", "-7"], ["a\nb", "2"], ["a" * 4097, "3"],
            ["ν", "+19", "unused"], ["a", ""]]
    cases = root / "args.jsonl"
    cases.write_text("".join(json.dumps(values) + "\n" for values in rows))
    env = {**os.environ, "BLOOD_DB": str(root / "store")}
    preview = run_json(root, env, "translate", source.name, "--app", "--preview")
    if preview["status"] != "preview" or (root / "blood-port").exists():
        raise ValueError("preview wrote a draft or failed to lower the command")
    first = run_json(root, env, "go", "--", "node", source.name, "𝄞", "-7")
    if first["draft"]["kind"] != "app":
        raise ValueError("go missed the Node command")
    draft = root / first["draft"]["directory"]
    if preview["code"] != {p.name: p.read_text() for p in (draft / "port").iterdir()}:
        raise ValueError("Node application preview differs from the generated package")
    report = run_json(root, env, "verify", draft, "--target", "both", "--cases", cases)
    if (report["verified_samples"] != len(rows) or report["targets"] != ["native", "wasm"]
            or run_json(root, env, "status", draft)["status"] != "sampled"):
        raise ValueError("incomplete Node command verification")
    bundle = draft / report["directory"]
    for command in ([bundle / "app"], ["node", "--disable-warning=ExperimentalWarning", bundle / "wasi.mjs"]):
        result = subprocess.run([*command, "é🚆", "-1"], env=env, capture_output=True, check=True, timeout=120)
        if result.stdout != b"2\n" or result.stderr:
            raise ValueError("wrong Unicode or integer handling at the application boundary")
    plan = draft / "blood-anything.json"
    check_dependencies(root, plan, ["rules.mts"], env)
    print("PASS Node argument arrays, UTF-16, imported TypeScript and stale dependency detection", flush=True)


def workload(root):
    project = root / "boundary"
    project.mkdir()
    source = ROOT / "examples/boundary/tasks.py"
    (project / "tasks.py").write_bytes(source.read_bytes())
    env = {**os.environ, "BLOOD_DB": str(root / "store")}
    first = run_json(project, env, "go", "--", "python3", "tasks.py")
    if first["draft"]["kind"] != "app" or first["draft"]["emitted"] != 2:
        raise ValueError("go missed the complete workload")
    second = run_json(project, env, "go", "--pairs", "11", "--", "python3", "tasks.py")
    if second["stage"] != "sampled" or second["evidence"]["targets"] != ["native"]:
        raise ValueError("no native application comparison on second go")
    result = subprocess.run([CLI, "run", "--mode", "blood"], cwd=project, env=env, input=b"",
                            capture_output=True, check=True, timeout=120)
    if result.stdout != b"133085076\n" or result.stderr:
        raise ValueError("unexpected Blood output through the application plan")
    proof = run_json(project, env, "audit")
    if proof != second["evidence"]:
        raise ValueError("automatic workload evidence changed")
    generated = project / first["draft"]["directory"] / "port"
    for name in ("package.blood", "port.blood"):
        if (generated / name).read_bytes() != (source.parent / "standalone" / name).read_bytes():
            raise ValueError(f"published generated {name} changed, recheck the source and timings")
    bucket, = proof["benchmark"]["results"]["native"]["buckets"]
    report = dict(platform=proof["platform"][:2], python=proof["python"],
                  compiler=proof["build"]["compiler"], source=proof["original"]["sources"]["tasks.py"],
                  generated=proof["build"]["sources"], output=result.stdout.decode(),
                  speedup=bucket["speedup"], interval=bucket["interval"], decision=bucket["decision"],
                  pairs=[[row[side][key] for side in ("original", "candidate")
                          for key in ("wall_ns", "max_rss_bytes")] for row in bucket["raw"]])
    print("PASS go translated and verified the complete 150,000-call workload", flush=True)
    print("BA_APPLICATION", json.dumps(report, sort_keys=True, separators=(",", ":")), flush=True)


def repair(root):
    """Follow the same compact replies an agent sees, including a failure and restart."""
    project = root / "repair"
    project.mkdir()
    env = {**os.environ, "BLOOD_DB": str(root / "store")}

    def agent(*args, expected=0):
        p = subprocess.run([CLI, *args], cwd=project, env=env, capture_output=True, timeout=3600)
        if p.returncode != expected or p.stderr:
            raise ValueError((p.stderr + p.stdout).decode(errors="replace")[:1500])
        data = json.loads(p.stdout)
        if data["exit"] != expected or len(p.stdout) > 3000:
            raise ValueError("incorrect or oversized agent reply")
        return data

    (project / "costs.py").write_text("def square(n): return n * n\n")
    draft = agent("translate", "costs.py", "draft", "--agent")
    path = project / draft["edit"][0]
    original = path.read_text()
    wrong = original.replace("v_n * v_n", "v_n + v_n")
    if wrong == original:
        raise ValueError("did not introduce the deliberate arithmetic defect")
    path.write_text(wrong)
    if draft["next"] != {"argv": ["blood-anything", "verify", "draft", "--agent"], "runs_code": True}:
        raise ValueError("unexpected draft handoff")
    failure = agent(*draft["next"]["argv"][1:], "--target", "both", "--count", "8", expected=1)
    incident = agent("status", "draft", "--agent")
    if incident["status"] != "mismatch" or incident["regression"] != failure["regression"]:
        raise ValueError(f"failure did not survive handoff: {incident}")
    fixture = json.loads((project / incident["regression"]).read_bytes())
    reduced = fixture["data"]["input"]
    if reduced["function"] != "square" or len(reduced["inputs"]) != 1 or path.read_text() != wrong:
        raise ValueError("expected a single-row failure on the edited source")
    path.write_text(original)
    if incident["next"] != draft["next"]:
        raise ValueError("an agent must be able to recheck the same edited port")
    result = agent(*incident["next"]["argv"][1:], "--fresh", "7", "--seed", "905")
    if (result["targets"] != ["native", "wasm"] or result["verified_samples"] != 16
            or result["generated_samples"] != 7):
        raise ValueError("the recorded, reduced and unseen inputs did not run on both targets")
    if result["next"] != {"argv": ["blood-anything", "status", "draft", "--agent"], "runs_code": False}:
        raise ValueError("unexpected status handoff")
    final = agent(*result["next"]["argv"][1:])
    if final["status"] != "sampled" or final["verified_samples"] != 16:
        raise ValueError("agent could not recover the verified result")
    proof = run_json(project, env, "audit", "--plan", final["plan"])
    old, new = set(), set()
    for row in proof["observations"]:
        values = new if row["source"] == "generated" else old
        values.update(v for v, in row["input"]["inputs"])
    if len(new) != 7 or new.intersection(old):
        raise ValueError("repeated or previously seen arguments in the fresh batch")
    print("PASS agent resumed a failure, kept the edit and checked 7 unseen inputs", flush=True)


def multiple(root):
    """A just-failed export must remain visible when another caller is stale."""
    src = root / "src"
    src.mkdir()
    (src / "a.py").write_text("def square(n): return n * n\n")
    (src / "b.py").write_text("def double(x): return x + x\n")
    env = {**os.environ, "BLOOD_DB": str(root / "store")}
    data = run_json(root, env, "translate", "src", "draft", "--count", "4", "--verify")
    if data["verified_samples"] != 8:
        raise ValueError("expected two fully tested callers")
    draft = root / "draft"
    source = draft / "port" / data["files"][0]["output"]
    original = source.read_text()
    source.write_text(original.replace("v_n * v_n", "v_n + v_n"))
    failure = run_json(root, env, "verify", "draft", expected=1)
    resumed = run_json(root, env, "status", "draft")
    if (resumed["status"] != "mismatch" or resumed.get("recheck_count") != 1
            or (root / resumed["regression"]) != draft / failure["regression"]
            or not (root / resumed["regression"]).is_file()):
        raise ValueError(f"multi-module status lost the current incident: {resumed}")
    source.write_text(original)
    run_json(root, env, "verify", "draft")
    verified = run_json(root, env, "status", "draft")
    if verified["status"] != "sampled" or verified["verified_samples"] != 9:
        raise ValueError("replay missed a caller after the repair")
    print("PASS multi-module status preserved the failing export and tracked its stale sibling", flush=True)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-commands", action="store_true",
                        help="run the two end-to-end positional CLI trials only")
    options = parser.parse_args()
    two = "def cost(a, b): return a * b\nprint(cost(int(input()), int(input())))\n"
    # A Blood store belongs to one workspace. Keep one open at a time, including its replays.
    for trial, *args in [
        (workload,),
        (js_command,),
        (node_library,),
        (python_arguments,),
        (accelerate_python,),
        (accelerate_python, True),
        (text_command,),
        (repair,),
        (multiple,),
        (execute, "two-lines", {"cost.py": two}, "cost.py", ["--app"]),
        (execute, "command", {"fare.py": PROGRAM}, "fare.py", ["--app"]),
        (execute, "workspace", WORKSPACE, "Cargo.toml", ["-f", "total"], "shop/src/prices.rs"),
        (execute, "esm", ESM, ".", ["-f", "charge"], "tax.mjs", "setup.mjs"),
        (execute, "python", PYTHON, ".", ["-f", "total"], "tax.py"),
        (execute, "headers", HEADERS, "quote.c", [], "include/prices.h", "include/policy.h"),
    ]:
        if options.python_commands and trial is not accelerate_python:
            continue
        with tempfile.TemporaryDirectory(prefix="ba-programs-") as work:
            trial(Path(work), *args)
