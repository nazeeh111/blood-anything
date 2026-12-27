#!/usr/bin/env python3
"""Exercise the same restricted function through each real source toolchain and its caller."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "py": "def calculate(x, y):\n    return x * y - 3\n",
    "mjs": "export function calculate(x, y) { return x * y - 3; }\n",
    "mts": "export function calculate(x: number, y: number): number { return x * y - 3; }\n",
    "c": "int calculate(int x, int y) { return x * y - 3; }\n",
    "cpp": "#include <cstdint>\nstd::int32_t calculate(std::int32_t x, std::int32_t y) { return x * y - 3; }\n",
    "rs": "pub fn calculate(x: i32, y: i32) -> i32 { x * y - 3 }\n",
    "go": "package main\nfunc calculate(x int32, y int32) int32 { return x * y - 3 }\n",
}


def test(cli, lang, both):
    def invoke(*args, data=None, status=0):
        p = subprocess.run([cli, *args], cwd=root, env=env, input=data, text=True, capture_output=True, timeout=3000)
        if p.returncode != status:
            raise SystemExit(f"{lang} {args[0]} returned {p.returncode}: {(p.stderr+p.stdout)[:850]}")
        return p.stdout

    with tempfile.TemporaryDirectory(prefix="ba-lift-") as tmp:
        root = Path(tmp)
        env = {**os.environ, "BLOOD_DB": str(root / "store")}
        source = root / (("-bill." if lang == "py" else "bill.") + lang)
        source.write_text(SOURCES[lang])
        flags = ["--target","both"] if both else []
        report = json.loads(invoke("lift","--min","2","--max","4","--out","calc","--json",
                                   *flags,"--",source.name,"calculate"))
        expected = {"native","wasm"} if both else {"wasm" if lang in ("mts","mjs") else "native"}
        if set(report["targets"]) != expected or report["status"] != "sampled":
            raise SystemExit(f"wrong target set for {lang}")
        observed = {tuple(row["input"]): row["expected"]["stdout"] for row in report["observations"]}
        if observed != {(i,j): i*j-3 for i in range(2,5) for j in range(2,5)}:
            raise SystemExit(f"did not exercise the full nine point grid for {lang}")
        subprocess.run(["blood","test"],cwd=root/"calc/port",env=env,check=True,timeout=900)
        if json.loads(invoke("audit","--plan","calc.json","--json")) != report:
            raise SystemExit("audit changed")
        if json.loads(invoke("run","--plan","calc.json","--mode","blood",data="[2,4]")) != 5:
            raise SystemExit(f"{lang} failed implicit target selection")
        for invalid in ("[2,5]", "[true,3]", "[4,2,3]", "[]", "[9007199254740993,2]"):
            invoke("run","--plan","calc.json",data=invalid,status=2)
        for target in sorted(expected):
            for mode in ("original","shadow","blood","original"):
                answer = invoke("run","--plan","calc.json","--mode",mode,"--target",target,data="[4,3]")
                if json.loads(answer) != 9:
                    raise SystemExit(f"{lang} {target} {mode} did not return 9")
        if (root / ".blood-anything").is_symlink() or source.read_text() != SOURCES[lang]:
            raise SystemExit("source drift")
        source.write_text(SOURCES[lang].replace("- 3","- 2"))
        invoke("audit","--plan","calc.json",status=2)
        invoke("run","--plan","calc.json","--mode","blood",data="[2,3]",status=2)
        print(f"PASS {lang} · {sorted(expected)} · all 9 inputs, routes, rollback, drift",flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cli",type=Path,default=ROOT / "bin/blood-anything")
    p.add_argument("--both",action="store_true")
    p.add_argument("languages",nargs="*",default=list(SOURCES))
    a=p.parse_args()
    for lang in a.languages:
        test(a.cli.resolve(),lang,a.both)
