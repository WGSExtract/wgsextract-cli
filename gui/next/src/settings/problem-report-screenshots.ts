export const MAX_SCREENSHOTS = 4;
export const MAX_SCREENSHOT_BYTES = 10 * 1024 * 1024;
export const DEFAULT_CAPTURE_FRAME_TIMEOUT_MS = 10_000;
export const ACCEPTED_SCREENSHOT_TYPES = ["image/png", "image/jpeg", "image/webp"] as const;
export const SCREENSHOT_FILE_ACCEPT = ACCEPTED_SCREENSHOT_TYPES.join(",");

export type AcceptedScreenshotType = (typeof ACCEPTED_SCREENSHOT_TYPES)[number];
export type ScreenshotSource = "capture" | "file" | "paste";
export type ScreenshotValidationError = "unsupported_type" | "too_large" | "empty_file" | "limit_reached";

export interface CaptureScreenOptions {
  signal?: AbortSignal;
  frameTimeoutMs?: number;
}

export interface PrepareScreenshotDeps {
  urls?: ObjectUrlApi;
  readDimensions?: (objectUrl: string) => Promise<{ width: number; height: number } | undefined>;
}

export type PrepareScreenshotResult =
  { ok: true; entry: ReportScreenshot } | { ok: false; error: ScreenshotValidationError };

export interface ReportScreenshot {
  id: string;
  name: string;
  mimeType: AcceptedScreenshotType;
  sizeBytes: number;
  width?: number;
  height?: number;
  blob: Blob;
  objectUrl: string;
  source: ScreenshotSource;
}

export interface ObjectUrlApi {
  createObjectURL(blob: Blob): string;
  revokeObjectURL(url: string): void;
}

export interface ClipboardDataLike {
  items?: ArrayLike<{ kind: string; type: string; getAsFile(): File | null }>;
  files?: ArrayLike<File>;
}

const MIME_EXTENSIONS: Record<AcceptedScreenshotType, string> = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/webp": "webp",
};

function normalizeMimeType(raw: string): string {
  return raw.split(";")[0]?.trim().toLowerCase() ?? "";
}

export function isAcceptedScreenshotType(mimeType: string): mimeType is AcceptedScreenshotType {
  const normalized = normalizeMimeType(mimeType);
  return (ACCEPTED_SCREENSHOT_TYPES as readonly string[]).includes(normalized);
}

export function detectImageMimeTypeFromBytes(bytes: Uint8Array): AcceptedScreenshotType | null {
  // PNG: 89 50 4E 47 0D 0A 1A 0A
  if (
    bytes.length >= 8 &&
    bytes[0] === 0x89 &&
    bytes[1] === 0x50 &&
    bytes[2] === 0x4e &&
    bytes[3] === 0x47 &&
    bytes[4] === 0x0d &&
    bytes[5] === 0x0a &&
    bytes[6] === 0x1a &&
    bytes[7] === 0x0a
  ) {
    return "image/png";
  }
  // JPEG: FF D8 FF
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) {
    return "image/jpeg";
  }
  // WebP: RIFF....WEBP
  if (
    bytes.length >= 12 &&
    bytes[0] === 0x52 &&
    bytes[1] === 0x49 &&
    bytes[2] === 0x46 &&
    bytes[3] === 0x46 &&
    bytes[8] === 0x57 &&
    bytes[9] === 0x45 &&
    bytes[10] === 0x42 &&
    bytes[11] === 0x50
  ) {
    return "image/webp";
  }
  return null;
}

export async function detectBlobImageMimeType(blob: Blob): Promise<AcceptedScreenshotType | null> {
  const header = await blob.slice(0, 12).arrayBuffer();
  return detectImageMimeTypeFromBytes(new Uint8Array(header));
}

export function validateScreenshotBlob(
  blob: { type: string; size: number },
  currentCount: number
): ScreenshotValidationError | null {
  if (currentCount >= MAX_SCREENSHOTS) return "limit_reached";
  if (!isAcceptedScreenshotType(blob.type)) return "unsupported_type";
  if (blob.size <= 0) return "empty_file";
  if (blob.size > MAX_SCREENSHOT_BYTES) return "too_large";
  return null;
}

export function normalizeScreenshotFilename(
  rawName: string | undefined,
  mimeType: AcceptedScreenshotType,
  index: number
): string {
  const cleaned = (rawName ?? "")
    .replaceAll("\\", "/")
    .split("/")
    .pop()
    ?.replace(/[\p{Cc}]/gu, "")
    .trim();
  if (cleaned) return cleaned;
  return `screenshot-${index}.${MIME_EXTENSIONS[mimeType]}`;
}

export function pngDownloadFilename(name: string): string {
  const trimmed = name.trim() || "screenshot";
  if (/\.png$/i.test(trimmed)) return trimmed;
  if (/\.(?:jpe?g|webp)$/i.test(trimmed)) return trimmed.replace(/\.(?:jpe?g|webp)$/i, ".png");
  return `${trimmed}.png`;
}

export function extractClipboardImageFiles(clipboardData: ClipboardDataLike | null | undefined): File[] {
  if (!clipboardData) return [];
  const extracted: File[] = [];
  if (clipboardData.items) {
    for (let i = 0; i < clipboardData.items.length; i += 1) {
      const item = clipboardData.items[i];
      if (!item || item.kind !== "file") continue;
      const itemType = normalizeMimeType(item.type);
      const file = item.getAsFile();
      if (!file) continue;
      const fileType = normalizeMimeType(file.type || itemType);
      if (fileType.startsWith("image/") || itemType.startsWith("image/")) {
        extracted.push(file);
      }
    }
  }
  if (extracted.length > 0) return extracted;
  if (clipboardData.files) {
    for (let i = 0; i < clipboardData.files.length; i += 1) {
      const file = clipboardData.files[i];
      if (file && normalizeMimeType(file.type).startsWith("image/")) {
        extracted.push(file);
      }
    }
  }
  return extracted;
}

export function supportsScreenCapture(
  nav: Pick<Navigator, "mediaDevices"> | undefined = typeof navigator !== "undefined" ? navigator : undefined
): boolean {
  return typeof nav?.mediaDevices?.getDisplayMedia === "function";
}

export function isScreenCaptureDismissedError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const name = "name" in error && typeof error.name === "string" ? error.name : "";
  return name === "NotAllowedError" || name === "AbortError";
}

export function supportsClipboardImageWrite(): boolean {
  return (
    typeof navigator !== "undefined" &&
    typeof navigator.clipboard?.write === "function" &&
    typeof ClipboardItem === "function"
  );
}

let nextScreenshotCounter = 0;

export function createScreenshotEntry(
  input: {
    blob: Blob;
    name?: string;
    source: ScreenshotSource;
    index: number;
    width?: number;
    height?: number;
    id?: string;
  },
  urls: ObjectUrlApi = URL
): ReportScreenshot {
  const normalized = normalizeMimeType(input.blob.type);
  const mimeType: AcceptedScreenshotType = isAcceptedScreenshotType(normalized) ? normalized : "image/png";
  nextScreenshotCounter += 1;
  const id = input.id ?? `screenshot-${Date.now()}-${nextScreenshotCounter}`;
  const objectUrl = urls.createObjectURL(input.blob);
  return {
    id,
    name: normalizeScreenshotFilename(input.name, mimeType, input.index),
    mimeType,
    sizeBytes: input.blob.size,
    width: input.width && input.width > 0 ? input.width : undefined,
    height: input.height && input.height > 0 ? input.height : undefined,
    blob: input.blob,
    objectUrl,
    source: input.source,
  };
}

export async function prepareScreenshotEntry(
  input: {
    blob: Blob;
    name?: string;
    source: ScreenshotSource;
    index: number;
    id?: string;
  },
  currentCount: number,
  deps: PrepareScreenshotDeps = {}
): Promise<PrepareScreenshotResult> {
  if (currentCount >= MAX_SCREENSHOTS) return { ok: false, error: "limit_reached" };
  const declaredType = normalizeMimeType(input.blob.type);
  if (declaredType && !isAcceptedScreenshotType(declaredType)) {
    return { ok: false, error: "unsupported_type" };
  }
  if (input.blob.size <= 0) return { ok: false, error: "empty_file" };
  if (input.blob.size > MAX_SCREENSHOT_BYTES) return { ok: false, error: "too_large" };

  const detectedMime = await detectBlobImageMimeType(input.blob);
  if (!detectedMime) return { ok: false, error: "unsupported_type" };

  const normalizedBlob =
    declaredType === detectedMime ? input.blob : input.blob.slice(0, input.blob.size, detectedMime);

  const urls = deps.urls ?? URL;
  const readDims = deps.readDimensions ?? readImageDimensions;
  const objectUrl = urls.createObjectURL(normalizedBlob);
  let dims: { width: number; height: number } | undefined;
  try {
    dims = await readDims(objectUrl);
  } catch {
    urls.revokeObjectURL(objectUrl);
    return { ok: false, error: "unsupported_type" };
  }
  if (!dims || dims.width <= 0 || dims.height <= 0) {
    urls.revokeObjectURL(objectUrl);
    return { ok: false, error: "unsupported_type" };
  }

  nextScreenshotCounter += 1;
  const id = input.id ?? `screenshot-${Date.now()}-${nextScreenshotCounter}`;
  return {
    ok: true,
    entry: {
      id,
      name: normalizeScreenshotFilename(input.name, detectedMime, input.index),
      mimeType: detectedMime,
      sizeBytes: normalizedBlob.size,
      width: dims.width,
      height: dims.height,
      blob: normalizedBlob,
      objectUrl,
      source: input.source,
    },
  };
}

export function revokeScreenshotUrl(
  shot: Pick<ReportScreenshot, "objectUrl">,
  urls: Pick<ObjectUrlApi, "revokeObjectURL"> = URL
): void {
  if (shot.objectUrl) urls.revokeObjectURL(shot.objectUrl);
}

export function revokeAllScreenshotUrls(
  shots: readonly Pick<ReportScreenshot, "objectUrl">[],
  urls: Pick<ObjectUrlApi, "revokeObjectURL"> = URL
): void {
  for (const shot of shots) revokeScreenshotUrl(shot, urls);
}

export async function readImageDimensions(objectUrl: string): Promise<{ width: number; height: number } | undefined> {
  if (typeof Image === "undefined") return undefined;
  const img = new Image();
  const loaded = await new Promise<boolean>((resolve) => {
    img.onload = () => resolve(true);
    img.onerror = () => resolve(false);
    img.src = objectUrl;
  });
  if (!loaded) return undefined;
  if (typeof img.decode === "function") {
    try {
      await img.decode();
    } catch {
      return undefined;
    }
  }
  return img.naturalWidth > 0 && img.naturalHeight > 0
    ? { width: img.naturalWidth, height: img.naturalHeight }
    : undefined;
}

function canvasToPngBlob(canvas: HTMLCanvasElement): Promise<Blob> {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error("Could not encode PNG image."));
    }, "image/png");
  });
}

export async function toPngBlob(blob: Blob): Promise<Blob> {
  if ((await detectBlobImageMimeType(blob)) === "image/png") {
    return normalizeMimeType(blob.type) === "image/png" ? blob : blob.slice(0, blob.size, "image/png");
  }
  if (typeof document === "undefined") throw new Error("Canvas conversion requires a browser document.");
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d");
  if (!context) throw new Error("2D canvas context unavailable.");

  if (typeof createImageBitmap === "function") {
    const bitmap = await createImageBitmap(blob);
    try {
      canvas.width = bitmap.width;
      canvas.height = bitmap.height;
      context.drawImage(bitmap, 0, 0);
    } finally {
      bitmap.close();
    }
    return canvasToPngBlob(canvas);
  }

  const tempUrl = URL.createObjectURL(blob);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const element = new Image();
      element.onload = () => resolve(element);
      element.onerror = () => reject(new Error("Could not decode image."));
      element.src = tempUrl;
    });
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    context.drawImage(img, 0, 0);
    return await canvasToPngBlob(canvas);
  } finally {
    URL.revokeObjectURL(tempUrl);
  }
}

export function copyScreenshotToClipboard(
  blob: Blob,
  convertToPng: (input: Blob) => Promise<Blob> = toPngBlob
): Promise<void> {
  if (!supportsClipboardImageWrite()) {
    return Promise.reject(new Error("Clipboard image write is not supported."));
  }
  if (normalizeMimeType(blob.type) === "image/png") {
    return navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
  }
  const pngPromise = convertToPng(blob);
  let item: ClipboardItem;
  try {
    item = new ClipboardItem({ "image/png": pngPromise });
  } catch {
    return pngPromise.then((pngBlob) => navigator.clipboard.write([new ClipboardItem({ "image/png": pngBlob })]));
  }
  return navigator.clipboard.write([item]);
}

function createAbortError(message = "Screen capture was cancelled."): Error {
  const error = new Error(message);
  error.name = "AbortError";
  return error;
}

function stopStreamTracks(stream: MediaStream): void {
  for (const track of stream.getTracks()) {
    track.stop();
  }
}

function waitForVideoFrame(video: HTMLVideoElement, signal?: AbortSignal): Promise<void> {
  if (video.readyState >= 2 && video.videoWidth > 0 && video.videoHeight > 0) {
    return Promise.resolve();
  }
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      video.removeEventListener("loadeddata", finish);
      video.removeEventListener("error", fail);
      signal?.removeEventListener("abort", onAbort);
    };
    const finish = () => {
      cleanup();
      resolve();
    };
    const fail = () => {
      cleanup();
      reject(new Error("Could not read screen frame."));
    };
    const onAbort = () => {
      cleanup();
      reject(signal?.reason instanceof Error ? signal.reason : createAbortError());
    };
    if (signal?.aborted) {
      onAbort();
      return;
    }
    video.addEventListener("loadeddata", finish, { once: true });
    video.addEventListener("error", fail, { once: true });
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export async function captureScreenPng(
  options: CaptureScreenOptions = {}
): Promise<{ blob: Blob; width: number; height: number }> {
  const { signal, frameTimeoutMs = DEFAULT_CAPTURE_FRAME_TIMEOUT_MS } = options;
  if (signal?.aborted) {
    throw createAbortError();
  }
  if (!supportsScreenCapture()) {
    throw new Error("Screen capture is not supported.");
  }
  const stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
  if (signal?.aborted) {
    stopStreamTracks(stream);
    throw createAbortError();
  }

  let video: HTMLVideoElement | undefined;
  let timeoutId: ReturnType<typeof setTimeout> | undefined;
  let rafId: number | undefined;
  const cancelState: { error?: Error } = {};
  let cancelReject: ((reason: Error) => void) | undefined;
  const frameAbort = new AbortController();
  const cancelled = new Promise<never>((_resolve, reject) => {
    cancelReject = reject;
  });
  cancelled.catch(() => {});

  const cancelCapture = (error: Error) => {
    if (cancelState.error) return;
    cancelState.error = error;
    stopStreamTracks(stream);
    if (video) video.srcObject = null;
    cancelReject?.(error);
    frameAbort.abort(error);
  };

  const onAbort = () => cancelCapture(createAbortError());
  signal?.addEventListener("abort", onAbort, { once: true });
  if (frameTimeoutMs > 0) {
    timeoutId = setTimeout(() => {
      cancelCapture(new Error("Timed out waiting for screen capture frame."));
    }, frameTimeoutMs);
  }

  const throwIfCancelled = () => {
    if (cancelState.error) throw cancelState.error;
  };

  const raceCancel = <T>(promise: Promise<T>): Promise<T> => {
    promise.catch(() => {});
    if (cancelState.error) return Promise.reject(cancelState.error);
    return Promise.race([promise, cancelled]);
  };

  try {
    video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.srcObject = stream;
    const frameReady = waitForVideoFrame(video, frameAbort.signal);
    frameReady.catch(() => {});
    await raceCancel(Promise.resolve(video.play()));
    await raceCancel(frameReady);
    if (typeof requestAnimationFrame === "function") {
      await raceCancel(
        new Promise<void>((resolve) => {
          rafId = requestAnimationFrame(() => {
            rafId = undefined;
            resolve();
          });
        })
      );
    }
    throwIfCancelled();
    const width = video.videoWidth;
    const height = video.videoHeight;
    if (width <= 0 || height <= 0) {
      throw new Error("Captured screen frame was empty.");
    }
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext("2d");
    if (!context) throw new Error("2D canvas context unavailable.");
    context.drawImage(video, 0, 0, width, height);
    const blob = await raceCancel(canvasToPngBlob(canvas));
    throwIfCancelled();
    return { blob, width, height };
  } finally {
    if (timeoutId !== undefined) clearTimeout(timeoutId);
    if (rafId !== undefined && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(rafId);
    }
    signal?.removeEventListener("abort", onAbort);
    frameAbort.abort();
    if (video) video.srcObject = null;
    stopStreamTracks(stream);
  }
}
