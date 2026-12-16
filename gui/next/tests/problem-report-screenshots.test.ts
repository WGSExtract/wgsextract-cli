import assert from "node:assert/strict";
import test from "node:test";
import {
  captureScreenPng,
  copyScreenshotToClipboard,
  createScreenshotEntry,
  detectBlobImageMimeType,
  detectImageMimeTypeFromBytes,
  extractClipboardImageFiles,
  isAcceptedScreenshotType,
  isScreenCaptureDismissedError,
  MAX_SCREENSHOT_BYTES,
  MAX_SCREENSHOTS,
  normalizeScreenshotFilename,
  pngDownloadFilename,
  prepareScreenshotEntry,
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

test("detectImageMimeTypeFromBytes and detectBlobImageMimeType validate PNG, JPEG, and WebP magic bytes", async () => {
  const pngHeader = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00]);
  const jpegHeader = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10]);
  const webpHeader = new Uint8Array([0x52, 0x49, 0x46, 0x46, 0x24, 0x00, 0x00, 0x00, 0x57, 0x45, 0x42, 0x50]);
  const plainText = new TextEncoder().encode("not actually a png file");
  const gifHeader = new TextEncoder().encode("GIF89a......");
  const riffWav = new TextEncoder().encode("RIFF1234WAVE");

  assert.equal(detectImageMimeTypeFromBytes(pngHeader), "image/png");
  assert.equal(detectImageMimeTypeFromBytes(jpegHeader), "image/jpeg");
  assert.equal(detectImageMimeTypeFromBytes(webpHeader), "image/webp");
  assert.equal(detectImageMimeTypeFromBytes(plainText), null);
  assert.equal(detectImageMimeTypeFromBytes(gifHeader), null);
  assert.equal(detectImageMimeTypeFromBytes(riffWav), null);
  assert.equal(detectImageMimeTypeFromBytes(new Uint8Array([0x89, 0x50])), null);

  assert.equal(await detectBlobImageMimeType(new Blob([pngHeader], { type: "image/png" })), "image/png");
  assert.equal(await detectBlobImageMimeType(new Blob([plainText], { type: "image/png" })), null);
});

test("prepareScreenshotEntry rejects bad.png plain text and corrupt images and revokes temporary URLs", async () => {
  let seq = 0;
  const active = new Set<string>();
  const revoked: string[] = [];
  const fakeUrls: ObjectUrlApi = {
    createObjectURL() {
      seq += 1;
      const url = `blob:prepare-${seq}`;
      active.add(url);
      return url;
    },
    revokeObjectURL(url) {
      active.delete(url);
      revoked.push(url);
    },
  };

  // Plain text renamed bad.png fails magic-byte inspection without creating any card or URL.
  const badPng = new File(["plain text disguised as png"], "bad.png", { type: "image/png" });
  const badResult = await prepareScreenshotEntry({ blob: badPng, name: badPng.name, source: "file", index: 1 }, 0, {
    urls: fakeUrls,
    readDimensions: () => Promise.resolve({ width: 100, height: 100 }),
  });
  assert.deepEqual(badResult, { ok: false, error: "unsupported_type" });
  assert.equal(seq, 0);
  assert.equal(active.size, 0);

  // Valid PNG header with corrupt body fails image decoding and immediately revokes its temporary URL.
  const corruptPng = new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0xff])], "corrupt.png", {
    type: "image/png",
  });
  const corruptResult = await prepareScreenshotEntry(
    { blob: corruptPng, name: corruptPng.name, source: "file", index: 1 },
    0,
    { urls: fakeUrls, readDimensions: () => Promise.resolve(undefined) }
  );
  assert.deepEqual(corruptResult, { ok: false, error: "unsupported_type" });
  assert.deepEqual(revoked, ["blob:prepare-1"]);
  assert.equal(active.size, 0);

  // JPEG bytes declared as image/png normalize mimeType/blob.type to image/jpeg so Save PNG converts genuinely.
  const misnamedJpeg = new File([new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10])], "renamed.png", {
    type: "image/png",
  });
  const jpegResult = await prepareScreenshotEntry(
    { blob: misnamedJpeg, name: misnamedJpeg.name, source: "file", index: 2 },
    0,
    { urls: fakeUrls, readDimensions: () => Promise.resolve({ width: 320, height: 200 }) }
  );
  assert.equal(jpegResult.ok, true);
  if (jpegResult.ok) {
    assert.equal(jpegResult.entry.mimeType, "image/jpeg");
    assert.equal(jpegResult.entry.blob.type, "image/jpeg");
    assert.equal(jpegResult.entry.width, 320);
    assert.equal(jpegResult.entry.height, 200);
    assert.equal(active.size, 1);
  }
});

test("prepareScreenshotEntry rejects truncated images when onload reports dimensions but img.decode() rejects and revokes the temporary URL", async () => {
  const origImage = Object.getOwnPropertyDescriptor(globalThis, "Image");

  let seq = 0;
  const active = new Set<string>();
  const revoked: string[] = [];
  const fakeUrls: ObjectUrlApi = {
    createObjectURL() {
      seq += 1;
      const url = `blob:decode-${seq}`;
      active.add(url);
      return url;
    },
    revokeObjectURL(url) {
      active.delete(url);
      revoked.push(url);
    },
  };

  let shouldRejectDecode = true;
  let decodeCalls = 0;
  class FakeDecodeImage {
    onload: (() => void) | null = null;
    onerror: (() => void) | null = null;
    naturalWidth = 0;
    naturalHeight = 0;

    set src(_value: string) {
      queueMicrotask(() => {
        this.naturalWidth = 16;
        this.naturalHeight = 16;
        this.onload?.();
      });
    }

    decode(): Promise<void> {
      decodeCalls += 1;
      return shouldRejectDecode ? Promise.reject(new Error("The source image cannot be decoded.")) : Promise.resolve();
    }
  }

  Object.defineProperty(globalThis, "Image", {
    configurable: true,
    writable: true,
    value: FakeDecodeImage,
  });

  try {
    // Valid PNG magic header with truncated/corrupt pixel data: onload reports 16x16, but img.decode() rejects.
    const truncatedPng = new File(
      [
        new Uint8Array([
          0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00, 0x00, 0x0d, 0x49, 0x48, 0x44, 0x52,
        ]),
      ],
      "truncated.png",
      { type: "image/png" }
    );
    const rejected = await prepareScreenshotEntry(
      { blob: truncatedPng, name: truncatedPng.name, source: "file", index: 1 },
      0,
      { urls: fakeUrls }
    );
    assert.deepEqual(rejected, { ok: false, error: "unsupported_type" });
    assert.equal(decodeCalls, 1);
    assert.deepEqual(revoked, ["blob:decode-1"]);
    assert.equal(active.size, 0);

    // When img.decode() resolves with positive dimensions, the screenshot is accepted and keeps its object URL.
    shouldRejectDecode = false;
    const accepted = await prepareScreenshotEntry(
      { blob: truncatedPng, name: "valid.png", source: "file", index: 2 },
      0,
      { urls: fakeUrls }
    );
    assert.equal(accepted.ok, true);
    assert.equal(decodeCalls, 2);
    if (accepted.ok) {
      assert.equal(accepted.entry.width, 16);
      assert.equal(accepted.entry.height, 16);
      assert.equal(accepted.entry.objectUrl, "blob:decode-2");
    }
    assert.deepEqual(revoked, ["blob:decode-1"]);
    assert.equal(active.size, 1);
  } finally {
    if (origImage) Object.defineProperty(globalThis, "Image", origImage);
    else Reflect.deleteProperty(globalThis, "Image");
  }
});

test("copyScreenshotToClipboard invokes navigator.clipboard.write synchronously before JPEG->PNG conversion settles", async () => {
  const origNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const origClipboardItem = Object.getOwnPropertyDescriptor(globalThis, "ClipboardItem");

  const events: string[] = [];
  let capturedItems: unknown[] = [];
  let resolveConversion!: (blob: Blob) => void;
  const conversionPromise = new Promise<Blob>((resolve) => {
    resolveConversion = resolve;
  });

  class FakeClipboardItem {
    readonly data: Record<string, Blob | Promise<Blob>>;
    constructor(data: Record<string, Blob | Promise<Blob>>) {
      this.data = data;
    }
  }

  Object.defineProperty(globalThis, "ClipboardItem", {
    configurable: true,
    writable: true,
    value: FakeClipboardItem,
  });
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      clipboard: {
        write: async (items: unknown[]) => {
          events.push("clipboard.write");
          capturedItems = items;
          const first = items[0] as FakeClipboardItem;
          const pngBlob = await first.data["image/png"];
          events.push(`resolved:${pngBlob?.type ?? "missing"}`);
        },
      },
    },
  });

  try {
    const jpegBlob = new Blob([new Uint8Array([0xff, 0xd8, 0xff, 0xe0])], { type: "image/jpeg" });
    const writePromise = copyScreenshotToClipboard(jpegBlob, () => {
      events.push("convert.start");
      return conversionPromise;
    });

    // Synchronous user-gesture requirement: clipboard.write must already have been invoked
    // BEFORE the JPEG->PNG conversion promise settles!
    assert.deepEqual(events, ["convert.start", "clipboard.write"]);
    assert.equal(capturedItems.length, 1);
    const item = capturedItems[0] as FakeClipboardItem;
    assert.equal(item.data["image/png"], conversionPromise);

    resolveConversion(new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: "image/png" }));
    await writePromise;
    assert.deepEqual(events, ["convert.start", "clipboard.write", "resolved:image/png"]);
  } finally {
    if (origNavigator) Object.defineProperty(globalThis, "navigator", origNavigator);
    else Reflect.deleteProperty(globalThis, "navigator");
    if (origClipboardItem) Object.defineProperty(globalThis, "ClipboardItem", origClipboardItem);
    else Reflect.deleteProperty(globalThis, "ClipboardItem");
  }
});

test("captureScreenPng stops all tracks immediately when aborted before getDisplayMedia resolves without creating <video>", async () => {
  const origNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const origDocument = Object.getOwnPropertyDescriptor(globalThis, "document");

  let resolveStream!: (stream: MediaStream) => void;
  let videoCreated = false;
  let stoppedCount = 0;

  const fakeStream = {
    getTracks: () => [
      {
        stop() {
          stoppedCount += 1;
        },
      },
      {
        stop() {
          stoppedCount += 1;
        },
      },
    ],
  } as unknown as MediaStream;

  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      mediaDevices: {
        getDisplayMedia: () =>
          new Promise<MediaStream>((resolve) => {
            resolveStream = resolve;
          }),
      },
    },
  });
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: {
      createElement: () => {
        videoCreated = true;
        throw new Error("Should not create DOM elements after abort");
      },
    },
  });

  try {
    const controller = new AbortController();
    const capturePromise = captureScreenPng({ signal: controller.signal });
    // Simulate component unmount while user still has browser picker open.
    controller.abort();
    resolveStream(fakeStream);

    await assert.rejects(capturePromise, (error: unknown) => {
      assert.equal(isScreenCaptureDismissedError(error), true);
      return true;
    });
    assert.equal(stoppedCount, 2);
    assert.equal(videoCreated, false);
  } finally {
    if (origNavigator) Object.defineProperty(globalThis, "navigator", origNavigator);
    else Reflect.deleteProperty(globalThis, "navigator");
    if (origDocument) Object.defineProperty(globalThis, "document", origDocument);
    else Reflect.deleteProperty(globalThis, "document");
  }
});

test("captureScreenPng stops all tracks immediately when aborted or timed out while waiting for a video frame", async () => {
  const origNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const origDocument = Object.getOwnPropertyDescriptor(globalThis, "document");

  function installMockCaptureEnv() {
    let stoppedCount = 0;
    const listeners = new Map<string, Set<() => void>>();
    const fakeVideo = {
      muted: false,
      playsInline: false,
      srcObject: null as unknown,
      readyState: 0,
      videoWidth: 0,
      videoHeight: 0,
      play: () => Promise.resolve(),
      addEventListener(type: string, fn: () => void) {
        let set = listeners.get(type);
        if (!set) {
          set = new Set();
          listeners.set(type, set);
        }
        set.add(fn);
      },
      removeEventListener(type: string, fn: () => void) {
        listeners.get(type)?.delete(fn);
      },
    };
    const fakeStream = {
      getTracks: () => [
        {
          stop() {
            stoppedCount += 1;
          },
        },
      ],
    } as unknown as MediaStream;

    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: {
        mediaDevices: {
          getDisplayMedia: () => Promise.resolve(fakeStream),
        },
      },
    });
    Object.defineProperty(globalThis, "document", {
      configurable: true,
      value: {
        createElement: (tag: string) => {
          if (tag === "video") return fakeVideo;
          throw new Error(`Unexpected element: ${tag}`);
        },
      },
    });

    return {
      getStoppedCount: () => stoppedCount,
      fakeVideo,
      listenerCount: () => [...listeners.values()].reduce((sum, set) => sum + set.size, 0),
    };
  }

  try {
    // Case 1: Abort while stalled waiting for loadeddata frame delivery.
    const abortEnv = installMockCaptureEnv();
    const controller = new AbortController();
    const capturePromise = captureScreenPng({ signal: controller.signal, frameTimeoutMs: 5_000 });
    await new Promise((resolve) => setTimeout(resolve, 10));
    controller.abort();

    await assert.rejects(capturePromise, (error: unknown) => {
      assert.equal(isScreenCaptureDismissedError(error), true);
      return true;
    });
    assert.ok(abortEnv.getStoppedCount() >= 1);
    assert.equal(abortEnv.fakeVideo.srcObject, null);
    assert.equal(abortEnv.listenerCount(), 0);

    // Case 2: Bounded frame timeout stops sharing if no frame arrives.
    const timeoutEnv = installMockCaptureEnv();
    await assert.rejects(captureScreenPng({ frameTimeoutMs: 25 }), (error: unknown) => {
      assert.equal(isScreenCaptureDismissedError(error), false);
      assert.match(String(error), /Timed out/i);
      return true;
    });
    assert.ok(timeoutEnv.getStoppedCount() >= 1);
    assert.equal(timeoutEnv.fakeVideo.srcObject, null);
    assert.equal(timeoutEnv.listenerCount(), 0);
  } finally {
    if (origNavigator) Object.defineProperty(globalThis, "navigator", origNavigator);
    else Reflect.deleteProperty(globalThis, "navigator");
    if (origDocument) Object.defineProperty(globalThis, "document", origDocument);
    else Reflect.deleteProperty(globalThis, "document");
  }
});
