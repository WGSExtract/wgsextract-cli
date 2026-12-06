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

interface CachedPhoto {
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
  key: string;
  controller: AbortController;
  subscribers: number;
  promise: Promise<CachedPhoto | null>;
}

const photoCache = new Map<string, CachedPhoto>();
const inflight = new Map<string, InflightPhoto>();

function revokeIfUnused(entry: CachedPhoto): void {
  if (entry.evicted && entry.refs <= 0 && !entry.revoked) {
    entry.revoked = true;
    URL.revokeObjectURL(entry.url);
  }
}

function evictEntry(personId: string, entry: CachedPhoto): void {
  if (photoCache.get(personId) === entry) {
    photoCache.delete(personId);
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

export function photoCacheKey(personId: string, avatar: PersonAvatar): string {
  return `${personId}:${avatar.path}:${avatar.mtime}:${avatar.etag ?? ""}`;
}

export function photoEndpoint(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean
): `/v1/${string}` | `/api/${string}` {
  const version = encodeURIComponent(`${avatar.mtime}-${avatar.etag ?? ""}`);
  const id = encodeURIComponent(personId);
  return remote ? `/api/next/people/${id}/photo?v=${version}` : `/v1/library/people/${id}/photo?v=${version}`;
}

export function invalidatePersonPhoto(personId: string): void {
  const existing = photoCache.get(personId);
  if (existing) {
    evictEntry(personId, existing);
  }
  for (const [requestKey, entry] of inflight) {
    if (entry.personId === personId) {
      inflight.delete(requestKey);
      entry.controller.abort();
    }
  }
}

export function syncPersonPhotoCache(people: readonly Pick<Person, "id" | "avatar">[]): void {
  const activeKeys = new Map<string, string | null>();
  for (const person of people) {
    activeKeys.set(person.id, person.avatar ? photoCacheKey(person.id, person.avatar) : null);
  }
  for (const [personId, entry] of [...photoCache.entries()]) {
    if (!activeKeys.has(personId) || activeKeys.get(personId) !== entry.key) {
      evictEntry(personId, entry);
    }
  }
  for (const [requestKey, entry] of [...inflight.entries()]) {
    if (!activeKeys.has(entry.personId) || activeKeys.get(entry.personId) !== entry.key) {
      inflight.delete(requestKey);
      entry.controller.abort();
    }
  }
}

export function cachedPersonPhoto(personId: string, avatar: PersonAvatar): string | undefined {
  const existing = photoCache.get(personId);
  const key = photoCacheKey(personId, avatar);
  return existing && !existing.evicted && !existing.revoked && existing.key === key ? existing.url : undefined;
}

export function retainPersonPhoto(personId: string, avatar: PersonAvatar): PhotoLease | undefined {
  const existing = photoCache.get(personId);
  const key = photoCacheKey(personId, avatar);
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
  signal: AbortSignal
): Promise<CachedPhoto | null> {
  if (signal.aborted) return null;
  const key = photoCacheKey(personId, avatar);
  const cached = photoCache.get(personId);
  if (cached && !cached.evicted && !cached.revoked && cached.key === key) return cached;

  const requestKey = `${remote ? "remote" : "local"}:${key}`;
  const existing = inflight.get(requestKey);
  if (existing && !existing.controller.signal.aborted) {
    return subscribeInflight(existing, requestKey, signal);
  }

  const controller = new AbortController();
  const entry: InflightPhoto = {
    personId,
    key,
    controller,
    subscribers: 0,
    promise: Promise.resolve(null),
  };
  entry.promise = (async () => {
    try {
      const response = await desktopFetch(photoEndpoint(personId, avatar, remote), {
        signal: controller.signal,
      });
      if (!response.ok) {
        await response.body?.cancel();
        return null;
      }
      const blob = await response.blob();
      if (blob.size === 0 || controller.signal.aborted) return null;
      const url = URL.createObjectURL(blob);
      const next: CachedPhoto = { key, url, refs: 0, evicted: false, revoked: false };
      const previous = photoCache.get(personId);
      if (previous && previous.url !== url) evictEntry(personId, previous);
      photoCache.set(personId, next);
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
  signal: AbortSignal
): Promise<PhotoLease | null> {
  const entry = await loadPersonPhotoEntry(personId, avatar, remote, signal);
  if (!entry || entry.evicted || entry.revoked || signal.aborted) return null;
  return makeLease(entry);
}

export async function loadPersonPhoto(
  personId: string,
  avatar: PersonAvatar,
  remote: boolean,
  signal: AbortSignal
): Promise<string | null> {
  const entry = await loadPersonPhotoEntry(personId, avatar, remote, signal);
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
