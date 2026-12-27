// CI acceptance test for the packaged document. Only two in-memory responses
// are served. The browser has a new temporary profile and needs no external site.
import { execFile } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

const demo = await readFile(process.argv[2]);
const widths = [320, 390, 700, 701, 768, 1024, 1120, 1121, 1440];

async function check(widths) {
  const frame = document.querySelector("iframe");
  const doc = frame.contentDocument;
  await doc.fonts.ready;
  const el = id => doc.getElementById(id);
  const view = key => doc.querySelector('[data-view="' + key + '"]').click();
  function assert(ok, message) {
    if (!ok) throw Error(message + " · " + el("summary")?.textContent);
  }
  function fits() {
    for (const width of widths) {
      frame.width = width;
      const page = doc.documentElement;
      assert(frame.contentWindow.innerWidth === width, "viewport did not resize to " + width);
      if (page.scrollWidth > page.clientWidth) {
        const overflow = [...doc.querySelectorAll("body *")]
          .filter(n => n.getBoundingClientRect().right > page.clientWidth + 1)
          .map(n => n.id || n.tagName).slice(0, 8);
        throw Error("page overflow at " + width + " in " + overflow.join(", "));
      }
      for (const id of ["shrink", "switch", "save", "reset"]) {
        const btn = el(id);
        const box = btn.getBoundingClientRect();
        assert(box.width > 0 && box.left >= 0 && box.right <= page.clientWidth, id + " clipped at " + width);
        const x = box.left + box.width / 2, y = box.top + box.height / 2;
        assert(btn.contains(doc.elementFromPoint(x, y)), id + " obstructed at " + width);
      }
    }
  }
  const rgba = id => Array.from(el(id).getContext("2d").getImageData(2, 1, 1, 1).data).join(",");
  assert(el("counts").textContent === "38 = 38" && el("diff").textContent === "76 / 768", "wrong full result");
  assert(rgba("left") === "255,0,0,255" && rgba("right") === "0,0,255,255", "wrong canvas pixels");
  assert(el("finding").textContent.includes("[72]"), "wrong first offset");
  fits();
  el("pixel").value = "191";
  el("pixel").dispatchEvent(new Event("input"));
  assert(el("coord").textContent === "x 15 · y 11", "range did not inspect pixel 191");
  view("inputs");
  assert(el("name0").textContent === "Before" && el("name1").textContent === "After", "source view");
  view("bytes");
  const raw = el("right").parentElement.querySelector("pre");
  assert(el("right").hidden && !raw.hidden && raw.textContent.includes("072   00 00 FF FF"), "bytes view");
  view("outputs");
  el("shrink").click();
  assert(el("counts").textContent === "1 = 1" && el("diff").textContent === "2 / 4", "single pixel");
  assert(el("left").width === 1 && el("pixel").disabled, "bad single-pixel controls");
  el("switch").click();
  assert(el("diff").textContent === "0 / 4", "repair on single pixel");
  fits();
  el("shrink").click();
  assert(el("diff").textContent === "0 / 768" && rgba("left") === rgba("right"), "full repair");
  el("switch").click();
  assert(el("diff").textContent === "76 / 768", "undo did not restore mismatch");
}

const harness = '<!doctype html><body><iframe src="/demo" height="1200"></iframe><output>pending</output>' +
  '<script>addEventListener("load", async () => {const out = document.querySelector("output");' +
  'try {await (' + check.toString() + ')(' + JSON.stringify(widths) + '); out.textContent = "pass";}' +
  'catch(e){out.textContent = String(e);}});</script>';
const server = createServer((req, res) => {
  if (req.method !== "GET" || !["/", "/demo"].includes(req.url)) {
    res.writeHead(404).end();
    return;
  }
  res.writeHead(200, {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": "default-src 'none'; frame-src 'self'; font-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline' 'wasm-unsafe-eval'",
  });
  res.end(req.url === "/" ? harness : demo);
});
const profile = await mkdtemp(join(tmpdir(), "ba-page-"));
try {
  await new Promise((resolve, reject) => server.once("error", reject).listen(0, "127.0.0.1", resolve));
  const { stdout } = await promisify(execFile)(process.env.CHROME_BIN || "google-chrome", [
    "--headless", "--disable-background-networking", "--user-data-dir=" + profile,
    "--dump-dom", "--virtual-time-budget=5000", "http://127.0.0.1:" + server.address().port + "/",
  ], { timeout: 30000 });
  const result = stdout.match(/<output>(.*?)<\/output>/s)?.[1];
  if (result !== "pass") throw Error("Packaged demo check failed. " + (result || "No result"));
  console.log("PASS · RGB bytes, 38 → 1, byte inspector, repair, undo, layout at", widths.join(", "));
} finally {
  server.close();
  await rm(profile, { recursive: true, force: true, maxRetries: 3 });
}
