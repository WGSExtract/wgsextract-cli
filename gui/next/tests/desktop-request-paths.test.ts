import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import {
  DEFAULT_REQUEST_TIMEOUT_MS,
  DesktopApiError,
  desktopBrowsePicker,
  invalidateDesktopManifest,
  readDesktopManifest,
  registerUnauthorizedHandler,
} from "../src/desktop-api.ts";
import { cancelFolderScan } from "../src/library-edit.ts";
import { readDisks, readLibrary, type PersonAvatar } from "../src/library.ts";
import {
  loadPersonPhoto,
  syncPersonPhotoCache,
  fetchPersonPhotoBlob,
  removePersonPhoto,
  uploadPersonPhoto,
} from "../src/person-photo.ts";
import { desktop } from "../src/settings/api.ts";
import {
  readDesktopRemoteAccessStatus,
  readClientRemoteAccessStatus,
  logoutRemoteAccess,
  updateRemoteAccessConfig,
  revokeRemoteSession,
} from "../src/settings/remote-access-api.ts";
import { nativeUpdates } from "../src/settings/updates.ts";
import { streamSetup } from "../src/settings/setup-run.ts";
import { readArtifact } from "../src/tools/api.ts";
import { geneRequest } from "../src/tools/gene/gene.ts";
import { reviewAnalyses } from "../src/batch/review-analyses.ts";
import { analyses, analysisPeople } from "../src/batch/analyses.ts";
import { createJobsApi } from "../src/jobs/api.ts";

const srcDir = fileURLToPath(new URL("../src/", import.meta.url));
function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    return entry.isDirectory() ? sourceFiles(path) : /\.(?:[cm]?[jt]s|svelte)$/.test(entry.name) ? [path] : [];
  });
}

test("#2785: only desktop-api owns raw fetch; no separate EventSource or XMLHttpRequest transport", () => {
  const offenders = sourceFiles(srcDir).flatMap((path) => {
    const name = relative(srcDir, path).replaceAll("\\", "/");
    if (name === "desktop-api.ts") return [];
    return readFileSync(path, "utf8")
      .split("\n")
      .flatMap((line, index) =>
        /\bfetch\s*\(|\bnew\s+(?:EventSource|XMLHttpRequest)\s*\(/.test(line) ? [`${name}:${index + 1}`] : []
      );
  });
  assert.deepEqual(offenders, [], "Route requests through desktop-api.ts");
});

const avatar: PersonAvatar = { path: "photo.jpg", mtime: 1, media_type: "image/jpeg" };
const paths: Array<{ name: string; call: (signal: AbortSignal) => Promise<unknown>; timeout?: number }> = [
  { name: "tools/gene/gene geneRequest", call: (signal) => geneRequest("gene", {}, signal) },
  {
    name: "tools/api readArtifact (remote)",
    call: (signal) => readArtifact("job", "report", new URLSearchParams(), signal, true),
  },
  { name: "library readLibrary", call: (signal) => readLibrary(signal) },
  { name: "library readLibrary (remote)", call: (signal) => readLibrary(signal, false, true) },
  { name: "library readDisks", call: (signal) => readDisks(signal) },
  { name: "remote-access readDesktopRemoteAccessStatus", call: readDesktopRemoteAccessStatus },
  { name: "remote-access readClientRemoteAccessStatus", call: readClientRemoteAccessStatus },
  { name: "remote-access logoutRemoteAccess", call: logoutRemoteAccess },
  { name: "remote-access updateRemoteAccessConfig", call: () => updateRemoteAccessConfig({ action: "disable" }) },
  { name: "remote-access revokeRemoteSession", call: () => revokeRemoteSession({ id: "session" }) },
  {
    name: "person-photo fetchPersonPhotoBlob",
    call: (signal) => fetchPersonPhotoBlob("person", avatar, false, signal),
  },
  {
    name: "person-photo uploadPersonPhoto",
    call: (signal) => uploadPersonPhoto("person", new File(["photo"], "photo.jpg", { type: "image/jpeg" }), signal),
  },
  { name: "person-photo removePersonPhoto", call: (signal) => removePersonPhoto("person", signal) },
  { name: "library-edit cancelFolderScan", call: () => cancelFolderScan("scan"), timeout: 3_000 },
  { name: "desktop-api readDesktopManifest", call: (signal) => readDesktopManifest(signal, { fresh: true }) },
  { name: "desktop-api desktopBrowsePicker", call: (signal) => desktopBrowsePicker("/v1/browse?root=home", signal) },
  { name: "settings/api desktop", call: (signal) => desktop("state", {}, signal) },
  {
    name: "jobs/api checkAlternate",
    call: (signal) => createJobsApi(false, () => "").checkAlternate("job", "/output", signal),
  },
];

for (const { name, call, timeout = DEFAULT_REQUEST_TIMEOUT_MS } of paths) {
  test(`#2785: ${name} uses the deadline and preserves structured errors and 401 notification`, async (t) => {
    t.after(invalidateDesktopManifest);
    let unauthorized = 0;
    t.after(registerUnauthorizedHandler(() => unauthorized++));
    const deadline = new AbortController();
    const durations: number[] = [];
    t.mock.method(AbortSignal, "timeout", (duration: number) => {
      durations.push(duration);
      return deadline.signal;
    });
    let status = 409;
    t.mock.method(globalThis, "fetch", (_input: unknown, init?: RequestInit) => {
      assert.ok(init?.signal);
      if (status === 0) {
        return new Promise<Response>((_resolve, reject) => {
          const signal = init.signal;
          assert.ok(signal);
          signal.addEventListener(
            "abort",
            () => {
              assert.ok(signal.reason instanceof Error);
              reject(signal.reason);
            },
            { once: true }
          );
        });
      }
      return Promise.resolve(Response.json({ error: { code: "test_problem", message: "Problem detail" } }, { status }));
    });
    const signal = new AbortController().signal;
    for (status of [409, 401]) {
      await assert.rejects(call(signal), (error: unknown) => {
        assert.ok(error instanceof DesktopApiError);
        assert.equal(error.status, status);
        assert.equal(error.code, "test_problem");
        return true;
      });
    }
    assert.equal(unauthorized, 1);
    status = 0;
    const pending = call(signal);
    const reason = new DOMException("Request timed out", "TimeoutError");
    deadline.abort(reason);
    await assert.rejects(pending, (error: unknown) => error === reason);
    assert.deepEqual(durations, [timeout, timeout, timeout]);
  });
}

test("#2785: setup streams gain structured errors and 401 handling without a finite stream deadline", async (t) => {
  let unauthorized = 0;
  t.after(registerUnauthorizedHandler(() => unauthorized++));
  const signal = new AbortController().signal;
  t.mock.method(AbortSignal, "timeout", () => {
    throw new Error("A setup stream must not have a total deadline");
  });
  t.mock.method(globalThis, "fetch", (_input: unknown, init?: RequestInit) => {
    assert.equal(init?.signal, signal);
    return Promise.resolve(Response.json({ error: { code: "expired", message: "Sign in again" } }, { status: 401 }));
  });
  await assert.rejects(
    streamSetup("setup/stream", {}, signal, undefined, () => {}),
    (error: unknown) => {
      assert.ok(error instanceof DesktopApiError);
      assert.equal(error.code, "expired");
      assert.equal(error.message, "Sign in again");
      return true;
    }
  );
  assert.equal(unauthorized, 1);
});

test("#2785: library optional reads and missing scan cancellation retain their non-error results", async (t) => {
  t.mock.method(globalThis, "fetch", () =>
    Promise.resolve(Response.json({ error: { code: "not_found" } }, { status: 404 }))
  );
  const signal = new AbortController().signal;
  assert.equal(await readLibrary(signal), null);
  assert.deepEqual(await readDisks(signal, true), []);
  assert.equal(await cancelFolderScan("gone"), undefined);
});

test("#2785: unchecked desktopFetch calls stay in the audited response/stream adapters", () => {
  const inventory = Object.fromEntries(
    sourceFiles(srcDir).flatMap((path) => {
      const name = relative(srcDir, path).replaceAll("\\", "/");
      if (name === "desktop-api.ts") return [];
      const calls = [...readFileSync(path, "utf8").matchAll(/\bdesktopFetch\s*\(/g)].length;
      return calls ? [[name, calls]] : [];
    })
  );
  assert.deepEqual(inventory, {
    "LibraryDialog.svelte": 1,
    "components/ArtifactActions.svelte": 2,
    "jobs/api.ts": 7,
    "library-edit.ts": 1,
    "routes/access/remote-viewer.ts": 1,
    "server-events.ts": 1,
    "settings/api.ts": 2,
    "settings/remote-access-api.ts": 1,
  });
});

test("#2785: failed cached photo reads still return null, with a deadline and unauthorized notification", async (t) => {
  t.after(() => syncPersonPhotoCache([]));
  let unauthorized = 0;
  t.after(registerUnauthorizedHandler(() => unauthorized++));
  const durations: number[] = [];
  t.mock.method(AbortSignal, "timeout", (ms: number) => {
    durations.push(ms);
    return new AbortController().signal;
  });
  t.mock.method(globalThis, "fetch", () =>
    Promise.resolve(Response.json({ error: { code: "expired" } }, { status: 401 }))
  );
  assert.equal(await loadPersonPhoto("unauthorized-photo", avatar, false, new AbortController().signal), null);
  assert.equal(unauthorized, 1);
  assert.deepEqual(durations, [DEFAULT_REQUEST_TIMEOUT_MS]);
});

for (const target of ["/v1/jobs/saved?full=1", "/api/next/jobs/saved/current"]) {
  test(`#2785: batch saved-result lookup ${target} adds a deadline and notifies on 401 without losing its fallback`, async (t) => {
    const analysis = analyses.find(({ op }) => op === "qc/coverage");
    assert.ok(analysis);
    const choices = analysisPeople(analysis, [
      {
        id: "person",
        name: "Person",
        files: [
          {
            id: "reads",
            name: "reads.bam",
            tag: "BAM",
            location: "/fixture/reads.bam",
            status: "ready",
            size_gb: 1,
            readiness: { index: "present" },
          },
        ],
      },
    ]);
    let unauthorized = 0;
    t.after(registerUnauthorizedHandler(() => unauthorized++));
    let called = false;
    t.mock.method(globalThis, "fetch", (input: string | URL | Request, init?: RequestInit) => {
      const path = input instanceof Request ? input.url : String(input);
      if (path === target) {
        called = true;
        assert.ok(init?.signal);
        assert.notEqual(init.signal, signal, "The shared deadline must be combined with caller cancellation");
        return Promise.resolve(Response.json({ error: { code: "expired", message: "Sign in" } }, { status: 401 }));
      }
      if (path === "/v1/ops/qc/coverage")
        return Promise.resolve(Response.json({ op: analysis.op, params: { properties: { input: {}, outdir: {} } } }));
      if (path === "/v1/jobs/saved?full=1")
        return Promise.resolve(Response.json({ params: { input: "/fixture/reads.bam" } }));
      if (path === "/v1/estimate") return Promise.resolve(Response.json({ ready: false, diagnostics: [] }));
      throw new Error(`Unexpected request: ${path}`);
    });
    const signal = new AbortController().signal;
    const plan = await reviewAnalyses(
      analysis,
      choices,
      [{ id: "saved", op: analysis.op, status: "succeeded", created: "2026-01-01" }],
      false,
      signal
    );
    assert.equal(called, true);
    assert.equal(unauthorized, 1);
    assert.equal(plan.notes?.length, 1);
  });
}

test("#2785: nativeUpdates handles a timed-out or unauthorized settings read quietly without checking for updates", async (t) => {
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  let updateChecks = 0;
  const windowStub = Object.assign(new EventTarget(), {
    __TAURI__: {
      core: {
        invoke: () => {
          updateChecks++;
          return Promise.resolve({});
        },
      },
    },
  });
  Object.defineProperty(globalThis, "window", { configurable: true, value: windowStub });
  t.after(() => {
    if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
    else Reflect.deleteProperty(globalThis, "window");
  });
  let unauthorized = 0;
  t.after(registerUnauthorizedHandler(() => unauthorized++));
  const deadline = new AbortController();
  const durations: number[] = [];
  t.mock.method(AbortSignal, "timeout", (ms: number) => {
    durations.push(ms);
    return deadline.signal;
  });
  let failWithTimeout = false;
  t.mock.method(globalThis, "fetch", (_input: unknown, init?: RequestInit) => {
    if (!failWithTimeout) return Promise.resolve(Response.json({ error: { code: "expired" } }, { status: 401 }));
    return new Promise<Response>((_resolve, reject) => {
      assert.ok(init?.signal);
      init.signal.addEventListener("abort", () => reject(new DOMException("Deadline", "TimeoutError")), { once: true });
    });
  });
  const updates = nativeUpdates(
    () => assert.fail("No update result expected"),
    () => assert.fail("Startup failures stay quiet")
  );
  t.after(() => updates.dispose());
  await updates.check();
  assert.equal(unauthorized, 1);
  failWithTimeout = true;
  const pending = updates.check();
  deadline.abort();
  await pending;
  assert.deepEqual(durations, [DEFAULT_REQUEST_TIMEOUT_MS, DEFAULT_REQUEST_TIMEOUT_MS]);
  assert.equal(updateChecks, 0);
});
