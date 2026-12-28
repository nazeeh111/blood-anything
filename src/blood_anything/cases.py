"""Bounded input grammars, deterministic edge probes and failure-preserving reduction."""
from __future__ import annotations

import itertools
import random

from .core import Problem, b64, key, require, un64, wire


def _bounds(spec, low, high):
    lo, hi = spec.get("min", low), spec.get("max", high)
    require(type(lo) is type(hi) is int and low <= lo <= hi <= high, "invalid domain bounds")
    return lo, hi


def _integer(lo, hi, index, rng):
    edges = [x for x in (lo, hi, 0, 1, -1, lo + 1, hi - 1, 127, 128, 255, 256,
                          2**31 - 1, 2**31) if lo <= x <= hi]
    return edges[index] if index < len(edges) else rng.randint(lo, hi)


def draw(spec, rng, index, budget):
    require(isinstance(spec, dict), "each domain needs a type")
    budget[0] -= 1
    require(budget[0] >= 0, "generated case exceeds node budget")
    kind = spec.get("type")
    if kind == "int":
        lo, hi = _bounds(spec, -(2**53 - 1), 2**53 - 1)
        return _integer(lo, hi, index, rng)
    if kind == "choice":
        values = spec.get("values")
        require(isinstance(values, list) and values, "choice requires values")
        return values[index] if index < len(values) else rng.choice(values)
    if kind == "bool":
        return bool(index) if index < 2 else rng.choice([True, False])
    if kind == "tuple":
        items = spec.get("items")
        require(isinstance(items, list), "tuple requires an items array")
        return [draw(sub, rng, index + (i if index >= 2 else 0), budget)
                for i, sub in enumerate(items)]
    if kind == "object":
        fields = spec.get("fields")
        require(isinstance(fields, dict), "object requires fields")
        return {k: draw(fields[k], rng, index + (i if index >= 2 else 0), budget)
                for i, k in enumerate(sorted(fields))}
    if kind in ("list", "text"):
        lo, hi = _bounds(spec, 0, 4096)
        n = _integer(lo, hi, index, rng)
        if kind == "text":
            alphabet = spec.get("alphabet", "aA0, \u0000\néßΩ雪🚀\u0301")
            require(isinstance(alphabet, str) and alphabet, "expected a nonempty text alphabet")
            budget[0] -= n
            require(budget[0] >= 0, "generated text exceeds node budget")
            if index < 4:
                return alphabet[index % len(alphabet)] * n
            return "".join(rng.choices(alphabet, k=n))
        return [draw(spec["items"], rng, index + i, budget) for i in range(n)]
    raise Problem(f"unknown generator type {kind!r}")


def generate(domain, count, seed, corpus):
    require(type(count) is int and 0 <= count <= 10000, "fresh count must be 0..10000")
    require(type(seed) is int, "seed must be an integer")
    if not count:
        return []
    require(isinstance(domain, dict), "fresh inputs require a JSON domain in the plan")
    if domain.get("type") == "calls":
        from .translate_cases import fresh_batches
        return fresh_batches(domain, count, seed, corpus)
    rng, seen, cases = random.Random(seed), {key(v) for v in corpus}, []
    for i in range(100 + count * 8):
        value = draw(domain, rng, i, [65536])
        ident = key(value)
        if ident not in seen:
            seen.add(ident)
            cases.append(value)
            if len(cases) == count:
                break
    require(len(cases) == count,
            f"requested {count} fresh inputs but generated {len(cases)} distinct ones, reduce --fresh")
    return cases


def valid(value, spec):
    if not spec:
        return True
    kind = spec["type"]
    if kind == "calls":
        from .translate_cases import valid_batch
        return valid_batch(value, spec)
    if kind == "choice":
        return any(wire(v) == wire(value) for v in spec["values"])
    if kind == "int":
        return type(value) is int and spec.get("min", -(2**53 - 1)) <= value <= spec.get("max", 2**53 - 1)
    if kind == "bool":
        return type(value) is bool
    if kind == "tuple":
        return isinstance(value, list) and len(value) == len(spec["items"]) and all(
            valid(v, s) for v, s in zip(value, spec["items"]))
    if kind == "object":
        return isinstance(value, dict) and value.keys() == spec["fields"].keys() and all(
            valid(v, spec["fields"][k]) for k, v in value.items())
    if kind in ("list", "text"):
        if not isinstance(value, list if kind == "list" else str):
            return False
        if not spec.get("min", 0) <= len(value) <= spec.get("max", 4096):
            return False
        if kind == "text":
            return "alphabet" not in spec or all(c in spec["alphabet"] for c in value)
        return all(valid(item, spec["items"]) for item in value)
    raise Problem(f"unknown generator type {kind!r}")


def reductions(value):
    if isinstance(value, dict):
        # Retain record shape. Dropping a required field often creates unrelated failures.
        for name, child in sorted(value.items(), key=lambda kv: -len(wire(kv[1]))):
            for smaller in reductions(child):
                yield {**value, name: smaller}
    elif isinstance(value, (bytes, list, str)):
        n = len(value)
        if n:
            yield value[:0]
        if n > 1:
            yield value[:1]
            yield value[-1:]
        width = (n + 1) // 2
        while width:
            for start in range(0, n, width):
                yield value[:start] + value[start + width:]
            width //= 2
        if isinstance(value, list):
            for i, item in enumerate(value):
                for smaller in reductions(item):
                    yield value[:i] + [smaller] + value[i+1:]
    elif isinstance(value, bool):
        if value:
            yield False
    elif type(value) in (int, float) and value:
        yield type(value)(0)
        if abs(value) > 1:
            yield type(value)(1 if value > 0 else -1)
            half = abs(value) // 2
            yield half if value > 0 else -half


def _proposals(value, binary):
    if not binary:
        yield from reductions(value)
        return
    # A base64 character boundary need not be a byte boundary. Probe the actual
    # request, and never send invalid base64 during a binary reduction.
    data = un64(value["base64"])
    for shorter in reductions(data):
        yield {"base64": b64(shorter)}


def shrink(value, predicate, *, domain=None, budget=40, binary=False):
    require(type(budget) is int and 0 <= budget <= 2000, "shrink budget must be 0..2000")
    best, seen, probes = value, {key(value)}, 0
    while probes < budget:
        for candidate in itertools.islice(_proposals(best, binary), 4096):
            if domain and not valid(candidate, domain):
                continue
            ident = key(candidate)
            if ident in seen:
                continue
            seen.add(ident)
            probes += 1
            if predicate(candidate):
                best = candidate
                break
            if probes >= budget:
                break
        else:
            break
    return best, probes
