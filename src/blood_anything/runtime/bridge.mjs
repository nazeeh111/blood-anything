import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { bind } from "./web.mjs";
export { route } from "./web.mjs";

const read = name => readFileSync(new URL(name, import.meta.url));
const abi = JSON.parse(read("abi.json"));
const target = process.env.BA_TARGET || "wasm";
if (!["wasm", "native"].includes(target) || !abi[target]) throw Error("unbuilt Blood target");
const { file, sha256 } = abi[target];
const bytes = read(file);
if (createHash("sha256").update(bytes).digest("hex") !== sha256)
  throw Error("Blood artifact differs from build manifest");
const path = process.env.BA_WITNESS;
const receipt = path ? {id: sha256, detail: Boolean(process.env.BA_DETAIL), calls: 0, traps: 0, marshal_ns: 0, invoke_ns: 0} : null;
if (path) process.on("exit", () => writeFileSync(path, JSON.stringify(receipt), {flag: "wx", mode: 0o600}));
function openNative() {
  const addon = "addon.node";
  if (createHash("sha256").update(read(addon)).digest("hex") !== abi.artifacts[addon])
    throw Error("Node addon differs from build manifest");
  const open = createRequire(import.meta.url)("./addon.node");
  return open(fileURLToPath(new URL(file, import.meta.url)));
}
const native = target === "native" ? openNative() : null;
const module = native ? null : new WebAssembly.Module(bytes);
export default bind(abi, module, receipt, native);
