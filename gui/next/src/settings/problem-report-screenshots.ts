export const MAX_SCREENSHOTS = 4;
export const MAX_SCREENSHOT_BYTES = 10 * 1024 * 1024;
export const ACCEPTED_SCREENSHOT_TYPES = ["image/png", "image/jpeg", "image/webp"] as const;
export const SCREENSHOT_FILE_ACCEPT = ACCEPTED_SCREENSHOT_TYPES.join(",");

export type AcceptedScreenshotType = (typeof ACCEPTED_SCREENSHOT_TYPES)[number];
export type ScreenshotSource = "capture" | "file" | "paste";
export type ScreenshotValidationError = "unsupported_type" | "too_large" | "empty_file" | "limit_reached";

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

export function readImageDimensions(objectUrl: string): Promise<{ width: number; height: number } | undefined> {
  if (typeof Image === "undefined") return Promise.resolve(undefined);
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => {
      resolve(
        img.naturalWidth > 0 && img.naturalHeight > 0
          ? { width: img.naturalWidth, height: img.naturalHeight }
          : undefined
      );
    };
    img.onerror = () => resolve(undefined);
    img.src = objectUrl;
  });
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
  if (normalizeMimeType(blob.type) === "image/png") return blob;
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

export async function copyScreenshotToClipboard(blob: Blob): Promise<void> {
  if (!supportsClipboardImageWrite()) {
    throw new Error("Clipboard image write is not supported.");
  }
  const pngBlob = await toPngBlob(blob);
  await navigator.clipboard.write([new ClipboardItem({ "image/png": pngBlob })]);
}

function waitForVideoFrame(video: HTMLVideoElement): Promise<void> {
  return new Promise((resolve, reject) => {
    const finish = () => {
      video.removeEventListener("loadeddata", finish);
      video.removeEventListener("error", fail);
      resolve();
    };
    const fail = () => {
      video.removeEventListener("loadeddata", finish);
      video.removeEventListener("error", fail);
      reject(new Error("Could not read screen frame."));
    };
    if (video.readyState >= 2 && video.videoWidth > 0 && video.videoHeight > 0) {
      resolve();
      return;
    }
    video.addEventListener("loadeddata", finish, { once: true });
    video.addEventListener("error", fail, { once: true });
  });
}

export async function captureScreenPng(): Promise<{ blob: Blob; width: number; height: number }> {
  if (!supportsScreenCapture()) {
    throw new Error("Screen capture is not supported.");
  }
  const stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
  const video = document.createElement("video");
  try {
    video.muted = true;
    video.playsInline = true;
    video.srcObject = stream;
    const frameReady = waitForVideoFrame(video);
    await video.play();
    await frameReady;
    if (typeof requestAnimationFrame === "function") {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    }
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
    const blob = await canvasToPngBlob(canvas);
    return { blob, width, height };
  } finally {
    video.srcObject = null;
    for (const track of stream.getTracks()) {
      track.stop();
    }
  }
}
