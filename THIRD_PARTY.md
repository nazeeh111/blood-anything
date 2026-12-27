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

[Erkam Yaman's Rust Anything](https://github.com/erkamyaman/rust-anything) inspired the
profile-to-port workflow. [CLI-Anything](https://github.com/HKUDS/CLI-Anything) influenced
the use of a CLI as a common user and agent interface. This independent implementation
shares a name with several tools. [Research and comparisons](docs/research.md) lists the
reviewed projects, versions and the limits of the comparisons.
