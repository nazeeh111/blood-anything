#!/usr/bin/env python3
"""Build and exercise local release artifacts. No publisher, credentials, or network required."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = json.loads((ROOT / "package.json").read_text())["version"]
NEEDED = ("agent.py", "mcp.py", "status.py", "snippet.py", "api.py", "translate.py", "translate_app.py", "translate_links.py", "translate_vectors.py", "runtime/port.mjs", "runtime/call.py", "runtime/call.mjs", "runtime/call.rb", "translate_ruby.py", "translate_text.py", "translate_argv.py", "translate_js_app.py", "translate_filters.py", "translate_tagged.py", "runtime/addon.c", "runtime/native.py", "runtime/bridge.mjs", "runtime/web.mjs", "runtime/wasi.mjs",
          "accelerate.py", "hot_patch.py", "runtime/hot_patch.py", "runtime/trace_calls.py", "live_calls.py", "cargo_graph.py", "engine.py", "export.py",
          "hot_js.py", "runtime/hot_patch.mjs", "refresh.py",
          "proof.py", "proof_regions.py", "mutants.py", "mutation.py", "rust_bindings.py", "rust_model.py", "rust_project.py", "rust_generics.py",
          "rust_tests.py", "rust_probes.py", "rust_wire.py", "workloads.py", "blood_releases.py", "releases.json", "compatibility.py", "toolchains.py", "sync.py", "sync_cases.py", "translate_plans.py", "incremental.py", "translate_bash.py", "demo.html", "skills/blood-anything/SKILL.md", "cli.py")
PRIVATE = {".git", ".blood-anything", ".blood", "__pycache__", "node_modules", "dist",
           ".venv", ".lab", ".stackplus-review", ".DS_Store"}
BAD = (".dylib", ".so", ".o", ".node", ".exe", ".pyc", ".pyo", ".wasm", ".a")


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def command(args, cwd, env, *, allowed=0):
    proc = subprocess.run([str(v) for v in args], cwd=cwd, env=env, capture_output=True, timeout=2400)
    if proc.returncode != allowed:
        log = (proc.stdout + proc.stderr).decode(errors="replace")
        raise SystemExit(f"{args[0]} exited {proc.returncode}\n{log[:1400]}\n{log[-400:]}")
    return proc.stdout.decode()


def _npm_payload(stage):
    """Make the staged package match a clean checkout, irrespective of local umask."""
    # npm pack preserves file permissions. An atomically updated releases.json
    # can be 0600 locally even though Git checks it out as a regular 0644 file.
    paths = [stage / name for name in ("package.json", "README.md", "LICENSE", "THIRD_PARTY.md",
                                       "bin/blood-anything")]
    paths.extend(p for p in (stage / "src/blood_anything").rglob("*") if p.is_file())
    payload = {}
    for path in paths:
        name = path.relative_to(stage).as_posix()
        mode = 0o755 if name == "bin/blood-anything" else 0o644
        path.chmod(mode)
        payload["package/" + name] = (mode, path.read_bytes())
    return payload


def inspect(file, env, *, npm=None):
    if zipfile.is_zipfile(file):
        require(npm is None, "expected an npm tarball")
        with zipfile.ZipFile(file) as arc:
            items = [(n,arc.read(n)) for n in arc.namelist()]
    else:
        with tarfile.open(file) as arc:
            items = []
            for item in arc.getmembers():
                require(item.isfile() or (npm is None and item.isdir()), f"unexpected archive entry {item.name}")
                if item.isfile():
                    data = arc.extractfile(item).read()
                    if npm is not None:
                        require(npm.get(item.name) == (item.mode, data),
                                f"unexpected npm member, permissions or bytes: {item.name}")
                    items.append((item.name, data))
    names = set()
    for name, payload in items:
        path = Path(name)
        require(not path.is_absolute() and ".." not in path.parts and name not in names, name)
        names.add(name)
        require(not PRIVATE.intersection(path.parts) and not name.endswith(BAD)
                and not any(p.startswith((".env", ".b2-")) for p in path.parts),
                f"private or generated member {name}")
        local = re.search(rb"/(?:Users|private/var/folders|home/runner/work)/[A-Za-z0-9_.-]+/", payload)
        require(not local, f"local path in {name}")
    if npm is not None:
        require(names == npm.keys(), f"missing npm members: {sorted(npm.keys() - names)}")
    for part in NEEDED:
        require(any(name.endswith("blood_anything/"+part) for name in names), f"{file} missing {part}")
    # Reproduce the source-only checks in a fresh tree, with no checkout to
    # supply missing docs, workflows or evidence. Reuse the validated bytes.
    if file.name.endswith((".tar.gz", ".zip")):
        with tempfile.TemporaryDirectory(prefix="ba-source-check-") as folder:
            for name, data in items:
                path = Path(folder) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            project, = Path(folder).iterdir()
            for script in ("check_docs.py", "audit.py", "audit_comparison.py", "audit_trials.py"):
                command([sys.executable, "-B", "scripts/" + script], project, env)
    print(f"Checked {file.name} · {len(names)} members", flush=True)


def environment(work):
    env = {k:v for k,v in os.environ.items()
           if k in ("PATH","TMPDIR","LANG","LC_ALL","BLOOD_CC","BLOOD_WASM_LD","BA_WASM_CC","NODE_INCLUDE",
                    "SYSTEMROOT","SDKROOT","DEVELOPER_DIR","CC","CXX")}
    home = work / "home"
    home.mkdir()
    env.update(HOME=str(home), XDG_CACHE_HOME=str(home / "cache"),
               UV_CACHE_DIR=str(home / "uv"), PYTHONDONTWRITEBYTECODE="1",
               UV_PYTHON_DOWNLOADS="never", UV_OFFLINE="1",
               npm_config_cache=str(home / "npm"), npm_config_offline="true",
               npm_config_audit="false", npm_config_fund="false", npm_config_update_notifier="false")
    return env


def check_wheel_api(python, cwd, env):
    # Generate the caller without compiling. Rollback must need no native artifacts.
    result = command([python, "-I", "-B", "-c", """
from pathlib import Path
from blood_anything.api import load_port
from blood_anything.translate import lower, _manifest

source = Path.cwd() / "subtotal.py"
source.write_text("def subtotal(qty, cents): return qty * cents")
out = Path.cwd() / "api"
base, units, summary = lower(source, out)
record, _, exports = units[0]
plan = _manifest(base, out, record, exports, label="caller", target="native",
                 custom=None, count=3, seed=42, low=1, high=5, node=False,
                 records=summary["files"])
print(load_port(plan).subtotal(cents=12, qty=3))
"""], cwd, env)
    require(result.strip() == "36", "installed Python API failed to call the original")


def agent_smoke(cli, cwd, env):
    """Use only the installed command. The MCP and stdin preview must emit identical code."""
    def run(*args, stdin=b""):
        result = subprocess.run([cli, *args], cwd=cwd, env=env, input=stdin,
                                capture_output=True, timeout=180)
        require(result.returncode == 0 and not result.stderr,
                f"{args[0]} agent check failed: {result.stderr[:200]!r}")
        return result.stdout

    require(json.loads(run("status", "--agent"))["status"] == "empty", "unexpected project state")
    rejected = json.loads(command([cli, "translate", "missing.rs", "unchecked", "--rust-tests", "--agent"],
                                  cwd, env, allowed=2))
    require(rejected["status"] == "blocked" and "--verify" in rejected["reason"] and not (cwd / "unchecked").exists(),
            "Rust test capture must require explicit verification")
    selection = json.loads(run("toolchain", "status", "--agent"))
    require(selection["source"] == "PATH" and not selection["follow"], "unexpected managed compiler")
    source = "raise RuntimeError('do not execute')\ndef fee(n): return n * 3 + 7\n"
    preview = json.loads(run("translate", "-", "--language", "python", "--agent", stdin=source.encode()))
    require("port_fee" in preview["code"]["port.blood"] and preview["status"] == "emitted",
            "inline source translation failed")
    stream = b"".join(json.dumps(dict(id=i, language="python", source=source)).encode() + b"\n"
                      for i in (1, 2))
    responses = [json.loads(line) for line in run("serve", stdin=stream).splitlines()]
    require([r["id"] for r in responses] == [1, 2] and all(
        r["ok"] and r["result"]["code"] == preview["code"] for r in responses),
        "persistent translation differs from packaged CLI")
    calls = [("initialize", dict(protocolVersion="2025-11-25", capabilities={},
                                 clientInfo=dict(name="smoke", version="1"))),
             ("notifications/initialized", {}), ("tools/list", {}),
             ("tools/call", dict(name="translate_source", arguments=dict(language="python", source=source))),
             ("tools/call", dict(name="translate_source", arguments=dict(language="python", source=source,
                                                                         functions=["feee"])))]
    lines = []
    for index, (method, params) in enumerate(calls, 1):
        req = dict(jsonrpc="2.0", method=method, params=params)
        if index != 2:
            req["id"] = index
        lines.append(json.dumps(req).encode())
    transport = run("mcp", stdin=b"\n".join(lines) + b"\n")
    replies = [json.loads(line) for line in transport.splitlines()]
    require([r["id"] for r in replies] == [1, 3, 4, 5] and
            replies[1]["result"]["tools"][0]["name"] == "translate_source" and
            replies[2]["result"]["structuredContent"]["code"] == preview["code"],
            "packaged MCP tool differs from static translator")
    missed = replies[3]["result"]
    result = missed["structuredContent"]
    require(missed["isError"] and result["missing"] == ["feee"] and not result["code"]
            and result["available"] == [{"name": "fee", "line": 2}], "wrong selector recovery in packaged MCP")
    require(not any(cwd.iterdir()), "read-only preview left project files")
    setup = json.loads(run("skill", "all", "--agent"))
    require(setup["current"] and setup == json.loads(run("skill", "all", "--check", "--agent")),
            "failed to install or inspect project skills")


def check_selection(invoke, cwd, full):
    """Follow an installed agent's suggestion only after checking the exact command."""
    (cwd / "parts.py").write_text("def _needs_review(data: bytes):\n"
                                  "    return any(b >= 192 for b in data if b != 255)\n")
    options = ["--target", "both", "--count", "11"]
    planned = json.loads(invoke("translate", "parts.py", "parts", *options, "--preview", "--json"))
    require(planned["status"] == "preview" and not (cwd / "parts").exists(), "project preview wrote a draft")
    initial = json.loads(invoke("translate", "parts.py", "parts", *options, "--agent"))
    require(planned["code"] == {p.name: p.read_text() for p in (cwd / "parts/port").iterdir()},
            "installed preview differed from the draft")
    saved = cwd / "parts/translation.json"
    original = saved.read_bytes()
    command = ["translate", "-f", "_needs_review", *options, "parts.py", "parts-selected", "--agent"]
    require(initial["exports"] == 0 and initial["next"] == dict(
        argv=["blood-anything", *command], runs_code=False), "unexpected private selection")
    choice = json.loads(invoke(*command))
    check = ["verify", *options, "parts-selected", "--agent"]
    require(choice["exports"] == 1 and choice["next"] == dict(
        argv=["blood-anything", *check], runs_code=True), "lost selected function or replay settings")
    if full:
        verified = json.loads(invoke(*check))
        status = json.loads(invoke("status", "parts-selected", "--agent"))
        require(verified["status"] == status["status"] == "sampled"
                and verified["targets"] == status["targets"] == ["native", "wasm"]
                and verified["verified_samples"] == status["verified_samples"] == 11,
                "packaged verification did not match the saved request")
    require(saved.read_bytes() == original, "the first draft changed during selection")


def exercise(cli, cwd, env, full):
    def invoke(*args, allowed=0):
        return command([cli,*args], cwd, env, allowed=allowed)
    require(invoke("--version").strip() == "blood-anything " + VERSION, "version drift")
    agent_smoke(cli, cwd, env)
    invoke("doctor", "--json")
    invoke("demo")
    page = cwd / "blood-anything-demo.html"
    require(page.read_bytes() == (ROOT/"src/blood_anything/demo.html").read_bytes(), "wrong demo")
    command(["node", ROOT/"scripts/check_demo.mjs",page], cwd, env)
    for agent, folder in [("codex",".agents"),("claude",".claude"),("opencode",".opencode")]:
        invoke("skill",agent)
        installed = cwd / folder / "skills/blood-anything/SKILL.md"
        require(installed.read_bytes() == (ROOT/"src/blood_anything/skills/blood-anything/SKILL.md").read_bytes(),
                f"{agent} skill drift")
    (cwd/"calc.py").write_text("def score(x):\n    return x*x+1\nprint(sum(score(i) for i in range(10000)))\n")
    p = json.loads(invoke("go","--json","--","python3","calc.py"))
    require(p["method"] == "cProfile" and any(n["name"]=="score" for n in p["nodes"].values()),
            "no measured function in clean install")
    require(p.get("draft", {}).get("emitted") == 1, "no automatic Blood draft on first run")
    draft = cwd / ".blood-anything/draft/port/port.blood"
    require("port_score" in draft.read_text(), "missing measured function")
    resume = json.loads(invoke("status", ".blood-anything/draft", "--agent"))
    require(resume["status"] == "emitted" and resume["next"]["runs_code"], "wrong draft handoff")
    (cwd / "label.py").write_text("def fits(s, n): return len(s) <= n\nprint(fits(input(), int(input())))\n")
    options = ["--target", "both", "--count", "1", "--min", "7", "--max", "7", "--seed", "99"]
    draft = json.loads(invoke("translate", "label.py", "review", "--app", *options, "--agent"))
    resumed = json.loads(invoke("status", "review", "--agent"))
    require(draft["status"] == "emitted" and draft["kind"] == "app" and draft["emitted"] == 1,
            "missing Python text command")
    require(resumed["next"] == draft["next"] and resumed["next"]["argv"] ==
            ["blood-anything", "verify", *options, "review", "--agent"], "lost requested verification options")
    check_selection(invoke, cwd, full)
    if cwd.parent.name == "wheel":
        check_wheel_api(cli.with_name("python"), cwd, env)
    (cwd / "fee.py").write_text("def fee(n): return n * 3 + 7\n")
    invoke("translate", "fee.py", "fees")
    require(json.loads(invoke("prove", "fees", "--agent"))["status"] == "proved", "packaged proof failed")
    (cwd / "threshold.py").write_text("def band(x): return 1 if x < 123456 else 2\n")
    invoke("translate", "threshold.py", "bracket")
    source = cwd / "bracket/port/port.blood"
    source.write_text(source.read_text().replace(" < ", " <= "))
    failure = json.loads(invoke("prove", "bracket", "--max", "123456", "--case-out", "boundary.jsonl",
                                "--agent", allowed=1))
    require(failure["status"] == "counterexample" and failure["next"]["runs_code"]
            and json.loads((cwd / "boundary.jsonl").read_text()) == {"function": "band", "inputs": [[123456]]},
            "packaged counterexample recovery failed")
    (cwd / "fee.py").write_text("def fee(n): return n * 3 + 8\n")
    require(json.loads(invoke("sync", "fees", "--out", "updated", "--agent"))["status"] == "written",
            "packaged sync failed")
    (cwd/"cases.jsonl").write_text('{"x":1}\n{"x":2}\n')
    args = ["compare","--cases","cases.jsonl","--json","--","/bin/cat",":::"]
    report = json.loads(invoke(*args,"/bin/cat"))
    require(report["status"] == "sampled" and len(report["observations"])==2,"bad comparison")
    mismatch = json.loads(invoke(*args,"/bin/echo","0",allowed=1))
    require(mismatch["status"] == "mismatch", "no failure on bad candidate")
    if full:
        if cwd.parent.name == "wheel":
            (cwd/"cart.py").write_text("def price(qty, cents):\n    return qty * cents - 3\n")
            data = json.loads(invoke("lift","cart.py","price","--min","1","--max","20","--json"))
            invoke("verify","--plan","lifted.json","--seed","714","--fresh","24")
            answer = subprocess.run([cli,"run","--plan","lifted.json","--mode","shadow"], cwd=cwd,
                                    env=env, input=b"[3,10]", capture_output=True, check=True, timeout=240)
            require(answer.stdout == b"27\n" and not answer.stderr, "README shadow example changed")
        else:
            (cwd/"score.py").write_text("def score(x):\n    return x*x+1\n")
            data = json.loads(invoke("lift","score.py","score","--min","1","--max","2","--json"))
        require(data["status"] == "sampled" and data["targets"] == ["native"], "lift failed")
        command(["blood","test"],cwd / "lifted/port",env)
        invoke("audit","--plan","lifted.json")
        shutil.copytree(ROOT/"examples/cli",cwd/"cli",ignore=shutil.ignore_patterns(".blood-anything","__pycache__"))
        app = json.loads(invoke("verify","--json","--plan","cli/blood-anything.json"))
        require(app["targets"]==["native","wasm"], "missing application target")
    print(f"Clean install passed · {cli.parent.name}/{cli.name} · full={full}",flush=True)


def source_copy(stage):
    # Deliberate allowlist. Do not copy machine-local caches even into staging.
    for name in ("src","bin","demo","docs","evidence","examples","scripts","tests",".github"):
        src = ROOT / name
        if src.exists():
            shutil.copytree(src,stage/name,ignore=shutil.ignore_patterns(
                *PRIVATE, ".env*", ".b2-*", "*.pyc", "*.pyo"))
    for name in ("README.md","LICENSE","SECURITY.md","THIRD_PARTY.md","CONTRIBUTING.md",
                 "CHANGELOG.md","llms.txt","package.json","pyproject.toml",".gitignore",".npmignore"):
        if (ROOT/name).is_file():
            shutil.copyfile(ROOT/name,stage/name)


def package(out, full):
    require(not out.exists(), f"choose a fresh directory. {out} already exists")
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="ba-release-") as temp:
        work = Path(temp)
        env = environment(work)
        source = work / f"blood-anything-{VERSION}"
        source.mkdir()
        source_copy(source)
        npm = _npm_payload(source)
        env["SOURCE_DATE_EPOCH"] = "1798329600"
        command(["uv","build","--offline","--no-sources","--no-create-gitignore","--out-dir",out],source,env)
        command(["npm","pack","--offline","--ignore-scripts","--pack-destination",out],source,env)
        zipfile_path = out / f"{source.name}.zip"
        with zipfile.ZipFile(zipfile_path,"w",compression=zipfile.ZIP_DEFLATED) as arc:
            for file in sorted(source.rglob("*")):
                if file.is_file():
                    rel = file.relative_to(work).as_posix()
                    item = zipfile.ZipInfo(rel, date_time=(2026,12,27,0,0,0))
                    item.external_attr = (0o100755 if os.access(file,os.X_OK) else 0o100644) << 16
                    item.compress_type = zipfile.ZIP_DEFLATED
                    arc.writestr(item, file.read_bytes())
        npm_archive, = out.glob("*.tgz")
        for artifact in out.iterdir():
            inspect(artifact, env, npm=npm if artifact == npm_archive else None)
        shutil.copyfile(source / "src/blood_anything/demo.html",out/"blood-anything-demo.html")
        for form in ("wheel","source","npm","zip"):
            room = work/form
            room.mkdir()
            local = environment(room)
            if form == "npm":
                command(["npm","install","--prefix",room,"--offline","--ignore-scripts",
                         "--no-save","--no-package-lock","--no-audit","--no-fund",npm_archive],room,local)
                cli = room / "node_modules/.bin/blood-anything"
            elif form == "zip":
                with zipfile.ZipFile(zipfile_path) as arc:
                    arc.extractall(room)
                cli = room / source.name / "bin/blood-anything"
                cli.chmod(0o755)
            else:
                archive = next(out.glob("*.whl" if form=="wheel" else "*.tar.gz"))
                command(["uv","venv","--offline","--python",sys.executable,"venv"],room,local)
                command(["uv","pip","install","--offline","--no-deps","--python",room/"venv/bin/python",archive],
                        room,local)
                cli = room / "venv/bin/blood-anything"
            caller = room/"example project"
            caller.mkdir()
            print(f"Testing {form}",flush=True)
            exercise(cli,caller,local,full)
    rows = []
    for item in sorted(out.iterdir()):
        rows.append(hashlib.sha256(item.read_bytes()).hexdigest()+"  "+item.name)
    (out/"SHA256SUMS").write_text("\n".join(rows)+"\n")
    print("Local release verified",out)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--full",action="store_true",help="also compile and replay a library and a dual-target app from each install")
    args=p.parse_args()
    package(args.out.resolve(),args.full)
