// Stdin/stdout only. No application arguments, directory grants or inherited environment.
import { WASI } from "node:wasi";
import { readFileSync } from "node:fs";
const wasi = new WASI({version: "preview1", args: [], env: {}, preopens: {}, returnOnExit: true});
const program = readFileSync(new URL("app.wasm", import.meta.url));
const {instance} = await WebAssembly.instantiate(program, wasi.getImportObject());
process.exitCode = wasi.start(instance);
