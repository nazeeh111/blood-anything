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
    logo = (ROOT / "docs/assets/drop.svg").read_text().strip()
    out.append(logo.replace('width="256" height="208"', 'x="42" y="32" width="56" height="46"'))
    text(110,65,"Blood Anything",25,weight=700,spacing=-.7)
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


def hosted():
    """The repeated 16-call sweep, with independent intervals for each runner."""
    import math
    hosts = json.loads((ROOT/"evidence/repeat.json").read_text())["hosts"]
    rows = [[r for r in hosts[name]["rows"] if r["experiment"] == "sweep/native"]
            for name in ("Linux", "macOS")]
    colors = ["#ff8491", "#93b6ff"]
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="1180" height="594" viewBox="0 0 1180 594" role="img" aria-labelledby="heading detail">',
           '<title id="heading">When did native Blood beat Python?</title>',
           '<desc id="detail">Paired edit-distance timings in the repeat. At sixteen calls per process, the first clear win was 128 characters on Linux and 384 on macOS.</desc>',
           '<rect width="1180" height="594" rx="12" fill="#141416"/>']
    def label(x,y,text,size=17,color="#c8c8cf",align="start",weight=400):
        svg.append(f'<text x="{x}" y="{y}" font-family="Helvetica Neue,Arial,sans-serif" font-size="{size}" font-weight="{weight}" text-anchor="{align}" fill="{color}">{text}</text>')
    def pos(n):
        return round(194 + 152 * math.log2(2*n), 2)
    label(36,52,"When did native Blood beat Python?",32,WHITE,weight=700)
    label(36,87,"Edit distance   /   16 calls per process   /   11 pairs per size   /   Repeat on two hosts",19)
    label(36,143,"Characters")
    for n in (.5, 1, 2, 4, 8):
        x = pos(n)
        label(x,143,str(n) + "×",align="middle")
        svg.append(f'<path d="M{x} 158v356" stroke="#38383f"/>')
    svg.append(f'<path d="M{pos(1.1)} 157v359" stroke="#e5e5ed" stroke-width="1.6" stroke-dasharray="5 5"/>')
    for j, name in enumerate(("Linux", "macOS")):
        label(993+140*j,143,name,20,colors[j],"end",600)
    for i, pair in enumerate(zip(*rows, strict=True)):
        y = 182 + 52*i
        label(114,y+7,pair[0]["label"].split()[0],22,WHITE,"end",500)
        for j, row in enumerate(pair):
            center = y + j*16 - 8
            low, high = [pos(n) for n in row["interval"]]
            x = pos(row["speedup"])
            color = colors[j]
            svg.append(f'<path d="M{low} {center}H{high}M{low} {center-5}v10M{high} {center-5}v10" fill="none" stroke="{color}" stroke-width="2.5"/>')
            if j == 0:
                svg.append(f'<circle cx="{x}" cy="{center}" r="6" fill="{color}"/>')
            else:
                svg.append(f'<path d="M{x} {center-7}l7 7-7 7-7-7z" fill="{color}"/>')
            label(993+140*j,y+7,f"{row['speedup']:.2f}×",22,color,"end",600)
    label(36,554,"Marks show median speedup. Bars show its interval. A win requires the full bar to clear the dashed 1.10× line.",18)
    svg.append("</svg>")
    (ROOT/"docs/assets/hosted.svg").write_text("\n".join(svg)+"\n")


if __name__ == "__main__":
    render()
    render(True)
    crossover()
    hosted()
