#!/usr/bin/env python3
"""Exercise the public CLI against fresh projects and the real compiler."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_cargo_oracle import WORKSPACE
from test_rust_model import BUILDER
from test_rust_index import INDEXED
from test_rust_tuple_records import QUOTES, BATCHES as QUOTE_CASES
from test_rust_wire import SOURCE as RUST
from test_rust_generics import EXAMPLE, FUNCTIONS
from test_translate_bash import PROGRAM as BASH


def check(value, detail):
    if not value:
        raise SystemExit(f"Migration check failed: {detail}")


def cli(root, *args, code=0):
    env = dict(os.environ, BLOOD_DB=str(root / ".db"))
    result = subprocess.run([ROOT / "bin/blood-anything", *args, "--agent"], cwd=root, env=env,
                            capture_output=True, timeout=1500)
    check(result.returncode == code, f"{args} {result.stderr[:400]} {result.stdout[:800]}")
    reply = json.loads(result.stdout)
    check(reply["exit"] == code, args)
    return reply


def detached(root, name, target):
    report = cli(root, "export", "draft", name, "--target", target)
    check(report["status"] == "exported", report)
    audit = cli(root, "audit", "--export", name, "--sha256", report["manifest_sha256"])
    check(audit["status"] == "intact", audit)
    return root / name


def arithmetic(root):
    src = root / "fees.py"
    src.write_text("def fee(n): return n * 3 + 7\n")
    cli(root, "translate", src, "draft")
    proof = cli(root, "prove", "draft", "--min", "-500", "--max", "500")
    check(proof["status"] == "proved", proof)
    report = cli(root, "verify", "draft", "--target", "both", "--min", "-500", "--max", "500",
                 "--fresh", "4", "--seed", "8")
    check(report["verified_samples"] == 36 and report["targets"] == ["native", "wasm"], report)
    for target in ("native", "wasm"):
        out = detached(root, target, target)
        if target == "native":
            command = [sys.executable, "-B", "-c", "import native; print(native.exports['port_fee'](-4))"]
        else:
            command = ["node", "--input-type=module", "-e",
                       "import port from './bridge.mjs'; console.log(port.port_fee(-4))"]
        answer = subprocess.check_output(command, cwd=out, timeout=30,
                                         env=dict(os.environ, BA_TARGET=target))
        check(answer.strip() == b"-5", answer)
    mutant = cli(root, "mutate", "draft", "--limit", "1")
    check(mutant["detected"] == 1 and not mutant["inconclusive"], mutant)
    path = root / "draft/port/port.blood"
    initial = path.read_bytes()
    wrong = initial.replace(b"7i32", b"8i32")
    check(initial != wrong, "missing literal in fee")
    path.write_bytes(wrong)
    failure = cli(root, "prove", "draft", code=1)
    check(failure["status"] == "counterexample", failure)
    check(cli(root, "verify", "draft", code=1)["status"] == "mismatch", "regression")
    path.write_bytes(initial)
    check(cli(root, "verify", "draft")["status"] == "sampled", "repaired program")
    src.write_text("def fee(n): return n * 3 + 9\n")
    report = cli(root, "sync", "draft", "--out", "fresh")
    check(report["status"] == "written" and path.read_bytes() == initial, report)
    check(cli(root, "prove", "fresh")["status"] == "proved", "updated fee")


def guarded_return(root):
    """A one-in-2**32 error must turn into a real, replayable regression."""
    (root / "rates.py").write_text("def charge(n):\n    if n < 1000003:\n        return 9\n    return 23\n")
    cli(root, "translate", "rates.py", "draft", "--target", "both")
    args = ("prove", "draft", "--min", "-2147483648", "--max", "2147483647")
    path = root / "draft/port/port.blood"
    initial = path.read_text()
    check(initial.count(" < ") == 1, "expected an exclusive threshold")
    path.write_text(initial.replace(" < ", " <= "))
    failure = cli(root, *args, "--case-out", "edge.jsonl", code=1)
    case = {"function": "charge", "inputs": [[1000003]]}
    check(failure["status"] == "counterexample" and failure["case"] == case
          and json.loads((root / "edge.jsonl").read_text()) == case, failure)
    replay = ["verify", "--target", "both", "--cases", "edge.jsonl", "draft"]
    check(failure["next"] == {"argv": ["blood-anything", *replay, "--agent"], "runs_code": True}, failure)
    mismatch = cli(root, *replay, "--budget", "0", code=1)
    check(mismatch["status"] == "mismatch" and (root / mismatch["regression"]).is_file(), mismatch)
    path.write_text(initial)
    check(cli(root, *args)["status"] == "proved", "guard repair failed")
    fixed = cli(root, "verify", "draft")
    check(fixed["status"] == "sampled" and fixed["targets"] == ["native", "wasm"], fixed)
    check((root / mismatch["regression"]).is_file(), "lost saved regression")


def module(root):
    (root / "meter.rs").write_text(RUST)
    cli(root, "translate", "meter.rs", "draft", "--strict")
    report = cli(root, "verify", "draft", "--count", "12", "--target", "both")
    check(report["exports"] == 5 and report["kind"] == "module" and report["verified_samples"] > 24, report)
    for state in (cli(root, "status", "draft"), cli(root, "audit", "--plan", "draft/blood-anything.json")):
        check(state["verified_samples"] == report["verified_samples"], state)
    for target in ("native", "wasm"):
        out = detached(root, target, target)
        command = ([str(out / "app")] if target == "native" else
                   ["node", "--disable-warning=ExperimentalWarning", "wasi.mjs"])
        result = subprocess.check_output(command, cwd=out, input=b"1 10 4 -7\n", timeout=30)
        check(result == b"Meter__record () self Meter units= i64 3 visits= u64 5\n", result)


def edited_helpers(root):
    """Compile exactly the last package returned by one Rust editor stream."""
    first = """fn discount(x:i64)->i64 { x - 4 }
pub fn net(x:i64)->i64 { discount(x) + 3 }
pub fn due(x:i64)->i64 { net(x) * 2 }
pub fn tax(x:i64)->i64 { x + 1 }
"""
    second = first.replace("x - 4", "x - 8")
    final = second.replace("net(x) * 2", "net(x) + tax(x)")
    stream = "".join(json.dumps(dict(id=i, language="rust", source=s)) + "\n"
                     for i, s in enumerate((first, second, final)))
    replies = subprocess.check_output([ROOT / "bin/blood-anything", "serve"], cwd=root,
                                      input=stream.encode(), timeout=120).splitlines()
    outputs = [json.loads(reply)["result"]["code"] for reply in replies]
    check(len(outputs) == len({output["port.blood"] for output in outputs}) == 3, "missing Rust edit")
    (root / "snippet.rs").write_text(final)
    report = cli(root, "translate", "snippet.rs", "draft", "--strict")
    port = root / "draft/port"
    check({p.name: p.read_text() for p in port.iterdir()} == outputs[-1], "stale incremental package")
    verified = cli(root, "verify", "draft", "--count", "8", "--target", "both")
    check(report["exports"] == 3 and verified["verified_samples"] == 24, verified)


def local_bindings(root):
    """Select internal helpers without editing the modules or changing their public exports."""
    src = root / "src"
    src.mkdir()
    sources = {
        "rate.mjs": "export const tax = n => n + 2;\n",
        "cart.mjs": "import {tax} from './rate.mjs';\nfunction cost(n) { return tax(n * 3); }\n",
        "level.mts": "const tier = (n: number): number => n < 0 ? 0 : n + 1;\n",
        "factor.cjs": "function scale(n) { return n * 2; }\n",
    }
    for name, source in sources.items():
        (src / name).write_text(source)
    flags = [v for name in ("cost", "tier", "scale") for v in ("-f", name)]
    report = cli(root, "translate", "src", "draft", *flags, "--strict", "--verify",
                 "--target", "both", "--count", "9")
    check((report["emitted"], report["exports"], report["verified_samples"]) == (4, 3, 27), report)
    check(cli(root, "status", "draft")["status"] == "sampled", "private draft evidence")
    check({f.name: f.read_text() for f in src.iterdir()} == sources, "original modules changed")
    (src / "rate.mjs").write_text(sources["rate.mjs"].replace("+ 2", "+ 3"))
    check(cli(root, "status", "draft")["status"] == "stale", "missed a changed JS dependency")


def selected_local(root):
    """A blocked public result must not hide a measured, replayable helper."""
    from blood_anything.command import draft_hot_module
    from blood_anything.profile import inventory, rank

    sources = {
        "app.mjs": "import {report} from './cart.mjs';\nconsole.log(report(8));\n",
        "cart.mjs": ("import {tax} from './rate.mjs';\nfunction cost(n) { return tax(n * 3); }\n"
                     "export function report(n) { return {value: cost(n)}; }\n"),
        "rate.mjs": "export const tax = n => n + 2;\n",
    }
    for name, source in sources.items():
        (root / name).write_text(source)
    # Keep frame selection reproducible even on machines too fast to sample this call.
    repo = inventory(root)
    nodes = {name: dict(name=name, file="cart.mjs", line=line, calls=1, ms=ms)
             for name, line, ms in [("report", 3, 60), ("cost", 2, 35)]}
    report = dict(inventory=repo, nodes=nodes, edges=[], notes=[],
                  candidates=rank(nodes, {}, 100, repo["files"]))
    draft_hot_module(report, root, root / ".blood-anything", ["node", "app.mjs"])
    draft = report["draft"]
    check(draft.get("local_binding") and draft["function"] == "cost"
          and (draft["emitted"], draft["exports"]) == (2, 1), draft)
    result = cli(root, "verify", draft["directory"], "--target", "both", "--count", "9")
    check(result["verified_samples"] == 9 and result["targets"] == ["native", "wasm"], result)
    check(all((root / k).read_text() == v for k, v in sources.items()), "profiled modules changed")
    (root / "rate.mjs").write_text(sources["rate.mjs"].replace("+ 2", "+ 3"))
    check(cli(root, "status", draft["directory"])["status"] == "stale", "upstream change missed")


def predicates(root):
    """Single build across Python, JavaScript and TypeScript callers."""
    src = root / "src"
    src.mkdir()
    (src / "packets.py").write_text("""def has_zero(data: bytes):
    return any(b == 0 for b in data)

def printable(data: bytes):
    return all(32 <= b < 127 for b in data)

def digits(s: str):
    return all('0' <= c <= '9' for c in s)

def stops(n: int):
    return any(i == 0 or 10 // (i - 1) > 0 for i in range(n))

def above(data: bytes, cutoff: int):
    return any(b > cutoff for b in data if b != 255)
""")
    (src / "order.mjs").write_text("""export const hasZero = data => data.some(x => x === 0);
export const ascending = data => data.every((x, i) => i === 0 || x >= data[i - 1]);
""")
    (src / "ranges.ts").write_text("""export const inRange = (data: Uint8Array, lo: number, hi: number): boolean =>
    data.every((x: number): boolean => x >= lo && x <= hi);
""")
    report = cli(root, "translate", "src", "draft", "--strict", "--verify", "--count", "12", "--target", "both")
    check(report["verified_samples"] == 96 and report["exports"] == 8, report)


def records(root):
    (root / "state.rs").write_text("""pub struct State { pub hits: i64, pub visits: u64, pub active: bool }

impl State {
    pub fn bump(self, delta: i64) -> Self {
        Self { hits: self.hits.wrapping_add(delta), ..self }
    }
    pub fn disable(&self) -> Self { Self { active: false, ..*self } }
}

pub fn update(old: State, visits: u64) -> State { State { visits, ..old } }
""")
    report = cli(root, "translate", "state.rs", "draft", "--strict", "--verify", "--count", "12", "--target", "both")
    check(report["kind"] == "module" and report["exports"] == 3 and report["verified_samples"] >= 36, report)


def tuples(root):
    """Exercise signed wraparound and nested tuple receivers on both targets."""
    (root / "quotes.rs").write_text(QUOTES)
    (root / "cases.jsonl").write_text("".join(json.dumps(row) + "\n" for row in QUOTE_CASES))
    report = cli(root, "translate", "quotes.rs", "draft", "--strict", "--verify",
                 "--cases", "cases.jsonl", "--target", "both")
    check(report["exports"] == len(QUOTE_CASES) and report["kind"] == "module"
          and report["verified_samples"] == sum(len(row["inputs"]) for row in QUOTE_CASES), report)


def builders(root):
    """Consuming builders change a copy. Only &mut self changes the observed argument."""
    (root / "quote.rs").write_text(BUILDER)
    names = ["Quote__adjust", "Quote__with_fee", "checkout", "changed"]
    calls = [[dict(cents=cents, active=active), fee] for cents, active, fee in
             ((0, False, 9), (12, True, -20), (2**63 - 1, False, 1), (-2**63, True, 2**63 - 1))]
    rows = [dict(function=name, inputs=calls) for name in names]
    (root / "cases.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    report = cli(root, "translate", "quote.rs", "draft", "--strict", "--verify",
                 "--cases", "cases.jsonl", "--target", "both")
    check(report["exports"] == 4 and report["verified_samples"] == 16, report)


def sequences(root):
    """Check Python code points, Go offsets and indexed Rust bytes in one package."""
    src = root / "src"
    src.mkdir()
    (src / "weights.py").write_text("""def weighted_cutoff(data: bytes, cutoff: int):
    return sum((i + 1) * b for i, b in enumerate(data) if b >= cutoff if b != 255)

def digits(text: str):
    return sum('0' <= c <= '9' for c in text)

def quota(n, k):
    return sum(i * k for i in range(n) if i % 7 < k)
""")
    (src / "metrics.go").write_text("""package metrics
func Window(n int) int {
    a, b, c := 0, 1, 1
    for i := 0; i < n; i++ { a, b, c = b, c, a+b+c }
    return a
}
func Offsets(s string) int { total := 0; for i := range s { total += i }; return total }
func Count(s string) int { n := 0; for range s { n++ }; return n }
func SumOdd(s string) int {
    n := 0
    for i, _ := range s { if i % 2 == 0 { continue }; n += i }
    return n
}
""")
    (src / "indexed.rs").write_text(INDEXED)
    texts = [[s] for s in ("", "ab", "λ2", "🙂a", "aλ🙂b", "e\u0301x", "\0α\u0301🙂", "05٣９")]
    data = [[xs] for xs in ([], [58], [0, 58, 255], [255, 0, 16], list(range(256)))]
    batches = dict(position=data, weighted=data, text_weight=texts,
                   weighted_cutoff=[[[], -3], [[0, 128, 254, 255, 3], 2], [list(range(256)), 22]],
                   quota=[[-2, 1], [0, 0], [21, 3], [240, 7]],
                   Window=[[n] for n in (-1, 0, 1, 3, 6, 10)])
    batches.update(dict.fromkeys(("digits", "Offsets", "Count", "SumOdd"), texts))
    (root / "cases.jsonl").write_text("".join(json.dumps(dict(function=k, inputs=v)) + "\n"
                                              for k, v in batches.items()))
    report = cli(root, "translate", "src", "draft", "--strict", "--verify",
                 "--cases", "cases.jsonl", "--target", "both")
    check(report["exports"] == len(batches) and report["verified_samples"] == sum(map(len, batches.values())), report)


def rust_caller(root):
    """The library is correct and the source test passes even through a faulty binding."""
    from copy import deepcopy
    from shutil import copyfile
    from blood_anything.core import Problem, file_hash
    from blood_anything.rust_tests import run_native
    from blood_anything.session import Session

    source = root / "shop.rs"
    original = """#![deny(warnings)]
pub fn charge(mut n: i32) -> i32 {
    if n >= 1000 { n -= 5; }
    n
}

#[test] fn bulk_order() { assert!(charge(1000) > 0); }
"""
    source.write_text(original)
    options = ["translate", "shop.rs", "draft", "-f", "charge", "--strict", "--verify", "--rust-tests",
               "--target", "both"]
    report = cli(root, *options)
    check(report["targets"] == ["native", "wasm"] and report["rust_tests"]["native_calls"] == 1
          and report["rust_tests"]["runs"] == 2, report)
    session = Session.from_path(root / "draft/blood-anything.json", read_only=True)
    evidence = session.audit()
    build = session.root / evidence["directory"]
    # Exercise the documented Rust client with the detached bundle, outside the draft.
    bundle = detached(root, "bundle", "native")
    (root / "order.rs").write_text('''#[path = "bundle/bridge.rs"]
mod bridge;

fn main() {
    assert_eq!(bridge::call_port_charge(1000), Ok(995));
}
''')
    subprocess.run(["rustc", "--edition=2021", "order.rs", "-L", "native=bundle", "-o", "order"],
                   cwd=root, check=True, timeout=180)
    subprocess.run([root / "order"], cwd=root, check=True, timeout=30,
                   env=dict(os.environ, LD_LIBRARY_PATH=str(bundle), DYLD_LIBRARY_PATH=str(bundle)))
    check(cli(root, "audit", "--export", bundle)["status"] == "intact", "bundle changed")
    print("Ran the detached Rust client through the exported bridge.")
    altered = root / "broken-bridge"
    altered.mkdir()
    library = evidence["build"]["native"]["file"]
    copyfile(build / library, altered / library)
    bridge = altered / "bridge.rs"
    binding = (build / "bridge.rs").read_text()
    check(binding.count("Ok(result)") == 1, "expected one bound function")
    bridge.write_text(binding.replace("Ok(result)", "Ok(result + 1)"))
    # Bind this negative control to its own bytes so it must fail on a
    # wrong returned value, even though both 995 and 996 are positive.
    trial = deepcopy(evidence)
    trial["build"]["artifacts"]["bridge.rs"] = file_hash(bridge)
    try:
        run_native(session, trial, altered)
    except Problem as exc:
        check("unexpected value on call 1 to charge" in str(exc), str(exc))
    else:
        raise SystemExit("a positive but incorrect return escaped the Rust test")
    check(session.audit() == evidence and source.read_text() == original, "original trial changed")
    print("Caught a wrong Rust bridge return (996 instead of 995) even though the assertion passed.")


def generics(root):
    (root / "generic.rs").write_text(EXAMPLE)
    flags = [v for name in FUNCTIONS for v in ("-f", name)]
    report = cli(root, "translate", "generic.rs", "draft", *flags, "--strict", "--verify",
                 "--min", "-255", "--max", "255", "--target", "both")
    check((report["emitted"], report["exports"], report["verified_samples"]) == (4, 4, 128), report)


def slices(root):
    """Replay the same extreme i64 values through borrowed and by-value loops."""
    loops = [("x in xs", "*x"), ("&x in xs.iter()", "x"), ("x in xs.iter()", "*x"),
             ("x in xs.into_iter()", "*x"), ("x in xs.iter().copied()", "x"),
             ("x in xs.iter().cloned()", "x"), ("x in xs.into_iter().copied()", "x")]
    inputs = [[xs] for xs in ([], [0], [-5, 8, 1], [2**63-1, 1], [-2**63, -1], [-2**63, 2**63-1])]
    source, cases = [], []
    for i, (binding, item) in enumerate(loops):
        source.append(f"""pub fn sum{i}(xs: &[i64]) -> i64 {{
    let mut n: i64 = 0;
    for {binding} {{ n = n.wrapping_add({item}); }}
    n
}}
""")
        cases.append(json.dumps(dict(function=f"sum{i}", inputs=inputs)))
    (root / "slices.rs").write_text("".join(source))
    (root / "calls.jsonl").write_text("\n".join(cases) + "\n")
    report = cli(root, "translate", "slices.rs", "draft", "--strict", "--verify",
                 "--cases", "calls.jsonl", "--target", "both")
    check(report["exports"] == len(loops) and report["verified_samples"] == len(inputs) * len(loops), report)


def workspace(root):
    files = {**WORKSPACE,
             "unit/src/lib.rs": "pub fn price(x:i32)->i32 { x*2 }\npub fn tax(x:i32)->i32 { x+1 }\n",
             "rates/src/lib.rs": "use unit_cost::{price, tax as levy,};\n"
                                 "pub fn adjust(x:i32)->i32 { price(x) + levy(x) }\n"}
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
    report = cli(root, "translate", "Cargo.toml", "draft", "-f", "total", "--strict", "--verify",
                 "--target", "both")
    check((report["emitted"], report["exports"], report["verified_samples"]) == (4, 1, 32), report)
    path = root / "unit/Cargo.toml"
    path.write_text(path.read_text() + "\n# changed\n")
    check(cli(root, "status", "draft")["status"] == "stale", "manifest drift")


def shell(root):
    (root / "maths.sh").write_text(BASH)
    report = cli(root, "translate", "maths.sh", "draft", "--verify", "--strict", "--target", "both")
    check(report["exports"] == 5 and report["verified_samples"] == 160, report)


def upgrade(root, against):
    """Exercise two callers, two compiler builds, a damaged artifact and a bad edit."""
    src = root / "src"
    src.mkdir()
    (src / "costs.py").write_text("def subtotal(count, price): return count * price + 2\n")
    (src / "carts.mjs").write_text("export function total(q, unit) { return q * unit + 3; }\n")
    cli(root, "translate", "src", "draft", "--strict")
    args = ["verify", "draft", "--against", against]
    result = cli(root, *args, "--target", "both", "--count", "9")
    check(result["verified_samples"] == 18 and result["targets"] == ["native", "wasm"]
          and len(result["compilers"]) == 2, result)
    check(cli(root, "status", "draft")["compilers"] == result["compilers"], result)
    draft = root / "draft"
    records = json.loads((draft / "translation.json").read_bytes())["files"]
    pairs = []
    for record in records:
        path = (draft / record["evidence"]).with_name("compilers.json")
        runs = json.loads(path.read_bytes())["data"]["runs"]
        check(runs[0]["trace"] == runs[1]["trace"], "different inputs across compilers")
        pairs.append([r["directory"] for r in runs])
    check(len(pairs) == 2 and pairs[0] == pairs[1] and len(set(pairs[0])) == 2, pairs)
    reference = draft / pairs[0][0] / "port.wasm"
    missing = reference.with_suffix(".saved")
    reference.rename(missing)
    check(cli(root, "status", "draft")["status"] == "stale", "missing old artifact ignored")
    missing.rename(reference)
    source = draft / "port" / next(r["output"] for r in records if r["language"] == "python")
    before = source.read_text()
    check(before.count("+ 2i32") == 1, "unexpected subtotal emission")
    source.write_text(before.replace("+ 2i32", "+ 4i32"))
    bad = cli(root, *args, "--budget", "0", code=1)
    check(bad["stage"] == "reference-failed" and (root / bad["regression"]).is_file()
          and "--against" in bad["next"]["argv"], bad)
    check(cli(root, "status", "draft")["status"] == "mismatch", "lost the reference mismatch")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--against"]:
        check(len(sys.argv) == 3, "usage: check_migration.py --against PATH|previous")
        with TemporaryDirectory(prefix="ba-upgrade-") as directory:
            against = sys.argv[2]
            if "/" in against:
                against = str(Path(against).absolute())
            upgrade(Path(directory).resolve(), against)
        print("Passed two-compiler draft replay, artifact checks and reference mismatch")
        raise SystemExit(0)
    for test in (arithmetic, module, generics, rust_caller, workspace, shell, predicates, records, tuples, slices,
                 local_bindings, selected_local, edited_helpers, guarded_return, builders, sequences):
        if len(sys.argv) == 1 or test.__name__ in sys.argv[1:]:
            with TemporaryDirectory(prefix="ba-check-") as directory:
                test(Path(directory).resolve())
                if test is rust_caller:
                    print("Passed Rust input replay on both targets and caller substitution on native", flush=True)
                else:
                    print(f"Passed {test.__name__} on native and WebAssembly", flush=True)
