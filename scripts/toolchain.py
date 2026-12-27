#!/usr/bin/env python3
"""Fetch two checksum-pinned public release archives into an explicit local directory."""
import argparse
import hashlib
from pathlib import Path
import platform
import subprocess
import sys
import tarfile

# Public release metadata at the named tags. Changes require an intentional update.
ASSETS = {
    ("darwin", "arm64"): (
        ("blood-0.0.25-macos-arm64.tar.gz", "d480f13c805a11a829297fd5dcc9cb0cef71fbcbbacae87725dd3edaabdbe566"),
        ("wasi-sdk-35.0-arm64-macos.tar.gz", "257b6c4cf1fa06006418c59e7c53a5ccf7d7020a8f18698ddef5550c17db3109")),
    ("linux", "x86_64"): (
        ("blood-0.0.25-linux-x86_64.tar.gz", "0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84"),
        ("wasi-sdk-35.0-x86_64-linux.tar.gz", "92848e3c1e3ba924d88489232ab916af7e7ff143ae9dd5f0e437ee0ba4e88d72")),
    ("linux", "aarch64"): (
        ("blood-0.0.25-linux-arm64.tar.gz", "68a0dd09f4386ee8a39c4120857e015fc94afa1830ca98341bb7a0fb294b2249"),
        ("wasi-sdk-35.0-arm64-linux.tar.gz", "9f80f1cf1a9fcbcd205a9ac1f0a73b3e979b1f21a91838969429a4fd6401c76d")),
}
URLS = ("https://github.com/anomalyco/blood/releases/download/v0.0.25/",
        "https://github.com/WebAssembly/wasi-sdk/releases/download/wasi-sdk-35/")


def install(destination, cache):
    pair = ASSETS.get((sys.platform,platform.machine()))
    if not pair or not hasattr(tarfile, "data_filter"):
        raise SystemExit("Use a supported architecture and Python 3.12+ for this optional installer.")
    if destination.exists():
        raise SystemExit("Choose a new tool directory. Existing files will not be upgraded.")
    cache.mkdir(parents=True, exist_ok=True)
    for (filename, expected), url in zip(pair, URLS):
        file = cache / filename
        if not file.exists():
            subprocess.run(["curl","--fail","--location","--retry","2","--proto","=https",
                            url + filename, "--output",file],check=True)
        with file.open("rb") as raw:
            if hashlib.file_digest(raw,"sha256").hexdigest() != expected:
                raise SystemExit(f"checksum mismatch, review the cached file {file}")
    destination.mkdir(parents=True)
    for (filename, _), name in zip(pair,("blood","wasi")):
        with tarfile.open(cache / filename) as archive:
            archive.extractall(destination / name, filter="data")
    compiler = next(p for p in (destination / "blood").rglob("blood") if p.is_file())
    linker = next((destination / "wasi").rglob("wasm-ld"))
    subprocess.run([compiler,"--version"],check=True)
    subprocess.run([linker,"--version"],check=True)
    if sys.platform == "darwin":
        clang = linker.with_name("clang")
        targets = subprocess.check_output([clang, "--print-targets"], text=True)
        if "wasm32" not in targets:
            raise SystemExit("installed Clang lacks wasm32")
        print(f"Set BA_WASM_CC to {clang} to use SDK Clang for Wasm builds only.")
    print(f"Add {compiler.parent} to PATH and set BLOOD_WASM_LD to {linker}.")
    return compiler.parent, linker


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dir",type=Path,required=True)
    p.add_argument("--cache",type=Path,default=Path(".blood-anything/downloads"))
    p.add_argument("--ci-env",type=Path,help="append tool paths in GitHub environment format")
    args = p.parse_args()
    folder, ld = install(args.dir.resolve(),args.cache.resolve())
    if args.ci_env:
        with args.ci_env.open("a") as f:
            print(f"BLOOD_BIN={folder}\nBLOOD_WASM_LD={ld}",file=f)
            if sys.platform == "darwin":
                print(f"BA_WASM_CC={ld.with_name('clang')}", file=f)
