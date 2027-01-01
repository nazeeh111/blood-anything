# Installation and toolchain

## Run from a clean checkout

Blood Anything uses the Python standard library on POSIX. The CLI requires Python 3.11+.
The browser example includes compiled modules and does not require a Blood installation.
Use this checkout or a locally built release. No registry publication is implied.

```sh
./bin/blood-anything --version
./bin/blood-anything doctor
./bin/blood-anything demo
```

For development, put this checkout's bin directory first in your shell's PATH.
Other projects use the same executable name. Check that help lists `go`, `lift`,
`audit` and `demo` before following the examples.

```sh
export PATH="$PWD/bin:$PATH"
blood-anything --help
```

## Download tested packages

Open [Migration checks](https://github.com/nazeeh111/blood-anything/actions/workflows/ci.yml)
and choose a successful Linux build on `main`. Check [macOS arm64](https://github.com/nazeeh111/blood-anything/actions/workflows/macos.yml)
for the **same commit**. Each host runs the full suite and builds the packages
independently. Linux also downloads the uploaded archive by ID, checks its
digest and compares every file with the tested build.

In the Linux run's **Artifacts**, select `blood-anything-`
followed by that commit's full revision. GitHub requires sign-in for Actions downloads.
Unpack the artifact into a fresh directory. It contains the wheel, Python source package,
npm tarball, source ZIP, offline demo and `SHA256SUMS`.

```sh
shasum -a 256 -c SHA256SUMS
```

Compare the digests to the end of the **Exercise the actual release packages offline**
step on both hosts. If an artifact expires, check out that revision and follow the
[release verification steps](#release-verification). The packages are built from this
repository. No installation from an unscoped registry name is required.

## Install a local package

Use the provided wheel or build one with uv 0.11.20. No dependency resolution is needed at
runtime. Install into a local environment to keep global commands untouched.

```sh
uv build --offline
uv venv --offline .venv
uv pip install --offline --python .venv/bin/python dist/blood_anything_cli-0.1.0-py3-none-any.whl
.venv/bin/blood-anything --version
```

With a local npm tarball, run the following from a separate, empty directory and substitute
the path to your tarball.

```sh
npm install --offline --ignore-scripts --no-audit --no-fund /path/to/nazeeh111-blood-anything-0.1.0.tgz
./node_modules/.bin/blood-anything doctor
```

The npm package wraps the same Python command. The Python package name is
`blood-anything-cli`. The npm name is `@nazeeh111/blood-anything`. Both install
`blood-anything`. Use only one in a given PATH. Remove the isolated environment or use
your package manager to uninstall the corresponding package. Preserve any fixtures and
reviewed plans before discarding local state.

## Compile ports

The installer uses the newest version in the [verified release registry](../src/blood_anything/releases.json).
The [application benchmarks](benchmarks.md) identify the exact release tested.
The [native challenge](comparison.md) and [earlier timing studies](evidence.md)
use [0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25).
We tested the CLI on Apple silicon with Python 3.14.7, Node 24.14.0, Apple Clang 21
and wasm-ld 23.1.6. The upstream compiler is pre-alpha and the exported ABI may
change. Windows is outside the tested process model.

- Use an official [compiler release](https://github.com/anomalyco/blood/releases)
  and keep its sibling std-store. Check the archive's SHA-256. Read the bundled
  share/skill/SKILL.md for guidance tied to that compiler.
- Native builds need Clang and a system linker. On macOS, install the Xcode command-line tools.
  Consult the README in the matching SDK for host architectures and runtime requirements.
- For Wasm, use a Clang build with a wasm32 backend and set BLOOD_WASM_LD to wasm-ld.
  The [WASI SDK 35 release](https://github.com/WebAssembly/wasi-sdk/releases/tag/wasi-sdk-35)
  supplies the linker used here. Keep its bin directory out of the native PATH to avoid
  selecting a cross-compiler by accident. If Apple Clang lacks the wasm32 backend, set
  BA_WASM_CC to the SDK clang executable. The CLI supplies that path to Blood only for the
  WebAssembly build. Native libraries and Node addons keep using the host compiler.
- Use Node 24 for the JS/TS adapters and WASI runner. The optional native Node connector
  needs the Node headers and a C compiler. Set NODE_INCLUDE to the directory containing
  node_api.h if it is not next to the Node installation.
- The C++, Rust and Go smoke tests additionally need a C++20 compiler, rustc with unsafe
  extern block support, and Go 1.22+ with cgo enabled.
- Ruby source replay needs Ruby with `json` and `bigdecimal`. The translator itself runs in Python.

### Follow official Blood releases

The CLI uses `blood` on `PATH` until you install a managed compiler. Check
the official [anomalyco/blood releases](https://github.com/anomalyco/blood/releases)
without downloading a compiler, or opt in to updates. In JSON, `available`
means there is a managed compiler to install or upgrade. The check does
not execute or identify an external compiler on `PATH`. Use `doctor` for that.

```sh
blood-anything toolchain check
blood-anything toolchain sync --follow
blood-anything toolchain status
```

Add `--wasm` to `sync` to require WebAssembly as well as native verification.
Install Node, a Wasm-capable Clang and `wasm-ld` first. A bare `sync` installs
the latest release once and keeps the current follow preference. The managed
installer requires Python with `tarfile.data_filter`, `curl` and a supported
Linux or macOS host. It leaves system executables and project code untouched.

With `--follow` the first normal CLI compiler operation after an hour checks
[GitHub’s release endpoint](https://api.github.com/repos/anomalyco/blood/releases/latest)
for a newer stable, immutable release. There is no background process. Translating
without `--check` or `--verify`, previewing, status and audit stay offline.
Use `BA_TOOLCHAIN_OFFLINE=1` to skip automatic checks. An explicit compiler
path takes precedence. Reproducible CI can still use the pinned installer below.

Before a switch, the CLI cross-checks release assets and `SHA256SUMS.txt`,
verifies the downloaded bytes, stages a private SDK, checks its reported
version and replays 12 arithmetic and Unicode cases per selected target.
If discovery, download or a probe fails, the CLI warns and keeps the intact SDK.
It retries after an hour. Altered SDK files block use. You can still roll back
to a verified installation offline.

**When a project discovers an update**, the CLI tries the new compiler in
that run. This applies to `verify`, `bench`, `translate --verify`, `sync --verify`
and `go` when it verifies a port or benchmarks a candidate with `--accelerate`.
The selection changes only after a complete sampled replay with the staged
compiler. Timing can still favor the original application.

If a replay fails or stops halfway, `toolchain status` shows the waiting
release. Repair the port and repeat the same check with the original plan,
inputs and sampling settings. Use `verify DRAFT` for a failed translation
or source sync. For a benchmark, repeat the original command with the same
workloads and pair count. The CLI reuses the staged SDK immediately.
Other projects and a running watch keep the previous selection.
A concurrent pin or rollback wins.

An explicit `toolchain sync` overrides a pending replay. It checks the SDK
without running your application. The same SDK checks apply when a watch
or a build without project verification discovers a release first. To test
your application after that switch, [compare both compilers](#compare-your-application-after-an-upgrade).

```sh
blood-anything toolchain pin       # Pause following and retain this compiler
blood-anything toolchain rollback  # Return to the prior selection and pause
```

The first rollback after an initial install returns to `PATH`. The CLI keeps
installed versions under `~/.local/share/blood-anything/toolchains`. Set
`BA_TOOLCHAIN_HOME` to a trusted absolute directory for an isolated install.
Point `BA_TOOLCHAIN_CACHE` at an absolute directory with previously downloaded official archives to reuse them read-only. A new archive is removed as soon as it has been unpacked. Sync reuses a
previously verified SDK when the release and platform match.

### Follow the release feed while idle

After enabling `--follow`, leave this command open to check for releases
even when you are not compiling.

```sh
blood-anything toolchain watch
```

The watcher checks immediately, then every 15 minutes. Set `--interval 300`
for five-minute checks. It sends outbound HTTPS requests to the official
repository and uses GitHub's conditional requests when available. It opens no
inbound port, uploads no project files and never executes upstream branch tips.
Each candidate goes through the same archive and compiler checks as `sync`.

Ctrl-C stops the foreground process. The usual on-use checks continue.
Use `blood-anything toolchain pin` to stop both. A pin or rollback made
during a release check takes precedence. A watch notices a changed selection
at the next poll. `BA_TOOLCHAIN_OFFLINE=1` prevents watching.

For scripts use `toolchain watch --agent` to receive one JSON line per
check. Read `status`, `active_version` and `next_check_seconds`.
`updated` reports the previous release and the passed probes.
`unchanged` reports that the official release matches the selection.
`deferred` leaves the prior selection in place and backs off for at least
one hour, respecting longer server delays. `paused` ends the stream.

### Compare your application after an upgrade

After a managed compiler upgrade, replay a trusted draft with both releases.
The command runs your original code and generated adapters. Start with a
reviewed draft and preserve your existing target and sample settings.

```sh
blood-anything verify draft --against previous --agent
blood-anything status draft
```

`previous` selects the prior verified SDK recorded by the upgrade. This
command does not fetch a compiler or change the active release. On a first
installation there is no prior managed version. Pass an explicit path such
as `--against /opt/blood-old/blood` instead. For a plan, use
`verify --plan blood-anything.json --against previous`.

Each compiler builds the same edited package once, even for a directory
with several callers. Each caller keeps its own `compilers.json` next to its
verification evidence. Status checks both builds without running code.
A missing artifact or changed input makes the comparison stale. A passing
comparison means both builds matched the original on those samples only.
A later ordinary verification checks just its selected compiler.

On pushes, [Linux](../.github/workflows/ci.yml) and [macOS](../.github/workflows/macos.yml) check the official release alongside
the pinned compiler. When they differ, it also replays binary line counting
and Unicode edit distance with both binaries. A [mixed Python and JavaScript
draft](../scripts/check_migration.py) exercises build reuse, missing artifacts
and a deliberate mismatch. To repeat the latter check from the repo, run
`python3 scripts/check_migration.py --against /opt/blood-old/blood`.
Maintainers can [prepare the next pin from both successful push jobs](../CONTRIBUTING.md#use-both-ci-replays)
without keeping a second SDK locally. The repository pin changes only after
reviewing the [compiler replay](evidence.md#toolchain-and-bindings).
Read the release's upgrade notes before porting existing Blood code.
Use separate stores for different versions.

### Optional project-local compiler download

The [installer](../scripts/toolchain.py) reads the release registry. It downloads
two public release assets with curl, verifies both before extraction and declines to
overwrite a previous installation. Use Python 3.12+ for this script. Review it first.

```sh
python3 scripts/toolchain.py --dir .blood-anything/tools
export PATH="$PWD/.blood-anything/tools/blood:$PATH"
export BLOOD_WASM_LD="$(find "$PWD/.blood-anything/tools/wasi" -name wasm-ld -print -quit)"
export BA_WASM_CC="$(dirname "$BLOOD_WASM_LD")/clang"
blood-anything doctor
```

For the native challenge, add `--blood-version 0.0.25` and choose a fresh
directory. Reuse an installed toolchain across ports. The installer leaves
your shell profile alone. It reuses verified downloads in
`.blood-anything/downloads` or the directory you supply with `--cache`.

### When a second port cannot build

Managed builds use a temporary store per workspace. Check, lint and build
reuse it during the command. Updating a managed compiler leaves your existing
workspace databases intact.

For a compiler on PATH, leave `BLOOD_DB` unset so Blood can choose a store per workspace. If you set it
explicitly, give each port and compiler version a separate store. When Blood
reports that the store belongs to another workspace, keep the existing store
intact. Retry just that command without the override.

```sh
env -u BLOOD_DB blood-anything verify draft
```

A prepared plan keeps the selected inputs and targets. If a managed runner
prevents atomic renames, use a writable private temporary directory for
`TMPDIR` and `XDG_CACHE_HOME`.

## Release verification

```sh
python3 scripts/release.py --full --out dist/local
(cd dist/local && shasum -a 256 -c SHA256SUMS)
```

The command stages public paths, builds a source archive, wheel, npm tarball and source ZIP,
inspects their members and installs them in separate temporary directories.
It unpacks each source archive into a fresh directory, checks the local links
and audits the evidence there. Every package must pass the profile, comparison,
mismatch, skill and offline demo checks. The full mode
adds a real native port and a dual-target app. The release directory also contains the
portable HTML. No deployment or publishing command runs. Checksums detect changed bytes
only when their reference is trusted.
