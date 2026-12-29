"""Replay Python text searches on both targets and check independent results."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from check_programs import run_json

SOURCE = r"""def prefix(s: str, t: str): return s.startswith(t)
def suffix(s: str, t: str): return s.endswith(t)
def same(s: str, t: str): return s == t
def contains(s: str, t: str): return t in s
def missing(s: str, t: str): return t not in s
def position(s: str, t: str): return s.find(t)
def occurrences(s: str, t: str): return s.count(t)
def words(s: str): return len(s.split())
def label(s: str): return s != '' and s.startswith('😀') and s.endswith('\0') and 'A' not in s
def score(s: str): return s.count("aa") + s.find("A") + s.count("")
def first(s: str): return s[0] == 'A' if s else False
def lookup(t: str): return '😀a\0😀a'.find(t)
"""

PAIRS = [
    ["", ""], ["", "a"], ["a", ""], ["abc", "abc"], ["aaa", "aa"], ["aaaaa", "aa"],
    ["ababa", "aba"], ["abc", "bc"], ["xy", "xyz"], ["ab", "ba"], ["A", "A"], ["\u4100\0", "A"],
    ["😀\0", ""], ["😀A\0", "A"], ["😀\u4100\0", "A"], ["😀a\0😀a", "😀a"], ["😀a\0😀a", "a\0"],
    ["😀a\0😀a", "\0"], ["\0\0\0", "\0\0"], ["é", "e\u0301"], ["e\u0301", "é"],
    ["e\u0301👩‍💻", "👩‍💻"], ["👩‍💻e\u0301", "\u0301"], ["\U0010ffff", "\U0010ffff"],
    ["a" * 600 + "A", "A"], ["😀" * 300, "😀"],
]


def probes():
    # Slicing enumerates aligned candidates, including the final empty suffix.
    hits = [[i for i in range(len(s) + 1) if s[i:i + len(t)] == t] for s, t in PAIRS]
    strings = [s for s, _ in PAIRS] + [
        " \t\n", "   a b\t\tc\n", "a\u200bb\ufeffc", "a\x1c\x1db\x1ec\x1fd",
        "a \u0085b\xa0c\u1680d\u2000e\u200af\u2028g\u2029h\u202fi\u205fj\u3000k",
    ]
    pairs = {
        "prefix": [0 in found for found in hits],
        "suffix": [len(s) - len(t) in found for (s, t), found in zip(PAIRS, hits)],
        "same": [list(s) == list(t) for s, t in PAIRS],
        "contains": [bool(found) for found in hits],
        "missing": [not found for found in hits],
        "position": [next(iter(found), -1) for found in hits],
        "occurrences": [len(re.findall(re.escape(t), s)) for s, t in PAIRS],
    }
    single = {
        "words": [len(re.findall(r"\S+", s)) for s in strings],
        "label": [s[:1] == "😀" and s[-1:] == "\0" and all(c != "A" for c in s) for s in strings],
        "score": [len(re.findall("aa", s)) + next((i for i, c in enumerate(s) if c == "A"), -1)
                  + len(s) + 1 for s in strings],
        "first": [s[:1] == "A" for s in strings],
    }
    lookup = [m.start() if (m := re.search(re.escape(t), "😀a\0😀a")) else -1 for _, t in PAIRS]
    rows = {name: PAIRS for name in pairs}
    rows.update({name: [[s] for s in strings] for name in single})
    rows["lookup"] = [[t] for _, t in PAIRS]
    return rows, {**pairs, **single, "lookup": lookup}


def exercise(root):
    env = {**os.environ, "BLOOD_DB": str(root / "db")}
    src, out, cases = root / "search.py", root / "draft", root / "cases.jsonl"
    src.write_text(SOURCE, encoding="utf-8")
    run_json(root, env, "translate", src, out, "--strict")
    rows, expected = probes()
    cases.write_text("".join(json.dumps({"function": k, "inputs": v}) + "\n" for k, v in rows.items()))
    doc = run_json(root, env, "verify", out, "--cases", cases, "--target", "both")
    if (doc["status"] != "sampled" or doc["verified_samples"] != sum(map(len, rows.values()))
            or doc["targets"] != ["native", "wasm"] or doc["sources"] != doc["verified_sources"]):
        raise ValueError("incomplete Python search replay")
    evidence = run_json(root, env, "audit", "--plan", out / doc["files"][0]["plan"])
    results = {row["input"]["function"]: row["expected"]["stdout"] for row in evidence["observations"]}
    for name, values in expected.items():
        if json.dumps(results[name]) != json.dumps(values):
            raise ValueError(f"{name} disagrees with independent expectations")
    print("PASS Python text search", doc["verified_samples"], doc["targets"])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="ba-search-") as tmp:
        exercise(Path(tmp))
