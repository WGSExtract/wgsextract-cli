import assert from "node:assert/strict";
import test from "node:test";
import { createLinkedTimeoutSignal } from "../src/person-photo.ts";
import {
  clampCropState,
  computeCropOutputSize,
  computeDisplayRect,
  computeSourceRect,
  coverScale,
  croppedFileName,
  decodePhotoForCrop,
  DEFAULT_CROP_OUTPUT_SIZE,
  INITIAL_CROP_STATE,
  isAnimatedImageBlob,
  isAnimatedImageHeader,
  isDefaultCrop,
  isLikelySvgFile,
  MAX_CROP_ZOOM,
  maxPanOffsets,
  MIN_CROP_ZOOM,
  panCrop,
  pinchCrop,
  rescaleCropState,
  zoomCropAt,
  type CropImageDimensions,
} from "../src/routes/library/photo-crop.ts";

function assertNear(actual: number, expected: number, epsilon = 1e-6, message?: string) {
  assert.ok(
    Math.abs(actual - expected) <= epsilon,
    `${message ? `${message}: ` : ""}expected ${actual} to be within ${epsilon} of ${expected}`
  );
}

test("#2732: coverScale fills the crop circle for every aspect ratio and rejects invalid sizes", () => {
  assertNear(coverScale({ width: 1000, height: 1000 }, 250), 0.25);
  assertNear(coverScale({ width: 1600, height: 800 }, 200), 0.25);
  assertNear(coverScale({ width: 800, height: 1600 }, 200), 0.25);
  assertNear(coverScale({ width: 4000, height: 200 }, 256), 1.28);
  assertNear(coverScale({ width: 200, height: 4000 }, 256), 1.28);
  assertNear(coverScale({ width: 48, height: 48 }, 240), 5);

  assert.equal(coverScale({ width: 0, height: 100 }, 200), 0);
  assert.equal(coverScale({ width: 100, height: -1 }, 200), 0);
  assert.equal(coverScale({ width: 100, height: 100 }, 0), 0);
  assert.equal(coverScale({ width: Number.NaN, height: 100 }, 200), 0);
});

test("#2732: clampCropState and computeDisplayRect never expose empty gaps across aspect ratios and zoom levels", () => {
  const aspectCases: CropImageDimensions[] = [
    { width: 1000, height: 1000 }, // square
    { width: 1600, height: 800 }, // 2:1 landscape
    { width: 800, height: 1600 }, // 1:2 portrait
    { width: 4000, height: 200 }, // 20:1 extreme horizontal panorama
    { width: 200, height: 4000 }, // 1:20 extreme vertical panorama
    { width: 64, height: 96 }, // small portrait
  ];
  const stageSize = 320;
  const cropDiameter = 268.8;
  const cropLeft = (stageSize - cropDiameter) / 2;
  const cropRight = cropLeft + cropDiameter;

  for (const image of aspectCases) {
    for (const rawZoom of [0.2, MIN_CROP_ZOOM, 1.5, 2.5, MAX_CROP_ZOOM, 9.9]) {
      for (const [rawX, rawY] of [
        [-10_000, -10_000],
        [10_000, 10_000],
        [-10_000, 10_000],
        [10_000, -10_000],
        [0, 0],
      ] as const) {
        const clamped = clampCropState({ zoom: rawZoom, offsetX: rawX, offsetY: rawY }, image, cropDiameter);
        assert.ok(clamped.zoom >= MIN_CROP_ZOOM && clamped.zoom <= MAX_CROP_ZOOM);

        const display = computeDisplayRect(image, stageSize, cropDiameter, clamped);
        assert.ok(display.left <= cropLeft + 1e-6, `left gap for ${image.width}x${image.height} at z=${clamped.zoom}`);
        assert.ok(
          display.left + display.width >= cropRight - 1e-6,
          `right gap for ${image.width}x${image.height} at z=${clamped.zoom}`
        );
        assert.ok(display.top <= cropLeft + 1e-6, `top gap for ${image.width}x${image.height} at z=${clamped.zoom}`);
        assert.ok(
          display.top + display.height >= cropRight - 1e-6,
          `bottom gap for ${image.width}x${image.height} at z=${clamped.zoom}`
        );

        const rect = computeSourceRect(image, cropDiameter, clamped);
        assert.ok(rect.sx >= 0 && rect.sy >= 0);
        assert.ok(rect.sx + rect.sw <= image.width + 1e-6);
        assert.ok(rect.sy + rect.sh <= image.height + 1e-6);
        assertNear(rect.sw, rect.sh, 1e-6, "source crop must stay square");
      }
    }
  }
});

test("#2732: panCrop clamps per-axis pan bounds accurately for square, landscape, and portrait photos", () => {
  // Square at 1x cannot pan; at 2x can pan +-100px for a 200px circle.
  const square: CropImageDimensions = { width: 800, height: 800 };
  assert.deepEqual(maxPanOffsets(square, 200, 1), { maxX: 0, maxY: 0 });
  assert.deepEqual(panCrop(INITIAL_CROP_STATE, 50, -50, square, 200), { zoom: 1, offsetX: 0, offsetY: 0 });
  assert.deepEqual(maxPanOffsets(square, 200, 2), { maxX: 100, maxY: 100 });
  assert.deepEqual(panCrop({ zoom: 2, offsetX: 0, offsetY: 0 }, 150, -180, square, 200), {
    zoom: 2,
    offsetX: 100,
    offsetY: -100,
  });

  // Landscape 1600x800 in a 200px circle at 1x: rendered 400x200 -> maxX = 100, maxY = 0.
  const landscape: CropImageDimensions = { width: 1600, height: 800 };
  assert.deepEqual(maxPanOffsets(landscape, 200, 1), { maxX: 100, maxY: 0 });
  assert.deepEqual(panCrop(INITIAL_CROP_STATE, -140, 80, landscape, 200), {
    zoom: 1,
    offsetX: -100,
    offsetY: 0,
  });

  // Portrait 800x1600 in a 200px circle at 1x: rendered 200x400 -> maxX = 0, maxY = 100.
  const portrait: CropImageDimensions = { width: 800, height: 1600 };
  assert.deepEqual(maxPanOffsets(portrait, 200, 1), { maxX: 0, maxY: 100 });
  assert.deepEqual(panCrop(INITIAL_CROP_STATE, 80, 140, portrait, 200), {
    zoom: 1,
    offsetX: 0,
    offsetY: 100,
  });
});

test("#2732: zoomCropAt preserves center pixel or off-center pointer focal pixel and re-clamps on zoom out", () => {
  const image: CropImageDimensions = { width: 1000, height: 1000 };
  const cropDiameter = 250;

  // 1. Zooming around viewport center (0, 0) keeps the center source pixel fixed.
  const start = { zoom: 2, offsetX: 40, offsetY: -30 };
  const beforeCenter = computeSourceRect(image, cropDiameter, start);
  const zoomedIn = zoomCropAt(start, 3, { x: 0, y: 0 }, image, cropDiameter);
  const afterCenter = computeSourceRect(image, cropDiameter, zoomedIn);
  assertNear(afterCenter.sx + afterCenter.sw / 2, beforeCenter.sx + beforeCenter.sw / 2, 1e-6);
  assertNear(afterCenter.sy + afterCenter.sh / 2, beforeCenter.sy + beforeCenter.sh / 2, 1e-6);

  // 2. Zooming around an off-center focal point keeps that source pixel under the same viewport point.
  const focal = { x: 50, y: -40 };
  const scale1 = coverScale(image, cropDiameter) * 1.5;
  const state1 = { zoom: 1.5, offsetX: 10, offsetY: 5 };
  const sourceAtFocalBefore = {
    x: image.width / 2 + (focal.x - state1.offsetX) / scale1,
    y: image.height / 2 + (focal.y - state1.offsetY) / scale1,
  };
  const state2 = zoomCropAt(state1, 3, focal, image, cropDiameter);
  const scale2 = coverScale(image, cropDiameter) * state2.zoom;
  const sourceAtFocalAfter = {
    x: image.width / 2 + (focal.x - state2.offsetX) / scale2,
    y: image.height / 2 + (focal.y - state2.offsetY) / scale2,
  };
  assertNear(sourceAtFocalAfter.x, sourceAtFocalBefore.x, 1e-6);
  assertNear(sourceAtFocalAfter.y, sourceAtFocalBefore.y, 1e-6);

  // 3. Zooming back to 1x on a square image re-clamps offsets cleanly back to (0, 0).
  const zoomedOut = zoomCropAt(state2, 1, focal, image, cropDiameter);
  assert.deepEqual(zoomedOut, { zoom: 1, offsetX: 0, offsetY: 0 });
});

test("#2732: computeSourceRect maps exact source pixels for centered, edge-panned, and zoomed crops", () => {
  // Landscape 1600x800 in 200px circle.
  const landscape: CropImageDimensions = { width: 1600, height: 800 };
  const centered = computeSourceRect(landscape, 200, INITIAL_CROP_STATE);
  assert.deepEqual(centered, { sx: 400, sy: 0, sw: 800, sh: 800 });

  // Dragging image right (+100px) reveals the leftmost 800x800 square.
  const leftEdge = computeSourceRect(landscape, 200, { zoom: 1, offsetX: 100, offsetY: 0 });
  assert.deepEqual(leftEdge, { sx: 0, sy: 0, sw: 800, sh: 800 });

  // Dragging image left (-100px) reveals the rightmost 800x800 square.
  const rightEdge = computeSourceRect(landscape, 200, { zoom: 1, offsetX: -100, offsetY: 0 });
  assert.deepEqual(rightEdge, { sx: 800, sy: 0, sw: 800, sh: 800 });

  // Square 1000x1000 zoomed 2x in 250px circle with (+62.5, -62.5) offset -> [125..625, 375..875].
  const zoomed = computeSourceRect({ width: 1000, height: 1000 }, 250, { zoom: 2, offsetX: 62.5, offsetY: -62.5 });
  assert.deepEqual(zoomed, { sx: 125, sy: 375, sw: 500, sh: 500 });
});

test("#2732: rescaleCropState preserves the exact source crop when the stage resizes", () => {
  const image: CropImageDimensions = { width: 1800, height: 1200 };
  const initial = { zoom: 2.2, offsetX: -48, offsetY: 36 };
  const before = computeSourceRect(image, 268.8, initial);
  const rescaled = rescaleCropState(initial, 268.8, 210, image);
  const after = computeSourceRect(image, 210, rescaled);
  assertNear(after.sx, before.sx, 1e-6);
  assertNear(after.sy, before.sy, 1e-6);
  assertNear(after.sw, before.sw, 1e-6);
  assertNear(after.sh, before.sh, 1e-6);
});

test("#2732: pinchCrop combines midpoint pan + zoom before clamping once at final zoom, and supports continued 1-finger drag", () => {
  const square: CropImageDimensions = { width: 1000, height: 1000 };
  const cropDiameter = 200;

  // Starting at 1x on a square image, maxPanOffsets is (0, 0).
  // Pinching out to 2x while translating midpoint by (+30, -20) must preserve the midpoint shift
  // instead of clamping translation to (0, 0) at 1x before zooming.
  const prevMid = { x: 20, y: 10 };
  const nextMid = { x: 50, y: -10 };
  const pinched = pinchCrop(INITIAL_CROP_STATE, prevMid, nextMid, 100, 200, square, cropDiameter);
  assertNear(pinched.zoom, 2, 1e-6);
  // Expected: nextMid - (prevMid - 0) * 2 = (50 - 40, -10 - 20) = (10, -30), well inside +-100 at 2x.
  assertNear(pinched.offsetX, 10, 1e-6);
  assertNear(pinched.offsetY, -30, 1e-6);

  // Verify the exact source pixel under prevMid at 1x moved directly under nextMid at 2x.
  const scale1 = coverScale(square, cropDiameter) * 1;
  const scale2 = coverScale(square, cropDiameter) * pinched.zoom;
  assertNear(
    square.width / 2 + (nextMid.x - pinched.offsetX) / scale2,
    square.width / 2 + (prevMid.x - INITIAL_CROP_STATE.offsetX) / scale1,
    1e-6
  );
  assertNear(
    square.height / 2 + (nextMid.y - pinched.offsetY) / scale2,
    square.height / 2 + (prevMid.y - INITIAL_CROP_STATE.offsetY) / scale1,
    1e-6
  );

  // After lifting one finger, continuing with a 1-finger drag pans smoothly from the pinched state.
  const dragged = panCrop(pinched, 25, -15, square, cropDiameter);
  assertNear(dragged.zoom, 2, 1e-6);
  assertNear(dragged.offsetX, 35, 1e-6);
  assertNear(dragged.offsetY, -45, 1e-6);

  // Extreme pinch + translation still clamps cleanly at final zoom without exposing gaps.
  const extreme = pinchCrop(INITIAL_CROP_STATE, { x: 0, y: 0 }, { x: 500, y: -500 }, 50, 100, square, cropDiameter);
  assertNear(extreme.zoom, 2, 1e-6);
  assertNear(extreme.offsetX, 100, 1e-6);
  assertNear(extreme.offsetY, -100, 1e-6);
});

test("#2732: output size floors fractional source sizes (7px at 4x -> 1px), and detects animated headers", () => {
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 1600, sh: 1600 }), DEFAULT_CROP_OUTPUT_SIZE);
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 320, sh: 320 }), 320);
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 48, sh: 48 }), 48);
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 1200, sh: 1200 }, 256), 256);

  // 7x7 image zoomed 4x -> sourceSide = 1.75 -> floored to 1 (never upscaled to 2).
  const tinyRect = computeSourceRect({ width: 7, height: 7 }, 268.8, { zoom: 4, offsetX: 0, offsetY: 0 });
  assertNear(tinyRect.sw, 1.75, 1e-6);
  assert.equal(computeCropOutputSize(tinyRect), 1);
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 3.9, sh: 3.9 }), 3);

  assert.equal(isDefaultCrop(INITIAL_CROP_STATE), true);
  assert.equal(isDefaultCrop({ zoom: 1.1, offsetX: 0, offsetY: 0 }), false);
  assert.equal(isDefaultCrop({ zoom: 1, offsetX: 5, offsetY: 0 }), false);

  assert.equal(croppedFileName("portrait.webp", "image/jpeg"), "portrait.jpg");
  assert.equal(croppedFileName("portrait.png", "image/png"), "portrait.png");
  assert.equal(croppedFileName("  ", "image/jpeg"), "person_photo.jpg");

  assert.equal(isLikelySvgFile({ name: "vector.svg", type: "" }), true);
  assert.equal(isLikelySvgFile({ name: "photo.png", type: "image/svg+xml" }), true);
  assert.equal(isLikelySvgFile({ name: "photo.png", type: "image/png" }), false);

  // Animated header detection: GIF, animated WebP (VP8X + 0x02), APNG (acTL before IDAT), vs static PNG/WebP/JPEG.
  assert.equal(isAnimatedImageHeader(new Uint8Array(), "image/gif", "anim.gif"), true);
  assert.equal(isAnimatedImageHeader(new TextEncoder().encode("GIF89a"), "", "anim.bin"), true);
  const animWebp = new Uint8Array(24);
  animWebp.set(new TextEncoder().encode("RIFF"), 0);
  animWebp.set(new TextEncoder().encode("WEBPVP8X"), 8);
  animWebp[20] = 0x02;
  assert.equal(isAnimatedImageHeader(animWebp, "image/webp", "anim.webp"), true);
  animWebp[20] = 0x10; // alpha only, not animated
  assert.equal(isAnimatedImageHeader(animWebp, "image/webp", "static.webp"), false);
  const apng = new Uint8Array([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00, 0x00, 0x08, 0x61, 0x63, 0x54, 0x4c,
  ]);
  assert.equal(isAnimatedImageHeader(apng, "image/png", "anim.png"), true);
  const staticPng = new Uint8Array([
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00, 0x00, 0x04, 0x49, 0x44, 0x41, 0x54,
  ]);
  assert.equal(isAnimatedImageHeader(staticPng, "image/png", "static.png"), false);
});

function makePngChunk(type: string, dataLength: number): Uint8Array<ArrayBuffer> {
  const chunk = new Uint8Array(12 + dataLength);
  chunk[0] = (dataLength >>> 24) & 0xff;
  chunk[1] = (dataLength >>> 16) & 0xff;
  chunk[2] = (dataLength >>> 8) & 0xff;
  chunk[3] = dataLength & 0xff;
  chunk.set(new TextEncoder().encode(type), 4);
  return chunk;
}

test("#2732: isAnimatedImageBlob walks PNG chunks past 4 KiB metadata to detect APNG acTL and ignores static PNGs", async () => {
  const signature = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  const ihdr = makePngChunk("IHDR", 13);
  const largeMetadata = makePngChunk("tEXt", 6 * 1024); // > 4 KiB before acTL
  const actl = makePngChunk("acTL", 8);
  const idat = makePngChunk("IDAT", 4);
  const iend = makePngChunk("IEND", 0);

  const apngAfter6K = new Blob([signature, ihdr, largeMetadata, actl, idat, iend], { type: "image/png" });
  assert.equal(await isAnimatedImageBlob(apngAfter6K, "large-meta.png"), true);

  const staticAfter6K = new Blob([signature, ihdr, largeMetadata, idat, iend], { type: "image/png" });
  assert.equal(await isAnimatedImageBlob(staticAfter6K, "large-meta-static.png"), false);

  // Animated AVIF (`avis` compatible brand in ftyp box, including past 64 bytes) is detected.
  const avifBytes = new Uint8Array(68);
  avifBytes[3] = 68;
  avifBytes.set(new TextEncoder().encode("ftypavif"), 4);
  for (let offset = 16; offset < 64; offset += 4) {
    avifBytes.set(new TextEncoder().encode("mif1"), offset);
  }
  avifBytes.set(new TextEncoder().encode("avis"), 64);
  assert.equal(await isAnimatedImageBlob(new Blob([avifBytes], { type: "image/avif" }), "anim.avif"), true);
  // Declared size 0 extends to EOF per ISO BMFF.
  avifBytes[3] = 0;
  assert.equal(await isAnimatedImageBlob(new Blob([avifBytes], { type: "image/avif" }), "anim-eof.avif"), true);
});

test("#2732: decodePhotoForCrop fails closed and revokes the animated URL if first-frame freezing fails", async (t) => {
  const prevImage = Object.getOwnPropertyDescriptor(globalThis, "Image");
  const prevDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const prevCreate = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
  const prevRevoke = Object.getOwnPropertyDescriptor(URL, "revokeObjectURL");

  const created: string[] = [];
  const revoked: string[] = [];
  class StubImage {
    decoding = "async";
    naturalWidth = 32;
    naturalHeight = 32;
    onload: (() => void) | null = null;
    onerror: (() => void) | null = null;
    set src(_value: string) {
      queueMicrotask(() => this.onload?.());
    }
  }
  Object.defineProperty(globalThis, "Image", { configurable: true, writable: true, value: StubImage });
  let mode: "null-ctx" | "throw-draw" = "null-ctx";
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    writable: true,
    value: {
      createElement: () => ({
        width: 0,
        height: 0,
        getContext: () =>
          mode === "null-ctx"
            ? null
            : {
                drawImage: () => {
                  throw new Error("canvas drawImage failed");
                },
              },
      }),
    },
  });
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    writable: true,
    value: () => {
      const next = `blob:stub-anim-${created.length + 1}`;
      created.push(next);
      return next;
    },
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    writable: true,
    value: (url: string) => {
      revoked.push(url);
    },
  });
  t.after(() => {
    if (prevImage) Object.defineProperty(globalThis, "Image", prevImage);
    else Reflect.deleteProperty(globalThis, "Image");
    if (prevDocument) Object.defineProperty(globalThis, "document", prevDocument);
    else Reflect.deleteProperty(globalThis, "document");
    if (prevCreate) Object.defineProperty(URL, "createObjectURL", prevCreate);
    if (prevRevoke) Object.defineProperty(URL, "revokeObjectURL", prevRevoke);
  });

  const gifBlob = new Blob([new TextEncoder().encode("GIF89a")], { type: "image/gif" });
  const result = await decodePhotoForCrop(gifBlob, "animated.gif");
  assert.equal(result, null, "must fail closed instead of returning an unfrozen animated URL");
  assert.deepEqual(revoked, created, "must revoke the animated object URL on freeze failure");

  mode = "throw-draw";
  const thrownResult = await decodePhotoForCrop(gifBlob, "animated.gif");
  assert.equal(thrownResult, null, "must catch thrown freeze errors and fail closed");
  assert.deepEqual(revoked, created, "must revoke the animated object URL when freeze throws");
});

test("#2732: createLinkedTimeoutSignal forwards caller abort even when AbortSignal.any is unavailable", (t) => {
  const originalAny = Object.getOwnPropertyDescriptor(AbortSignal, "any");
  Object.defineProperty(AbortSignal, "any", { configurable: true, writable: true, value: undefined });
  t.after(() => {
    if (originalAny) Object.defineProperty(AbortSignal, "any", originalAny);
  });

  const parent = new AbortController();
  const linked = createLinkedTimeoutSignal(parent.signal, 30_000);
  assert.equal(linked.signal.aborted, false);
  const reason = new Error("dialog closed");
  parent.abort(reason);
  assert.equal(linked.signal.aborted, true);
  assert.equal(linked.signal.reason, reason);
  linked.cleanup();

  // Already-aborted parent aborts immediately without leaking a timer.
  const preAborted = new AbortController();
  preAborted.abort("already-stopped");
  const linkedPre = createLinkedTimeoutSignal(preAborted.signal, 30_000);
  assert.equal(linkedPre.signal.aborted, true);
  assert.equal(linkedPre.signal.reason, "already-stopped");
  linkedPre.cleanup();
});
