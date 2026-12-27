#!/usr/bin/env python3
"""Render the public cover from the actual, count-preserving Pixelmatch counterexample."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = json.loads((ROOT / "evidence/pixelmatch.json").read_text())["broken"]
DARK = "#121214"
WHITE = "#f6f5f3"


def render(social=False):
    height = 640 if social else 420
    offset = (height - 420) // 2
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="{height}" viewBox="0 0 1280 {height}" role="img" aria-labelledby="title description">',
           '<title id="title">Blood Anything · Same count. Wrong image.</title>',
           '<desc id="description">A Pixelmatch port reports 38, identical to JavaScript, but paints 38 pixels blue instead of red. Both images come from the recorded run.</desc>',
           f'<rect width="1280" height="{height}" fill="{DARK}"/>',
           f'<g transform="translate(0 {offset})">']
    def text(x, y, value, size, color=WHITE, weight=400, mono=False, spacing=0):
        font = "Menlo,Consolas,monospace" if mono else "Helvetica Neue,Arial,sans-serif"
        out.append(f'<text x="{x}" y="{y}" font-family="{font}" font-size="{size}" font-weight="{weight}" fill="{color}" letter-spacing="{spacing}">{value}</text>')
    out += ['<g transform="translate(44 38) scale(1.1)">',
            f'<path fill="{WHITE}" fill-rule="evenodd" d="M8 2h12v4h4v4h-4v4h4v4h4v8h-4v4H4V18h4v-4H4V6h4zM12 8v6h4V8zm0 12v4h8v-4z"/>',
            '<path fill="#ff6b78" d="M26 2h6v6h-6z"/></g>']
    text(92,65,"Blood Anything",25,weight=700,spacing=-.7)
    text(44,172,"Same count.",74,weight=700,spacing=-3)
    text(44,248,"Wrong image.",74,weight=700,spacing=-3)
    text(48,314,"Migrate to Blood. Check every byte.",24,"#c2c3c8")
    text(48,371,"$ blood-anything go -- node app.mjs",18,"#ff8896",mono=True)
    for i, (field, display) in enumerate([("expected","JavaScript"), ("actual","Blood · mutant")]):
        obj = DATA[field]["stdout"]
        pixels = bytes(obj["mutations"]["output"])
        x, y = 588 + i * 338, 90
        text(x,65,display,22,weight=600,spacing=-.4)
        out.append(f'<rect x="{x}" y="{y}" width="304" height="228" fill="#dadadd"/>')
        for j in range(obj["height"]):
            for k in range(obj["width"]):
                begin = (j * obj["width"] + k) * 4
                color = pixels[begin:begin+3].hex()
                out.append(f'<rect x="{x+k*19}" y="{y+j*19}" width="18" height="18" fill="#{color}"/>')
        text(x,359,"return " + str(obj["return"]),18,mono=True)
        first = int(DATA["difference"]["path"].split("/")[-1])
        text(x,389,f"output[{first}] = " + str(pixels[first]),16,"#b7b8bf",mono=True)
    out.append('</g></svg>')
    dest = ROOT / "docs" / "assets" / ("social.svg" if social else "cover.svg")
    dest.write_text("\n".join(out) + "\n")


def crossover():
    """A dot and interval per measured bucket on the same logarithmic scale."""
    import math
    rows = json.loads((ROOT/"evidence/sweep/summary.json").read_text())["sweep/native"]
    regions = {"migrate": "#77e1bd", "inconclusive": "#bbbec7", "keep": "#ff8591"}
    lines = ['<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="558" viewBox="0 0 1200 558">',
             '<title>Python distance, sixteen calls per fresh process</title>',
             '<desc>Seven input sizes. Length 128 is the first tested bucket whose lower confidence bound clears a 1.10 times target.</desc>',
             '<rect width="1200" height="558" fill="#171719"/>']
    def tx(x,y,label,size=18,color="#bdbdc4",align="start",weight=400):
        lines.append(f'<text x="{x}" y="{y}" font-family="Helvetica Neue,Arial,sans-serif" font-size="{size}" font-weight="{weight}" text-anchor="{align}" fill="{color}">{label}</text>')
    def px(speed):
        return round(220+92*(math.log2(speed)+3.2),2)
    tx(36,50,"When does the port pay off?",32,WHITE,weight=600)
    tx(36,84,"Python → native Blood · 16 calls · 11 fresh-process pairs per length · heavily loaded host",19)
    tx(36,135,"Characters",16)
    tx(1010,135,"Median",16,align="end")
    tx(1160,135,"Decision",16,align="end")
    for tick in (0.125,.25,.5,1,2,4,8,16):
        x=px(tick)
        lines.append(f'<path d="M{x} 149v330" stroke="#38383d"/>')
        tx(x,135,str(tick)+"×",16,align="middle")
    x=px(1.1)
    lines.append(f'<path d="M{x} 145v340" stroke="#f7f7fa" stroke-dasharray="5,6" stroke-width="1.5"/>')
    for index,row in enumerate(rows):
        y=173+47*index
        x=px(row["speedup"])
        a,b=map(px,row["interval"])
        c=regions[row["decision"]]
        tx(100,y+6,row["label"].split()[0],20,WHITE,"end")
        lines.append(f'<path d="M{a} {y}H{b}M{a} {y-6}v12M{b} {y-6}v12" stroke="{c}" stroke-width="2.5"/>')
        lines.append(f'<circle cx="{x}" cy="{y}" r="7" fill="{c}" stroke="{DARK}" stroke-width="2"/>')
        tx(1010,y+6,f"{row['speedup']:.2f}×",20,WHITE,"end",600)
        tx(1160,y+6,row["decision"].capitalize(),17,c,"end")
    tx(36,523,"Dot = median paired speedup. Bar = exact median interval. Dashed line = 1.10× decision threshold.",18)
    lines.append("</svg>")
    (ROOT/"docs/assets/crossover.svg").write_text("\n".join(lines)+"\n")


if __name__ == "__main__":
    render()
    render(True)
    crossover()
