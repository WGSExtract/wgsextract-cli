export const MIN_CROP_ZOOM = 1;
export const MAX_CROP_ZOOM = 4;
/** Diameter of the circular crop cutout relative to the square stage size. */
export const CROP_CIRCLE_RATIO = 0.84;
export const DEFAULT_CROP_OUTPUT_SIZE = 512;
export const CROP_JPEG_QUALITY = 0.92;

export interface CropImageDimensions {
  readonly width: number;
  readonly height: number;
}

export interface CropState {
  /** Zoom multiplier relative to cover-fit base scale (`1.0` to `MAX_CROP_ZOOM`). */
  readonly zoom: number;
  /** Pan offset of the image center from the crop circle center, in viewport pixels. */
  readonly offsetX: number;
  readonly offsetY: number;
}

export interface CropPoint {
  readonly x: number;
  readonly y: number;
}

export interface CropSourceRect {
  readonly sx: number;
  readonly sy: number;
  readonly sw: number;
  readonly sh: number;
}

export interface CropDisplayRect {
  readonly width: number;
  readonly height: number;
  readonly left: number;
  readonly top: number;
}

export interface DecodedCropPhoto {
  readonly image: HTMLImageElement;
  readonly objectUrl: string;
  readonly width: number;
  readonly height: number;
  readonly sourceType: string;
  readonly fileName: string;
  readonly revoke: () => void;
}

export const INITIAL_CROP_STATE: CropState = Object.freeze({
  zoom: MIN_CROP_ZOOM,
  offsetX: 0,
  offsetY: 0,
});

function clamp(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  if (value < min) return min;
  if (value > max) return max;
  return value;
}

function normalizeZero(value: number): number {
  return value === 0 ? 0 : value;
}

function isValidGeometry(image: CropImageDimensions, cropDiameter: number): boolean {
  return (
    Number.isFinite(image.width) &&
    Number.isFinite(image.height) &&
    Number.isFinite(cropDiameter) &&
    image.width > 0 &&
    image.height > 0 &&
    cropDiameter > 0
  );
}

/** Base scale factor so the image completely covers a `cropDiameter × cropDiameter` circle at `zoom = 1`. */
export function coverScale(image: CropImageDimensions, cropDiameter: number): number {
  if (!isValidGeometry(image, cropDiameter)) return 0;
  return Math.max(cropDiameter / image.width, cropDiameter / image.height);
}

/** Maximum pan offset from center in viewport pixels before the image edge would enter the crop circle. */
export function maxPanOffsets(
  image: CropImageDimensions,
  cropDiameter: number,
  zoom: number
): { readonly maxX: number; readonly maxY: number } {
  const base = coverScale(image, cropDiameter);
  if (base <= 0) return { maxX: 0, maxY: 0 };
  const clampedZoom = clamp(zoom, MIN_CROP_ZOOM, MAX_CROP_ZOOM);
  const scale = base * clampedZoom;
  return {
    maxX: Math.max(0, (image.width * scale - cropDiameter) / 2),
    maxY: Math.max(0, (image.height * scale - cropDiameter) / 2),
  };
}

/** Clamp zoom to `[MIN_CROP_ZOOM, MAX_CROP_ZOOM]` and pan offsets so the crop circle never exposes gaps. */
export function clampCropState(state: CropState, image: CropImageDimensions, cropDiameter: number): CropState {
  const zoom = clamp(state.zoom, MIN_CROP_ZOOM, MAX_CROP_ZOOM);
  const { maxX, maxY } = maxPanOffsets(image, cropDiameter, zoom);
  return {
    zoom,
    offsetX: normalizeZero(clamp(state.offsetX, -maxX, maxX)),
    offsetY: normalizeZero(clamp(state.offsetY, -maxY, maxY)),
  };
}

/** Shift the image by `(deltaX, deltaY)` viewport pixels and clamp within bounds. */
export function panCrop(
  state: CropState,
  deltaX: number,
  deltaY: number,
  image: CropImageDimensions,
  cropDiameter: number
): CropState {
  return clampCropState(
    {
      zoom: state.zoom,
      offsetX: state.offsetX + (Number.isFinite(deltaX) ? deltaX : 0),
      offsetY: state.offsetY + (Number.isFinite(deltaY) ? deltaY : 0),
    },
    image,
    cropDiameter
  );
}

/**
 * Zoom to `nextZoom`, keeping the image point currently under `focalPoint`
 * (measured relative to the crop center in viewport pixels) pinned in place before clamping.
 */
export function zoomCropAt(
  state: CropState,
  nextZoom: number,
  focalPoint: CropPoint,
  image: CropImageDimensions,
  cropDiameter: number
): CropState {
  const current = clampCropState(state, image, cropDiameter);
  const clampedNextZoom = clamp(nextZoom, MIN_CROP_ZOOM, MAX_CROP_ZOOM);
  if (clampedNextZoom === current.zoom) return current;
  const ratio = clampedNextZoom / current.zoom;
  const fx = Number.isFinite(focalPoint.x) ? focalPoint.x : 0;
  const fy = Number.isFinite(focalPoint.y) ? focalPoint.y : 0;
  return clampCropState(
    {
      zoom: clampedNextZoom,
      offsetX: fx - (fx - current.offsetX) * ratio,
      offsetY: fy - (fy - current.offsetY) * ratio,
    },
    image,
    cropDiameter
  );
}

/**
 * Combine a 2-pointer pinch midpoint shift (`prevMid -> nextMid`, relative to crop center)
 * with zoom scaling (`nextDistance / prevDistance`) and clamp ONCE at the final zoom.
 * That avoids prematurely clamping midpoint translation at the previous (smaller) zoom level.
 */
export function pinchCrop(
  state: CropState,
  prevMid: CropPoint,
  nextMid: CropPoint,
  prevDistance: number,
  nextDistance: number,
  image: CropImageDimensions,
  cropDiameter: number
): CropState {
  const current = clampCropState(state, image, cropDiameter);
  const validZoom =
    Number.isFinite(prevDistance) && Number.isFinite(nextDistance) && prevDistance > 0 && nextDistance > 0;
  const targetZoom = validZoom
    ? clamp(current.zoom * (nextDistance / prevDistance), MIN_CROP_ZOOM, MAX_CROP_ZOOM)
    : current.zoom;
  const ratio = targetZoom / current.zoom;
  const pmx = Number.isFinite(prevMid.x) ? prevMid.x : 0;
  const pmy = Number.isFinite(prevMid.y) ? prevMid.y : 0;
  const nmx = Number.isFinite(nextMid.x) ? nextMid.x : pmx;
  const nmy = Number.isFinite(nextMid.y) ? nextMid.y : pmy;
  return clampCropState(
    {
      zoom: targetZoom,
      offsetX: nmx - (pmx - current.offsetX) * ratio,
      offsetY: nmy - (pmy - current.offsetY) * ratio,
    },
    image,
    cropDiameter
  );
}

/** Preserve the same relative crop when the stage resizes from `fromDiameter` to `toDiameter`. */
export function rescaleCropState(
  state: CropState,
  fromDiameter: number,
  toDiameter: number,
  image: CropImageDimensions
): CropState {
  if (!Number.isFinite(fromDiameter) || fromDiameter <= 0 || !Number.isFinite(toDiameter) || toDiameter <= 0) {
    return clampCropState(state, image, toDiameter);
  }
  const factor = toDiameter / fromDiameter;
  return clampCropState(
    {
      zoom: state.zoom,
      offsetX: state.offsetX * factor,
      offsetY: state.offsetY * factor,
    },
    image,
    toDiameter
  );
}

/** Compute the rendered `<img>` size and top-left offset inside a `stageSize × stageSize` square stage. */
export function computeDisplayRect(
  image: CropImageDimensions,
  stageSize: number,
  cropDiameter: number,
  state: CropState
): CropDisplayRect {
  const base = coverScale(image, cropDiameter);
  if (base <= 0 || !Number.isFinite(stageSize) || stageSize <= 0) {
    return { width: 0, height: 0, left: 0, top: 0 };
  }
  const clamped = clampCropState(state, image, cropDiameter);
  const scale = base * clamped.zoom;
  const width = image.width * scale;
  const height = image.height * scale;
  const center = stageSize / 2;
  return {
    width,
    height,
    left: normalizeZero(center + clamped.offsetX - width / 2),
    top: normalizeZero(center + clamped.offsetY - height / 2),
  };
}

/** Compute the exact square source-image rectangle `(sx, sy, sw, sh)` visible inside the crop circle. */
export function computeSourceRect(image: CropImageDimensions, cropDiameter: number, state: CropState): CropSourceRect {
  const base = coverScale(image, cropDiameter);
  if (base <= 0) return { sx: 0, sy: 0, sw: 0, sh: 0 };
  const clamped = clampCropState(state, image, cropDiameter);
  const scale = base * clamped.zoom;
  const side = Math.min(image.width, image.height, cropDiameter / scale);
  const rawSx = (image.width - side) / 2 - clamped.offsetX / scale;
  const rawSy = (image.height - side) / 2 - clamped.offsetY / scale;
  return {
    sx: normalizeZero(clamp(rawSx, 0, Math.max(0, image.width - side))),
    sy: normalizeZero(clamp(rawSy, 0, Math.max(0, image.height - side))),
    sw: side,
    sh: side,
  };
}

/** Output square pixel dimension, capped at `maxOutputSize` without upscaling fractional or low-resolution sources. */
export function computeCropOutputSize(sourceRect: CropSourceRect, maxOutputSize = DEFAULT_CROP_OUTPUT_SIZE): number {
  const sourceSide = Math.min(sourceRect.sw, sourceRect.sh);
  if (!Number.isFinite(sourceSide) || sourceSide <= 0) return 1;
  const cap =
    Number.isFinite(maxOutputSize) && maxOutputSize > 0 ? Math.floor(maxOutputSize) : DEFAULT_CROP_OUTPUT_SIZE;
  return Math.max(1, Math.min(cap, Math.floor(sourceSide)));
}

export function isDefaultCrop(state: CropState): boolean {
  return Math.abs(state.zoom - MIN_CROP_ZOOM) < 1e-4 && Math.abs(state.offsetX) < 0.5 && Math.abs(state.offsetY) < 0.5;
}

export function croppedFileName(originalName: string, outputType: "image/png" | "image/jpeg"): string {
  const ext = outputType === "image/png" ? ".png" : ".jpg";
  const base = originalName.trim().replace(/\.[^.]+$/, "") || "person_photo";
  return `${base}${ext}`;
}

export function isLikelySvgFile(file: Pick<File, "name" | "type">): boolean {
  return file.type === "image/svg+xml" || /\.svg$/i.test(file.name);
}

function bytesMatchAscii(bytes: Uint8Array, offset: number, ascii: string): boolean {
  if (offset < 0 || offset + ascii.length > bytes.length) return false;
  for (let i = 0; i < ascii.length; i += 1) {
    if (bytes[offset + i] !== ascii.charCodeAt(i)) return false;
  }
  return true;
}

function readUint32BE(bytes: Uint8Array, offset: number): number {
  return (
    (((bytes[offset] ?? 0) << 24) |
      ((bytes[offset + 1] ?? 0) << 16) |
      ((bytes[offset + 2] ?? 0) << 8) |
      (bytes[offset + 3] ?? 0)) >>>
    0
  );
}

function isAnimatedAvifHeader(bytes: Uint8Array): boolean {
  if (bytes.length < 16 || !bytesMatchAscii(bytes, 4, "ftyp")) return false;
  const declared = readUint32BE(bytes, 0);
  const boxSize = declared === 0 ? bytes.length : Math.min(bytes.length, declared);
  if (boxSize < 16) return false;
  if (bytesMatchAscii(bytes, 8, "avis")) return true;
  for (let offset = 16; offset + 4 <= boxSize; offset += 4) {
    if (bytesMatchAscii(bytes, offset, "avis")) return true;
  }
  return false;
}

/** Inspect bytes to detect GIFs, animated WebPs (VP8X animation flag), animated AVIFs (`avis`), and APNGs (`acTL` before `IDAT`). */
export function isAnimatedImageHeader(bytes: Uint8Array, mediaType: string, fileName: string): boolean {
  if (mediaType === "image/gif" || /\.gif$/i.test(fileName)) return true;
  if (bytesMatchAscii(bytes, 0, "GIF87a") || bytesMatchAscii(bytes, 0, "GIF89a")) return true;
  // Animated WebP: RIFF....WEBPVP8X with bit 1 (0x02) set in the feature flags byte at offset 20.
  if (
    bytes.length >= 21 &&
    bytesMatchAscii(bytes, 0, "RIFF") &&
    bytesMatchAscii(bytes, 8, "WEBPVP8X") &&
    ((bytes[20] ?? 0) & 0x02) !== 0
  ) {
    return true;
  }
  if (isAnimatedAvifHeader(bytes)) return true;
  // APNG: PNG signature followed by an `acTL` chunk before `IDAT`.
  if (bytes.length >= 16 && bytes[0] === 0x89 && bytesMatchAscii(bytes, 1, "PNG")) {
    let offset = 8;
    while (offset + 8 <= bytes.length) {
      const length = readUint32BE(bytes, offset);
      if (bytesMatchAscii(bytes, offset + 4, "acTL")) return true;
      if (bytesMatchAscii(bytes, offset + 4, "IDAT") || bytesMatchAscii(bytes, offset + 4, "IEND")) break;
      offset += 12 + length;
    }
  }
  return false;
}

/**
 * Inspect an image `Blob` for animation without truncating PNG chunk scanning at a fixed prefix size.
 * Walks PNG chunk headers (8 bytes per chunk) through `IDAT`/`IEND`, catching APNG `acTL` even after large metadata chunks.
 */
export async function isAnimatedImageBlob(blob: Blob, fileName: string): Promise<boolean> {
  if (blob.type === "image/gif" || /\.gif$/i.test(fileName)) return true;
  const prefix = new Uint8Array(await blob.slice(0, 64).arrayBuffer());
  if (isAnimatedImageHeader(prefix, blob.type, fileName)) return true;
  // AVIF `ftyp` box may declare compatible brands beyond the initial 64-byte prefix.
  if (prefix.length >= 16 && bytesMatchAscii(prefix, 4, "ftyp")) {
    const declaredSize = readUint32BE(prefix, 0);
    const boxEnd = declaredSize === 0 ? blob.size : Math.min(blob.size, declaredSize);
    if (boxEnd > prefix.length) {
      const ftypBytes = new Uint8Array(await blob.slice(0, boxEnd).arrayBuffer());
      if (isAnimatedAvifHeader(ftypBytes)) return true;
    }
    return false;
  }
  if (prefix.length < 8 || prefix[0] !== 0x89 || !bytesMatchAscii(prefix, 1, "PNG")) return false;

  let offset = 8;
  while (offset + 8 <= blob.size) {
    const header = new Uint8Array(await blob.slice(offset, offset + 8).arrayBuffer());
    if (header.length < 8) break;
    const length = readUint32BE(header, 0);
    if (bytesMatchAscii(header, 4, "acTL")) return true;
    if (bytesMatchAscii(header, 4, "IDAT") || bytesMatchAscii(header, 4, "IEND")) return false;
    const nextOffset = offset + 12 + length;
    if (nextOffset <= offset) break;
    offset = nextOffset;
  }
  return false;
}

function loadImageUrl(objectUrl: string): Promise<HTMLImageElement | null> {
  return new Promise((resolve) => {
    const img = new Image();
    img.decoding = "async";
    img.onload = () => resolve(img.naturalWidth > 0 && img.naturalHeight > 0 ? img : null);
    img.onerror = () => resolve(null);
    img.src = objectUrl;
  });
}

async function freezeFirstFrame(
  img: HTMLImageElement
): Promise<{ readonly image: HTMLImageElement; readonly objectUrl: string } | null> {
  if (typeof document === "undefined" || typeof document.createElement !== "function") return null;
  const canvas = document.createElement("canvas");
  canvas.width = img.naturalWidth;
  canvas.height = img.naturalHeight;
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  ctx.drawImage(img, 0, 0);
  const blob = await exportCanvasBlob(canvas, "image/png");
  if (!blob || blob.size === 0) return null;
  const frozenUrl = URL.createObjectURL(blob);
  const frozenImg = await loadImageUrl(frozenUrl);
  if (!frozenImg) {
    URL.revokeObjectURL(frozenUrl);
    return null;
  }
  return { image: frozenImg, objectUrl: frozenUrl };
}

/**
 * Decode a local image `Blob` into an `HTMLImageElement` backed by an object URL.
 * Animated formats (GIF, animated WebP, animated AVIF, APNG) are frozen to their first frame so preview and
 * canvas export always use the exact same static frame; fails closed (`null`) if freezing fails.
 * Returns `null` (and revokes any created URL immediately) when the browser cannot decode the format (e.g. HEIC on Linux).
 */
export async function decodePhotoForCrop(blob: Blob, fileName: string): Promise<DecodedCropPhoto | null> {
  if (typeof Image === "undefined" || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
    return null;
  }
  let animated: boolean;
  try {
    animated = await isAnimatedImageBlob(blob, fileName);
  } catch {
    return null;
  }

  let objectUrl = URL.createObjectURL(blob);
  let img = await loadImageUrl(objectUrl);
  if (!img) {
    URL.revokeObjectURL(objectUrl);
    return null;
  }

  if (animated) {
    let frozen: { objectUrl: string; image: HTMLImageElement } | null;
    try {
      frozen = await freezeFirstFrame(img);
    } catch {
      return null;
    } finally {
      URL.revokeObjectURL(objectUrl);
    }
    if (!frozen) return null;
    objectUrl = frozen.objectUrl;
    img = frozen.image;
  }

  let revoked = false;
  const revoke = () => {
    if (revoked) return;
    revoked = true;
    URL.revokeObjectURL(objectUrl);
  };
  return {
    image: img,
    objectUrl,
    width: img.naturalWidth,
    height: img.naturalHeight,
    sourceType: blob.type,
    fileName,
    revoke,
  };
}

function canvasHasTransparency(ctx: CanvasRenderingContext2D, width: number, height: number): boolean {
  try {
    const { data } = ctx.getImageData(0, 0, width, height);
    for (let i = 3; i < data.length; i += 4) {
      if ((data[i] ?? 255) < 255) return true;
    }
    return false;
  } catch {
    return true;
  }
}

function exportCanvasBlob(
  canvas: HTMLCanvasElement,
  type: "image/png" | "image/jpeg",
  quality?: number
): Promise<Blob | null> {
  return new Promise((resolve) => {
    canvas.toBlob((blob) => resolve(blob), type, quality);
  });
}

/** Render the active circular crop square onto an offscreen canvas and export a clean PNG or JPEG `File`. */
export async function renderCroppedPhotoFile(
  photo: Pick<DecodedCropPhoto, "image" | "width" | "height" | "sourceType" | "fileName">,
  cropDiameter: number,
  state: CropState,
  maxOutputSize = DEFAULT_CROP_OUTPUT_SIZE
): Promise<File> {
  const rect = computeSourceRect({ width: photo.width, height: photo.height }, cropDiameter, state);
  const outputSize = computeCropOutputSize(rect, maxOutputSize);
  const canvas = document.createElement("canvas");
  canvas.width = outputSize;
  canvas.height = outputSize;
  const ctx = canvas.getContext("2d");
  if (!ctx) {
    throw new Error("2D canvas context unavailable");
  }
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(photo.image, rect.sx, rect.sy, rect.sw, rect.sh, 0, 0, outputSize, outputSize);

  const mayHaveAlpha = photo.sourceType !== "image/jpeg";
  const preserveAlpha = mayHaveAlpha && canvasHasTransparency(ctx, outputSize, outputSize);
  const outputType: "image/png" | "image/jpeg" = preserveAlpha ? "image/png" : "image/jpeg";
  const quality = preserveAlpha ? undefined : CROP_JPEG_QUALITY;
  const blob = await exportCanvasBlob(canvas, outputType, quality);
  if (!blob || blob.size === 0) {
    throw new Error("Failed to encode cropped photo");
  }
  return new File([blob], croppedFileName(photo.fileName, outputType), { type: outputType });
}
