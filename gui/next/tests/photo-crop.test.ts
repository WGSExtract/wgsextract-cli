import assert from "node:assert/strict";
import test from "node:test";
import {
  clampCropState,
  computeCropOutputSize,
  computeDisplayRect,
  computeSourceRect,
  coverScale,
  croppedFileName,
  DEFAULT_CROP_OUTPUT_SIZE,
  INITIAL_CROP_STATE,
  isDefaultCrop,
  isLikelySvgFile,
  MAX_CROP_ZOOM,
  maxPanOffsets,
  MIN_CROP_ZOOM,
  panCrop,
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

test("#2732: output size, filenames, default state, and SVG detection behave cleanly", () => {
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 1600, sh: 1600 }), DEFAULT_CROP_OUTPUT_SIZE);
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 320, sh: 320 }), 320);
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 48, sh: 48 }), 48);
  assert.equal(computeCropOutputSize({ sx: 0, sy: 0, sw: 1200, sh: 1200 }, 256), 256);

  assert.equal(isDefaultCrop(INITIAL_CROP_STATE), true);
  assert.equal(isDefaultCrop({ zoom: 1.1, offsetX: 0, offsetY: 0 }), false);
  assert.equal(isDefaultCrop({ zoom: 1, offsetX: 5, offsetY: 0 }), false);

  assert.equal(croppedFileName("portrait.webp", "image/jpeg"), "portrait.jpg");
  assert.equal(croppedFileName("portrait.png", "image/png"), "portrait.png");
  assert.equal(croppedFileName("  ", "image/jpeg"), "person_photo.jpg");

  assert.equal(isLikelySvgFile({ name: "vector.svg", type: "" }), true);
  assert.equal(isLikelySvgFile({ name: "photo.png", type: "image/svg+xml" }), true);
  assert.equal(isLikelySvgFile({ name: "photo.png", type: "image/png" }), false);
});
