"""Fixed native translation challenge. Read third-party source from pinned checkouts.

Only seed rows are available during generation. An independent formula supplies
the expected value for every row, including 32 distinct probes per task.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from itertools import product
import json
from pathlib import Path
from random import Random
import re

if __package__:
    from .check_programs import ESM, PROGRAM, ROOT, WORKSPACE
else:
    from check_programs import ESM, PROGRAM, ROOT, WORKSPACE


@dataclass(frozen=True)
class Task:
    id: str
    group: str
    files: dict[str, bytes]
    source: str
    entry: str
    function: str | None
    types: str | None
    seed: list
    probe: list
    expected: list


def _task(name, group, files, source, function, seed, candidates, oracle, *, types=None, entry=None):
    probe = []
    for row in candidates:
        if row not in seed and row not in probe:
            probe.append(row)
            if len(probe) == 32:
                break
    if len(probe) != 32 or not seed:
        raise ValueError(f"insufficient distinct cases for {name}")
    data = {path: body.encode() if isinstance(body, str) else body for path, body in files.items()}
    expected = [oracle(row) if function is None else oracle(*row) for row in seed + probe]
    return Task(name, group, data, source, entry or source, function, types, seed, probe, expected)


def _reserve(stock, units, priority):
    if stock < 0:
        return {"err": "missing stock"}
    if units <= 0:
        return {"err": "invalid quantity"}
    if units > stock:
        return {"err": "out of stock"}
    if not priority and units > 10:
        return {"err": "quota"}
    return {"ok": stock - units}


def _output(value):
    return {"stdout": f"{value}\n", "stderr": "", "exit": 0}


def _shop(argv):
    account, coupon = (argv + ["", ""])[:2]
    free = account.startswith("VIP") or len(account.encode("utf-16-le")) >= 16 or coupon == "FREESHIP"
    return _output(0 if free else 795)


@lru_cache(None)
def _distance(a, b):
    if not a or not b:
        return len(a) + len(b)
    if a[-1] == b[-1]:
        return _distance(a[:-1], b[:-1])
    return 1 + min(_distance(a, b[:-1]), _distance(a[:-1], b), _distance(a[:-1], b[:-1]))


def _lucas(n):
    a, b = 2, 1
    for _ in range(n):
        a, b = b, a + b
    return a


LOOP = """int balance(int n, int offset) {
    int total = 0;
    for (int i = 0; i < n; ++i) {
        if (i % 3 == 1) continue;
        total += (i - offset) % 7;
    }
    return total;
}
"""


def _loop(n, offset):
    # C truncates toward zero, so negative dividends can give negative remainders.
    values = (i - offset for i in range(n) if i % 3 != 1)
    return sum(v - 7 * int(v / 7) for v in values)


def tasks(peer: Path, prepared: Path):
    """Use the peer release and scripts/upstream_functions.py's verified directory."""
    rng = Random(730)
    examples = peer / "examples"
    inventory = examples / "rust/inventory"
    rows = json.loads((inventory / "cases.json").read_bytes())
    stock = list(product((-2, 0, 1, 10, 11, 99), (-1, 0, 1, 10, 11, 12), (False, True)))
    rng.shuffle(stock)
    yield _task("reserve", "peer", {"reserve.rs": (inventory / "reserve.rs").read_bytes()},
                "reserve.rs", "reserve", rows, map(list, stock), _reserve)

    tests = (peer / "tests/node/translate-f64-vec.test.mjs").read_text()
    real, vector = re.findall(r"`(export function f\([^`]+)`", tests)[:2]
    yield _task("float", "peer", {"float.mjs": real}, "float.mjs", "f",
                [[-3.5], [0], [1.25], [5]], [[n / 16] for n in range(-19, 20)],
                lambda x: abs(x + 0.75) if x < 0 else 0.0, types="f64->f64")
    words = ("", "a", " ", "🙂", "e\u0301", "\n", "中")
    pairs = list(product(words, repeat=2))
    rng.shuffle(pairs)
    yield _task("vector", "peer", {"vector.mjs": vector}, "vector.mjs", "f",
                [[[]], [["a", "", "🙂"]], [[""]], [[" ", " "]]], [[["", a, "", b]] for a, b in pairs],
                lambda xs: list(filter(bool, xs)), types="Vec<str>->Vec<str>")

    shop = examples / "shop"
    commands = json.loads((shop / "commands.json").read_bytes())["cases"]
    args = product(("VIP", "vip", "", "abcdefg", "abcdefgh", "🙂🙂🙂a", "🙂🙂🙂ab", "🙂🙂🙂🙂", "x"),
                   ("", "freeship", "FREESHIP", "paid", " "))
    yield _task("shop", "peer", {f: (shop / f).read_bytes() for f in ("fees.mjs", "benefits.mts", "entry.mjs")},
                "entry.mjs", None, [c["args"] for c in commands], map(list, args), _shop)

    source = "levenshtein_distance.py"
    text = ("", "kitten", "sitting", "a🙂", "🙂a", "e\u0301", "é", "中", "🙂")
    yield _task("distance", "ours", {source: (ROOT / "examples/distance/upstream" / source).read_bytes()},
                source, "levenshtein_distance_optimized", [["", ""], ["aa", ""], ["a", "b"], ["ab", "ab"]],
                map(list, product(text, repeat=2)), _distance, types="str,str->i64")
    numbers = [[n] for n in range(-12, 30)]
    yield _task("workspace", "ours", WORKSPACE, "shop/src/lib.rs", "total", [[0], [1], [4], [6]],
                numbers, lambda n: n - (0 if n in (0, 1) else 1 if 2 <= n <= 5 else 2), entry="Cargo.toml")
    yield _task("esm", "ours", ESM, "cost.mjs", "charge", [[0], [1], [4], [6]],
                numbers, lambda n: n + 1 + int(n >= 4), types="i64->i64", entry=".")
    yield _task("fare", "ours", {"fare.py": PROGRAM}, "fare.py", None, ["-1\n", "0\n", "1\n", "2\n"],
                [f"{n}\n" for n in range(-7, 40)], lambda s: _output(100 + 25 * int(s) if int(s) > 0 else 0))

    def upstream(file):
        return {file: (prepared / file).read_bytes()}

    years = (-400, -100, -4, 0, 1, 4, 100, 400, 1600, 1700, 1800, 2004, 2100, 2400)
    yield _task("isleap", "external", upstream("calendar.py"), "calendar.py", "isleap",
                [[1900], [1996], [2000], [2001]], [[n] for n in (*years, *rng.sample(range(-4000, 4000), 32))],
                lambda y: y % 400 == 0 or (y % 4 == 0 and y % 100 != 0), types="i64->bool")
    yield _task("paeth", "external", upstream("paeth-predictor.cjs"), "paeth-predictor.cjs", "paethPredictor",
                [[0, 0, 0], [255, 0, 0], [1, 2, 3], [127, 128, 129]],
                [[0, 3, 1], [3, 0, 1], [255, 255, 255]] + [rng.sample(range(256), 3) for _ in range(32)],
                lambda a, b, c: min((a, b, c), key=lambda v: abs(a + b - c - v)), types="i64,i64,i64->i64")
    yield _task("lucas", "external", upstream("algorithms.rs"), "algorithms.rs", "dynamic_lucas_number",
                [[0], [1], [2], [10]], [[n] for n in range(41, 0, -1)], _lucas)
    yield _task("loop", "external", {"balance.c": LOOP}, "balance.c", "balance",
                [[0, 0], [1, 2], [3, 0], [15, -1]], map(list, product((1, 2, 3, 5, 10, 32, 58), (-11, -1, 0, 2, 7, 13))), _loop)

    prices = json.loads((examples / "cases.json").read_bytes())
    values = (-1, 0, 1, 4998, 4999, 5000, 5001, 5002, 10000, 2147483647, *rng.sample(range(2500, 7500), 10))
    for ext in ("py", "mjs", "mts", "rs", "go", "rb"):
        source = f"pricing.{ext}"
        yield _task(f"pricing-{ext}", "control", {source: (examples / source).read_bytes()},
                    source, "Shipping" if ext == "go" else "shipping", prices,
                    map(list, product(values, (True, False))),
                    lambda cents, member: 795 if cents < 5000 and not member else 0,
                    types="i64,bool->i64" if ext in ("mjs", "rb") else None)
