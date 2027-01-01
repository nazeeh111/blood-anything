"""Bind each generated caller to the selected original before trusting any run."""
from __future__ import annotations

import os

from .core import file_hash, key, load, require
from .session import PLAN, Session


def caller_label(record, multiple):
    return "caller_" + key(record["path"])[:12] if multiple else "caller"


def callers(out, report):
    """Verify the entire selection, including callers with identical export names."""
    files = report["files"]
    kind = report.get("kind", "library")
    expected = files[:1] if kind == "app" else [
        r for r in files if any(fn.get("exported") for fn in r["functions"])]
    selected = [r for r in files if "plan" in r]
    require(selected and selected == expected and len({r["plan"] for r in selected}) == len(selected),
            "missing or duplicate caller plan")
    base = (out / report["source_root"]).resolve()
    result = []
    for rec in selected:
        label = caller_label(rec, len(selected) > 1)
        name = PLAN if len(selected) == 1 else label + ".json"
        path = out / name
        require(rec["plan"] == name and not path.is_symlink() and path.is_file()
                and file_hash(path) == rec.get("plan_sha256"),
                f"caller plan changed for {rec['path']}, review {name}")
        caller = Session.from_path(path, read_only=True)
        source = base / rec["path"]
        relative = os.path.relpath(source, out)
        require(caller.port and caller.port.get("dir") == "port", "expected the generated port")
        if kind == "library":
            folder = out / label
            spec_path = folder / "spec.json"
            require(not folder.is_symlink() and not spec_path.is_symlink() and spec_path.is_file()
                    and f"{label}/spec.json" in caller.sources and len(caller.original) >= 4
                    and caller.original[1] in {f"{label}/call.{suffix}" for suffix in ("py", "mjs", "rb")}
                    and caller.original[2:4] == ["original", relative], "caller source binding changed")
            spec = load(spec_path)
            tests = rec.get("replay", {}).get("rust_tests", {})
            if "boundary" in tests or "rust_suite" in caller.plan:
                require("boundary" in tests and caller.plan.get("rust_suite") == tests,
                        "Rust test policy changed")
            require(spec["source"] == os.path.relpath(source, folder)
                    and spec["source_sha256"] == rec["sha256"] and spec["language"] == rec["language"]
                    and set(spec["functions"]) == {fn["name"] for fn in rec["functions"] if fn.get("exported")},
                    "caller specification changed")
        else:
            require(kind in ("app", "module") and caller.original[1:] == [relative],
                    "application source binding changed")
            require(caller.port.get("python_module") == report.get("python_module"),
                    "Python sibling binding changed")
            if kind == "module":
                from .rust_project import check_oracle
                check_oracle(out, rec)
        result.append((rec, caller))
    return result
