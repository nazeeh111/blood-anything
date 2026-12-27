import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { join } from "node:path";

let distance;
if (process.argv[2] === "original") {
  distance = (await import("./upstream/leven.mjs")).default;
} else {
  const { default: port } = await import(pathToFileURL(join(process.env.BA_BUILD, "bridge.mjs")));
  distance = (left, right) => port.distance(Buffer.from(left, "utf16le"), Buffer.from(right, "utf16le"), 2);
}
function work({ left, right, repeat = 1 }) {
  let total = 0;
  for (let i = 0; i < repeat; i++) total += distance(left, right);
  return total;
}
console.log(work(JSON.parse(readFileSync(0, "utf8"))));
