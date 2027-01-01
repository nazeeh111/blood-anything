// Browser and Node bridge. Keep views short-lived across memory growth.
const ticks = () => Math.round(performance.now() * 1e6);

function scalar(kind, arg) {
  if (kind === "bool" && typeof arg === "boolean") return Number(arg);
  if (kind === "f64" && Number.isFinite(arg)) return arg;
  if (kind === "u32" && Object.is(arg >>> 0, arg)) return arg;
  if (kind === "i32" && Object.is(arg | 0, arg)) return arg;
  if (typeof arg === "bigint") {
    if (kind === "u64" && BigInt.asUintN(64, arg) === arg) return arg;
    if (kind === "i64" && BigInt.asIntN(64, arg) === arg) return arg;
  }
  throw new RangeError("expected " + kind);
}

function validate(signature, args) {
  if (args.length !== signature.length) throw new TypeError("wrong argument count");
  const buffers = [];
  return args.map((v, i) => {
    const type = signature[i];
    if (!type.endsWith("bytes")) return scalar(type, v);
    if (!(v instanceof Uint8Array || v instanceof Uint8ClampedArray) ||
        (typeof SharedArrayBuffer !== "undefined" && v.buffer instanceof SharedArrayBuffer))
      throw new TypeError("expected an unshared byte array");
    const write = type === "mut_bytes";
    for (const [other, writable] of buffers) {
      if ((write || writable) && v.buffer === other.buffer &&
          v.byteOffset < other.byteOffset + other.byteLength &&
          other.byteOffset < v.byteOffset + v.byteLength)
        throw new RangeError("overlapping mutable buffers");
    }
    buffers.push([v, write]);
    return v;
  });
}

export function bind(abi, wasm, receipt, native) {
  const load = () => {
    const exports = new WebAssembly.Instance(wasm, {}).exports;
    exports.__wasm_call_ctors?.();
    return exports;
  };
  let e = native ? null : load();
  return Object.fromEntries(Object.entries(abi.exports).map(([name, spec]) => {
    const call = (...args) => {
      const start = receipt?.detail && ticks();
      const checked = validate(spec.args, args);
      const flat = [], allocated = [], pending = [];
      let result, before, after;
      try {
        if (!native && !e) e = load();
        for (const [i, arg] of checked.entries()) {
          if (!spec.args[i].endsWith("bytes")) {
            flat.push(arg);
            continue;
          }
          const write = spec.args[i] === "mut_bytes";
          if (native) {
            const buffer = write ? new Uint8Array(arg) : arg;
            flat.push(buffer);
            if (write) pending.push([arg, buffer]);
          } else {
            const n = arg.byteLength;
            const p = e.blood_alloc(n, 16) >>> 0;
            if (!p && n) throw new RangeError("Blood allocation failed");
            allocated.push([p, n]);
            new Uint8Array(e.memory.buffer, p, n).set(arg);
            flat.push(p, n);
            if (write) pending.push([arg, p]);
          }
        }
        before = receipt?.detail && ticks();
        result = (native || e)[name](...flat);
        after = receipt?.detail && ticks();
        if (!native) {
          // Copy out before freeing memory. Publish only after every free succeeds.
          for (const item of pending)
            item[1] = new Uint8Array(e.memory.buffer, item[1], item[0].byteLength).slice();
          for (const [p, n] of allocated.reverse()) e.blood_free(p, n);
        }
        for (const [dst, source] of pending) dst.set(source);
      } catch (error) {
        // A trap retires the entire instance, even when cleanup itself traps.
        // Recreate it on the next call so a failed restart cannot mask this error.
        if (!native) e = null;
        if (receipt) receipt.traps++;
        throw error;
      }
      if (receipt) receipt.calls++;
      if (receipt?.detail) {
        receipt.invoke_ns += after - before;
        receipt.marshal_ns += (before - start) + (ticks() - after);
      }
      if (spec.result === "bool") return Boolean(result);
      if (spec.result === "u32") return result >>> 0;
      if (spec.result === "u64") return BigInt.asUintN(64, result);
      return result;
    };
    return [name, call];
  }));
}

export function instantiate(abi, bytes) {
  return bind(abi, new WebAssembly.Module(bytes));
}

export function route(original, candidate, mode = "original", report) {
  if (mode === "original") return original;
  if (mode === "blood") return candidate;
  if (mode !== "shadow" || typeof report !== "function")
    throw new TypeError("shadow mode requires a mismatch reporter");
  return function (...args) {
    const copies = args.map(a => {
      if (typeof Buffer !== "undefined" && Buffer.isBuffer(a)) return Buffer.from(a);
      if (a instanceof Uint8ClampedArray) return new Uint8ClampedArray(a);
      if (a instanceof Uint8Array) return new Uint8Array(a);
      if (ArrayBuffer.isView(a)) throw new TypeError("expected a byte array");
      return a;
    });
    const expected = original.apply(this, args);
    let actual;
    try { actual = candidate.apply(this, copies); }
    catch (error) { report({error: String(error)}); return expected; }
    const mutations = [];
    for (const [i, v] of copies.entries())
      if (ArrayBuffer.isView(v) && v.some((byte, at) => byte !== args[i][at])) mutations.push(i);
    if (!Object.is(actual, expected) || mutations.length) report({expected, actual, mutations});
    return expected;
  };
}
