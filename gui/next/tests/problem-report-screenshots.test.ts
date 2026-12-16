import assert from "node:assert/strict";
import test from "node:test";
import {
  createScreenshotEntry,
  extractClipboardImageFiles,
  isAcceptedScreenshotType,
  isScreenCaptureDismissedError,
  MAX_SCREENSHOT_BYTES,
  MAX_SCREENSHOTS,
  normalizeScreenshotFilename,
  pngDownloadFilename,
  revokeAllScreenshotUrls,
  revokeScreenshotUrl,
  supportsScreenCapture,
  validateScreenshotBlob,
  type ObjectUrlApi,
} from "../src/settings/problem-report-screenshots.ts";

test("isAcceptedScreenshotType accepts PNG, JPEG, and WebP (including MIME parameters) and rejects others", () => {
  assert.equal(isAcceptedScreenshotType("image/png"), true);
  assert.equal(isAcceptedScreenshotType("IMAGE/JPEG; charset=binary"), true);
  assert.equal(isAcceptedScreenshotType("image/webp"), true);
  assert.equal(isAcceptedScreenshotType("image/gif"), false);
  assert.equal(isAcceptedScreenshotType("image/svg+xml"), false);
  assert.equal(isAcceptedScreenshotType("text/plain"), false);
  assert.equal(isAcceptedScreenshotType(""), false);
});

test("validateScreenshotBlob enforces max count, MIME type, non-empty size, and max byte size", () => {
  assert.equal(validateScreenshotBlob({ type: "image/png", size: 1024 }, 0), null);
  assert.equal(validateScreenshotBlob({ type: "image/jpeg", size: MAX_SCREENSHOT_BYTES }, MAX_SCREENSHOTS - 1), null);

  assert.equal(validateScreenshotBlob({ type: "image/png", size: 1024 }, MAX_SCREENSHOTS), "limit_reached");
  assert.equal(validateScreenshotBlob({ type: "image/gif", size: 1024 }, 0), "unsupported_type");
  assert.equal(validateScreenshotBlob({ type: "image/png", size: 0 }, 0), "empty_file");
  assert.equal(validateScreenshotBlob({ type: "image/webp", size: MAX_SCREENSHOT_BYTES + 1 }, 0), "too_large");
});

test("normalizeScreenshotFilename sanitizes paths/control chars and falls back to indexed names", () => {
  assert.equal(normalizeScreenshotFilename("crash.png", "image/png", 1), "crash.png");
  assert.equal(normalizeScreenshotFilename("folder\\subfolder\\shot.jpg", "image/jpeg", 2), "shot.jpg");
  assert.equal(normalizeScreenshotFilename("/tmp/dir/capture.webp", "image/webp", 3), "capture.webp");
  assert.equal(normalizeScreenshotFilename("   ", "image/png", 1), "screenshot-1.png");
  assert.equal(normalizeScreenshotFilename(undefined, "image/jpeg", 2), "screenshot-2.jpg");
  assert.equal(normalizeScreenshotFilename(undefined, "image/webp", 3), "screenshot-3.webp");
});

test("pngDownloadFilename guarantees a .png extension", () => {
  assert.equal(pngDownloadFilename("screen.png"), "screen.png");
  assert.equal(pngDownloadFilename("SCREEN.PNG"), "SCREEN.PNG");
  assert.equal(pngDownloadFilename("photo.jpg"), "photo.png");
  assert.equal(pngDownloadFilename("photo.jpeg"), "photo.png");
  assert.equal(pngDownloadFilename("capture.webp"), "capture.png");
  assert.equal(pngDownloadFilename("clipboard"), "clipboard.png");
});

test("extractClipboardImageFiles extracts images from items, falls back to files, and ignores plain text", () => {
  const pngFile = new File([new Uint8Array([1, 2, 3])], "pasted.png", { type: "image/png" });
  const textFile = new File(["hello"], "note.txt", { type: "text/plain" });

  assert.deepEqual(
    extractClipboardImageFiles({
      items: [
        { kind: "string", type: "text/plain", getAsFile: () => null },
        { kind: "file", type: "text/plain", getAsFile: () => textFile },
        { kind: "file", type: "image/png", getAsFile: () => pngFile },
      ],
    }),
    [pngFile]
  );

  // Fallback to files when items yields no image files.
  assert.deepEqual(
    extractClipboardImageFiles({
      items: [{ kind: "string", type: "text/plain", getAsFile: () => null }],
      files: [textFile, pngFile],
    }),
    [pngFile]
  );

  // Plain text paste returns empty array so text inputs keep normal paste behavior.
  assert.deepEqual(
    extractClipboardImageFiles({
      items: [{ kind: "string", type: "text/plain", getAsFile: () => null }],
      files: [],
    }),
    []
  );
  assert.deepEqual(extractClipboardImageFiles(null), []);
});

test("supportsScreenCapture and isScreenCaptureDismissedError handle capability and user cancellation", () => {
  assert.equal(supportsScreenCapture(undefined), false);
  assert.equal(supportsScreenCapture({ mediaDevices: undefined as unknown as MediaDevices }), false);
  assert.equal(
    supportsScreenCapture({
      mediaDevices: { getDisplayMedia: () => Promise.resolve({} as MediaStream) } as unknown as MediaDevices,
    }),
    true
  );

  assert.equal(isScreenCaptureDismissedError({ name: "NotAllowedError" }), true);
  assert.equal(isScreenCaptureDismissedError({ name: "AbortError" }), true);
  assert.equal(isScreenCaptureDismissedError(new Error("Unknown capture error")), false);
  assert.equal(isScreenCaptureDismissedError(null), false);
});

test("createScreenshotEntry and revoke helpers track and release every object URL without leaks", () => {
  let seq = 0;
  const active = new Set<string>();
  const revoked: string[] = [];
  const fakeUrls: ObjectUrlApi = {
    createObjectURL() {
      seq += 1;
      const url = `blob:test-${seq}`;
      active.add(url);
      return url;
    },
    revokeObjectURL(url) {
      active.delete(url);
      revoked.push(url);
    },
  };

  const first = createScreenshotEntry(
    {
      blob: new Blob([new Uint8Array([1, 2, 3, 4])], { type: "image/png" }),
      name: "first.png",
      source: "file",
      index: 1,
      width: 640,
      height: 480,
    },
    fakeUrls
  );
  const second = createScreenshotEntry(
    {
      blob: new Blob([new Uint8Array([5, 6])], { type: "image/webp" }),
      source: "paste",
      index: 2,
    },
    fakeUrls
  );

  assert.equal(first.objectUrl, "blob:test-1");
  assert.equal(first.width, 640);
  assert.equal(first.height, 480);
  assert.equal(second.name, "screenshot-2.webp");
  assert.equal(second.width, undefined);
  assert.equal(active.size, 2);

  revokeScreenshotUrl(first, fakeUrls);
  assert.deepEqual(revoked, ["blob:test-1"]);
  assert.equal(active.size, 1);

  revokeAllScreenshotUrls([second], fakeUrls);
  assert.deepEqual(revoked, ["blob:test-1", "blob:test-2"]);
  assert.equal(active.size, 0);
});
