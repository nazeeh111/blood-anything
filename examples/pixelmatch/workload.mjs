import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { join } from "node:path";
import { pixelmatch } from "./bridge.mjs";

const original = process.argv[2] === "original";
const compare = original ? (await import("./upstream/pixelmatch.mjs")).default :
  pixelmatch((await import(pathToFileURL(join(process.env.BA_BUILD, "bridge.mjs")))).default);

function unpack(rows) {
  const height = rows.length, width = rows[0]?.length;
  if (!width || !rows.every(r => r.length === width)) throw Error("expected a nonempty rectangle");
  const a = new Uint8Array(width * height * 4), b = new Uint8Array(a.length);
  const x = new DataView(a.buffer), y = new DataView(b.buffer);
  let offset = 0;
  for (const row of rows) for (const pair of row) {
    if (pair.length !== 2 || !pair.every(n => Number.isInteger(n) && n >= 0 && n <= 0xffffffff))
      throw Error("expected a pair of RGBA words");
    x.setUint32(offset, pair[0]);
    y.setUint32(offset, pair[1]);
    offset += 4;
  }
  return {a, b, width, height};
}

const data = JSON.parse(readFileSync(0, "utf8"));
const { a, b, width, height } = unpack(data.rows || [data.pixels]);
const output = new Uint8Array(a.length).fill(data.fill || 0);
const options = data.options ?? {};
if (options.ignoreMask) options.ignoreMask = Uint8Array.from(options.ignoreMask);
const count = compare(a, b, output, width, height, options);
console.log(JSON.stringify({return: count, mutations: {output: Array.from(output)}, width, height}));
