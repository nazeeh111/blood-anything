#!/usr/bin/env python3
"""Build one portable offline document from a verified Pixelmatch replay."""
import argparse
import base64
import hashlib
import html
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "demo"
SRC = ROOT / "src" / "blood_anything"
PM = ROOT / "examples" / "pixelmatch"


def encode(path):
    return base64.b64encode(path.read_bytes()).decode("ascii")


def make(replay, destination):
    report = json.loads((replay / "replay.json").read_bytes())
    bad, fixed = report["broken"], report["fixed"]
    reduced = bad["reduced"]
    if (bad["expected"]["stdout"]["return"] != bad["actual"]["stdout"]["return"]
            or bad["expected"] == bad["actual"] or "wasm" not in fixed["targets"]):
        raise SystemExit("invalid control or missing WebAssembly")
    data = {"first": int(bad["difference"]["path"].split("/")[-1]) // 4,
            "full": bad["input"], "reduced": reduced["input"], "before": reduced["before_bytes"],
            "after": reduced["after_bytes"], "probes": reduced["probes"],
            "abi": {"exports": fixed["build"]["exports"]}}
    for key in ("broken", "fixed"):
        row = report[key]
        wasm = replay / row["directory"] / "port.wasm"
        if hashlib.sha256(wasm.read_bytes()).hexdigest() != row["build"]["wasm"]["sha256"]:
            raise SystemExit("wasm build drift")
        data[key] = encode(wasm)
    if data["fixed"] == data["broken"]:
        raise SystemExit("expected two different implementations")
    oracle = PM / "upstream" / "pixelmatch.mjs"
    if hashlib.sha256(oracle.read_bytes()).hexdigest() != report["oracle"]:
        raise SystemExit("upstream source drift")
    notices = [ROOT / "LICENSE", PM / "upstream" / "LICENSE", DEMO / "OFL.txt", DEMO / "LICENSE.font",
               *sorted((DEMO / "blood-notices").glob("*"))]
    text = "\n\n".join(f"{p.relative_to(ROOT)}\n{p.read_text()}" for p in notices)
    replacements = dict(REGULAR=encode(DEMO / "Regular.woff2"), SEMIBOLD=encode(DEMO / "SemiBold.woff2"),
                        VERSION=fixed["build"]["compiler"]["version"].split()[1],
                        DATA=json.dumps(data, separators=(",", ":")).replace("<", "\\u003c"),
                        WEB=(SRC / "runtime" / "web.mjs").read_text(),
                        UPSTREAM=oracle.read_text().replace("export default function", "function"),
                        ADAPTER=(PM / "bridge.mjs").read_text(),
                        STYLE=(DEMO / "style.css").read_text(),
                        CLIENT=(DEMO / "client.js").read_text(), NOTICES=html.escape(text))
    template = (DEMO / "index.html").read_text()
    result = re.sub(r"@@([A-Z]+)@@", lambda m: replacements[m[1]], template)
    if result.count("</script>") != 1:
        raise SystemExit("unexpected script boundary")
    destination.write_text(result)
    print(destination, len(result.encode()), "bytes")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("replay", type=Path)
    p.add_argument("--out", type=Path, default=SRC / "demo.html")
    args = p.parse_args()
    make(args.replay.resolve(), args.out)
