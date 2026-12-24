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
import {
  checkToolInventory,
  desktop,
  desktopTimeoutMs,
  moveWorkspace,
  pickAllowedFolder,
  pickFolder,
} from "../src/settings/api.ts";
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

test("#2785: every settings endpoint declares its expected request lifetime", () => {
  const expected = {
    "state/save": 20_000,
    "ui-preference": 20_000,
    "network-settings": 20_000,
    "open-bundle-workspace": 20_000,
    "next/setup": 20_000,
    "next/setup/job-server": 20_000,
    "next/settings": 20_000,
    "next/settings/save": 20_000,
    "next/problem-report/open": 20_000,
    "next/problem-report/preview": null,
    "next/settings/allowed-roots": null,
    "path/pick": null,
    "next/settings/storage": 20_000,
    "next/tools": null,
  };
  for (const body of [{}, { usage: false, cachedOnly: false }, { usage: true, cachedOnly: true }]) {
    const actual = Object.fromEntries(
      Object.entries(desktopTimeoutMs).map(([path, lifetime]) => [
        path,
        typeof lifetime === "function" ? lifetime(body) : lifetime,
      ])
    );
    assert.deepEqual(actual, {
      ...expected,
      "next/settings/storage": body.usage === true ? null : 20_000,
      "next/tools": body.cachedOnly === true ? 20_000 : null,
    });
  }
});

const avatar: PersonAvatar = { path: "photo.jpg", mtime: 1, media_type: "image/jpeg" };
const paths: Array<{ name: string; call: (signal: AbortSignal) => Promise<unknown>; timeout?: number | null }> = [
  { name: "gene lookup/export", call: (signal) => geneRequest("gene/open", {}, signal), timeout: null },
  { name: "gene labels", call: (signal) => geneRequest("manifest", undefined, signal) },
  { name: "gene result reveal", call: (signal) => geneRequest("result/open", {}, signal) },
  { name: "gene iobio link", call: (signal) => geneRequest("gene/iobio/open", {}, signal) },
  {
    name: "tools/api readArtifact (local)",
    call: (signal) => readArtifact("job", "variants", new URLSearchParams(), signal, false),
    timeout: null,
  },
  {
    name: "tools/api readArtifact (remote)",
    call: (signal) => readArtifact("job", "report", new URLSearchParams(), signal, true),
    timeout: null,
  },
  { name: "library readLibrary", call: (signal) => readLibrary(signal), timeout: null },
  { name: "library readLibrary (remote)", call: (signal) => readLibrary(signal, false, true), timeout: null },
  {
    name: "library cold stale-ok read",
    call: (signal) => readLibrary(signal, true, false, { staleOk: true }),
    timeout: null,
  },
  { name: "library readDisks", call: (signal) => readDisks(signal) },
  { name: "remote-access readDesktopRemoteAccessStatus", call: readDesktopRemoteAccessStatus },
  { name: "remote-access readClientRemoteAccessStatus", call: readClientRemoteAccessStatus },
  { name: "remote-access logoutRemoteAccess", call: logoutRemoteAccess },
  { name: "remote-access updateRemoteAccessConfig", call: () => updateRemoteAccessConfig({ action: "disable" }) },
  { name: "remote-access revokeRemoteSession", call: () => revokeRemoteSession({ id: "session" }) },
  {
    name: "person-photo fetchPersonPhotoBlob",
    call: (signal) => fetchPersonPhotoBlob("person", avatar, false, signal),
    timeout: null,
  },
  {
    name: "person-photo uploadPersonPhoto",
    call: (signal) => uploadPersonPhoto("person", new File(["photo"], "photo.jpg", { type: "image/jpeg" }), signal),
    timeout: null,
  },
  { name: "person-photo removePersonPhoto", call: (signal) => removePersonPhoto("person", signal), timeout: null },
  { name: "library-edit cancelFolderScan", call: () => cancelFolderScan("scan"), timeout: 3_000 },
  { name: "desktop-api readDesktopManifest", call: (signal) => readDesktopManifest(signal, { fresh: true }) },
  { name: "desktop-api desktopBrowsePicker", call: (signal) => desktopBrowsePicker("/v1/browse?root=home", signal) },
  { name: "settings read", call: (signal) => desktop("next/settings", {}, signal) },
  { name: "settings folder picker", call: (signal) => pickAllowedFolder("Choose", undefined, signal), timeout: null },
  {
    name: "settings folder confirmation",
    call: (signal) => desktop("path/pick", { selection: {} }, signal),
    timeout: null,
  },
  { name: "settings tools history", call: (signal) => desktop("next/tools", { cachedOnly: true }, signal) },
  {
    name: "settings tools diagnostics",
    call: (signal) => desktop("next/tools", { diagnostics: true }, signal),
    timeout: null,
  },
  { name: "settings tools stream", call: (signal) => checkToolInventory(true, signal), timeout: null },
  { name: "settings storage placement", call: (signal) => desktop("next/settings/storage", {}, signal) },
  {
    name: "settings storage usage",
    call: (signal) => desktop("next/settings/storage", { usage: true }, signal),
    timeout: null,
  },
  {
    name: "settings allowed roots",
    call: (signal) => desktop("next/settings/allowed-roots", { action: "apply" }, signal),
    timeout: null,
  },
  {
    name: "settings report preview",
    call: (signal) => desktop("next/problem-report/preview", {}, signal),
    timeout: null,
  },
  { name: "settings report open", call: (signal) => desktop("next/problem-report/open", {}, signal) },
  {
    name: "jobs/api checkAlternate",
    call: (signal) => createJobsApi(false, () => "").checkAlternate("job", "/output", signal),
    timeout: 30_000,
  },
  {
    name: "jobs/api startAlternate",
    call: () => createJobsApi(false, () => "").startAlternate("job", "/output", "attempt"),
    timeout: 30_000,
  },
];

for (const { name, call, timeout = DEFAULT_REQUEST_TIMEOUT_MS } of paths) {
  const lifetime = timeout === null ? "caller cancellation" : "the deadline";
  test(`#2785: ${name} uses ${lifetime} and preserves structured errors and 401 notification`, async (t) => {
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
      return Promise.resolve(
        Response.json(
          { error: { code: "test_problem", message: "Problem detail", field: "selected", reason: "conflict" } },
          { status }
        )
      );
    });
    const caller = new AbortController();
    const signal = caller.signal;
    for (status of [409, 401]) {
      await assert.rejects(call(signal), (error: unknown) => {
        assert.ok(error instanceof DesktopApiError);
        assert.equal(error.status, status);
        assert.equal(error.code, "test_problem");
        if (name.startsWith("settings ") || name.startsWith("jobs/api ")) {
          assert.equal(error.message, "Problem detail");
          assert.equal(error.field, "selected");
          assert.equal(error.reason, "conflict");
        }
        return true;
      });
    }
    assert.equal(unauthorized, 1);
    status = 0;
    const pending = call(signal);
    const reason =
      timeout === null
        ? new DOMException("Cancelled", "AbortError")
        : new DOMException("Request timed out", "TimeoutError");
    if (timeout === null) caller.abort(reason);
    else deadline.abort(reason);
    await assert.rejects(pending, (error: unknown) => error === reason);
    assert.deepEqual(durations, timeout === null ? [] : [timeout, timeout, timeout]);
  });
}

// Node's native AbortSignal.timeout does not run on the test clock.
function useDeadlineClock(t: test.TestContext) {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  return t.mock.method(AbortSignal, "timeout", (ms: number) => {
    const controller = new AbortController();
    setTimeout(() => controller.abort(new DOMException("Deadline", "TimeoutError")), ms);
    return controller.signal;
  });
}

test("#2785: workspace move keeps reading NDJSON progress beyond 20 seconds", async (t) => {
  const timeout = useDeadlineClock(t);
  t.mock.method(globalThis, "fetch", (path: string, init: RequestInit) => {
    assert.equal(path, "/api/workspace-location/move");
    const body = new ReadableStream({
      start(controller) {
        const encoder = new TextEncoder();
        init.signal?.addEventListener("abort", () => controller.error(init.signal?.reason));
        controller.enqueue(encoder.encode('{"type":"progress","percent":25}\n'));
        setTimeout(() => {
          if (init.signal?.aborted) return;
          controller.enqueue(encoder.encode('{"type":"complete"}\n'));
          controller.close();
        }, 20_001);
      },
    });
    return Promise.resolve(new Response(body));
  });
  const result = await moveWorkspace("/destination", "revision", (percent) => {
    assert.equal(percent, 25);
    t.mock.timers.tick(20_001);
  });
  assert.equal(result.type, "complete");
  assert.equal(timeout.mock.callCount(), 0);
});

for (const { name, call, expected } of [
  { name: "native folder picker", call: () => pickFolder("Choose"), expected: "/api/path/pick" },
  {
    name: "gene lookup",
    call: () => geneRequest("gene/open", {}, new AbortController().signal),
    expected: { path: "/api/gene/open" },
  },
]) {
  test(`#2785: ${name} can finish after the ordinary settings deadline`, async (t) => {
    useDeadlineClock(t);
    t.mock.method(globalThis, "fetch", async (path: string, init: RequestInit) => {
      await new Promise<void>((resolve) => setTimeout(resolve, 20_001));
      init.signal?.throwIfAborted();
      return Response.json({ path });
    });
    const settings = desktop("next/settings");
    const pending = call();
    t.mock.timers.tick(20_001);
    await assert.rejects(settings, { name: "TimeoutError" });
    assert.deepEqual(await pending, expected);
  });
}

for (const path of ["setup/stream", "next/setup/tool/stream"] as const) {
  test(`#2785: ${path} gains structured errors and 401 handling without a finite stream deadline`, async (t) => {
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
      streamSetup(path, {}, signal, undefined, () => {}),
      (error: unknown) => {
        assert.ok(error instanceof DesktopApiError);
        assert.equal(error.code, "expired");
        assert.equal(error.message, "Sign in again");
        return true;
      }
    );
    assert.equal(unauthorized, 1);
  });
}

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
    "jobs/api.ts": 2,
    "library-edit.ts": 1,
    "routes/access/remote-viewer.ts": 1,
    "server-events.ts": 1,
    "settings/remote-access-api.ts": 1,
  });
});

test("#2785: cached photo reads allow a full scan and still return null and notify on 401", async (t) => {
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
  assert.deepEqual(durations, []);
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
