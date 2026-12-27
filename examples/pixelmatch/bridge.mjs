// Public fast path for aligned Uint8Array RGBA data, including Buffer.
// See SCOPE.md for the supported subset of Pixelmatch 8.
export function pixelmatch(api) {
  return function pixelmatch(img1, img2, output, width, height, options = {}) {
    const { threshold = 0.1, alpha = 0.1, includeAA = false, diffMask = false,
      diffColor = [255, 0, 0], diffColorAlt = diffColor, aaColor = [255, 255, 0],
      ignoreMask, windowSize = Infinity, checkerboard = true } = options;
    if (!(img1 instanceof Uint8Array && img2 instanceof Uint8Array) ||
        (output && !(output instanceof Uint8Array)) ||
        (ignoreMask && !(ignoreMask instanceof Uint8Array)))
      throw new Error("Image data: Uint8Array, Uint8ClampedArray or Buffer expected.");
    if (img1.length !== img2.length || (output && output.length !== img1.length))
      throw new Error("Image sizes do not match. Image 1 size: " + img1.length + ", image 2 size: " + img2.length);
    if (!Number.isInteger(width) || !Number.isInteger(height) || width < 0 || height < 0)
      throw new RangeError("Use nonnegative integer dimensions");
    const n = width * height;
    if (img1.length !== n * 4)
      throw new Error("Image data size does not match width/height. Expecting " + n*4 + ". Got " + img1.length);
    if (ignoreMask && ignoreMask.length !== n)
      throw new Error("Ignore mask size does not match image width/height. Expecting " + n + ". Got " + ignoreMask.length);
    if (img1.byteOffset % 4 || img2.byteOffset % 4 || width > 65535 || height > 65535 ||
        !(threshold >= 0 && threshold <= 1 && alpha >= 0 && alpha <= 1))
      throw new RangeError("Input outside port bounds");
    const flags = Number(Boolean(includeAA)) | Number(Boolean(diffMask)) << 1 | Number(Boolean(checkerboard)) << 2;
    const palette = Uint8Array.of(...diffColor, ...(diffColorAlt || diffColor), ...aaColor);
    const window = Number.isFinite(windowSize) ? Math.min(Math.max(1, Math.floor(windowSize)), width, height) : 0;
    return api.compare_rgba(img1, img2, output || new Uint8Array(), width, height, threshold, alpha,
      flags, palette, ignoreMask || new Uint8Array(), window);
  };
}
