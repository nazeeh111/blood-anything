# Third-party code and assets

The CLI and its original examples use the MIT license. Code derived from an upstream work
retains that work's terms. The following sources are included to make offline comparisons
possible. Upstream authors do not endorse this project.

| Work | Included material | Source and terms |
| --- | --- | --- |
| Mapbox Pixelmatch 8.0.0 | Unmodified JavaScript oracle under a new extension, Blood and JavaScript port, inline browser copy and derived images | [40558aa](https://github.com/mapbox/pixelmatch/tree/40558aa7a835ce822771b564c88b644b455627df) · [ISC](examples/pixelmatch/upstream/LICENSE) |
| TheAlgorithms/Python | Original Python module, optimized Levenshtein function used as the reference | [9059f70](https://github.com/TheAlgorithms/Python/blob/9059f70e80e3be3c987b9e7c20d63f5053b0d440/strings/levenshtein_distance.py) · [MIT](examples/distance/upstream/LICENSE.python) |
| Sindre Sorhus, leven 4.2.0 | JavaScript module under a new extension, two-argument default export used as the reference | [0c8c7f4](https://github.com/sindresorhus/leven/tree/0c8c7f459c3bf29fcf4a0c679f7cced3c6c28a53) · [MIT](examples/distance/upstream/LICENSE.leven) |
| Anomaly Blood 0.0.25 | Runtime code linked into the browser demonstration | [Release](https://github.com/anomalyco/blood/releases/tag/v0.0.25) · [MIT and bundled notices](demo/blood-notices/) |
| USWDS Public Sans | Unmodified Regular and SemiBold WOFF2 files in the offline inspector | [e40fcf5](https://github.com/uswds/public-sans/tree/e40fcf567e44b4f5f08a658247663275fa1ad741) · [font terms](demo/LICENSE.font) · [OFL](demo/OFL.txt) |

The distance kernel is an independent rolling-row implementation for the two call sites.
The browser file includes the applicable notices. Its JavaScript oracle is enclosed in a
function to avoid global names. The only source transformation removes the module export.

The optional upstream test runner fetches pinned test files and [pngjs](https://github.com/pngjs/pngjs/tree/c565210c602527eb459f857eeb78183997482d5b)
into a local cache. Test fixtures and dependency packages are excluded from distribution.

## Translation inputs

The optional [Rust comparison](scripts/bench_rust_peer.py) uses Cinder's
[rust2blood benchmarks](https://github.com/cinderflaer/rust2blood/tree/ef7584defa0b665c38a2b7e78c8cb57676433dba/benches)
under the [MIT license](https://github.com/cinderflaer/rust2blood/blob/ef7584defa0b665c38a2b7e78c8cb57676433dba/LICENSE).
The [earlier revision](https://github.com/cinderflaer/rust2blood/tree/362834160a326b07b8e6e0236941572eba807b42/benches)
used the same medium input. The benchmark reads pinned Git objects locally.
The optional scale run executes the digest-checked upstream numeric input generator.
The fixtures, generator and peer executable are excluded from distribution.

The [replay](docs/evidence.md#automatic-translation-of-upstream-functions) fetches these sources
on demand. The [manifest](scripts/translation-inputs.json) pins commits, hashes and Rust line
ranges. The Rust selections follow [cmdr-chara’s external benchmark](https://github.com/cmdr-chara/blood-anything/blob/c70a38330ad91433c527a973975352e99c4ad9f1/benchmarks/external.py).

| Input | Attribution and terms |
| --- | --- |
| CPython `Lib/calendar.py` | Python Software Foundation · [PSF license](https://github.com/python/cpython/blob/823f0323ee6ec1402088b73bce1a38473cac36dc/LICENSE) |
| PNGJS `lib/paeth-predictor.js` saved as `.cjs` | Luke Page and original contributors, Kuba Niegowski · [MIT](https://github.com/pngjs/pngjs/blob/c565210c602527eb459f857eeb78183997482d5b/LICENSE) |
| TheAlgorithms/Rust math functions | The Algorithms · [MIT](https://github.com/TheAlgorithms/Rust/blob/976f1cdcdab3fab85301c38b28c28e6c5c503e9a/LICENSE) |
| imageproc Haar feature counts | PistonDevelopers · [MIT](https://github.com/image-rs/imageproc/blob/f28465ed1dcf35c55f9a7ebf2b22033bed168354/LICENSE) |
| Ryu division functions | David Tolnay, based on Ulf Adams’s work · [Apache 2.0 or Boost 1.0](https://github.com/dtolnay/ryu/blob/75f9e707e77c89717ffb9c2a01fe2c28a016cc82/src/d2s_intrinsics.rs#L1-L18) |

The [Go replay](evidence/go-stdlib.json) uses four files from a local Go 1.26.12
installation under the [Go authors’ BSD license](https://github.com/golang/go/blob/go1.26.12/LICENSE).
This repository includes the source digests, input generator and expected result digests.

The [native comparison](docs/comparison.md) reads the Rust inventory, shop,
shipping examples and two JavaScript test functions from a separate checkout
of [vincentkoc/blood-anything v0.3.0](https://github.com/vincentkoc/blood-anything/tree/8119453d9958005fea70ecec985a385c58dfc80b)
under its [MIT license](https://github.com/vincentkoc/blood-anything/blob/8119453d9958005fea70ecec985a385c58dfc80b/LICENSE).
The comparison stores hashes, measured results and diagnostics. The peer
tool and its examples remain in that separate checkout.

## Related projects

[Erkam Yaman's Rust Anything](https://github.com/erkamyaman/rust-anything) inspired the
profile-to-port workflow. [CLI-Anything](https://github.com/HKUDS/CLI-Anything) influenced
the use of a CLI as a common user and agent interface. This independent implementation
shares a name with several tools. [Research and comparisons](docs/research.md) lists the
reviewed projects, versions and the limits of the comparisons.
