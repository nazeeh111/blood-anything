// Observe or replace one named function in a trusted ES module. Keep the real
// module URL, live export bindings and application argv intact.
import { createHash, hash } from "node:crypto";
import { lstatSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { dirname, resolve, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const sha = data => hash("sha256", data);
const url = file => pathToFileURL(file).href;
const exists = file => lstatSync(file, {throwIfNoEntry: false});
class Refused extends Error {}
function check(ok, message) {
  if (!ok) throw new Refused(message);
}

function read(file) {
  check(file.startsWith(process.cwd() + sep) && !file.split(sep).some(p => p.startsWith(".env")) &&
        realpathSync(file) === file && lstatSync(file).isFile(), "expected a local project file");
  return readFileSync(file);
}

function checkDestination(file) {
  const path = resolve(file), parent = dirname(path), actual = realpathSync(parent);
  // TemporaryDirectory may use either spelling of Darwin's /private paths.
  const alias = process.platform === "darwin" && /^\/(var|tmp)\//.test(parent) && actual === "/private" + parent;
  check((parent === actual || alias) && !path.split(sep).some(p => p.startsWith(".env")) &&
        !exists(path), "expected a fresh trace file");
}

function checked(type, value) {
  if (type === "bool" && typeof value === "boolean") return value;
  if (type === "utf16" && typeof value === "string" && value.isWellFormed()) return value;
  if (Number.isInteger(value) && !Object.is(value, -0)) {
    if (type === "i32" && (value | 0) === value) return value;
    if (type === "u32" && (value >>> 0) === value) return value;
  }
  throw new Refused("call outside the translated Node signature");
}

function less(a, b) {
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return a[i] < b[i];
  return false;
}

class Sample {
  rows = new Map();
  truncated = false;

  remember(args, value) {
    const token = JSON.stringify(args);
    if (this.rows.has(token)) {
      check(this.rows.get(token).value === value, "unstable Node result for a repeated input");
      return;
    }
    const row = {args, value, digest: sha(token)};
    this.rows.set(token, row);
    if (!this.first) this.first = this.low = this.high = row;
    if (less(args, this.low.args)) this.low = row;
    if (less(this.high.args, args)) this.high = row;
    if (this.rows.size > 32) {
      // Keep first, latest and lexicographic extrema. Sample other argument
      // lists by stable digest order, independent of call counts.
      let drop;
      for (const candidate of this.rows.values()) {
        if (candidate === row || candidate === this.first ||
            candidate === this.low || candidate === this.high) continue;
        if (!drop || candidate.digest > drop.digest) drop = candidate;
      }
      this.rows.delete(JSON.stringify(drop.args));
      this.truncated = true;
    }
  }

  report() {
    const rows = Array.from(this.rows.values(), ({args, value}) => ({args, value}));
    return {rows, truncated: this.truncated, distinct_lower_bound: rows.length + Number(this.truncated)};
  }
}

async function prepare() {
  const [, , specName, pin, script, ...args] = process.argv;
  const entry = resolve(script), specPath = resolve(specName), here = dirname(specPath);
  const {BA_TRACE_PATH: trace, BA_SHADOW_PATH: shadow, BA_BUILD: build,
         BA_TARGET, BA_MODE, BA_WITNESS, BA_EXPECT_CALLS} = process.env;
  const files = [entry, specPath, resolve(here, "call.mjs")];
  if (trace) {
    check(!shadow && !build && !BA_TARGET && !BA_MODE && !BA_WITNESS, "conflicting Node replay modes");
  } else {
    check(build && BA_TARGET === "native" && BA_MODE === "blood", "expected a verified native Blood build");
    if (shadow) check(BA_WITNESS, "expected a shadow bridge receipt");
    files.push(resolve(build, "abi.json"));
  }
  const output = trace || shadow;
  if (output) {
    check(BA_EXPECT_CALLS === undefined, "cannot observe a timed invocation");
    checkDestination(output);
    delete process.env.BA_TRACE_PATH;
    delete process.env.BA_SHADOW_PATH;
  }
  const contents = files.map(read);
  check(sha(contents.map(sha).join("")) === pin, "script, caller or build changed, verify again");
  const spec = JSON.parse(contents[1]);
  const source = resolve(here, spec.source);
  const names = Object.keys(spec.functions), [name] = names;
  const fn = spec.functions[name];
  check(source !== entry && /\.m[jt]s$/.test(source) && names.length === 1 &&
        ["javascript", "typescript"].includes(spec.language) &&
        /^[A-Za-z_][A-Za-z0-9_]*$/.test(name) && fn.origin === name &&
        fn.params.every(t => ["i32", "u32", "bool", "utf16"].includes(t)) &&
        ["i32", "u32", "bool"].includes(fn.result), "unsupported Node binding");
  const selected = url(source);
  const sources = new Map([[url(entry), sha(contents[0])], [selected, spec.source_sha256]]);
  for (const [path, digest] of Object.entries(spec.imports ?? {})) {
    const file = resolve(here, path);
    check(sha(read(file)) === digest && !sources.has(url(file)), "an imported Node module changed");
    sources.set(url(file), digest);
  }
  for (const path of spec.absent_packages ?? [])
    check(!exists(resolve(here, path)), "package.json changed, verify again");
  check(sha(read(source)) === spec.source_sha256, "selected Node source changed");

  let native;
  if (!trace) {
    const abi = JSON.parse(contents[3]);
    for (const file of ["bridge.mjs", "web.mjs"])
      check(sha(read(resolve(build, file))) === abi.artifacts[file], "Node bridge changed");
    const port = (await import(url(resolve(build, "bridge.mjs")))).default;
    check(Object.hasOwn(port, fn.symbol) && typeof port[fn.symbol] === "function", "missing native export");
    native = port[fn.symbol];
  }

  return {entry, pin, args, name, fn, native, selected, sources, output, trace, expected: BA_EXPECT_CALLS};
}

async function run() {
  const {entry, pin, args, name, fn, native, selected, sources, output, trace, expected} = await prepare();
  const sample = trace && new Sample(), stream = output && createHash("sha256");
  let installed = false, active = false, calls = 0, attempts = 0, mismatch = null;
  function wrap(original) {
    check(!installed && typeof original === "function" && original.name === name &&
          original.length === fn.params.length, "unexpected Node binding");
    installed = true;
    return new Proxy(original, {
      construct() { attempts++; throw new Refused("cannot replace a constructor"); },
      apply(target, receiver, values) {
        // Recursion within the original is not a second boundary crossing.
        if (active) return Reflect.apply(target, receiver, values);
        attempts++;
        check(values.length === fn.params.length, "wrong Node argument count");
        for (let i = 0; i < values.length; i++) checked(fn.params[i], values[i]);
        let value;
        if (output) {
          active = true;
          try { value = Reflect.apply(target, receiver, values); }
          finally { active = false; }
          checked(fn.result, value);
          const row = JSON.stringify([values, value]) + "\n";
          check(Buffer.byteLength(row) <= 192 * 1024, "Node call too large");
          stream.update(row);
          if (sample) sample.remember(values, value);
        }
        if (native) {
          const result = native(...values.map((v, i) => fn.params[i] === "utf16" ? Buffer.from(v, "utf16le") : v));
          checked(fn.result, result);
          if (!output) value = result;
          else if (!mismatch && result !== value) mismatch = {args: values, value};
        }
        calls++;
        return value;
      }
    });
  }

  const slot = "__blood_anything_" + pin;
  check(!(slot in globalThis), "Node observer already installed");
  const hook = registerHooks({
    load(target, context, next) {
      const result = next(target, context);
      if (!sources.has(target)) return result;
      check(result.source && sha(result.source) === sources.get(target), "loaded Node module changed");
      if (target !== selected) return result;
      const patch = "\n;" + name + " = globalThis[" + JSON.stringify(slot) + "](" + name + ");\n";
      return {...result, source: Buffer.concat([Buffer.from(result.source), Buffer.from(patch)])};
    }
  });
  try {
    Object.defineProperty(globalThis, slot, {configurable: true, value: wrap});
    process.argv = [process.execPath, entry, ...args];
    await import(url(entry));
  } finally {
    hook.deregister();
    delete globalThis[slot];
  }
  check(installed && calls && calls === attempts, "expected successful Node calls without fallback");
  check(expected === undefined || String(calls) === expected, "unexpected Node call count");
  if (output) {
    for (const [path, digest] of sources)
      check(sha(read(fileURLToPath(path))) === digest, "Node source changed during observation");
    checkDestination(output);
    const report = {version: 1, calls, stream_sha256: stream.digest("hex"), ...(sample ? sample.report() : {mismatch})};
    writeFileSync(output, JSON.stringify(report), {flag: "wx", mode: 0o600});
  }
}

// An early process.exit(0) cannot authorize a partial replacement.
let complete = false;
process.on("exit", code => { if (!complete && !code) process.exitCode = 1; });
try {
  await run();
  complete = true;
} catch (error) {
  console.error(error instanceof Refused ? error.message : "Node boundary replay failed");
  process.exitCode = 1;
}
