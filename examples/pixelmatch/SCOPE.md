# Pixelmatch boundary

The oracle is the unmodified Mapbox code in [upstream](upstream/pixelmatch.mjs). Its ISC
[license](upstream/LICENSE) also applies to the adapted Blood files and the public bridge.

The port accepts non-overlapping, aligned Uint8Array or Node Buffer RGBA input and an optional
Uint8Array output. Width and height are integers from 0 through 65535. Use unit-interval
threshold and alpha, boolean options, RGB byte triples, a Uint8Array ignoreMask, and a
finite windowSize or Infinity. The adapter returns the count and writes the caller's buffer.
A null output requests the count alone. Clamped arrays, shared buffers, unaligned views,
accessor properties, invalid argument coercions, and overlapping output buffers are outside
this boundary. Floating-point decisions extremely close to a threshold can vary by runtime.

The workload uses rectangular rows of pixel pairs. Each pair contains two unsigned words
in RGBA order, most significant byte first. It records the count and every output byte,
including untouched bytes in a prefilled diff mask. The deliberate mutant writes a wrong
color channel and leaves the counting path alone. The source of that change is in the
reproduction script. The fixed implementation is in [port](port/compare.blood).
