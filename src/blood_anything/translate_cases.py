"""Deterministic positional requests for translated functions."""
from __future__ import annotations

from itertools import product
import math
import random

from .core import LIMIT, Problem, require, wire
from .runtime.call import BOUNDS as _INTS, SAFE as _SAFE, arguments


_TEXT_KINDS = {"str", "utf8", "utf16"}
_BYTES = (b"", b"\xff", b"\0", b"\0\x7f\x80\xff\0", b"\xff" * 32, bytes(range(256)))
# Paired probes distinguish Python code points from UTF-8 bytes, UTF-16 units
# and normalized text. Keep related strings close enough to catch one bad edit.
_TEXT, _OTHER_TEXT = zip(
    ("", ""), ("a", "a"), ("\0", ""), ("a\0b", "ab"),
    ("é", "e\u0301"), ("e\u0301", "é"), ("😀", "😀x"), (" \t\r\n", "\n"),
    ("\U00010061", "a"), ("\ud7ff\ue000\U0010ffff", "\ud7ff\ue000"),
    ("x" * 31, "x" * 32), ("x" * 32, "x" * 33), ("x" * 64, "x" * 63),
)


def input_hints(batches, *, defer_width=False) -> dict[str, list[str]]:
    """Infer parameter kinds across every row for each dynamically typed export."""
    if batches is None:
        return {}
    require(isinstance(batches, (tuple, list)) and batches, "expected nonempty JSONL call batches")
    hints = {}
    kinds = {int: "i32", bool: "bool", float: "f64", str: "str", list: "bytes"}
    for index, batch in enumerate(batches, 1):
        require(isinstance(batch, dict) and set(batch) == {"function", "inputs"}
                and isinstance(batch["function"], str) and batch["function"].strip()
                and isinstance(batch["inputs"], list) and batch["inputs"],
                f"batch {index}: expected a function name and nonempty inputs")
        name = batch["function"]
        for number, row in enumerate(batch["inputs"], 1):
            where = f"{name} batch {index} row {number}"
            require(isinstance(row, list) and len(row) <= 256,
                    f"{where}: expected an array of at most 256 arguments")
            params = hints.setdefault(name, [None] * len(row))
            require(len(row) == len(params), f"{where}: expected {len(params)} arguments")
            for i, value in enumerate(row):
                kind = kinds.get(type(value))
                require(kind, f"{where} argument {i+1}: expected a scalar, byte array or string array")
                if isinstance(value, list):
                    if not value:
                        kind = "array"
                    elif isinstance(value[0], str):
                        kind = "strings"
                    if params[i] == "array" or kind == "array" and params[i] in ("bytes", "strings"):
                        kind = kind if params[i] == "array" else params[i]
                        params[i] = kind
                if params[i] and params[i] != kind:
                    require({params[i], kind} == {"i32", "f64"},
                            f"{where} argument {i+1}: inconsistent types {params[i]} and {kind}")
                    kind = "f64"
                params[i] = kind
    for name, params in hints.items():
        hints[name] = ["bytes" if kind == "array" else kind for kind in params]
    # Check values after promotion. An integer may fit f64 but exceed i32,
    # and the answer must not depend on which batch contained the float.
    for index, batch in enumerate(batches, 1):
        name = batch["function"]
        for number, row in enumerate(batch["inputs"], 1):
            try:
                # Declarations can widen integers. Check exact widths once resolved.
                signature = ["i64" if defer_width and t == "i32" else t for t in hints[name]]
                arguments(signature, row)
            except (ValueError, TypeError) as error:
                raise Problem(f"{name} batch {index} row {number}: {error}") from error
    return hints


def _domain(kind, low, high, count):
    """Return boundary probes and, where feasible, a discrete sampling grid."""
    if kind == "bool":
        return (False, True), (False, True)
    if kind == "bytes":
        return _BYTES, None
    if kind == "strings":
        return ([], [""], ["", "x", "", "x"], ["é", "e\u0301", "🙂", "\0"], [" ", "\n", "中"]), None
    if kind in _TEXT_KINDS:
        return _TEXT, None
    if kind == "f64":
        edges = [v for v in (float(low), float(high), 0.0, -0.0, 0.5, -0.5, 1.0, -1.0,
                             low + 0.5, high - 0.5) if low <= v <= high]
        # Near 2**53 even a nonempty interval may have very few distinct doubles.
        if high - low <= 2 * count * max(math.ulp(low), math.ulp(high)):
            grid = [float(low)]
            while grid[-1] < high:
                grid.append(math.nextafter(grid[-1], math.inf))
            if low == high == 0:
                grid.append(-0.0)
            return edges, grid
        return edges, None
    require(kind in _INTS, f"unsupported parameter type {kind!r}")
    start, stop = _INTS[kind]
    lo, hi = max(start, low), min(stop, high)
    require(lo <= hi, f"no {kind} values in [{low}, {high}], adjust the sample bounds")
    edges = [v for v in (lo, hi, 0, 1, -1, lo + 1, hi - 1, 127, 128, 255, 256)
             if lo <= v <= hi]
    return edges, range(lo, hi + 1)


def _candidates(params, count, rng, low, high):
    domains = {kind: _domain(kind, low, high, count) for kind in dict.fromkeys(params)}
    edges = [domains[k][0] for k in params]
    text_columns = [i for i, kind in enumerate(params) if kind in _TEXT_KINDS]
    for column in text_columns[1::2]:
        edges[column] = _OTHER_TEXT
    grids = [domains[k][1] for k in params]
    finite = None not in grids
    if finite and math.prod(map(len, grids)) <= count:
        yield from product(*grids)  # A zero-argument function has a single empty row.
        return
    for i in range(max(map(len, edges))):
        yield [xs[i % len(xs)] for xs in edges]
        if i == 1 and len(params) > 1:
            for j in (0, 1):
                yield [xs[(k + j) % 2] for k, xs in enumerate(edges)]
    def draw(kind, grid):
        if grid is not None:
            return rng.choice(grid)
        if kind == "strings":
            return rng.choices(_TEXT, k=rng.randint(2, 12))
        if kind == "bytes":
            return rng.randbytes(rng.randint(1, 64))
        if kind in _TEXT_KINDS:
            return "".join(rng.choices("aAbc09 \t\n\0é\u0301文😀", k=rng.randint(1, 64)))
        return rng.uniform(low, high)

    for _ in range(4 * count):
        yield [draw(kind, grid) for kind, grid in zip(params, grids)]
    # Fill the last gaps of an almost exhausted grid without unbounded retries.
    require(finite, "could not draw enough distinct rows, widen the sample bounds")
    yield from product(*(grid[:count] for grid in grids))


def cases(functions: dict[str, dict], count: int, seed: int, low: int, high: int, *, exclude=None) -> list[dict]:
    """Generate up to count distinct rows per function within inclusive bounds."""
    require(type(count) is int and 1 <= count <= 10000, "sample count must be 1..10000")
    require(type(seed) is int, "seed must be an integer")
    require(type(low) is type(high) is int and -_SAFE <= low <= high <= _SAFE,
            "sample bounds must be ordered JSON-safe integers")
    require(isinstance(functions, dict) and 1 <= len(functions) <= 10000,
            "expected 1..10000 functions to sample")
    batches = []
    size = 2
    for name, spec in functions.items():
        require(isinstance(name, str) and name and isinstance(spec, dict), "invalid function spec")
        params = spec.get("params")
        require(isinstance(params, list) and len(params) <= 256 and all(isinstance(k, str) for k in params),
                f"{name} requires a list of at most 256 parameter types")
        batch = {"function": name, "inputs": []}
        size += len(wire(batch)) + bool(batches)
        seen = set((exclude or {}).get(name, ()))
        total = count + len(seen)
        for values in _candidates(params, total, random.Random(f"{seed}:{name}"), low, high):
            row = [list(v) if isinstance(v, bytes) else v for v in values]
            encoded = wire(row)  # Distinguish signed zero.
            if encoded in seen:
                continue
            size += len(encoded) + bool(seen)
            require(size <= LIMIT, "sample batches exceed the byte limit, reduce the sample count")
            seen.add(encoded)
            batch["inputs"].append(row)
            if len(batch["inputs"]) == count:
                break
        if exclude is not None:
            require(len(batch["inputs"]) == count,
                    f"{name} has too few unseen rows for --fresh {count}. "
                    "Reduce --fresh or translate with wider valid bounds.")
        batches.append(batch)
    return batches


def valid_batch(value, domain):
    """Apply the same argument validation as the actual translation adapter."""
    if (not isinstance(value, dict) or set(value) != {"function", "inputs"} or
            not isinstance(value["function"], str) or not isinstance(value["inputs"], list)
            or not value["inputs"]):
        return False
    params = domain["functions"].get(value["function"])
    if not isinstance(params, list):
        return False
    try:
        for row in value["inputs"]:
            args = arguments(params, row)
            if any(type(x) in (int, float) and not domain["min"] <= x <= domain["max"] for x in args):
                return False
    except (ValueError, TypeError):
        return False
    return True


def fresh_batches(domain, count, seed, corpus):
    """Exclude individual argument rows even when their enclosing batches differ."""
    signatures = domain.get("functions")
    require(isinstance(signatures, dict) and signatures, "missing function signatures")
    prior = {name: set() for name in signatures}
    for batch in corpus:
        require(isinstance(batch, dict) and batch.get("function") in prior
                and isinstance(batch.get("inputs"), list), "expected recorded argument batches")
        prior[batch["function"]].update(wire(row) for row in batch["inputs"])
    functions = {name: {"params": params} for name, params in signatures.items()}
    return cases(functions, count, seed, domain["min"], domain["max"], exclude=prior)
