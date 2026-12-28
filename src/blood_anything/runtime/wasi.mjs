// WASI reserves argv[0] for the program. Never pass Node flags, host paths or environment.
import { WASI } from "node:wasi";
import { readFileSync } from "node:fs";
const args = ["app.wasm", ...process.argv.slice(2)];
const wasi = new WASI({version: "preview1", args, env: {}, preopens: {}, returnOnExit: true});
const imports = wasi.getImportObject();
const program = readFileSync(new URL("app.wasm", import.meta.url));

// Blood 0.0.25 emits no args_get import for std.os.args(). Only generated
// argv commands opt into this transport. Other WASI apps keep process stdin.
const argvAsStdin = false;
if (argvAsStdin) {
  const bytes = Buffer.from(JSON.stringify(args.slice(1)));
  const wasiRead = imports.wasi_snapshot_preview1.fd_read;
  let offset = 0;
  imports.wasi_snapshot_preview1.fd_read = (fd, vectors, count, result) => {
    if (fd !== 0) return wasiRead(fd, vectors, count, result);
    const memory = instance.exports.memory.buffer;
    const view = new DataView(memory);
    const start = offset;
    for (let i = 0; i < count && offset < bytes.length; i++) {
      const ptr = view.getUint32(vectors + 8 * i, true);
      const capacity = view.getUint32(vectors + 8 * i + 4, true);
      const n = Math.min(capacity, bytes.length - offset);
      new Uint8Array(memory, ptr, n).set(bytes.subarray(offset, offset + n));
      offset += n;
    }
    view.setUint32(result, offset - start, true);
    return 0;
  };
}
const {instance} = await WebAssembly.instantiate(program, imports);
process.exitCode = wasi.start(instance);
