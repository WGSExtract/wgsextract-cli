import { DesktopApiError, desktopJson, desktopRequest } from "./desktop-api.ts";
import { LibraryError } from "./library-edit.ts";
import type { Person, PersonAvatar } from "./library.ts";

export const MAX_PHOTO_BYTES = 20 * 1024 * 1024;
export const PHOTO_ACCEPT =
  "image/jpeg,image/png,image/webp,image/gif,image/avif,image/heic,image/heif,.jpg,.jpeg,.png,.webp,.gif,.avif,.heic,.heif";

const ALLOWED_UPLOAD_TYPES = new Set([
  "image/jpeg",
  "image/png",
  "image/webp",
  "image/gif",
  "image/avif",
  "image/heic",
  "image/heif",
]);

export type PhotoThumbSize = 64 | 256;
export const DEFAULT_PHOTO_THUMB_SIZE: PhotoThumbSize = 64;
const PHOTO_THUMB_SIZES: readonly PhotoThumbSize[] = [64, 256];
/** Originals the browser can't shrink (e.g. HEIC outside Safari) above this size live only while leased. */
export const MAX_RETAINED_ORIGINAL_BYTES = 2 * 1024 * 1024;

interface CachedPhoto {
  personId: string;
  baseKey: string;
  url: string;
  refs: number;
  /** Evicted and revoked once the last lease is released, instead of staying cached. */
  leaseOnly: boolean;
  evicted: boolean;
  revoked: boolean;
}

export interface PhotoLease {
  url: string;
  release: () => void;
}

interface InflightPhoto {
  personId: string;
  baseKey: string;
  remote: boolean;
  size: PhotoThumbSize | undefined;
  controller: AbortController;
  subscribers: number;
  promise: Promise<CachedPhoto | null>;
}

interface SiblingWaiter {
  personId: string;
  baseKey: string;
  invalidated: boolean;
}

const photoCache = new Map<string, CachedPhoto>();
const inflight = new Map<string, InflightPhoto>();
const siblingWaiters = new Set<SiblingWaiter>();

function slotKey(personId: string, size?: PhotoThumbSize): string {
  return `${personId}:${size ?? "full"}`;
}

function basePhotoKey(personId: string, avatar: PersonAvatar): string {
  return `${personId}:${avatar.path}:${avatar.mtime}:${avatar.etag ?? ""}`;
}

function revokeIfUnused(entry: CachedPhoto): void {
  if (entry.evicted && entry.refs <= 0 && !entry.revoked) {
    entry.revoked = true;
    URL.revokeObjectURL(entry.url);
  }
}

function evictEntry(slot: string, entry: CachedPhoto): void {
  if (photoCache.get(slot) === entry) {
    photoCache.delete(slot);
  }
  entry.evicted = true;
  revokeIfUnused(entry);
}

function evictEverywhere(entry: CachedPhoto): void {
  for (const [slot, cached] of [...photoCache.entries()]) {
    if (cached === entry) photoCache.delete(slot);
  }
  entry.evicted = true;
  revokeIfUnused(entry);
}

function makeLease(entry: CachedPhoto): PhotoLease {
  entry.refs += 1;
  let released = false;
  return {
    url: entry.url,
    release: () => {
      if (released) return;
      released = true;
      entry.refs -= 1;
      if (entry.leaseOnly && entry.refs <= 0) evictEverywhere(entry);
      else revokeIfUnused(entry);
    },
  };
}

function storeEntry(slot: string, entry: CachedPhoto): void {
  const previous = photoCache.get(slot);
  if (previous && previous !== entry) evictEntry(slot, previous);
  photoCache.set(slot, entry);
}

function liveEntry(personId: string, avatar: PersonAvatar, size?: PhotoThumbSize): CachedPhoto | undefined {
  const existing = photoCache.get(slotKey(personId, size));
  return existing && !existing.evicted && !existing.revoked && existing.baseKey === basePhotoKey(personId, avatar)
    ? existing
    : undefined;
}

/** Server thumbnails carry a `-t<size>` ETag; anything else is the original photo. */
function isServerThumbnail(response: Response, size: PhotoThumbSize): boolean {
  return (response.headers.get("etag") ?? "").endsWith(`-t${size}"`);
}

export function isHeicMediaType(mediaType: string | undefined): boolean {
  return mediaType === "image/heic" || mediaType === "image/heif";
}

export function photoCacheKey(personId: string, avatar: PersonAvatar, size?: PhotoThumbSize): string {
  const base = basePhotoKey(personId, avatar);
  return size === undefined ? base : `${base}:${size}`;
}

export function photoEndpoint(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean,
  size?: PhotoThumbSize
): `/v1/${string}` | `/api/${string}` {
  const version = encodeURIComponent(`${avatar.mtime}-${avatar.etag ?? ""}`);
  const id = encodeURIComponent(personId);
  const query = size === undefined ? `v=${version}` : `size=${size}&v=${version}`;
  return remote ? `/api/next/people/${id}/photo?${query}` : `/v1/library/people/${id}/photo?${query}`;
}

async function canvasToBlob(canvas: HTMLCanvasElement, type: string, quality?: number): Promise<Blob | null> {
  return new Promise((resolve) => {
    canvas.toBlob((out) => resolve(out), type, quality);
  });
}

async function scaledCopy(
  bitmap: ImageBitmap,
  width: number,
  height: number,
  outType: string,
  quality: number | undefined
): Promise<Blob | null> {
  if (typeof OffscreenCanvas !== "undefined") {
    const canvas = new OffscreenCanvas(width, height);
    const ctx = canvas.getContext("2d");
    if (ctx) {
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(bitmap, 0, 0, width, height);
      const options = quality === undefined ? { type: outType } : { type: outType, quality };
      const scaled = await canvas.convertToBlob(options);
      if (scaled.size > 0) return scaled;
    }
  }
  if (typeof document !== "undefined" && typeof document.createElement === "function") {
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (ctx) {
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(bitmap, 0, 0, width, height);
      const scaled = await canvasToBlob(canvas, outType, quality);
      if (scaled && scaled.size > 0) return scaled;
    }
  }
  return null;
}

/** Decode `blob` once and return a copy bounded to each size; unshrinkable sizes map to `blob` itself. */
export async function downscalePhotoBlobs(
  blob: Blob,
  sizes: readonly PhotoThumbSize[]
): Promise<Map<PhotoThumbSize, Blob>> {
  const results = new Map<PhotoThumbSize, Blob>(sizes.map((size) => [size, blob]));
  if (typeof createImageBitmap !== "function") return results;
  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(blob);
  } catch {
    // Keep undecodable blobs (e.g. HEIC on non-Safari browsers or minimal test stubs)
    // so <img onerror> still reports decode failures as expected.
    return results;
  }
  try {
    if (bitmap.width <= 0 || bitmap.height <= 0) return results;
    const largest = Math.max(bitmap.width, bitmap.height);
    // Only JPEG is known to be opaque; every other supported format may carry alpha.
    const preserveAlpha = blob.type !== "image/jpeg";
    const outType = preserveAlpha ? "image/png" : "image/jpeg";
    const quality = preserveAlpha ? undefined : 0.85;
    for (const size of sizes) {
      if (largest <= size) continue;
      const scale = size / largest;
      const width = Math.max(1, Math.round(bitmap.width * scale));
      const height = Math.max(1, Math.round(bitmap.height * scale));
      try {
        const scaled = await scaledCopy(bitmap, width, height, outType, quality);
        if (scaled) results.set(size, scaled);
      } catch {
        // Keep the original for this size.
      }
    }
    return results;
  } finally {
    bitmap.close();
  }
}

export async function downscalePhotoBlob(blob: Blob, maxSize: PhotoThumbSize): Promise<Blob> {
  return (await downscalePhotoBlobs(blob, [maxSize])).get(maxSize) ?? blob;
}

export function invalidatePersonPhoto(personId: string): void {
  for (const waiter of siblingWaiters) {
    if (waiter.personId === personId) waiter.invalidated = true;
  }
  for (const [slot, entry] of [...photoCache.entries()]) {
    if (entry.personId === personId) {
      evictEntry(slot, entry);
    }
  }
  for (const [requestKey, entry] of [...inflight.entries()]) {
    if (entry.personId === personId) {
      inflight.delete(requestKey);
      entry.controller.abort();
    }
  }
}

export function syncPersonPhotoCache(people: readonly Pick<Person, "id" | "avatar">[]): void {
  const activeKeys = new Map<string, string | null>();
  for (const person of people) {
    activeKeys.set(person.id, person.avatar ? basePhotoKey(person.id, person.avatar) : null);
  }
  for (const waiter of siblingWaiters) {
    if (!activeKeys.has(waiter.personId) || activeKeys.get(waiter.personId) !== waiter.baseKey) {
      waiter.invalidated = true;
    }
  }
  for (const [slot, entry] of [...photoCache.entries()]) {
    if (!activeKeys.has(entry.personId) || activeKeys.get(entry.personId) !== entry.baseKey) {
      evictEntry(slot, entry);
    }
  }
  for (const [requestKey, entry] of [...inflight.entries()]) {
    if (!activeKeys.has(entry.personId) || activeKeys.get(entry.personId) !== entry.baseKey) {
      inflight.delete(requestKey);
      entry.controller.abort();
    }
  }
}

export function cachedPersonPhoto(personId: string, avatar: PersonAvatar, size?: PhotoThumbSize): string | undefined {
  return liveEntry(personId, avatar, size)?.url;
}

export function retainPersonPhoto(
  personId: string,
  avatar: PersonAvatar,
  size?: PhotoThumbSize
): PhotoLease | undefined {
  const existing = liveEntry(personId, avatar, size);
  return existing ? makeLease(existing) : undefined;
}

function subscribeInflight(entry: InflightPhoto, requestKey: string, signal: AbortSignal): Promise<CachedPhoto | null> {
  if (signal.aborted) return Promise.resolve(null);
  entry.subscribers += 1;
  return new Promise<CachedPhoto | null>((resolve, reject) => {
    let active = true;
    const onAbort = () => {
      if (!active) return;
      active = false;
      signal.removeEventListener("abort", onAbort);
      entry.subscribers -= 1;
      if (entry.subscribers <= 0) {
        if (inflight.get(requestKey) === entry) inflight.delete(requestKey);
        entry.controller.abort();
      }
      resolve(null);
    };
    signal.addEventListener("abort", onAbort, { once: true });
    entry.promise.then(
      (cached) => {
        if (!active) return;
        active = false;
        signal.removeEventListener("abort", onAbort);
        entry.subscribers -= 1;
        if (signal.aborted || !cached || cached.evicted || cached.revoked) resolve(null);
        else resolve(cached);
      },
      (error: unknown) => {
        if (!active) return;
        active = false;
        signal.removeEventListener("abort", onAbort);
        entry.subscribers -= 1;
        if (signal.aborted) resolve(null);
        else reject(error instanceof Error ? error : new Error(String(error)));
      }
    );
  });
}

function siblingInflight(
  remote: boolean,
  baseKey: string,
  size: PhotoThumbSize
): { requestKey: string; entry: InflightPhoto } | undefined {
  for (const [requestKey, entry] of inflight) {
    if (
      entry.remote === remote &&
      entry.baseKey === baseKey &&
      entry.size !== undefined &&
      entry.size !== size &&
      !entry.controller.signal.aborted
    ) {
      return { requestKey, entry };
    }
  }
  return undefined;
}

/**
 * Cache every thumbnail size from an original photo the server could not shrink, so one
 * download serves both. Sizes the browser can't shrink either share one entry, which is
 * kept only while leased when it is large.
 */
async function cacheOriginalAsThumbnails(
  personId: string,
  baseKey: string,
  original: Blob,
  signal: AbortSignal
): Promise<Map<PhotoThumbSize, CachedPhoto> | null> {
  const scaled = await downscalePhotoBlobs(original, PHOTO_THUMB_SIZES);
  if (signal.aborted) return null;
  const entries = new Map<PhotoThumbSize, CachedPhoto>();
  let shared: CachedPhoto | undefined;
  for (const size of PHOTO_THUMB_SIZES) {
    const blob = scaled.get(size) ?? original;
    let entry: CachedPhoto;
    if (blob === original) {
      shared ??= {
        personId,
        baseKey,
        url: URL.createObjectURL(original),
        refs: 0,
        leaseOnly: original.size > MAX_RETAINED_ORIGINAL_BYTES,
        evicted: false,
        revoked: false,
      };
      entry = shared;
    } else {
      const url = URL.createObjectURL(blob);
      entry = { personId, baseKey, url, refs: 0, leaseOnly: false, evicted: false, revoked: false };
    }
    storeEntry(slotKey(personId, size), entry);
    entries.set(size, entry);
  }
  if (shared?.leaseOnly) {
    // Hold the entry until waiting subscribers (resolved in microtasks) take their leases.
    const hold = makeLease(shared);
    setTimeout(hold.release, 0);
  }
  return entries;
}

async function loadPersonPhotoEntry(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean,
  signal: AbortSignal,
  size?: PhotoThumbSize
): Promise<CachedPhoto | null> {
  if (signal.aborted) return null;
  const baseKey = basePhotoKey(personId, avatar);
  const cached = liveEntry(personId, avatar, size);
  if (cached) return cached;

  if (size !== undefined) {
    // Another size may already be downloading an original that fills this slot too.
    const sibling = siblingInflight(remote, baseKey, size);
    if (sibling) {
      const waiter: SiblingWaiter = { personId, baseKey, invalidated: false };
      siblingWaiters.add(waiter);
      try {
        await subscribeInflight(sibling.entry, sibling.requestKey, signal).catch(() => null);
      } finally {
        siblingWaiters.delete(waiter);
      }
      if (signal.aborted || waiter.invalidated || sibling.entry.controller.signal.aborted) {
        return null;
      }
      const derived = liveEntry(personId, avatar, size);
      if (derived) return derived;
    }
  }

  const key = photoCacheKey(personId, avatar, size);
  const slot = slotKey(personId, size);
  const requestKey = `${remote ? "remote" : "local"}:${key}`;
  const existing = inflight.get(requestKey);
  if (existing && !existing.controller.signal.aborted) {
    return subscribeInflight(existing, requestKey, signal);
  }

  const controller = new AbortController();
  const entry: InflightPhoto = {
    personId,
    baseKey,
    remote,
    size,
    controller,
    subscribers: 0,
    promise: Promise.resolve(null),
  };
  entry.promise = (async () => {
    try {
      // Even a thumbnail can require a full library snapshot to resolve its owner.
      // Revalidate with the ETag so a remount reuses the browser HTTP cache instead of re-downloading.
      const response = await desktopRequest(photoEndpoint(personId, avatar, remote, size), {
        signal: controller.signal,
        timeoutMs: null,
        cache: "no-cache",
      });
      const fetched = await response.blob();
      if (fetched.size === 0 || controller.signal.aborted) return null;
      if (size !== undefined && !isServerThumbnail(response, size)) {
        const entries = await cacheOriginalAsThumbnails(personId, baseKey, fetched, controller.signal);
        return entries?.get(size) ?? null;
      }
      const next: CachedPhoto = {
        personId,
        baseKey,
        url: URL.createObjectURL(fetched),
        refs: 0,
        leaseOnly: false,
        evicted: false,
        revoked: false,
      };
      storeEntry(slot, next);
      return next;
    } catch (error) {
      if (controller.signal.aborted || error instanceof DesktopApiError) return null;
      throw error;
    }
  })().finally(() => {
    if (inflight.get(requestKey) === entry) inflight.delete(requestKey);
  });

  inflight.set(requestKey, entry);
  return subscribeInflight(entry, requestKey, signal);
}

export async function acquirePersonPhoto(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean,
  signal: AbortSignal,
  size?: PhotoThumbSize
): Promise<PhotoLease | null> {
  const entry = await loadPersonPhotoEntry(personId, avatar, remote, signal, size);
  if (!entry || entry.evicted || entry.revoked || signal.aborted) return null;
  return makeLease(entry);
}

export async function loadPersonPhoto(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean,
  signal: AbortSignal,
  size?: PhotoThumbSize
): Promise<string | null> {
  const entry = await loadPersonPhotoEntry(personId, avatar, remote, signal, size);
  if (!entry || entry.evicted || entry.revoked || signal.aborted) return null;
  return entry.url;
}

/** Combine an optional caller `AbortSignal` with a timeout, preserving cancellation without `AbortSignal.any`. */
export function createLinkedTimeoutSignal(
  signal: AbortSignal | undefined,
  timeoutMs: number
): { readonly signal: AbortSignal; readonly cleanup: () => void } {
  if (!signal) {
    return { signal: AbortSignal.timeout(timeoutMs), cleanup: () => {} };
  }
  if (typeof AbortSignal.any === "function") {
    return { signal: AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)]), cleanup: () => {} };
  }
  const controller = new AbortController();
  const abortFromParent = () => controller.abort(signal.reason);
  if (signal.aborted) {
    abortFromParent();
    return { signal: controller.signal, cleanup: () => {} };
  }
  const timer = setTimeout(() => {
    controller.abort(new DOMException("The operation timed out.", "TimeoutError"));
  }, timeoutMs);
  signal.addEventListener("abort", abortFromParent, { once: true });
  return {
    signal: controller.signal,
    cleanup: () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", abortFromParent);
    },
  };
}

// Photo reads and edits share the same snapshot lookup. Keep the caller's
// operation-specific time budget (including 30 s uploads) and cancellation.
export async function fetchPersonPhotoBlob(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean,
  signal: AbortSignal
): Promise<Blob> {
  const response = await desktopRequest(photoEndpoint(personId, avatar, remote), {
    credentials: "same-origin",
    signal,
    timeoutMs: null,
    cache: "no-cache",
  }).catch((error: unknown) => {
    if (error instanceof DesktopApiError) throw new LibraryError(error.status, error.code);
    throw error;
  });
  const blob = await response.blob();
  if (blob.size === 0) {
    throw new LibraryError(404, "not_found");
  }
  return blob;
}

export async function uploadPersonPhoto(personId: string, file: File, signal: AbortSignal): Promise<PersonAvatar> {
  if (file.type === "image/svg+xml" || /\.svg$/i.test(file.name)) {
    throw new LibraryError(415, "unsupported_media_type");
  }
  if (file.size === 0) {
    throw new LibraryError(400, "usage");
  }
  if (file.size > MAX_PHOTO_BYTES) {
    throw new LibraryError(413, "too_large");
  }
  const contentType = ALLOWED_UPLOAD_TYPES.has(file.type) ? file.type : "application/octet-stream";
  const response = await desktopRequest(`/v1/library/people/${encodeURIComponent(personId)}/photo`, {
    method: "POST",
    headers: { "content-type": contentType },
    body: file,
    signal,
    timeoutMs: null,
  }).catch((error: unknown) => {
    if (error instanceof DesktopApiError) {
      if (error.code === "photo_saved_not_selected") invalidatePersonPhoto(personId);
      throw new LibraryError(error.status, error.code);
    }
    throw error;
  });
  invalidatePersonPhoto(personId);
  const { avatar } = await desktopJson<{ avatar: PersonAvatar }>(response);
  return avatar;
}

export async function removePersonPhoto(
  personId: string,
  signal: AbortSignal
): Promise<{ removed: boolean; avatar: PersonAvatar | null }> {
  const response = await desktopRequest(`/v1/library/people/${encodeURIComponent(personId)}/photo`, {
    method: "DELETE",
    signal,
    timeoutMs: null,
  }).catch((error: unknown) => {
    if (error instanceof DesktopApiError) throw new LibraryError(error.status, error.code);
    throw error;
  });
  invalidatePersonPhoto(personId);
  return desktopJson<{ removed: boolean; avatar: PersonAvatar | null }>(response);
}
