import { desktopFetch, desktopJson, desktopProblem } from "./desktop-api.ts";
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

interface CachedPhoto {
  personId: string;
  baseKey: string;
  key: string;
  url: string;
  refs: number;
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
  key: string;
  controller: AbortController;
  subscribers: number;
  promise: Promise<CachedPhoto | null>;
}

const photoCache = new Map<string, CachedPhoto>();
const inflight = new Map<string, InflightPhoto>();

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

function makeLease(entry: CachedPhoto): PhotoLease {
  entry.refs += 1;
  let released = false;
  return {
    url: entry.url,
    release: () => {
      if (released) return;
      released = true;
      entry.refs -= 1;
      revokeIfUnused(entry);
    },
  };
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

export async function downscalePhotoBlob(blob: Blob, maxSize: PhotoThumbSize): Promise<Blob> {
  if (typeof createImageBitmap !== "function") return blob;
  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(blob);
  } catch {
    // Keep undecodable blobs (e.g. HEIC on non-Safari browsers or minimal test stubs)
    // so <img onerror> still reports decode failures as expected.
    return blob;
  }
  try {
    const largest = Math.max(bitmap.width, bitmap.height);
    if (largest <= maxSize || bitmap.width <= 0 || bitmap.height <= 0) {
      return blob;
    }
    const scale = maxSize / largest;
    const width = Math.max(1, Math.round(bitmap.width * scale));
    const height = Math.max(1, Math.round(bitmap.height * scale));
    const preserveAlpha = blob.type === "image/png" || blob.type === "image/webp" || blob.type === "image/gif";
    const outType = preserveAlpha ? "image/png" : "image/jpeg";
    const quality = preserveAlpha ? undefined : 0.85;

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
    return blob;
  } catch {
    return blob;
  } finally {
    bitmap.close();
  }
}

export function invalidatePersonPhoto(personId: string): void {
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
  const existing = photoCache.get(slotKey(personId, size));
  const key = photoCacheKey(personId, avatar, size);
  return existing && !existing.evicted && !existing.revoked && existing.key === key ? existing.url : undefined;
}

export function retainPersonPhoto(
  personId: string,
  avatar: PersonAvatar,
  size?: PhotoThumbSize
): PhotoLease | undefined {
  const existing = photoCache.get(slotKey(personId, size));
  const key = photoCacheKey(personId, avatar, size);
  if (!existing || existing.evicted || existing.revoked || existing.key !== key) return undefined;
  return makeLease(existing);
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

async function loadPersonPhotoEntry(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean,
  signal: AbortSignal,
  size?: PhotoThumbSize
): Promise<CachedPhoto | null> {
  if (signal.aborted) return null;
  const baseKey = basePhotoKey(personId, avatar);
  const key = photoCacheKey(personId, avatar, size);
  const slot = slotKey(personId, size);
  const cached = photoCache.get(slot);
  if (cached && !cached.evicted && !cached.revoked && cached.key === key) return cached;

  const requestKey = `${remote ? "remote" : "local"}:${key}`;
  const existing = inflight.get(requestKey);
  if (existing && !existing.controller.signal.aborted) {
    return subscribeInflight(existing, requestKey, signal);
  }

  const controller = new AbortController();
  const entry: InflightPhoto = {
    personId,
    baseKey,
    key,
    controller,
    subscribers: 0,
    promise: Promise.resolve(null),
  };
  entry.promise = (async () => {
    try {
      const response = await desktopFetch(photoEndpoint(personId, avatar, remote, size), {
        signal: controller.signal,
      });
      if (!response.ok) {
        await response.body?.cancel();
        return null;
      }
      const fetched = await response.blob();
      if (fetched.size === 0 || controller.signal.aborted) return null;
      const blob = size === undefined ? fetched : await downscalePhotoBlob(fetched, size);
      if (blob.size === 0 || controller.signal.aborted) return null;
      const url = URL.createObjectURL(blob);
      const next: CachedPhoto = { personId, baseKey, key, url, refs: 0, evicted: false, revoked: false };
      const previous = photoCache.get(slot);
      if (previous && previous.url !== url) evictEntry(slot, previous);
      photoCache.set(slot, next);
      return next;
    } catch (error) {
      if (controller.signal.aborted) return null;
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
  const response = await desktopFetch(`/v1/library/people/${encodeURIComponent(personId)}/photo`, {
    method: "POST",
    headers: { "content-type": contentType },
    body: file,
    signal,
  });
  if (!response.ok) {
    const { code } = await desktopProblem(response);
    throw new LibraryError(response.status, code);
  }
  invalidatePersonPhoto(personId);
  const { avatar } = await desktopJson<{ avatar: PersonAvatar }>(response);
  return avatar;
}

export async function removePersonPhoto(
  personId: string,
  signal: AbortSignal
): Promise<{ removed: boolean; avatar: PersonAvatar | null }> {
  const response = await desktopFetch(`/v1/library/people/${encodeURIComponent(personId)}/photo`, {
    method: "DELETE",
    signal,
  });
  if (!response.ok) {
    const { code } = await desktopProblem(response);
    throw new LibraryError(response.status, code);
  }
  invalidatePersonPhoto(personId);
  return desktopJson<{ removed: boolean; avatar: PersonAvatar | null }>(response);
}
