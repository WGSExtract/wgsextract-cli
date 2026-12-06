import assert from "node:assert/strict";
import test from "node:test";
import type { PersonAvatar } from "../src/library.ts";
import { cachedPersonPhoto, invalidatePersonPhoto, loadPersonPhoto } from "../src/person-photo.ts";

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
