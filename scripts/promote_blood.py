#!/usr/bin/env python3
"""Prepare the repository's next compiler pin from a verified local upgrade."""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.blood_releases import BLOOD, DEFAULT, REGISTRY, latest, version_key
from blood_anything.core import Problem, atomic, file_hash, load, open_seal, require, save
from blood_anything.toolchains import home, previous_compiler, toolchain
if __package__:
    from .verify_translations import _link, reference
else:
    from verify_translations import _link, reference


def replay(folder):
    """Only the checked-in example is copied. No local plan, old run or build is reused."""
    for name in ("blood-anything.json", "original.py", "port/package.blood", "port/main.blood"):
        path = ROOT / "examples/cli" / name
        require(path.is_file() and not path.is_symlink(), f"missing example file {name}")
        (folder / name).parent.mkdir(exist_ok=True)
        shutil.copyfile(path, folder / name)
    subprocess.run([sys.executable, "-B", ROOT / "bin/blood-anything", "verify", "--against", "previous"],
                   cwd=folder, env=dict(os.environ, BA_TOOLCHAIN_OFFLINE="1"), check=True, timeout=2400)
    return open_seal(folder / ".blood-anything/compilers.json")


def promote(*, apply):
    # Lock the stable checkout directory. The registry itself is atomically
    # replaced, so a lock on its old inode could let another writer through.
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _promote(apply)
    finally:
        os.close(fd)


def _promote(apply):
    require(load(REGISTRY) == BLOOD and not REGISTRY.is_symlink(), "release pins changed, retry")
    original = REGISTRY.read_bytes()
    active = toolchain("status")
    require(active["version"] and active["test"]["targets"] == ["native", "wasm"],
            "first run blood-anything toolchain sync --follow --wasm")
    version = active["version"]
    release = latest(known=open_seal(home() / "active.json")["known"])
    require(release["version"] == version, "the active SDK must match the latest official release")
    previous = reference("translated.json", DEFAULT)["compiler"]
    if version == DEFAULT:
        print(f"Repository already pinned to Blood {DEFAULT}.")
        return
    require(version_key(version) > version_key(DEFAULT) and active["previous"] == DEFAULT,
            f"expected an upgrade from the repository pin {DEFAULT}")
    old = previous_compiler(Path(active["compiler"]))
    require(file_hash(old) == previous["sha256"], "use the reference host of the previous compiler replay")
    anchor = load(ROOT / "evidence/compilers.json")["runs"][-1]
    evidence = ROOT / "evidence" / f"compilers-{version}.json"
    badge = ROOT / "docs/assets/compiler.svg"
    readme = ROOT / "README.md"
    edits = {}
    for path, before, after, count in (
        (badge, DEFAULT, version, 3),
        (readme, f"Tested with Blood {DEFAULT}", f"Tested with Blood {version}", 1),
    ):
        raw = path.read_bytes()
        require(not path.is_symlink() and (raw.count(before.encode()), raw.count(after.encode()))
                in {(count, 0), (0, count)}, f"review the compiler label in {path.name}")
        edits[path] = raw, raw.replace(before.encode(), after.encode())
    require(not evidence.is_symlink() and not REGISTRY.is_symlink(), "refusing symlinked release evidence")
    with TemporaryDirectory(prefix="ba-upgrade-") as tmp:
        fresh = replay(Path(tmp))
        result = Path(tmp) / "result.json"
        save(result, fresh, new=True)
        compiler = _link(result, previous, version, anchor)
        require(compiler["sha256"] == active["test"]["sha256"], "replayed a different compiler")
        if evidence.exists():
            require(_link(evidence, previous, version, anchor) == compiler, "different existing evidence")
    require(active == toolchain("status") and load(REGISTRY) == BLOOD, "selection or pins changed during replay")
    if not apply:
        print(f"Verified Blood {DEFAULT} → {version}. Use --apply to update the checkout.")
        return
    if not evidence.exists():
        save(evidence, fresh, new=True)
    proof = evidence.read_bytes()
    for path, (old_bytes, new_bytes) in edits.items():
        require(path.read_bytes() == old_bytes, f"{path.name} changed during replay")
        if old_bytes != new_bytes:
            atomic(path, new_bytes)
    # Write the registry last. A retry accepts already-written, verified companions.
    pins = {**BLOOD, version: release["sha256"]}
    require(all(not p.is_symlink() and p.read_bytes() == new for p, (_, new) in edits.items()),
            "compiler labels changed during promotion")
    require(active == toolchain("status") and not evidence.is_symlink()
            and evidence.read_bytes() == proof and _link(evidence, previous, version, anchor) == compiler,
            "active compiler or replay changed during promotion")
    require(not REGISTRY.is_symlink() and REGISTRY.read_bytes() == original,
            "release pins changed during promotion")
    save(REGISTRY, pins)
    require(load(REGISTRY) == pins, "could not confirm compiler pins")
    print(f"Prepared Blood {version}. Review the diff and run CI before release.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write verified pins, replay and compiler labels")
    try:
        promote(apply=parser.parse_args().apply)
    except (OSError, Problem, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Compiler pin unchanged or incomplete: {exc}\n")
