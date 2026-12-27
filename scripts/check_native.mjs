// Real native bundles with identical symbols, deliberately different behavior.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { execFileSync } from "node:child_process";
import { pixelmatch } from "../examples/pixelmatch/bridge.mjs";

const root = resolve(process.argv[2]);
const report = JSON.parse(readFileSync(join(root, "replay.json")));
const folder = key => join(root, report[key].directory);
if (process.argv.length === 3) {
  for (const first of ["broken", "fixed"]) {
    const env = {...process.env, BA_TARGET: "native", LD_LIBRARY_PATH: folder(first)};
    execFileSync(process.execPath, [process.argv[1], root, first], {env, stdio: "inherit"});
  }
} else {
  const first = process.argv[3];
  const second = first === "broken" ? "fixed" : "broken";
  const functions = {};
  for (const key of [first, second]) {
    const url = pathToFileURL(join(folder(key), "bridge.mjs"));
    functions[key] = pixelmatch((await import(url)).default);
  }
  const {input, actual, expected} = report.broken.reduced;
  const [a, b] = input.rows[0][0].map(n => {
    const bytes = Buffer.alloc(4);
    bytes.writeUInt32BE(n);
    return bytes;
  });
  for (const key of [first, second, first]) {
    const pixels = Buffer.alloc(4);
    const oracle = (key === "broken" ? actual : expected).stdout;
    assert.equal(functions[key](a, b, pixels, 1, 1), oracle.return);
    assert.deepEqual([...pixels], oracle.mutations.output, key + " loaded the wrong library");
  }
  console.log("PASS · native modules in one Node process ·", first, second, first);
}
