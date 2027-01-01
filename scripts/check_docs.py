#!/usr/bin/env python3
"""Fail when a local documentation link, version or public interface drifts."""
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import tomllib
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

from audit_comparison import TOOLS, audit, replay_timings, unique
from lifts import SOURCES
from toolchain import DEFAULT as COMPILER

ROOT = Path(__file__).resolve().parents[1]


def check(test, message):
    if not test:
        raise ValueError(message)


def slug(text):
    return re.sub(r"[^\w -]", "", text.lower()).replace(" ", "-")


def links():
    files = list(ROOT.glob("*.md")) + list((ROOT/"docs").glob("*.md"))
    files += [ROOT/"llms.txt", ROOT/"examples/pixelmatch/SCOPE.md"]
    count = 0
    for doc in files:
        body = doc.read_text()
        destinations = re.findall(r"\]\(([^() \n]+)\)", body)
        destinations += re.findall(r'<(?:img|a)\b[^>]*?\b(?:src|href)="([^"]+)"', body)
        for href in destinations:
            parsed = urlsplit(href)
            if parsed.scheme == "https":
                continue
            check(not parsed.scheme and not parsed.netloc, f"unexpected link {href}")
            path = (doc.parent/unquote(parsed.path)).resolve() if parsed.path else doc
            check(path.is_relative_to(ROOT) and path.exists(), f"{doc.name} missing {href}")
            if parsed.fragment:
                headings = re.findall(r"^#+\s+([^\n]+)",path.read_text(),re.M)
                check(unquote(parsed.fragment) in [slug(h) for h in headings], f"{doc.name} missing #{parsed.fragment}")
            count += 1
    return count


class Elements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        for k,v in attrs:
            if k == "id":
                check(v not in self.ids,"duplicate HTML id "+v)
                self.ids.add(v)
            if k in ("href", "src"):
                check(v.startswith("#"), "external browser resource")
                self.links.add(v[1:])


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))
    from blood_anything import __version__

    py=tomllib.loads((ROOT/"pyproject.toml").read_text())["project"]
    npm=json.loads((ROOT/"package.json").read_text())
    check(py["version"] == npm["version"] == __version__, "version mismatch")
    check(set(py["scripts"]) == set(npm["bin"]) == {"blood-anything"}, "launcher drift")
    html=(ROOT / "src/blood_anything/demo.html").read_text()
    check("@@STYLE@@" not in html and "<script type=\"module\">" in html, "unbuilt demo")
    page=Elements()
    page.feed(html)
    check(page.links <= page.ids,"unresolved DOM references")
    names=re.findall(r'\b(?:byId|text)\("([a-zA-Z0-9]+)"\s*[,)]', (ROOT/"demo/client.js").read_text())
    check(set(names) <= page.ids, "missing demo controls")
    guide = (ROOT/"docs/languages.md").read_text()
    for ext, source in SOURCES.items():
        check(source in guide and f"lift bill.{ext} calculate --min 2 --max 4 --out calc" in guide,
              f"the {ext} quick start differs from the test driver")
    runs = [json.loads((ROOT/"evidence"/file).read_text())["hosts"]
            for file in ("hosted.json", "repeat.json")]
    readme = (ROOT/"README.md").read_text()
    trials = json.loads((ROOT / "evidence/trials-0.0.30.json").read_bytes(), object_pairs_hook=unique)
    results_page = (ROOT / "docs/benchmarks.md").read_text()
    standalone = json.loads((ROOT / "evidence/command.json").read_bytes(), object_pairs_hook=unique)
    for host in standalone["hosts"]:
        trial = host["data"]
        system = "Linux" if trial["system"] == "Linux" else "macOS"
        large, small = trial["rows"]
        check(large["status"] == "prepared" and f"{large['n']:,}-character strings" in readme
              and f"{large['speedup']:.2f}× faster on {system}" in readme
              and (system != "macOS" or small["status"] == "kept" and "the Mac kept Python" in readme),
              "standalone command claim changed")
    systems = {h["application"]["system"]: h["application"] for h in trials["hosts"]}
    for label, row in systems["Linux"]["outputs"].items():
        cells = []
        for system in ("Linux", "Darwin"):
            app = systems[system]
            check(app["outputs"][label]["length"] == row["length"]
                  and app["outputs"][label]["calls"] == row["calls"], "application workload drift")
            stats = next(b for b in app["timings"]["results"]["native"]["buckets"] if b["label"] == label)
            cells.append(f"**{stats['speedup']:.2f}× faster**" if stats["decision"] == "migrate" else "Keep Python")
        check(f"| {row['length']} characters × {row['calls']} | {cells[0]} | {cells[1]} |" in readme,
              f"application decision drift for {label}")
    for host in trials["hosts"]:
        check(host["revision"] in results_page and f"actions/runs/{host['run']}" in results_page,
              "benchmark attribution changed")
        for row in host["application"]["timings"]["results"]["native"]["buckets"]:
            speedup = f"{row['speedup']:.2f}×"
            lo, hi = row["interval"]
            check(f"{speedup} [{lo:.2f}, {hi:.2f}]" in results_page, "application measurement drift")
        for name in host["engine"]["labels"] + ["batch"]:
            v = host["engine"]["summary"][name]
            check(f"{v['fresh_ns']/1e6:.2f} → {v['serve_ns']/1e6:.2f} ms" in results_page,
                  f"persistent worker measurement drift {name}")
        rust = host["rust"]
        scale = rust["scale"]
        edits = scale["edits"]["summary"]
        system = "Linux" if host["application"]["system"] == "Linux" else "macOS"
        reuse = f"{edits['reuse_ns']/1e6:.2f} ms"
        check(f"{reuse} on {system}" in readme and reuse in results_page
              and f"{edits['ratio']:.2f}× [{edits['interval'][0]:.2f}, {edits['interval'][1]:.2f}]" in results_page,
              "Rust incremental comparison drift")
        for fixture in (rust, scale["small_numeric"], scale["large_numeric"]):
            for tool in ("blood-anything", "rust2blood"):
                v = fixture["translation"]["summary"][tool]
                low, high = v["interval_ns"]
                check(f"{v['median_ns']/1e6:.2f} ms [{low/1e6:.2f}, {high/1e6:.2f}]" in results_page,
                      "Rust comparison drift")
            if "in_process" in fixture:
                v = fixture["in_process"]["summary"]
                check(f"{v['ours_ns']/1e6:.3f} / {v['peer_ns']/1e6:.3f} ms" in results_page,
                      "Rust warm comparison drift")
                check(all(v["status"] == "sampled" for v in fixture["replay"]["tools"].values()),
                      "numeric replay drift")
        calls = rust["shared_native_replay"]["calls"] + sum(scale[k]["replay"]["calls"]
                                                           for k in ("small_numeric", "large_numeric"))
        check(rust["shared_native_replay"]["status"] == "sampled" and rust["peer"] in results_page
              and f"{calls:,} of {calls:,} native calls" in results_page, "shared Rust claim changed")
    comparison = (ROOT/"docs/comparison.md").read_text()
    challenge = json.loads((ROOT/"evidence/comparison.json").read_bytes(), object_pairs_hook=unique)
    results = audit(challenge)
    repeated, wins, pairs = replay_timings(challenge)
    check(f"{wins}/{pairs}" in comparison and f"actions/runs/{challenge['repeat']['run']}" in comparison,
          "draft comparison repeat drifted")
    for stats in repeated.values():
        check(f"{stats['median_ms']:.2f}" in comparison, "repeat median missing")
    check(f"actions/runs/{challenge['run']}" in comparison, "wrong native comparison link")
    for host in challenge["hosts"]:
        check(host["revision"] in comparison and host["peer"] in comparison, "comparison revisions drifted")
        for tool in TOOLS:
            result = results[host["system"], tool]
            passes, native, count = result["groups"]["total"]
            times = host["draft_ns"][tool]
            cell = (f"{result['median_ms']:.2f} ({min(times) / 1e6:.2f}–{max(times) / 1e6:.2f})")
            check(cell in comparison.replace("**", ""), f"draft timing drifted for {tool}")
            check(f"{passes}/{count}" in comparison and (tool == "vincentkoc" or f"{passes}/{count}" in readme),
                  f"translation score drifted for {tool}")
            check(result["groups"]["control"] == (6, 6, 6) and native == passes + (tool == "vincentkoc"),
                  "control or C diagnostic result drifted")
    proofs = [json.loads((ROOT / "evidence" / name).read_bytes())
              for name in ("translated.json", "go-stdlib.json", "unicode.json")]
    check(f"{sum(v['inputs'] for v in proofs):,} calls" in readme and
          f"{sum(v['exports'] for v in proofs)} functions" in readme, "translation totals drifted")
    app = json.loads((ROOT / "evidence/application.json").read_bytes())
    for host, row in app["hosts"].items():
        check(f"{row['speedup']:.2f}× faster on {host}" in readme, f"application result drift for {host}")
    repeat = json.loads((ROOT / "evidence/automatic.json").read_bytes())
    evidence = (ROOT / "docs/evidence.md").read_text()
    for host, suite in repeat["hosts"].items():
        check(f"{suite['standalone']['speedup']:.2f}×" in readme, f"standalone repeat drift on {host}")
        for row in suite["distance"]:
            lo, hi = row["interval"]
            cell = f"{row['speedup']:.2f}× [{lo:.2f}, {hi:.2f}]"
            check(cell in evidence, f"generated edit distance drift on {host} {cell}")
            if row["label"] == "384 x 16" and row["target"] == "native":
                check(f"{row['speedup']:.2f}× on {host}" in readme, "generated distance headline drift")
    for scenario, size in (("python/native","8 × 1"), ("python/native","128 × 32"),
                           ("python/native","384 × 16"), ("leven/native","6 × 100000"),
                           ("leven/wasm","6 × 100000")):
        for host in ("Linux", "macOS"):
            results = [next(row for row in run[host]["rows"]
                            if row["experiment"] == scenario and row["label"] == size) for run in runs]
            pair = " / ".join(f"{r['speedup']:.2f}×" for r in results)
            check(pair in readme, f"README medians drifted for {scenario} {size} on {host}")
    check(f"Tested with Blood {COMPILER}" in readme, "compiler version drifted")
    for asset in (ROOT/"docs/assets").glob("*.svg"):
        ET.parse(asset)
    for name, marker in (("compiler",COMPILER), ("pixelmatch","26 / 26"), ("license","MIT")):
        check(marker in (ROOT / f"docs/assets/{name}.svg").read_text(), "badge drift")
    check((ROOT / "demo/style.css").read_text() in html and
          (ROOT / "demo/client.js").read_text() in html and
          (ROOT / "src/blood_anything/runtime/web.mjs").read_text() in html, "rebuild the offline page")
    print(f"Checked {links()} local links, {len(page.ids)} demo elements, SVGs and version {__version__}")
