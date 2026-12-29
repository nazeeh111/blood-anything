// Load a trusted JS/TS translation in Node 24. Restart after editing modules.
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { lstatSync, readFileSync, realpathSync } from "node:fs";
import { createRequire } from "node:module";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { isDeepStrictEqual as equal, promisify } from "node:util";

const execute = promisify(execFile);
const sha = data => createHash("sha256").update(data).digest("hex");

function checked(path, hash) {
  const data = readFileSync(path);
  if (sha(data) !== hash) throw Error(basename(path) + " changed, verify again");
  return data;
}

function scalar(type, value) {
  if (type === "bool" && typeof value === "boolean") return value;
  if (type === "f64" && Number.isFinite(value) && Math.abs(value) <= Number.MAX_SAFE_INTEGER)
    return value;
  if (!Object.is(value, -0) && Number.isSafeInteger(value)) {
    if (type === "i32" && (value | 0) === value) return value;
    if (type === "u32" && (value >>> 0) === value) return value;
  }
  throw RangeError("expected a lossless " + type);
}

// Each string is one little-endian u32 byte length followed by UTF-16LE.
// The Blood filter writes the selected strings, preserving duplicates and order.
export function checkedStrings(xs) {
  if (!Array.isArray(xs) || Object.getPrototypeOf(xs) !== Array.prototype)
    throw TypeError("expected an array of strings");
  for (let i = 0; i < xs.length; i++) {
    const value = Object.getOwnPropertyDescriptor(xs, i)?.value;
    if (typeof value !== "string" || !value.isWellFormed())
      throw TypeError("expected dense, well-formed strings");
  }
  return xs;
}

export function stringFilter(call, blood) {
  return function (...args) {
    if (args.length !== 1) throw TypeError("expected one string array");
    const xs = checkedStrings(args[0]);
    if (!blood) {
      const before = xs.slice();
      const result = checkedStrings(call(xs));
      if (!equal(xs, before)) throw Error("changed a read-only string array");
      return result;
    }
    const length = xs.reduce((n, x) => n + 4 + 2 * x.length, 0);
    if (length > 32 * 1024 * 1024) throw RangeError("encoded array exceeds 32 MiB");
    const data = Buffer.alloc(length);
    let offset = 0;
    for (const x of xs) {
      offset = data.writeUInt32LE(x.length * 2, offset);
      offset += data.write(x, offset, x.length * 2, "utf16le");
    }
    const output = Buffer.alloc(length);
    const used = call(data, output);
    if (typeof used !== "bigint" || used < 0n || used > BigInt(length))
      throw RangeError("invalid output length");
    const end = Number(used);
    const result = [];
    for (let i = 0; i < end;) {
      if (i + 4 > end) throw RangeError("truncated record");
      const width = output.readUInt32LE(i);
      i += 4;
      if (width % 2 || i + width > end) throw RangeError("invalid string length");
      result.push(output.toString("utf16le", i, i + width));
      i += width;
    }
    return checkedStrings(result);
  };
}

function typed(name, fn, call, blood = false) {
  if (typeof call !== "function") throw Error("missing export " + name);
  if (fn.result === "strings") return stringFilter(call, blood);
  return function (...args) {
    if (args.length !== fn.params.length) throw TypeError("wrong argument count for " + name);
    for (const [i, type] of fn.params.entries()) {
      const arg = args[i];
      if (type === "bytes") {
        if (!(arg instanceof Uint8Array) || arg.buffer instanceof SharedArrayBuffer)
          throw TypeError("expected an unshared Uint8Array");
      } else if (type === "utf16") {
        if (typeof arg !== "string" || !arg.isWellFormed())
          throw TypeError("expected a Unicode string without surrogates");
        if (blood) args[i] = Buffer.from(arg, "utf16le");
      } else scalar(type, arg);
    }
    return scalar(fn.result, call(...args));
  };
}

async function verified(cli, path, command, spec, specHash, target) {
  let proof;
  try {
    const { stdout } = await execute(cli, ["audit", "--plan", path, "--json"],
      { maxBuffer: 64 * 1024 * 1024, timeout: 120000 });
    proof = JSON.parse(stdout);
  } catch (error) {
    // The CLI prints a structured reason on stdout even when it exits nonzero.
    let reason;
    try { reason = JSON.parse(error.stdout).reason; } catch {}
    throw Error("Blood audit failed: " + (reason || error.message));
  }
  if (proof.status !== "sampled" || !proof.targets.includes(target))
    throw Error("verify the " + target + " target first");
  if (!equal(proof.original.original.argv, command) ||
      !equal(proof.port.adapters[target].argv, ["node", command[1], "blood"]) ||
      proof.original.sources[join(dirname(command[1]), "spec.json")] !== specHash)
    throw Error("translation spec changed");
  const abi = proof.build;
  const sampled = new Set(proof.observations.filter(row =>
    row.expected.exit === 0 && row.input.inputs.length && Object.hasOwn(row.results, target)
  ).map(row => row.input.function));
  for (const [name, fn] of Object.entries(spec.functions)) {
    if (!sampled.has(name)) throw Error("no verified inputs for " + name);
    const signature = fn.result === "strings"
      ? {args: ["bytes", "mut_bytes"], result: "u64"}
      : {args: fn.params.map(type => type === "utf16" ? "bytes" : type), result: fn.result};
    if (!equal(abi.exports[fn.symbol], signature))
      throw Error("wrong ABI for " + name);
  }
  // Bind the audited target explicitly. Concurrent loads must never change BA_TARGET.
  const build = resolve(dirname(path), proof.directory);
  const { file, sha256 } = abi[target];
  const library = resolve(build, file);
  const bytes = checked(library, sha256);
  const web = resolve(build, "web.mjs");
  checked(web, abi.artifacts["web.mjs"]);
  const { bind, instantiate, route } = await import(pathToFileURL(web));
  if (target === "wasm") return { route, exports: instantiate(abi, bytes) };
  const addon = resolve(build, "addon.node");
  checked(addon, abi.artifacts["addon.node"]);
  const native = createRequire(import.meta.url)(addon)(library);
  return { route, exports: bind(abi, null, null, native) };
}

/** Load pure synchronous functions. Only shadow and blood need the CLI and saved build. */
export async function loadPort(plan, {mode = "original", target = "native", report, cli = "blood-anything"} = {}) {
  if (!["original", "shadow", "blood"].includes(mode) || !["native", "wasm"].includes(target))
    throw TypeError("expected original, shadow or blood and a native or wasm target");
  if (mode === "shadow" && typeof report !== "function")
    throw TypeError("shadow mode requires a mismatch reporter");
  const path = realpathSync(plan instanceof URL ? fileURLToPath(plan) : plan);
  const root = dirname(path);
  const { version, protocol, original, sources, port } = JSON.parse(readFileSync(path));
  if (version !== 1 || protocol !== "json" || original?.[0] !== "node" ||
      original[2] !== "original" || !/^caller(?:_[a-f0-9]+)?\/call\.mjs$/.test(original[1]))
    throw Error("expected a generated Node translation plan");
  const specName = join(dirname(original[1]), "spec.json");
  const here = resolve(root, dirname(specName));
  const data = readFileSync(resolve(root, specName));
  const spec = JSON.parse(data);
  const filters = Object.values(spec.functions).some(fn => fn.result === "strings");
  if (!equal(sources, filters ? [specName, "port.mjs"] : [specName]))
    throw Error("expected a tracked Node translation spec");
  const source = resolve(here, spec.source);
  const imports = Object.entries(spec.imports ?? {});
  if (!["javascript", "typescript"].includes(spec.language) ||
      source !== resolve(root, original[3]) || !/\.[cm]?[jt]s$/.test(source) ||
      !equal(imports.map(([file]) => resolve(here, file)).sort(),
             original.slice(4).map(file => resolve(root, file)).sort()))
    throw Error("source or dependencies differ from the Node plan");
  if (Object.hasOwn(spec.functions, "then") || Object.values(spec.functions).some(fn => fn.origin === "then"))
    throw Error("a then export cannot be loaded through an async API");
  let bridge;
  if (mode !== "original") {
    if (port.kind !== "library" || port.calls !== "inputs" ||
        !equal(port.adapters[target], ["node", original[1], "blood"]))
      throw Error("verify the " + target + " target first");
    bridge = await verified(cli, path, original, spec, sha(data), target);
  }
  checked(source, spec.source_sha256);
  for (const [file, hash] of imports) checked(resolve(here, file), hash);
  for (const file of spec.absent_packages ?? [])
    if (lstatSync(resolve(here, file), {throwIfNoEntry: false}))
      throw Error("package.json changed, translate again");
  const mod = mode === "blood" ? null : await import(pathToFileURL(source));
  const api = Object.create(null);
  for (const [name, fn] of Object.entries(spec.functions)) {
    const key = fn.origin || name;
    const owner = mod && !Object.hasOwn(mod, key) && Object.hasOwn(mod, "module.exports") ? mod.default : mod;
    const originalFn = mod && typed(name, fn, owner && Object.hasOwn(owner, key) && owner[key]);
    const blood = bridge && typed(name, fn, bridge.exports[fn.symbol], true);
    let run = bridge
      ? bridge.route(originalFn, blood, mode, event => report({function: name, ...event}))
      : originalFn;
    if (fn.result === "strings" && mode === "shadow") {
      run = (...args) => {
        const expected = originalFn(...args);
        let actual;
        try { actual = blood(...args); }
        catch (error) { report({function: name, error: String(error)}); return expected; }
        if (!equal(expected, actual)) report({function: name, expected, actual});
        return expected;
      };
    }
    api[name] = Object.defineProperties(run, {name: {value: name}, length: {value: fn.params.length}});
  }
  return Object.freeze(api);
}
