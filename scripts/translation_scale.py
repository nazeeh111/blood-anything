#!/usr/bin/env python3
"""Translate the top-level modules of the installed standard library as one package."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile

CLI = Path(__file__).resolve().parents[1] / "bin/blood-anything"


def screen(folder, files, check):
    src, out = folder / "src", folder / "port"
    src.mkdir()
    for f in files:
        shutil.copyfile(f, src / f.name)
    cmd = [CLI, "translate", src, out] + (["--check"] if check else [])
    proc = subprocess.run(cmd, env={**os.environ, "BLOOD_DB": str(folder / "store")},
                          capture_output=True, timeout=1800)
    if proc.returncode:
        raise SystemExit((proc.stderr or proc.stdout).decode(errors="replace")[-1500:])
    data = json.loads((out / "translation.json").read_bytes())
    names = {r["path"]: r["sha256"] for r in data["files"]}
    if names != {f.name: sha256(f.read_bytes()).hexdigest() for f in files}:
        raise SystemExit("standard library selection changed")
    if data["status"] != ("checked" if check else "emitted"):
        raise SystemExit("incomplete translation")
    snapshot = json.dumps(names, separators=(",", ":"), sort_keys=True).encode()
    return {
        "python": platform.python_implementation() + " " + platform.python_version(),
        "platform": [platform.system(), platform.machine()],
        "sources_sha256": sha256(snapshot).hexdigest(),
        "status": data["status"], "compiler": data.get("compiler"),
        "totals": {"files": len(files), "lines": sum(len(p.read_bytes().splitlines()) for p in files),
                   "functions": data["emitted"] + data["blocked"],
                   **{k: data[k] for k in ("emitted", "blocked", "exports", "unreadable")}},
        "emitted_by_module": {r["path"]: [f["name"] for f in r["functions"] if f["status"] == "emitted"]
                              for r in data["files"] if r.get("output")},
        "measure": "Top-level Python functions including private helpers. No behavior was tested.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("modules", nargs="*", help="limit to named modules, e.g. calendar")
    parser.add_argument("--check", action="store_true", help="typecheck the whole generated package")
    args = parser.parse_args()
    root = Path(sysconfig.get_path("stdlib"))
    paths = {p.stem: p for p in root.glob("*.py")
             if p.stem in sys.stdlib_module_names and not p.is_symlink() and p.is_file()}
    missing = sorted(set(args.modules) - paths.keys())
    if missing or not paths:
        parser.error("missing standard library source: " + ", ".join(missing or [str(root)]))
    files = [paths[name] for name in sorted(set(args.modules or paths))]
    with tempfile.TemporaryDirectory(prefix="ba-stdlib-") as tmp:
        print(json.dumps(screen(Path(tmp), files, args.check), indent=2))


if __name__ == "__main__":
    main()
