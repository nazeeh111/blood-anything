#!/usr/bin/env python3
"""Screen the installed standard library for Python-to-Blood candidates.

Run with python3 -B scripts/translation_scale.py [calendar difflib ...].
By default, scan every direct .py file in the stdlib directory whose stem
appears in sys.stdlib_module_names. Packages and site-packages are excluded.
The scanner reads source as data. It does not build or run candidate functions.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import platform
import sys
import sysconfig
import tokenize

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything.core import Problem
from blood_anything.translate_emit import emit
from blood_anything.translate_py import parse


def screen(path):
    data = path.read_bytes()
    entry = dict(sha256=hashlib.sha256(data).hexdigest(), lines=len(data.splitlines()))
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        functions = parse(data.decode(encoding), path.name)
    except (Problem, SyntaxError, UnicodeError) as error:
        return {**entry, "module_error": str(error)}

    symbols = {fn.name: fn for fn in functions}
    names = {name: "ba_" + name for name in symbols}
    accepted = [fn for fn in functions if not fn.reason]
    candidates = []
    for fn in accepted:
        try:
            emit(fn, symbols, names, "python")
        except Problem:
            continue
        candidates.append(dict(name=fn.name, line=fn.line, public=fn.public,
                               params=[kind for _, kind in fn.params], result=fn.result))
    return dict(entry, functions=len(functions), parsed=len(accepted),
                emitted=len(candidates), candidates=candidates)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("modules", nargs="*", help="optional stdlib module names without .py")
    args = parser.parse_args()
    root = Path(sysconfig.get_path("stdlib"))
    files = {p.stem: p for p in root.glob("*.py") if p.stem in sys.stdlib_module_names}
    unknown = sorted(set(args.modules) - files.keys())
    if unknown or not files:
        parser.error("missing top-level standard library source: " + ", ".join(unknown or [str(root)]))
    results = {files[name].name: screen(files[name]) for name in sorted(set(args.modules or files))}
    totals = {key: sum(row.get(key, 0) for row in results.values())
              for key in ("lines", "functions", "parsed", "emitted")}
    totals.update(files=len(results), module_errors=sum("module_error" in row for row in results.values()))
    report = {
        "python": platform.python_implementation() + " " + platform.python_version(),
        "scope": "Selected modules" if args.modules else "Top-level stdlib .py files",
        "measure": "Individual function emission only, including private names. "
                   "No dependency closure, compilation or equivalence check.",
        "totals": totals,
        "modules": results,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
