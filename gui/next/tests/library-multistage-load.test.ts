import assert from "node:assert/strict";
import test from "node:test";
import { readLibrary } from "../src/library.ts";

function withMockBrowser(fetchImpl: typeof globalThis.fetch, fn: () => Promise<void>) {
  const prevWindow = (globalThis as { window?: unknown }).window;
  const prevDocument = (globalThis as { document?: unknown }).document;
  const prevLocation = (globalThis as { location?: unknown }).location;
  const prevFetch = globalThis.fetch;

  (globalThis as { window?: unknown }).window = { __GFC_API_TOKEN__: "test-token" };
  (globalThis as { document?: unknown }).document = { querySelector: () => null };
  (globalThis as { location?: unknown }).location = { origin: "http://127.0.0.1:48120" };
  globalThis.fetch = fetchImpl;

  return fn().finally(() => {
    (globalThis as { window?: unknown }).window = prevWindow;
    (globalThis as { document?: unknown }).document = prevDocument;
    (globalThis as { location?: unknown }).location = prevLocation;
    globalThis.fetch = prevFetch;
  });
}

function jsonResponse(body: unknown, init: { status?: number; headers?: Record<string, string> } = {}) {
  return new Response(JSON.stringify(body), {
    status: init.status ?? 200,
    headers: { "content-type": "application/json", ...(init.headers ?? {}) },
  });
}

function requestPath(input: string | URL | Request): string {
  if (input instanceof URL) return input.pathname + input.search;
  if (typeof input === "string") return input;
  const parsed = new URL(input.url);
  return parsed.pathname + parsed.search;
}

function headerValue(init: RequestInit | undefined, name: string): string | null {
  if (!init?.headers) return null;
  return new Headers(init.headers).get(name);
}

test("#2738: readLibrary sends X-WGSE-Library-Stale-OK: 1 on canonical URL, reports X-WGSE-Library-Stale, and skips /v1/disks on Stage 1", async () => {
  const seen: { url: string; staleHeader: string | null }[] = [];
  const controller = new AbortController();

  await withMockBrowser(
    (input, init) => {
      const url = requestPath(input);
      const staleHeader = headerValue(init, "X-WGSE-Library-Stale-OK");
      seen.push({ url, staleHeader });
      if (url === "/v1/library?include_unlisted=1" && staleHeader === "1") {
        return Promise.resolve(
          jsonResponse(
            {
              version: "v1-stale",
              people: [{ id: "a".repeat(32), name: "Alice", files: [] }],
              unassigned: [],
              unlisted: [],
            },
            { headers: { "X-WGSE-Library-Stale": "1" } }
          )
        );
      }
      if (url === "/v1/library?include_unlisted=1") {
        return Promise.resolve(
          jsonResponse({
            version: "v2-fresh",
            people: [
              { id: "a".repeat(32), name: "Alice", files: [] },
              { id: "b".repeat(32), name: "Bob", files: [] },
            ],
            unassigned: [],
            unlisted: [],
          })
        );
      }
      if (url === "/v1/disks") {
        return Promise.resolve(
          jsonResponse({
            disks: [{ id: "d1", name: "Data", free_bytes: 20e9, reserved_bytes: 0, known_reserved_bytes: 0 }],
          })
        );
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    },
    async () => {
      const stage1 = await readLibrary(controller.signal, true, false, { staleOk: true });
      assert.ok(stage1);
      assert.equal(stage1.stale, true);
      assert.equal(stage1.version, "v1-stale");
      assert.equal(stage1.people.length, 1);
      assert.deepEqual(stage1.disks, []);
      assert.deepEqual(seen, [{ url: "/v1/library?include_unlisted=1", staleHeader: "1" }]);

      const stage2 = await readLibrary(controller.signal, true, false, { staleOk: false });
      assert.ok(stage2);
      assert.equal(stage2.stale, false);
      assert.equal(stage2.version, "v2-fresh");
      assert.equal(stage2.people.length, 2);
      assert.equal(stage2.disks.length, 1);
      assert.deepEqual(seen, [
        { url: "/v1/library?include_unlisted=1", staleHeader: "1" },
        { url: "/v1/library?include_unlisted=1", staleHeader: null },
        { url: "/v1/disks", staleHeader: null },
      ]);
    }
  );
  controller.abort();
});

test("#2738: readLibrary works seamlessly when a server ignores X-WGSE-Library-Stale-OK and keeps remote URL canonical", async () => {
  const seen: { url: string; staleHeader: string | null }[] = [];
  const controller = new AbortController();

  await withMockBrowser(
    (input, init) => {
      const url = requestPath(input);
      const staleHeader = headerValue(init, "X-WGSE-Library-Stale-OK");
      seen.push({ url, staleHeader });
      if (url === "/v1/library?include_unlisted=1") {
        return Promise.resolve(jsonResponse({ version: "fresh-only", people: [], unassigned: [], unlisted: [] }));
      }
      if (url === "/v1/disks") {
        return Promise.resolve(jsonResponse({ disks: [] }));
      }
      if (url === "/api/next/library") {
        return Promise.resolve(
          jsonResponse({
            version: "remote-fresh",
            people: [{ id: "c".repeat(32), name: "Carol", files: [] }],
            unassigned: [],
          })
        );
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    },
    async () => {
      const desktop = await readLibrary(controller.signal, true, false, { staleOk: true });
      assert.ok(desktop);
      assert.equal(desktop.stale, false);
      assert.equal(desktop.version, "fresh-only");

      const remote = await readLibrary(controller.signal, false, true, { staleOk: true });
      assert.ok(remote);
      assert.equal(remote.stale, false);
      assert.equal(remote.version, "remote-fresh");
      assert.equal(remote.people[0]?.name, "Carol");

      assert.deepEqual(seen, [
        { url: "/v1/library?include_unlisted=1", staleHeader: "1" },
        { url: "/v1/disks", staleHeader: null },
        { url: "/api/next/library", staleHeader: "1" },
      ]);
    }
  );
  controller.abort();
});

test("readLibrary preserves scan truncation for both local and remote consumers", async () => {
  for (const remote of [false, true]) {
    for (const truncated of [true, false]) {
      await withMockBrowser(
        () => Promise.resolve(jsonResponse({ people: [], unassigned: [], unlisted: [], disks: [], truncated })),
        async () => {
          const result = await readLibrary(new AbortController().signal, false, remote);
          assert.equal(result && "truncated" in result && result.truncated, truncated);
        }
      );
    }
  }
});

test("#3277: only a fresh local Library read carries the workspace picker scope", async () => {
  const controller = new AbortController();
  await withMockBrowser(
    (input, init) => {
      if (requestPath(input) === "/v1/disks") return Promise.resolve(jsonResponse({ disks: [] }));
      const stale = headerValue(init, "X-WGSE-Library-Stale-OK") === "1";
      const headers = { "X-WGSE-Picker-Scope": "scope", "X-WGSE-Library-Stale": stale ? "1" : "0" };
      return Promise.resolve(jsonResponse({ people: [], unassigned: [] }, { headers }));
    },
    async () => {
      const fresh = await readLibrary(controller.signal, true);
      const stale = await readLibrary(controller.signal, true, false, { staleOk: true });
      const remote = await readLibrary(controller.signal, false, true);
      assert.equal(fresh?.pickerScope, "scope");
      assert.equal(stale?.pickerScope, undefined);
      assert.equal(remote?.pickerScope, undefined);
    }
  );
  controller.abort();
});
