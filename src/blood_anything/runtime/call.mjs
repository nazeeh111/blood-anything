// Run one batch against the recorded JS/TS module or the chosen Blood bridge.
import { createHash } from "node:crypto";
import { lstatSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const spec = JSON.parse(readFileSync(resolve(here, "spec.json"), "utf8"));
const mode = process.argv[2];
const wide = kind => kind === "i64" || kind === "u64";
const isText = kind => kind === "str" || kind === "utf16" || kind === "utf8";

// Compare decimal digits and exponent independently of the serializer's notation.
function decimal(text) {
  const [mantissa, exponent = "0"] = text.replace(/^-/, "").split(/[eE]/);
  const [whole, fraction = ""] = mantissa.split(".");
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return "0";
  const significant = digits.replace(/0+$/, "");
  return significant + "e" + (Number(exponent) - fraction.length + digits.length - significant.length);
}

function literal(key, value, context) {
  if (typeof value !== "number" || !/[.eE]/.test(context.source)) return value;
  if (!Number.isFinite(value) || decimal(context.source) !== decimal(String(value)))
    throw RangeError("number cannot round-trip through binary64");
  // Keep JSON 1.0 distinct from 1 until a parameter type has been selected.
  return new Number(value);
}

function scalar(kind, value) {
  if (kind === "bool" && typeof value === "boolean") return value;
  if (kind === "f64" && Number.isFinite(value) && Math.abs(value) <= Number.MAX_SAFE_INTEGER)
    return value;
  if (Number.isSafeInteger(value) && !Object.is(value, -0)) {
    if (kind === "u8" && value >= 0 && value <= 255) return value;
    if (kind === "i32" && (value | 0) === value) return value;
    if (kind === "u32" && (value >>> 0) === value) return value;
    if (kind === "i64" || (kind === "u64" && value >= 0)) return value;
  }
  throw RangeError("expected a lossless JSON " + kind);
}

function argument(kind, value) {
  if (kind === "strings") return filters.checkedStrings(value);
  if (isText(kind)) {
    if (typeof value !== "string" || !value.isWellFormed())
      throw TypeError("expected a Unicode string without surrogates");
    if (mode === "original") return value;
    if (kind === "utf16") return Buffer.from(value, "utf16le");
    if (kind === "utf8") return Buffer.from(value, "utf8");
    // A JS string's length counts UTF-16 units. Iterate over whole code points instead.
    const bytes = new Uint8Array(4 * value.length);
    const view = new DataView(bytes.buffer);
    let offset = 0;
    for (const ch of value) {
      view.setUint32(offset, ch.codePointAt(0), true);
      offset += 4;
    }
    return bytes.subarray(0, offset);
  }
  if (kind === "bytes") {
    if (!Array.isArray(value) || !value.every(v => Number.isInteger(v) &&
        !Object.is(v, -0) && v >= 0 && v <= 255))
      throw TypeError("expected an array of bytes");
    return Uint8Array.from(value);
  }
  if (kind === "f64" && value instanceof Number) value = value.valueOf();
  const checked = scalar(kind, value);
  return wide(kind) ? BigInt(checked) : checked;
}

function result(kind, value) {
  if (wide(kind)) {
    if (typeof value !== "bigint") throw TypeError("expected a BigInt result");
    value = Number(value);
  }
  const checked = scalar(kind, value);
  return Object.is(checked, -0) ? "-0.0" : JSON.stringify(checked);
}

// One isolated Node process observes one explicitly selected local binding.
// Keep the real module URL, dependency resolution and export table intact.
async function localBinding(url, name, raw) {
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) throw Error("invalid local function name");
  const { registerHooks } = await import("node:module");
  if (typeof registerHooks !== "function") throw Error("local JS/TS verification requires Node 24");
  const slot = "__blood_anything_" + spec.source_sha256;
  if (slot in globalThis) throw Error("local observer already installed");
  let observed;
  const hook = registerHooks({
    load(target, context, next) {
      const result = next(target, context);
      if (target !== url) return result;
      if (!result.source || !raw.equals(Buffer.from(result.source)))
        throw Error("local module bytes differ from the verified source");
      // Either Node global alias may be shadowed by a module-local binding.
      const key = JSON.stringify(slot);
      const capture = "\n;(globalThis?.[" + key + "] ?? global?.[" + key + "])?.(" + name + ");\n";
      return {...result, source: Buffer.concat([raw, Buffer.from(capture)])};
    }
  });
  try {
    Object.defineProperty(globalThis, slot, {configurable: true, value: value => { observed = value; }});
    await import(url);
  } finally {
    hook.deregister();
    delete globalThis[slot];
  }
  if (typeof observed !== "function") throw Error("missing local binding " + name);
  return observed;
}

async function bind(name, fn) {
  if (mode === "blood") {
    const { BA_BUILD, BA_TARGET } = process.env;
    if (!BA_BUILD || !["native", "wasm"].includes(BA_TARGET))
      throw Error("expected BA_BUILD and BA_TARGET=native or wasm");
    const port = (await import(pathToFileURL(resolve(BA_BUILD, "bridge.mjs")))).default;
    if (Object.hasOwn(port, fn.symbol)) return port[fn.symbol];
    throw Error("missing Blood export " + fn.symbol);
  }
  if (mode !== "original" || !["javascript", "typescript"].includes(spec.language))
    throw Error("expected original JS/TS or blood");
  const source = resolve(here, spec.source);
  const raw = readFileSync(source);
  if (createHash("sha256").update(raw).digest("hex") !== spec.source_sha256)
    throw Error("original source changed, translate again");
  for (const [file, hash] of Object.entries(spec.imports || {}))
    if (createHash("sha256").update(readFileSync(resolve(here, file))).digest("hex") !== hash)
      throw Error("original import changed, translate again");
  for (const file of spec.absent_packages ?? [])
    if (lstatSync(resolve(here, file), {throwIfNoEntry: false}))
      throw Error("package.json changed, translate again");
  const url = pathToFileURL(source).href;
  const origin = fn.origin || name;
  if (fn.local === true) {
    if (origin !== name) throw Error("invalid local function alias");
    return localBinding(url, name, raw);
  }
  const module = await import(url);
  if (Object.hasOwn(module, origin)) return module[origin];
  // Node exposes a CommonJS exports object as default, even without named exports.
  if (Object.hasOwn(module, "module.exports") && module.default && Object.hasOwn(module.default, origin))
    return module.default[origin];
  throw Error("missing original export " + origin);
}

const utf8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const request = JSON.parse(utf8.decode(readFileSync(0)), literal);
const { function: name, inputs } = request;
if (Object.keys(request).length !== 2 || typeof name !== "string" ||
    !Object.hasOwn(spec.functions, name) || !Array.isArray(inputs) || !inputs.length)
  throw Error("expected a known function and a nonempty inputs array");
const fn = spec.functions[name];
if (fn.params.includes("str") && spec.language !== "python")
  throw TypeError("string inputs require a Python source");
if (fn.params.includes("utf16") && !["javascript", "typescript"].includes(spec.language))
  throw TypeError("UTF-16 inputs require a JavaScript or TypeScript source");
if (fn.params.includes("utf8") && !["go", "rust"].includes(spec.language))
  throw TypeError("UTF-8 inputs require a Go or Rust source");
const filters = fn.result === "strings" ? await import("../port.mjs") : null;
if (filters && (!["javascript", "typescript"].includes(spec.language) ||
    fn.params.length !== 1 || fn.params[0] !== "strings"))
  throw TypeError("expected a JavaScript or TypeScript string-array filter");
const batches = inputs.map(row => {
  if (!Array.isArray(row) || row.length !== fn.params.length)
    throw Error("expected a row of " + fn.params.length + " arguments");
  return row.map((v, i) => argument(fn.params[i], v));
});
const bound = await bind(name, fn);
const call = filters ? filters.stringFilter(bound, mode === "blood") : bound;
const encoded = mode === "blood" && fn.params.some(isText);
function tagged(kind, args) {
  const option = kind === "option_i32";
  const error = option ? null : new Uint8Array(4096);
  const value = option ? call(...args) : call(...args, error);
  if (typeof value !== "bigint") throw TypeError("expected a tagged i64");
  if (value >= -2147483648n && value < 2147483648n)
    return JSON.stringify({[option ? "some" : "ok"]: Number(value)});
  if (option && value === 2147483648n) return '{"none":true}';
  const length = value - 2147483648n;
  if (!option && length >= 0n && length <= BigInt(error.length))
    return JSON.stringify({err: utf8.decode(error.subarray(0, Number(length)))});
  throw RangeError("invalid tagged result");
}

const results = batches.map((args, i) => {
  if (filters) return JSON.stringify(call(...args));
  // Buffer.slice shares its backing store. Copy encoded strings before checking for mutation.
  const before = encoded ? inputs[i].map((v, j) => isText(fn.params[j]) ? Uint8Array.from(args[j]) : v) : inputs[i];
  const text = fn.result === "option_i32" || fn.result === "result_i32"
    ? tagged(fn.result, args) : result(fn.result, call(...args));
  for (const [j, arg] of args.entries())
    if (arg instanceof Uint8Array && (arg.length !== before[j].length || arg.some((v, k) => v !== before[j][k])))
      throw Error("changed a read-only byte argument");
  return text;
});
console.log("[" + results.join(",") + "]");
