import assert from "node:assert/strict";
import test from "node:test";
import { LibraryError } from "../src/library-edit.ts";
import { readLibrary, type PersonAvatar } from "../src/library.ts";
import {
  acquirePersonPhoto,
  cachedPersonPhoto,
  downscalePhotoBlob,
  invalidatePersonPhoto,
  loadPersonPhoto,
  MAX_RETAINED_ORIGINAL_BYTES,
  photoEndpoint,
  retainPersonPhoto,
  syncPersonPhotoCache,
  uploadPersonPhoto,
} from "../src/person-photo.ts";
import { expectFulfilled, exploreSchedules } from "./schedule.ts";

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function stubPhotoEnv(
  t: test.TestContext,
  fetchImpl: typeof globalThis.fetch
): { createdUrls: string[]; revokedUrls: string[] } {
  const prevFetch = globalThis.fetch;
  const prevLocation = Object.getOwnPropertyDescriptor(globalThis, "location");
  const prevWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const prevDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
  const prevCreate = Object.getOwnPropertyDescriptor(URL, "createObjectURL");
  const prevRevoke = Object.getOwnPropertyDescriptor(URL, "revokeObjectURL");

  const createdUrls: string[] = [];
  const revokedUrls: string[] = [];
  let seq = 0;

  globalThis.fetch = fetchImpl;
  Object.defineProperty(globalThis, "location", {
    configurable: true,
    value: new URL("http://127.0.0.1:4173/"),
  });
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: { __GFC_API_TOKEN__: "test-token" },
  });
  Object.defineProperty(globalThis, "document", {
    configurable: true,
    value: { querySelector: () => null },
  });
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    writable: true,
    value: () => {
      seq += 1;
      const url = `blob:test-photo-${seq}`;
      createdUrls.push(url);
      return url;
    },
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    writable: true,
    value: (url: string) => {
      revokedUrls.push(url);
    },
  });

  t.after(() => {
    globalThis.fetch = prevFetch;
    if (prevLocation) Object.defineProperty(globalThis, "location", prevLocation);
    else Reflect.deleteProperty(globalThis, "location");
    if (prevWindow) Object.defineProperty(globalThis, "window", prevWindow);
    else Reflect.deleteProperty(globalThis, "window");
    if (prevDocument) Object.defineProperty(globalThis, "document", prevDocument);
    else Reflect.deleteProperty(globalThis, "document");
    if (prevCreate) Object.defineProperty(URL, "createObjectURL", prevCreate);
    if (prevRevoke) Object.defineProperty(URL, "revokeObjectURL", prevRevoke);
  });

  return { createdUrls, revokedUrls };
}

const sampleAvatar: PersonAvatar = {
  path: "Ada.png",
  mtime: 1_760_000_000_000,
  media_type: "image/png",
  etag: "etag-1",
  removable: false,
};

test("#2191: aborting the first shared photo subscriber does not cancel the fetch for other consumers", async (t) => {
  const personId = "shared-survivor";
  t.after(() => invalidatePersonPhoto(personId));

  const pending = deferred<Response>();
  const seenSignals: AbortSignal[] = [];
  stubPhotoEnv(t, (_input, init) => {
    if (init?.signal) seenSignals.push(init.signal);
    return pending.promise;
  });

  const first = new AbortController();
  const second = new AbortController();
  const p1 = loadPersonPhoto(personId, sampleAvatar, false, first.signal);
  const p2 = loadPersonPhoto(personId, sampleAvatar, false, second.signal);

  assert.equal(seenSignals.length, 1);
  first.abort();
  assert.equal(await p1, null);
  assert.equal(seenSignals[0]?.aborted, false);

  pending.resolve(new Response(new Uint8Array([1, 2, 3]), { status: 200 }));
  const url = await p2;
  assert.equal(url, "blob:test-photo-1");
  assert.equal(cachedPersonPhoto(personId, sampleAvatar), "blob:test-photo-1");
});

test("#2191: aborting all subscribers cancels the shared fetch and subsequent loads do not reuse it", async (t) => {
  const personId = "abort-then-retry";
  t.after(() => invalidatePersonPhoto(personId));

  const requests: { signal: AbortSignal | undefined; response: Deferred<Response> }[] = [];
  stubPhotoEnv(t, (_input, init) => {
    const response = deferred<Response>();
    const signal = init?.signal ?? undefined;
    signal?.addEventListener("abort", () => {
      response.reject(new DOMException("Aborted", "AbortError"));
    });
    requests.push({ signal, response });
    return response.promise;
  });

  const first = new AbortController();
  const p1 = loadPersonPhoto(personId, sampleAvatar, false, first.signal);
  assert.equal(requests.length, 1);

  // Simulate library refresh cleanup followed synchronously by replacement effect.
  first.abort();
  assert.equal(requests[0]?.signal?.aborted, true);

  const second = new AbortController();
  const p2 = loadPersonPhoto(personId, sampleAvatar, false, second.signal);
  assert.equal(requests.length, 2);
  assert.equal(requests[1]?.signal?.aborted, false);

  requests[1]?.response.resolve(new Response(new Uint8Array([4, 5, 6]), { status: 200 }));
  assert.equal(await p1, null);
  assert.equal(await p2, "blob:test-photo-1");
});

test("#2191: already-aborted signal returns null without fetching and invalidate aborts inflight loads", async (t) => {
  const personId = "preaborted-and-invalidated";
  t.after(() => invalidatePersonPhoto(personId));

  const pending = deferred<Response>();
  let fetchCalls = 0;
  let fetchSignal: AbortSignal | undefined;
  stubPhotoEnv(t, (_input, init) => {
    fetchCalls += 1;
    fetchSignal = init?.signal ?? undefined;
    return pending.promise;
  });

  const aborted = new AbortController();
  aborted.abort();
  assert.equal(await loadPersonPhoto(personId, sampleAvatar, false, aborted.signal), null);
  assert.equal(fetchCalls, 0);

  const live = new AbortController();
  const load = loadPersonPhoto(personId, sampleAvatar, false, live.signal);
  assert.equal(fetchCalls, 1);

  invalidatePersonPhoto(personId);
  assert.equal(fetchSignal?.aborted, true);
  pending.resolve(new Response(new Uint8Array([7, 8, 9]), { status: 200 }));
  assert.equal(await load, null);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar), undefined);
});

test("#2191: syncPersonPhotoCache revokes and evicts cached URLs for absent or changed people", async (t) => {
  const adaId = "sync-ada";
  const graceId = "sync-grace";
  t.after(() => syncPersonPhotoCache([]));

  const graceAvatar: PersonAvatar = {
    path: "Grace.png",
    mtime: 1_760_000_000_500,
    media_type: "image/png",
    etag: "grace-1",
    removable: false,
  };
  const adaAvatarV2: PersonAvatar = {
    ...sampleAvatar,
    mtime: sampleAvatar.mtime + 1_000,
    etag: "etag-2",
  };

  const env = stubPhotoEnv(t, () => Promise.resolve(new Response(new Uint8Array([1, 2, 3]), { status: 200 })));
  const controller = new AbortController();

  const adaUrl = await loadPersonPhoto(adaId, sampleAvatar, false, controller.signal);
  const graceUrl = await loadPersonPhoto(graceId, graceAvatar, false, controller.signal);
  assert.equal(adaUrl, "blob:test-photo-1");
  assert.equal(graceUrl, "blob:test-photo-2");
  assert.deepEqual(env.revokedUrls, []);

  // Snapshot with both people keeps both entries cached.
  syncPersonPhotoCache([
    { id: adaId, avatar: sampleAvatar },
    { id: graceId, avatar: graceAvatar },
  ]);
  assert.deepEqual(env.revokedUrls, []);
  assert.equal(cachedPersonPhoto(adaId, sampleAvatar), adaUrl);
  assert.equal(cachedPersonPhoto(graceId, graceAvatar), graceUrl);

  // Removing Grace from the snapshot revokes and evicts Grace only.
  syncPersonPhotoCache([{ id: adaId, avatar: sampleAvatar }]);
  assert.deepEqual(env.revokedUrls, [graceUrl]);
  assert.equal(cachedPersonPhoto(graceId, graceAvatar), undefined);
  assert.equal(cachedPersonPhoto(adaId, sampleAvatar), adaUrl);

  // Changing Ada's avatar version in the snapshot revokes and evicts Ada's stale URL.
  syncPersonPhotoCache([{ id: adaId, avatar: adaAvatarV2 }]);
  assert.deepEqual(env.revokedUrls, [graceUrl, adaUrl]);
  assert.equal(cachedPersonPhoto(adaId, sampleAvatar), undefined);

  // Removing Ada's avatar altogether also revokes and evicts after reload.
  const adaUrl2 = await loadPersonPhoto(adaId, adaAvatarV2, false, controller.signal);
  assert.equal(adaUrl2, "blob:test-photo-3");
  syncPersonPhotoCache([{ id: adaId, avatar: undefined }]);
  assert.deepEqual(env.revokedUrls, [graceUrl, adaUrl, adaUrl2]);
  assert.equal(cachedPersonPhoto(adaId, adaAvatarV2), undefined);
});

test("#2191: refcounted photo leases preserve live Avatar sharing and defer revocation until final release", async (t) => {
  const personId = "refcount-shared";
  t.after(() => syncPersonPhotoCache([]));

  let fetchCalls = 0;
  const env = stubPhotoEnv(t, () => {
    fetchCalls += 1;
    return Promise.resolve(new Response(new Uint8Array([9, 8, 7]), { status: 200 }));
  });

  // Two live Avatar components load simultaneously -> one fetch, two leases to the same URL.
  const c1 = new AbortController();
  const c2 = new AbortController();
  const [lease1, lease2] = await Promise.all([
    acquirePersonPhoto(personId, sampleAvatar, false, c1.signal),
    acquirePersonPhoto(personId, sampleAvatar, false, c2.signal),
  ]);
  assert.equal(fetchCalls, 1);
  assert.ok(lease1 && lease2);
  assert.equal(lease1.url, "blob:test-photo-1");
  assert.equal(lease2.url, lease1.url);

  // A third live component synchronously retains the cached photo.
  const lease3 = retainPersonPhoto(personId, sampleAvatar);
  assert.ok(lease3);
  assert.equal(lease3.url, lease1.url);

  // Releasing one Avatar does not revoke the shared URL.
  lease1.release();
  assert.deepEqual(env.revokedUrls, []);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar), lease1.url);

  // Snapshot removes the person while two Avatars are still mounted:
  // entry is evicted from cache, but URL stays valid until the last live Avatar unmounts.
  syncPersonPhotoCache([]);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar), undefined);
  assert.equal(retainPersonPhoto(personId, sampleAvatar), undefined);
  assert.deepEqual(env.revokedUrls, []);

  lease2.release();
  assert.deepEqual(env.revokedUrls, []);

  lease3.release();
  assert.deepEqual(env.revokedUrls, [lease1.url]);
  // Double-release is a safe no-op.
  lease3.release();
  assert.deepEqual(env.revokedUrls, [lease1.url]);

  // Releasing all leases while the person remains in the snapshot keeps the cache warm
  // until a later snapshot removes the person.
  const lease4 = await acquirePersonPhoto(personId, sampleAvatar, false, new AbortController().signal);
  assert.ok(lease4);
  assert.equal(lease4.url, "blob:test-photo-2");
  lease4.release();
  assert.deepEqual(env.revokedUrls, [lease1.url]);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar), lease4.url);

  syncPersonPhotoCache([]);
  assert.deepEqual(env.revokedUrls, [lease1.url, lease4.url]);
});

test("#2191: syncPersonPhotoCache aborts in-flight fetches for people removed from snapshot", async (t) => {
  const personId = "inflight-removed";
  t.after(() => syncPersonPhotoCache([]));

  const pending = deferred<Response>();
  let fetchSignal: AbortSignal | undefined;
  const env = stubPhotoEnv(t, (_input, init) => {
    fetchSignal = init?.signal ?? undefined;
    return pending.promise;
  });

  const pendingLease = acquirePersonPhoto(personId, sampleAvatar, false, new AbortController().signal);
  syncPersonPhotoCache([]);
  assert.equal(fetchSignal?.aborted, true);

  pending.resolve(new Response(new Uint8Array([5, 6, 7]), { status: 200 }));
  assert.equal(await pendingLease, null);
  assert.deepEqual(env.createdUrls, []);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar), undefined);
});

test("#2191: readLibrary snapshot automatically revokes cached photos of removed people", async (t) => {
  const adaId = "snapshot-ada";
  const graceId = "snapshot-grace";
  t.after(() => syncPersonPhotoCache([]));

  const graceAvatar: PersonAvatar = {
    path: "Grace.png",
    mtime: 1_760_000_000_900,
    media_type: "image/png",
    etag: "grace-snap-1",
    removable: false,
  };
  let includeGrace = true;

  const env = stubPhotoEnv(t, (input) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.includes("/v1/library?") || url.endsWith("/v1/library")) {
      return Promise.resolve(
        new Response(
          JSON.stringify({
            version: "v1",
            people: [
              { id: adaId, name: "Ada", avatar: sampleAvatar, files: [] },
              ...(includeGrace ? [{ id: graceId, name: "Grace", avatar: graceAvatar, files: [] }] : []),
            ],
            unassigned: [],
            unlisted: [],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        )
      );
    }
    if (url.includes("/v1/disks")) {
      return Promise.resolve(
        new Response(JSON.stringify({ disks: [] }), { status: 200, headers: { "content-type": "application/json" } })
      );
    }
    return Promise.resolve(new Response(new Uint8Array([1, 2, 3]), { status: 200 }));
  });

  const scope = new AbortController();
  await readLibrary(scope.signal, false, false);
  const adaUrl = await loadPersonPhoto(adaId, sampleAvatar, false, scope.signal);
  const graceUrl = await loadPersonPhoto(graceId, graceAvatar, false, scope.signal);
  assert.equal(adaUrl, "blob:test-photo-1");
  assert.equal(graceUrl, "blob:test-photo-2");
  assert.deepEqual(env.revokedUrls, []);

  // Removing Grace and refreshing the library automatically revokes Grace's cached URL.
  includeGrace = false;
  await readLibrary(scope.signal, false, false);
  assert.deepEqual(env.revokedUrls, [graceUrl]);
  assert.equal(cachedPersonPhoto(graceId, graceAvatar), undefined);
  assert.equal(cachedPersonPhoto(adaId, sampleAvatar), adaUrl);

  // Aborting the app scope releases remaining cached URLs.
  scope.abort();
  assert.deepEqual(env.revokedUrls, [graceUrl, adaUrl]);
  assert.equal(cachedPersonPhoto(adaId, sampleAvatar), undefined);
});

test("#2218: an original served for a thumbnail fills both size slots from one download and one decode", async (t) => {
  const personId = "thumb-person";
  t.after(() => invalidatePersonPhoto(personId));

  assert.equal(
    photoEndpoint(personId, sampleAvatar, false, 64),
    `/v1/library/people/${personId}/photo?size=64&v=${encodeURIComponent(`${sampleAvatar.mtime}-${sampleAvatar.etag}`)}`
  );
  assert.equal(
    photoEndpoint(personId, sampleAvatar, true, 256),
    `/api/next/people/${personId}/photo?size=256&v=${encodeURIComponent(`${sampleAvatar.mtime}-${sampleAvatar.etag}`)}`
  );

  const requestedUrls: string[] = [];
  const createdBlobs: Blob[] = [];
  const env = stubPhotoEnv(t, (input) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    requestedUrls.push(url);
    return Promise.resolve(
      new Response(new Uint8Array([1, 2, 3, 4]), { status: 200, headers: { "content-type": "image/jpeg" } })
    );
  });
  let seq = 0;
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    writable: true,
    value: (blob: Blob) => {
      seq += 1;
      createdBlobs.push(blob);
      const url = `blob:thumb-photo-${seq}`;
      env.createdUrls.push(url);
      return url;
    },
  });

  // Stub createImageBitmap + OffscreenCanvas to verify browser-side downscale once.
  const prevBitmap = Object.getOwnPropertyDescriptor(globalThis, "createImageBitmap");
  const prevOffscreen = Object.getOwnPropertyDescriptor(globalThis, "OffscreenCanvas");
  let bitmapCalls = 0;
  let closedBitmaps = 0;
  let bitmapDimensions = { width: 1200, height: 800 };
  const drawnSizes: [number, number][] = [];

  Object.defineProperty(globalThis, "createImageBitmap", {
    configurable: true,
    writable: true,
    value: (blob: Blob) => {
      bitmapCalls += 1;
      if (blob.type === "image/heic") return Promise.reject(new Error("Unsupported codec"));
      return Promise.resolve({
        width: bitmapDimensions.width,
        height: bitmapDimensions.height,
        close: () => {
          closedBitmaps += 1;
        },
      });
    },
  });
  Object.defineProperty(globalThis, "OffscreenCanvas", {
    configurable: true,
    writable: true,
    value: class FakeOffscreenCanvas {
      width: number;
      height: number;
      constructor(width: number, height: number) {
        this.width = width;
        this.height = height;
      }
      getContext() {
        return {
          imageSmoothingEnabled: false,
          imageSmoothingQuality: "low",
          drawImage: (_img: unknown, _x: number, _y: number, w: number, h: number) => {
            drawnSizes.push([w, h]);
          },
        };
      }
      convertToBlob(options?: { type?: string }) {
        return Promise.resolve(new Blob([new Uint8Array([9, 8])], { type: options?.type ?? "image/jpeg" }));
      }
    },
  });
  t.after(() => {
    if (prevBitmap) Object.defineProperty(globalThis, "createImageBitmap", prevBitmap);
    else Reflect.deleteProperty(globalThis, "createImageBitmap");
    if (prevOffscreen) Object.defineProperty(globalThis, "OffscreenCanvas", prevOffscreen);
    else Reflect.deleteProperty(globalThis, "OffscreenCanvas");
  });

  // The stub response has no thumbnail ETag, so it is the original photo.
  const controller = new AbortController();
  const smallUrl = await loadPersonPhoto(personId, sampleAvatar, false, controller.signal, 64);
  assert.equal(smallUrl, "blob:thumb-photo-1");
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 256), "blob:thumb-photo-2");
  assert.deepEqual(drawnSizes, [
    [64, 43],
    [256, 171],
  ]);
  assert.equal(createdBlobs[0]?.size, 2);
  assert.equal(createdBlobs[1]?.size, 2);
  assert.equal(bitmapCalls, 1);
  assert.equal(closedBitmaps, 1);
  assert.equal(requestedUrls.length, 1);
  assert.ok(requestedUrls[0]?.includes("size=64"));

  // Cache hits do not re-fetch or re-downscale.
  const largeUrl = await loadPersonPhoto(personId, sampleAvatar, false, controller.signal, 256);
  assert.equal(largeUrl, "blob:thumb-photo-2");
  assert.equal(await loadPersonPhoto(personId, sampleAvatar, false, controller.signal, 64), smallUrl);
  assert.equal(requestedUrls.length, 1);
  assert.equal(bitmapCalls, 1);

  // Already-bounded image skips canvas re-encoding; undecodable HEIC keeps original blob.
  bitmapDimensions = { width: 48, height: 32 };
  const smallOriginal = new Blob([new Uint8Array([1, 2, 3])], { type: "image/png" });
  assert.equal(await downscalePhotoBlob(smallOriginal, 64), smallOriginal);
  assert.equal(drawnSizes.length, 2);
  const heicBlob = new Blob([new Uint8Array([1, 2, 3])], { type: "image/heic" });
  assert.equal(await downscalePhotoBlob(heicBlob, 64), heicBlob);

  // Transparent formats other than JPEG keep alpha when the browser downscales them.
  bitmapDimensions = { width: 1200, height: 800 };
  const avif = new Blob([new Uint8Array([1, 2, 3])], { type: "image/avif" });
  assert.equal((await downscalePhotoBlob(avif, 64)).type, "image/png");
  const jpeg = new Blob([new Uint8Array([1, 2, 3])], { type: "image/jpeg" });
  assert.equal((await downscalePhotoBlob(jpeg, 64)).type, "image/jpeg");

  // Changing avatar invalidates both 64 px and 256 px cached slots.
  const updatedAvatar: PersonAvatar = { ...sampleAvatar, etag: "etag-2", mtime: sampleAvatar.mtime + 1000 };
  syncPersonPhotoCache([{ id: personId, avatar: updatedAvatar }]);
  assert.deepEqual(env.revokedUrls, [smallUrl, largeUrl]);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 64), undefined);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 256), undefined);
});

function requestUrl(input: Parameters<typeof globalThis.fetch>[0]): string {
  return typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
}

test("#2218: server thumbnails are cached per size without browser downscaling", async (t) => {
  const personId = "server-thumb-person";
  t.after(() => invalidatePersonPhoto(personId));

  const requested: string[] = [];
  stubPhotoEnv(t, (input) => {
    const url = requestUrl(input);
    requested.push(url);
    const size = url.includes("size=256") ? 256 : 64;
    return Promise.resolve(
      new Response(new Uint8Array([1, 2]), {
        status: 200,
        headers: { "content-type": "image/jpeg", etag: `"${"a".repeat(32)}-t${size}"` },
      })
    );
  });

  const controller = new AbortController();
  const [small, large] = await Promise.all([
    loadPersonPhoto(personId, sampleAvatar, false, controller.signal, 64),
    loadPersonPhoto(personId, sampleAvatar, false, controller.signal, 256),
  ]);
  assert.equal(small, "blob:test-photo-1");
  assert.equal(large, "blob:test-photo-2");
  assert.equal(requested.length, 2);
  assert.ok(requested[0]?.includes("size=64"));
  assert.ok(requested[1]?.includes("size=256"));
});

test("#2218: a large original the browser can't shrink is fetched once and kept only while leased", async (t) => {
  const personId = "lease-only-original";
  t.after(() => invalidatePersonPhoto(personId));

  const pending = deferred<Response>();
  const requests: { url: string; cache: RequestCache | undefined }[] = [];
  const env = stubPhotoEnv(t, (input, init) => {
    requests.push({ url: requestUrl(input), cache: init?.cache });
    return requests.length === 1
      ? pending.promise
      : Promise.resolve(new Response(new Uint8Array(MAX_RETAINED_ORIGINAL_BYTES + 1), { status: 200 }));
  });

  // Sidebar (64 px) and person header (256 px) mount together: one download serves both.
  const c64 = new AbortController();
  const c256 = new AbortController();
  const leases = Promise.all([
    acquirePersonPhoto(personId, sampleAvatar, false, c64.signal, 64),
    acquirePersonPhoto(personId, sampleAvatar, false, c256.signal, 256),
  ]);
  assert.equal(requests.length, 1);
  pending.resolve(new Response(new Uint8Array(MAX_RETAINED_ORIGINAL_BYTES + 1), { status: 200 }));
  const [small, large] = await leases;
  assert.ok(small && large);
  assert.equal(requests.length, 1);
  assert.equal(small.url, large.url);
  assert.deepEqual(env.createdUrls, [small.url]);

  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 64), small.url);
  small.release();
  assert.deepEqual(env.revokedUrls, []);
  large.release();
  assert.deepEqual(env.revokedUrls, [small.url]);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 64), undefined);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 256), undefined);

  // A remount revalidates through the browser HTTP cache (ETag) rather than forcing a full download.
  const again = await acquirePersonPhoto(personId, sampleAvatar, false, new AbortController().signal, 64);
  assert.ok(again);
  assert.equal(requests.length, 2);
  assert.deepEqual(
    requests.map((request) => request.cache),
    ["no-cache", "no-cache"]
  );
  again.release();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(env.revokedUrls, [small.url, again.url]);
});

test("#2218: a small original the browser can't shrink stays cached in one shared entry", async (t) => {
  const personId = "shared-small-original";
  t.after(() => invalidatePersonPhoto(personId));

  let fetches = 0;
  const env = stubPhotoEnv(t, () => {
    fetches += 1;
    return Promise.resolve(new Response(new Uint8Array([1, 2, 3]), { status: 200 }));
  });

  const lease = await acquirePersonPhoto(personId, sampleAvatar, false, new AbortController().signal, 256);
  assert.ok(lease);
  lease.release();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(fetches, 1);
  assert.deepEqual(env.createdUrls, [lease.url]);
  assert.deepEqual(env.revokedUrls, []);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 64), lease.url);
  assert.equal(cachedPersonPhoto(personId, sampleAvatar, 256), lease.url);

  invalidatePersonPhoto(personId);
  assert.deepEqual(env.revokedUrls, [lease.url]);
});

test("#2218: invalidating or syncing a photo across all 64px/256px sibling wait interleavings never starts a stale fetch", async (t) => {
  const personId = "cross-size-invalidated";
  const updatedAvatar: PersonAvatar = { ...sampleAvatar, etag: "etag-2", mtime: sampleAvatar.mtime + 1_000 };
  let fetchImpl: typeof globalThis.fetch = () => Promise.resolve(new Response(null, { status: 404 }));
  const env = stubPhotoEnv(t, (...args) => fetchImpl(...args));
  t.after(() => invalidatePersonPhoto(personId));

  // Exhaustively interleave 64px primary fetch, 256px sibling waiter, and invalidation/sync across 200 and 404 replies.
  for (const mode of ["invalidate-200", "sync-200", "sync-404"] as const) {
    const schedules = await exploreSchedules(
      ({ hold }) => {
        invalidatePersonPhoto(personId);
        env.createdUrls.length = 0;
        env.revokedUrls.length = 0;
        let invalidated = false;
        const staleFetchesAfterInvalidate: string[] = [];
        const c64 = new AbortController();
        const c256 = new AbortController();

        fetchImpl = async (input, init) => {
          const url = requestUrl(input);
          if (invalidated) staleFetchesAfterInvalidate.push(url);
          const tag = url.includes("size=256") ? "fetch256" : "fetch64";
          await hold(`${tag}:reply`);
          if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
          return mode === "sync-404"
            ? new Response("", { status: 404 })
            : new Response(new Uint8Array([1, 2, 3]), { status: 200 });
        };

        // Both thumbnail consumers mount together before invalidation races with the in-flight response.
        const p64 = acquirePersonPhoto(personId, sampleAvatar, false, c64.signal, 64);
        const p256 = acquirePersonPhoto(personId, sampleAvatar, false, c256.signal, 256);

        return {
          operations: {
            invalidate: () => {
              invalidated = true;
              if (mode === "invalidate-200") invalidatePersonPhoto(personId);
              else syncPersonPhotoCache([{ id: personId, avatar: updatedAvatar }]);
            },
          },
          async check(outcomes) {
            const [lease64, lease256] = await Promise.all([p64, p256]);
            lease64?.release();
            lease256?.release();
            expectFulfilled(outcomes.invalidate);
            assert.deepEqual(
              staleFetchesAfterInvalidate,
              [],
              `sibling waiter must not start a stale fetch after ${mode}`
            );
            assert.equal(cachedPersonPhoto(personId, sampleAvatar, 64), undefined);
            assert.equal(cachedPersonPhoto(personId, sampleAvatar, 256), undefined);
            assert.deepEqual(
              [...env.revokedUrls].sort(),
              [...env.createdUrls].sort(),
              "every created blob URL must be revoked once after invalidation and lease release"
            );
          },
        };
      },
      { sameTick: mode === "sync-404" }
    );
    assert.ok(schedules > 1);
  }

  // Two-avatar-version schedule: syncing avatar B while avatar A's sibling waiter is still exiting
  // must cancel A's waiter without canceling B's valid sibling waiter.
  const twoVersionSchedules = await exploreSchedules(({ hold }) => {
    invalidatePersonPhoto(personId);
    env.createdUrls.length = 0;
    env.revokedUrls.length = 0;
    const scope = new AbortController();
    const staleAFetchesAfterSync: string[] = [];
    let syncedB = false;

    fetchImpl = async (input, init) => {
      const url = requestUrl(input);
      const isA = url.includes("etag-1");
      const size = url.includes("size=256") ? 256 : 64;
      if (isA && syncedB) staleAFetchesAfterSync.push(url);
      if (isA) {
        await hold(`a${size}:reply`);
        if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
        return new Response(null, { status: 404 });
      }
      if (size === 64) {
        await hold("b64:reply");
        if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
        return new Response(new Uint8Array([1, 2]), {
          status: 200,
          headers: { etag: `"${"b".repeat(32)}-t64"` },
        });
      }
      return new Response(new Uint8Array([3, 4]), {
        status: 200,
        headers: { etag: `"${"b".repeat(32)}-t256"` },
      });
    };

    const a64 = acquirePersonPhoto(personId, sampleAvatar, false, scope.signal, 64);
    const a256 = acquirePersonPhoto(personId, sampleAvatar, false, scope.signal, 256);
    const b64 = acquirePersonPhoto(personId, updatedAvatar, false, scope.signal, 64);
    const b256 = acquirePersonPhoto(personId, updatedAvatar, false, scope.signal, 256);

    return {
      operations: {
        syncB: () => {
          syncedB = true;
          syncPersonPhotoCache([{ id: personId, avatar: updatedAvatar }]);
        },
      },
      async check() {
        const [la64, la256, lb64, lb256] = await Promise.all([a64, a256, b64, b256]);
        assert.ok(lb64, "syncing avatar B must keep B's 64px load alive");
        assert.ok(lb256, "syncing avatar B while A's waiter exits must not cancel B's valid 256px sibling waiter");
        assert.equal(cachedPersonPhoto(personId, updatedAvatar, 256), lb256.url);
        assert.deepEqual(staleAFetchesAfterSync, [], "stale avatar A waiter must not start a fetch after sync B");
        la64?.release();
        la256?.release();
        lb64.release();
        lb256.release();
        invalidatePersonPhoto(personId);
        assert.deepEqual([...env.revokedUrls].sort(), [...env.createdUrls].sort());
      },
    };
  });
  assert.ok(twoVersionSchedules > 1);

  // Focused microtask race: real readLibrary (remote) finishes on the same turn as a 404 64px fetch
  // while 256px is waiting on the 64px sibling.
  const remoteSyncSchedules = await exploreSchedules(
    ({ hold }) => {
      invalidatePersonPhoto(personId);
      env.createdUrls.length = 0;
      env.revokedUrls.length = 0;
      let synced = false;
      const staleFetchesAfterSync: string[] = [];
      const scope = new AbortController();

      fetchImpl = async (input, init) => {
        const url = requestUrl(input);
        if (url.endsWith("/api/next/library")) {
          await hold("lib:reply");
          return {
            ok: true,
            status: 200,
            json: () => {
              synced = true;
              return Promise.resolve({
                version: "v2",
                people: [{ id: personId, name: "Ada", avatar: updatedAvatar, files: [] }],
                unassigned: [],
                unlisted: [],
              });
            },
          } as unknown as Response;
        }
        if (synced) staleFetchesAfterSync.push(url);
        const tag = url.includes("size=256") ? "fetch256" : "fetch64";
        await hold(`${tag}:reply`);
        if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
        return tag === "fetch64"
          ? new Response(null, { status: 404 })
          : new Response(new Uint8Array([1, 2, 3]), {
              status: 200,
              headers: { etag: `"${"a".repeat(32)}-t256"` },
            });
      };

      const p64 = acquirePersonPhoto(personId, sampleAvatar, true, scope.signal, 64);
      const p256 = acquirePersonPhoto(personId, sampleAvatar, true, scope.signal, 256);
      const lib = readLibrary(scope.signal, false, true);

      return {
        operations: {},
        async check() {
          const [lease64, lease256] = await Promise.all([p64, p256, lib]);
          lease64?.release();
          lease256?.release();
          assert.equal(
            cachedPersonPhoto(personId, sampleAvatar, 256),
            undefined,
            "stale 256px photo must never be cached after readLibrary synced a newer avatar"
          );
          assert.deepEqual(
            staleFetchesAfterSync,
            [],
            "sibling 256px waiter must not start a stale fetch after readLibrary synced a newer avatar"
          );
        },
      };
    },
    { sameTick: true }
  );
  assert.ok(remoteSyncSchedules > 1);
});

test("#2191: refcounted acquirePersonPhoto, subscriber abort, lease release and syncPersonPhotoCache never revoke live leases or leak URLs", async (t) => {
  const personId = "interleave-refcount";
  let fetchImpl: typeof globalThis.fetch = () => Promise.resolve(new Response(new Uint8Array([1, 2]), { status: 200 }));
  const env = stubPhotoEnv(t, (...args) => fetchImpl(...args));
  t.after(() => syncPersonPhotoCache([]));

  const schedules = await exploreSchedules(({ hold }) => {
    syncPersonPhotoCache([]);
    env.createdUrls.length = 0;
    env.revokedUrls.length = 0;
    const c1 = new AbortController();
    const c2 = new AbortController();
    let revokedWhileLive = false;

    fetchImpl = async (_input, init) => {
      await hold("photo:reply");
      if (init?.signal?.aborted) throw new DOMException("Aborted", "AbortError");
      return new Response(new Uint8Array([9, 8, 7]), { status: 200 });
    };

    const p1 = acquirePersonPhoto(personId, sampleAvatar, false, c1.signal);
    const p2 = acquirePersonPhoto(personId, sampleAvatar, false, c2.signal);
    return {
      operations: {
        consumer1: async () => {
          const lease = await p1;
          if (!lease) return null;
          if (env.revokedUrls.includes(lease.url)) revokedWhileLive = true;
          await hold("lease1:hold");
          if (env.revokedUrls.includes(lease.url)) revokedWhileLive = true;
          lease.release();
          return lease.url;
        },
        consumer2: async () => {
          const lease = await p2;
          if (!lease) return null;
          if (env.revokedUrls.includes(lease.url)) revokedWhileLive = true;
          await hold("lease2:hold");
          if (env.revokedUrls.includes(lease.url)) revokedWhileLive = true;
          lease.release();
          return lease.url;
        },
        evictOrAbort: () => {
          c1.abort();
          syncPersonPhotoCache([]);
        },
      },
      check(outcomes) {
        expectFulfilled(outcomes.consumer1);
        expectFulfilled(outcomes.consumer2);
        assert.equal(revokedWhileLive, false, "URL must never be revoked while a lease is still live");
        assert.equal(cachedPersonPhoto(personId, sampleAvatar), undefined);
        assert.deepEqual(
          [...env.revokedUrls].sort(),
          [...env.createdUrls].sort(),
          "every created URL must be revoked once after eviction and release"
        );
      },
    };
  });
  assert.ok(schedules > 1);
});

test("#2191: racing readLibrary snapshots never let a slower stale snapshot overwrite a newer photo cache sync", async (t) => {
  const adaId = "race-ada";
  const graceId = "race-grace";
  const graceAvatar: PersonAvatar = { ...sampleAvatar, path: "Grace.png", etag: "grace-1" };
  let fetchImpl: typeof globalThis.fetch = () => Promise.resolve(new Response(null, { status: 404 }));
  const env = stubPhotoEnv(t, (...args) => fetchImpl(...args));
  t.after(() => syncPersonPhotoCache([]));

  const schedules = await exploreSchedules(({ hold }) => {
    syncPersonPhotoCache([]);
    env.createdUrls.length = 0;
    env.revokedUrls.length = 0;
    let libReads = 0;
    const scope = new AbortController();

    fetchImpl = async (input) => {
      const url = requestUrl(input);
      if (url.endsWith("/v1/library")) {
        const readNo = ++libReads;
        await hold(`lib${readNo}:reply`);
        // Stale read 1 omits Grace; fresh read 2 retains Grace (so a missing latestLibraryRead guard evicts Grace!).
        const people =
          readNo === 1
            ? [{ id: adaId, name: "Ada", avatar: sampleAvatar, files: [] }]
            : [
                { id: adaId, name: "Ada", avatar: sampleAvatar, files: [] },
                { id: graceId, name: "Grace", avatar: graceAvatar, files: [] },
              ];
        return new Response(JSON.stringify({ version: `v${readNo}`, people, unassigned: [], unlisted: [] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.endsWith("/v1/disks")) {
        return new Response(JSON.stringify({ disks: [] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      await hold("grace-photo:reply");
      return new Response(new Uint8Array([1, 2, 3]), { status: 200 });
    };

    const readOld = readLibrary(scope.signal, false, false);
    const readNew = readLibrary(scope.signal, false, false);
    return {
      operations: {
        loadGrace: async () => {
          const lease = await acquirePersonPhoto(graceId, graceAvatar, false, scope.signal);
          lease?.release();
        },
      },
      async check(outcomes) {
        await Promise.all([readOld, readNew]);
        expectFulfilled(outcomes.loadGrace);
        assert.ok(
          cachedPersonPhoto(graceId, graceAvatar),
          "slower stale readOld (without Grace) must never evict Grace's photo retained by newer readNew"
        );
        scope.abort();
        assert.deepEqual([...env.revokedUrls].sort(), [...env.createdUrls].sort());
      },
    };
  });
  assert.ok(schedules > 1);
});

test("#2995: a saved but unselected upload invalidates the cached photo and preserves its code", async (t) => {
  const personId = "saved-not-selected";
  t.after(() => invalidatePersonPhoto(personId));
  stubPhotoEnv(t, (_input, init) => {
    if (init?.method === "POST") {
      return Promise.resolve(
        Response.json(
          { error: { code: "photo_saved_not_selected", message: "Saved but not selected" } },
          { status: 409 }
        )
      );
    }
    return Promise.resolve(new Response(new Blob(["photo"], { type: "image/png" })));
  });
  const signal = new AbortController().signal;
  await loadPersonPhoto(personId, sampleAvatar, false, signal);
  assert.ok(cachedPersonPhoto(personId, sampleAvatar));
  await assert.rejects(
    uploadPersonPhoto(personId, new File(["photo"], "portrait.png", { type: "image/png" }), signal),
    (error: unknown) => error instanceof LibraryError && error.code === "photo_saved_not_selected"
  );
  assert.equal(cachedPersonPhoto(personId, sampleAvatar), undefined);
});
